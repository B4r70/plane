# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

# Django imports
from django.db import transaction

# Third party imports
from rest_framework import serializers

# Module imports
from .base import BaseSerializer
from plane.db.models import Page, Project, ProjectPage
from plane.utils.content_validator import validate_html_content


class PageSerializer(BaseSerializer):
    """Page metadata for list responses. Content is in PageDetailSerializer."""

    class Meta:
        model = Page
        fields = [
            "id",
            "name",
            "access",
            "color",
            "parent",
            "is_locked",
            "archived_at",
            "workspace",
            "view_props",
            "logo_props",
            "external_id",
            "external_source",
            "owned_by",
            "created_at",
            "updated_at",
            "created_by",
            "updated_by",
        ]
        read_only_fields = [
            "id",
            "workspace",
            "owned_by",
            "is_locked",
            "archived_at",
            "created_at",
            "updated_at",
            "created_by",
            "updated_by",
        ]
        extra_kwargs = {"name": {"required": True, "allow_blank": False}}

    def validate_parent(self, value):
        if value is None:
            return value

        project_id = self.context.get("project_id") or (
            self.instance
            and self.instance.project_pages.values_list("project_id", flat=True).first()
        )

        # Parent must belong to the same project, be visible, unarchived, unlocked
        if project_id:
            if not ProjectPage.objects.filter(
                page_id=value.id, project_id=project_id, deleted_at__isnull=True
            ).exists():
                raise serializers.ValidationError(
                    "Parent page must belong to the same project"
                )
            if value.archived_at is not None:
                raise serializers.ValidationError(
                    "Parent page must not be archived"
                )
            if value.is_locked:
                raise serializers.ValidationError(
                    "Parent page must not be locked"
                )
            if value.access == Page.PRIVATE_ACCESS:
                raise serializers.ValidationError(
                    "Parent page must not be private"
                )

        # Cycle detection
        if self.instance:
            visited = set()
            ancestor = value
            while ancestor is not None:
                if ancestor.id == self.instance.id:
                    raise serializers.ValidationError(
                        "Parent page cannot be the page itself or one of its descendants"
                    )
                if ancestor.id in visited:
                    raise serializers.ValidationError(
                        "Parent page hierarchy contains a cycle"
                    )
                visited.add(ancestor.id)
                ancestor = ancestor.parent

        return value


class PageDetailSerializer(PageSerializer):
    """Extended serializer including HTML content."""

    description_html = serializers.CharField(required=False, allow_blank=True)

    class Meta(PageSerializer.Meta):
        fields = PageSerializer.Meta.fields + ["description_html"]

    def validate_description_html(self, value):
        if value:
            is_valid, error_msg, sanitized_html = validate_html_content(value)
            if not is_valid:
                raise serializers.ValidationError(
                    error_msg or "html content is not valid"
                )
            if sanitized_html is not None:
                return sanitized_html
        return value

    def create(self, validated_data):
        project_id = self.context["project_id"]
        owned_by_id = self.context["owned_by_id"]

        project = Project.objects.get(pk=project_id)

        with transaction.atomic():
            page = Page.objects.create(
                **validated_data,
                owned_by_id=owned_by_id,
                created_by_id=owned_by_id,
                updated_by_id=owned_by_id,
                workspace_id=project.workspace_id,
            )
            ProjectPage.objects.create(
                workspace_id=page.workspace_id,
                project_id=project_id,
                page_id=page.id,
                created_by_id=page.created_by_id,
                updated_by_id=page.updated_by_id,
            )

        return page
