# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

# Python imports
import json

# Django imports
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

# Third party imports
from rest_framework import status
from rest_framework.response import Response
from drf_spectacular.utils import OpenApiResponse, OpenApiRequest

# Module imports
from plane.api.serializers import PageSerializer, PageDetailSerializer
from plane.app.permissions import ROLE, ProjectEntityPermission
from plane.app.views.page.base import unarchive_archive_page_and_descendants
from plane.bgtasks.page_transaction_task import page_transaction
from plane.bgtasks.page_version_task import track_page_version
from plane.db.models import Page, Project, ProjectMember, ProjectPage, UserFavorite, UserRecentVisit
from .base import BaseAPIView
from plane.utils.openapi import (
    page_docs,
    PAGE_ID_PARAMETER,
    CURSOR_PARAMETER,
    PER_PAGE_PARAMETER,
    FIELDS_PARAMETER,
    EXPAND_PARAMETER,
    create_paginated_response,
    PAGE_CREATE_EXAMPLE,
    PAGE_UPDATE_EXAMPLE,
    PAGE_EXAMPLE,
    INVALID_REQUEST_RESPONSE,
    DELETED_RESPONSE,
    ARCHIVED_RESPONSE,
    UNARCHIVED_RESPONSE,
)


# -- A01: patchable fields for non-owner members (A02 restricts lock/access) --
_MEMBER_PATCHABLE = {"name", "description_html", "color", "view_props", "logo_props", "external_id", "external_source"}
_OWNER_ONLY = {"access", "parent"}


def _project_page_queryset(slug, project_id, user):
    """Pages of a project visible to the user: own pages plus public ones.

    A01: filters require an *active* ProjectPage link in this exact project
    (project_pages__project_id + project_pages__deleted_at) so a soft-deleted
    link or a cross-project page cannot leak through separate join rows.

    A01: guests without guest_view_all_features see only their own pages.
    """
    membership = ProjectMember.objects.filter(
        workspace__slug=slug, project_id=project_id, member=user, is_active=True
    ).values_list("role", flat=True).first()

    qs = (
        Page.objects.filter(workspace__slug=slug)
        .filter(
            project_pages__project_id=project_id,
            project_pages__deleted_at__isnull=True,
        )
        .filter(
            project_pages__project__project_projectmember__member=user,
            project_pages__project__project_projectmember__is_active=True,
            project_pages__project__archived_at__isnull=True,
        )
    )

    if membership == ROLE.GUEST.value:
        if not Project.objects.filter(pk=project_id, guest_view_all_features=True).exists():
            return qs.filter(owned_by=user).distinct()

    return qs.filter(Q(owned_by=user) | Q(access=Page.PUBLIC_ACCESS)).distinct()


class PageListCreateAPIEndpoint(BaseAPIView):
    serializer_class = PageSerializer
    model = Page
    permission_classes = [ProjectEntityPermission]
    use_read_replica = True

    def get_queryset(self):
        return _project_page_queryset(
            self.kwargs.get("slug"), self.kwargs.get("project_id"), self.request.user
        ).select_related("workspace", "owned_by")

    @page_docs(
        operation_id="create_page",
        summary="Create page",
        description="Create a new page in a project with HTML content.",
        request=OpenApiRequest(
            request=PageDetailSerializer,
            examples=[PAGE_CREATE_EXAMPLE],
        ),
        responses={
            201: OpenApiResponse(
                description="Page created",
                response=PageDetailSerializer,
                examples=[PAGE_EXAMPLE],
            ),
            400: INVALID_REQUEST_RESPONSE,
        },
    )
    def post(self, request, slug, project_id):
        serializer = PageDetailSerializer(
            data=request.data,
            context={"project_id": project_id, "owned_by_id": request.user.id},
        )
        if serializer.is_valid():
            # A04: dedup only against pages the caller can see
            if request.data.get("external_id") and request.data.get("external_source"):
                visible_qs = _project_page_queryset(slug, project_id, request.user)
                existing = visible_qs.filter(
                    external_source=request.data.get("external_source"),
                    external_id=request.data.get("external_id"),
                ).first()
                if existing:
                    return Response(
                        {
                            "error": "Page with the same external id and external source already exists",
                            "id": str(existing.id),
                        },
                        status=status.HTTP_409_CONFLICT,
                    )

            page = serializer.save()
            # A03: capture page transaction with sanitized content
            page_transaction.delay(
                new_description_html=page.description_html or "<p></p>",
                old_description_html=None,
                page_id=str(page.id),
            )
            # A03: capture version history (parity with internal pipeline)
            track_page_version.delay(
                page_id=str(page.id),
                existing_instance=None,
                user_id=str(request.user.id),
            )
            return Response(PageDetailSerializer(page).data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @page_docs(
        operation_id="list_pages",
        summary="List pages",
        description="Retrieve all pages in a project visible to the requesting user.",
        parameters=[CURSOR_PARAMETER, PER_PAGE_PARAMETER, FIELDS_PARAMETER, EXPAND_PARAMETER],
        responses={
            200: create_paginated_response(
                PageSerializer, "PaginatedPageResponse", "Paginated list of pages", "Paginated Pages",
            ),
        },
    )
    def get(self, request, slug, project_id):
        return self.paginate(
            request=request,
            queryset=(self.get_queryset()),
            on_results=lambda pages: PageSerializer(pages, many=True, fields=self.fields, expand=self.expand).data,
        )


class PageDetailAPIEndpoint(BaseAPIView):
    serializer_class = PageDetailSerializer
    model = Page
    permission_classes = [ProjectEntityPermission]
    use_read_replica = True

    def get_queryset(self):
        return _project_page_queryset(
            self.kwargs.get("slug"), self.kwargs.get("project_id"), self.request.user
        ).select_related("workspace", "owned_by")

    @page_docs(
        operation_id="retrieve_page",
        summary="Retrieve page",
        description="Retrieve details of a specific page including its HTML content.",
        parameters=[PAGE_ID_PARAMETER],
        responses={
            200: OpenApiResponse(
                description="Page retrieved",
                response=PageDetailSerializer,
                examples=[PAGE_EXAMPLE],
            ),
        },
    )
    def get(self, request, slug, project_id, pk):
        serializer = PageDetailSerializer(
            self.get_queryset().get(pk=pk),
            fields=self.fields,
            expand=self.expand,
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

    @page_docs(
        operation_id="update_page",
        summary="Update page",
        description="Partially update an existing page's properties or HTML content.",
        parameters=[PAGE_ID_PARAMETER],
        request=OpenApiRequest(request=PageDetailSerializer, examples=[PAGE_UPDATE_EXAMPLE]),
        responses={
            200: OpenApiResponse(
                description="Page updated",
                response=PageDetailSerializer,
                examples=[PAGE_EXAMPLE],
            ),
            400: INVALID_REQUEST_RESPONSE,
        },
    )
    def patch(self, request, slug, project_id, pk):
        page = self.get_queryset().get(pk=pk)

        # A02: locked pages cannot be changed at all via the external API
        if page.is_locked:
            return Response({"error": "Page is locked"}, status=status.HTTP_400_BAD_REQUEST)

        # A02: archived pages cannot be changed
        if page.archived_at is not None:
            return Response({"error": "Page is archived"}, status=status.HTTP_400_BAD_REQUEST)

        # A02: restrict writable fields — owner can also change access and parent
        supplied = set(request.data.keys())
        allowed = set(_MEMBER_PATCHABLE)
        if page.owned_by_id == request.user.id:
            allowed |= _OWNER_ONLY
        rejected = supplied - allowed
        if rejected:
            return Response(
                {"error": f"Cannot update: {', '.join(sorted(rejected))}"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # A05: access type coercion
        if "access" in request.data:
            try:
                requested_access = int(request.data["access"])
            except (TypeError, ValueError):
                return Response({"error": "Invalid access value"}, status=status.HTTP_400_BAD_REQUEST)
            if page.access != requested_access and page.owned_by_id != request.user.id:
                return Response(
                    {"error": "Access cannot be updated since this page is owned by someone else"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # A04: external_id dedup on PATCH
        if request.data.get("external_id") and (
            page.external_id != str(request.data.get("external_id"))
            or (
                request.data.get("external_source")
                and page.external_source != request.data.get("external_source")
            )
        ):
            visible_qs = _project_page_queryset(slug, project_id, request.user)
            if visible_qs.filter(
                external_source=request.data.get("external_source", page.external_source),
                external_id=request.data.get("external_id"),
            ).exists():
                return Response(
                    {"error": "Page with the same external id and external source already exists"},
                    status=status.HTTP_409_CONFLICT,
                )

        # A03: capture pre-update state for version tracking
        old_description_html = page.description_html
        existing_instance = json.dumps(
            {"description_html": old_description_html}, cls=DjangoJSONEncoder
        )

        serializer = PageDetailSerializer(
            page, data=request.data, partial=True, context={"project_id": project_id},
        )
        if serializer.is_valid():
            page = serializer.save()

            # A03: when description_html changes, clear the Yjs binary so the
            # collaboration service reconverts from HTML on next editor open
            # (fetchDocument converts only when binaryData.byteLength === 0).
            if request.data.get("description_html") is not None:
                Page.objects.filter(pk=pk).update(
                    description_binary=None, description_json={},
                )
                page_transaction.delay(
                    new_description_html=page.description_html or "<p></p>",
                    old_description_html=old_description_html,
                    page_id=str(pk),
                )

            # A03: capture version history (parity with internal pipeline)
            track_page_version.delay(
                page_id=str(pk),
                existing_instance=existing_instance,
                user_id=str(request.user.id),
            )
            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @page_docs(
        operation_id="delete_page",
        summary="Delete page",
        description="Permanently remove a page. Must be archived first; only owner or project admin.",
        parameters=[PAGE_ID_PARAMETER],
        responses={204: DELETED_RESPONSE, 400: INVALID_REQUEST_RESPONSE},
    )
    def delete(self, request, slug, project_id, pk):
        page = self.get_queryset().get(pk=pk)

        if page.archived_at is None:
            return Response(
                {"error": "The page should be archived before deleting"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if page.owned_by_id != request.user.id and (
            not ProjectMember.objects.filter(
                workspace__slug=slug,
                member=request.user,
                role=ROLE.ADMIN.value,
                project_id=project_id,
                is_active=True,
            ).exists()
        ):
            return Response(
                {"error": "Only admin or owner can delete the page"},
                status=status.HTTP_403_FORBIDDEN,
            )

        with transaction.atomic():
            Page.objects.filter(
                parent_id=pk,
                project_pages__project_id=project_id,
                workspace__slug=slug,
                project_pages__deleted_at__isnull=True,
            ).update(parent=None)

            page.delete()
            UserFavorite.objects.filter(
                project=project_id, workspace__slug=slug,
                entity_identifier=pk, entity_type="page",
            ).delete()
            UserRecentVisit.objects.filter(
                project_id=project_id, workspace__slug=slug,
                entity_identifier=pk, entity_name="page",
            ).delete(soft=False)
        return Response(status=status.HTTP_204_NO_CONTENT)


class PageArchiveUnarchiveAPIEndpoint(BaseAPIView):
    serializer_class = PageSerializer
    model = Page
    permission_classes = [ProjectEntityPermission]

    def get_queryset(self):
        return _project_page_queryset(
            self.kwargs.get("slug"), self.kwargs.get("project_id"), self.request.user
        )

    @page_docs(
        operation_id="archive_page",
        summary="Archive page",
        description="Archive a page and its nested pages. Only owner or project admin.",
        parameters=[PAGE_ID_PARAMETER],
        responses={200: ARCHIVED_RESPONSE, 400: INVALID_REQUEST_RESPONSE},
    )
    def post(self, request, slug, project_id, pk):
        page = self.get_queryset().get(pk=pk)

        if (
            ProjectMember.objects.filter(
                project_id=project_id, member=request.user,
                is_active=True, role__lte=ROLE.MEMBER.value,
            ).exists()
            and request.user.id != page.owned_by_id
        ):
            return Response(
                {"error": "Only the owner or admin can archive the page"},
                status=status.HTTP_403_FORBIDDEN,
            )

        UserFavorite.objects.filter(
            entity_type="page", entity_identifier=pk,
            project_id=project_id, workspace__slug=slug,
        ).delete()

        # A05: timezone-aware timestamp
        now = timezone.now()
        unarchive_archive_page_and_descendants(pk, now)

        return Response({"archived_at": now.isoformat()}, status=status.HTTP_200_OK)

    @page_docs(
        operation_id="unarchive_page",
        summary="Unarchive page",
        description="Restore an archived page and its nested pages. Only owner or project admin.",
        parameters=[PAGE_ID_PARAMETER],
        responses={204: UNARCHIVED_RESPONSE, 400: INVALID_REQUEST_RESPONSE},
    )
    def delete(self, request, slug, project_id, pk):
        page = self.get_queryset().get(pk=pk)

        if (
            ProjectMember.objects.filter(
                project_id=project_id, member=request.user,
                is_active=True, role__lte=ROLE.MEMBER.value,
            ).exists()
            and request.user.id != page.owned_by_id
        ):
            return Response(
                {"error": "Only the owner or admin can unarchive the page"},
                status=status.HTTP_403_FORBIDDEN,
            )

        if page.parent_id and page.parent.archived_at:
            page.parent = None
            page.save(update_fields=["parent"])

        unarchive_archive_page_and_descendants(pk, None)

        return Response(status=status.HTTP_204_NO_CONTENT)
