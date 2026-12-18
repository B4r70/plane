# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Contract tests for the external page API (api/v1).

Covers A01 (authorization, guest handling), A02 (lock/archive/parent/delete),
A03 (version tracking, page_transaction), A04 (external_id dedup, private
page ID leak), A05 (timezone.now), A06 (rollback safety / content audit).
"""

import pytest
from rest_framework import status
from uuid import uuid4

from plane.db.models import Page, Project, ProjectMember, ProjectPage


def _url(slug, project_id, suffix=""):
    return f"/api/v1/workspaces/{slug}/projects/{project_id}/pages/{suffix}"


@pytest.fixture
def project(db, workspace, create_user):
    proj = Project.objects.create(
        name="Page Test Project",
        identifier="PTP",
        workspace=workspace,
        created_by=create_user,
        page_view=True,
    )
    ProjectMember.objects.create(
        project=proj, member=proj.workspace.owner, role=20, is_active=True,
    )
    return proj


@pytest.fixture
def page(db, project, create_user):
    p = Page.objects.create(
        name="Test Page",
        description_html="<p>hello</p>",
        workspace=project.workspace,
        owned_by=create_user,
        created_by=create_user,
        updated_by=create_user,
    )
    ProjectPage.objects.create(
        workspace=project.workspace, project=project, page=p,
        created_by=create_user, updated_by=create_user,
    )
    return p


@pytest.fixture
def guest_user(db, workspace, project):
    from plane.db.models import User, WorkspaceMember
    from plane.db.models.api import APIToken

    user = User.objects.create(email="guest@plane.so", username=uuid4().hex)
    user.set_password("guest-pass")
    user.save()
    WorkspaceMember.objects.create(workspace=workspace, member=user, role=5)
    ProjectMember.objects.create(project=project, member=user, role=5, is_active=True)
    token = APIToken.objects.create(user=user, label="Guest Token", token="guest-token-123")
    return user, token


@pytest.fixture
def member_user(db, workspace, project):
    from plane.db.models import User, WorkspaceMember
    from plane.db.models.api import APIToken

    user = User.objects.create(email="member@plane.so", username=uuid4().hex)
    user.set_password("member-pass")
    user.save()
    WorkspaceMember.objects.create(workspace=workspace, member=user, role=15)
    ProjectMember.objects.create(project=project, member=user, role=15, is_active=True)
    token = APIToken.objects.create(user=user, label="Member Token", token="member-token-123")
    return user, token


# ---------------------------------------------------------------------------
# Basic CRUD
# ---------------------------------------------------------------------------


@pytest.mark.contract
class TestPageCRUD:

    @pytest.mark.django_db
    def test_create_page(self, api_key_client, workspace, project):
        url = _url(workspace.slug, project.id)
        resp = api_key_client.post(url, {
            "name": "New Page", "description_html": "<p>content</p>",
        }, format="json")
        assert resp.status_code == status.HTTP_201_CREATED
        data = resp.json()
        assert data["name"] == "New Page"
        assert "description_html" in data
        assert Page.objects.filter(id=data["id"]).exists()

    @pytest.mark.django_db
    def test_list_pages(self, api_key_client, workspace, project, page):
        url = _url(workspace.slug, project.id)
        resp = api_key_client.get(url)
        assert resp.status_code == status.HTTP_200_OK
        results = resp.json().get("results", resp.json())
        ids = [str(r["id"]) for r in results] if isinstance(results, list) else []
        assert str(page.id) in ids

    @pytest.mark.django_db
    def test_retrieve_page(self, api_key_client, workspace, project, page):
        url = _url(workspace.slug, project.id, f"{page.id}/")
        resp = api_key_client.get(url)
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["id"] == str(page.id)
        assert "description_html" in resp.json()

    @pytest.mark.django_db
    def test_patch_page(self, api_key_client, workspace, project, page):
        url = _url(workspace.slug, project.id, f"{page.id}/")
        resp = api_key_client.patch(url, {"name": "Renamed"}, format="json")
        assert resp.status_code == status.HTTP_200_OK
        page.refresh_from_db()
        assert page.name == "Renamed"

    @pytest.mark.django_db
    def test_patch_description_html(self, api_key_client, workspace, project, page):
        url = _url(workspace.slug, project.id, f"{page.id}/")
        resp = api_key_client.patch(url, {
            "description_html": "<p>updated</p>",
        }, format="json")
        assert resp.status_code == status.HTTP_200_OK
        page.refresh_from_db()
        assert "updated" in page.description_html

    @pytest.mark.django_db
    def test_delete_requires_archive_first(self, api_key_client, workspace, project, page):
        url = _url(workspace.slug, project.id, f"{page.id}/")
        resp = api_key_client.delete(url)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    @pytest.mark.django_db
    def test_archive_then_delete(self, api_key_client, workspace, project, page):
        archive_url = _url(workspace.slug, project.id, f"{page.id}/archive/")
        resp = api_key_client.post(archive_url)
        assert resp.status_code == status.HTTP_200_OK

        delete_url = _url(workspace.slug, project.id, f"{page.id}/")
        resp = api_key_client.delete(delete_url)
        assert resp.status_code == status.HTTP_204_NO_CONTENT
        assert not Page.objects.filter(id=page.id).exists()

    @pytest.mark.django_db
    def test_unarchive(self, api_key_client, workspace, project, page):
        archive_url = _url(workspace.slug, project.id, f"{page.id}/archive/")
        api_key_client.post(archive_url)

        resp = api_key_client.delete(archive_url)
        assert resp.status_code == status.HTTP_204_NO_CONTENT
        page.refresh_from_db()
        assert page.archived_at is None


# ---------------------------------------------------------------------------
# A01: Authorization — guest handling, private pages
# ---------------------------------------------------------------------------


@pytest.mark.contract
class TestPageAuthorization:

    @pytest.mark.django_db
    def test_guest_without_feature_flag_sees_only_own_pages(
        self, api_client, workspace, project, page, guest_user
    ):
        """A01: guest without guest_view_all_features cannot see other users' pages."""
        guest, token = guest_user
        api_client.credentials(HTTP_X_API_KEY=token.token)
        url = _url(workspace.slug, project.id)
        resp = api_client.get(url)
        assert resp.status_code == status.HTTP_200_OK
        results = resp.json().get("results", resp.json())
        ids = {str(r["id"]) for r in results} if isinstance(results, list) else set()
        assert str(page.id) not in ids

    @pytest.mark.django_db
    def test_guest_with_feature_flag_sees_public_pages(
        self, api_client, workspace, project, page, guest_user
    ):
        """A01: guest with guest_view_all_features sees public pages."""
        Project.objects.filter(pk=project.id).update(guest_view_all_features=True)
        guest, token = guest_user
        api_client.credentials(HTTP_X_API_KEY=token.token)
        url = _url(workspace.slug, project.id)
        resp = api_client.get(url)
        assert resp.status_code == status.HTTP_200_OK
        results = resp.json().get("results", resp.json())
        ids = {str(r["id"]) for r in results} if isinstance(results, list) else set()
        assert str(page.id) in ids

    @pytest.mark.django_db
    def test_private_page_invisible_to_non_owner(
        self, api_client, workspace, project, create_user, member_user
    ):
        """A01: private page visible only to owner."""
        priv = Page.objects.create(
            name="Private", description_html="<p>secret</p>",
            workspace=workspace, owned_by=create_user,
            created_by=create_user, updated_by=create_user,
            access=Page.PRIVATE_ACCESS,
        )
        ProjectPage.objects.create(
            workspace=workspace, project=project, page=priv,
            created_by=create_user, updated_by=create_user,
        )
        member, token = member_user
        api_client.credentials(HTTP_X_API_KEY=token.token)
        url = _url(workspace.slug, project.id)
        resp = api_client.get(url)
        results = resp.json().get("results", resp.json())
        ids = {str(r["id"]) for r in results} if isinstance(results, list) else set()
        assert str(priv.id) not in ids

    @pytest.mark.django_db
    def test_cross_project_page_invisible(
        self, api_key_client, workspace, create_user
    ):
        """A01: page from project A not visible via project B endpoint."""
        proj_a = Project.objects.create(
            name="A", identifier="PA", workspace=workspace, created_by=create_user,
        )
        ProjectMember.objects.create(project=proj_a, member=create_user, role=20, is_active=True)
        proj_b = Project.objects.create(
            name="B", identifier="PB", workspace=workspace, created_by=create_user,
        )
        ProjectMember.objects.create(project=proj_b, member=create_user, role=20, is_active=True)

        p = Page.objects.create(
            name="In A", workspace=workspace, owned_by=create_user,
            created_by=create_user, updated_by=create_user,
        )
        ProjectPage.objects.create(
            workspace=workspace, project=proj_a, page=p,
            created_by=create_user, updated_by=create_user,
        )

        url = _url(workspace.slug, proj_b.id)
        resp = api_key_client.get(url)
        results = resp.json().get("results", resp.json())
        ids = {str(r["id"]) for r in results} if isinstance(results, list) else set()
        assert str(p.id) not in ids


# ---------------------------------------------------------------------------
# A02: Lock, archive, parent, delete restrictions
# ---------------------------------------------------------------------------


@pytest.mark.contract
class TestPageRestrictions:

    @pytest.mark.django_db
    def test_locked_page_rejects_patch(self, api_key_client, workspace, project, page):
        """A02: locked page cannot be updated via API."""
        Page.objects.filter(pk=page.id).update(is_locked=True)
        url = _url(workspace.slug, project.id, f"{page.id}/")
        resp = api_key_client.patch(url, {"name": "Nope"}, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    @pytest.mark.django_db
    def test_archived_page_rejects_patch(self, api_key_client, workspace, project, page):
        """A02: archived page cannot be updated."""
        from django.utils import timezone
        Page.objects.filter(pk=page.id).update(archived_at=timezone.now().date())
        url = _url(workspace.slug, project.id, f"{page.id}/")
        resp = api_key_client.patch(url, {"name": "Nope"}, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    @pytest.mark.django_db
    def test_is_locked_not_writable(self, api_key_client, workspace, project, page):
        """A02: is_locked is read-only — cannot be set via PATCH."""
        url = _url(workspace.slug, project.id, f"{page.id}/")
        resp = api_key_client.patch(url, {"is_locked": True}, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    @pytest.mark.django_db
    def test_access_change_only_by_owner(
        self, api_client, workspace, project, page, member_user
    ):
        """A02: only owner can change access level."""
        member, token = member_user
        api_client.credentials(HTTP_X_API_KEY=token.token)
        url = _url(workspace.slug, project.id, f"{page.id}/")
        resp = api_client.patch(url, {"access": 1}, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    @pytest.mark.django_db
    def test_delete_only_owner_or_admin(
        self, api_client, workspace, project, page, member_user
    ):
        """A02: non-owner member cannot delete (only owner or admin)."""
        from django.utils import timezone
        Page.objects.filter(pk=page.id).update(archived_at=timezone.now().date())
        member, token = member_user
        api_client.credentials(HTTP_X_API_KEY=token.token)
        url = _url(workspace.slug, project.id, f"{page.id}/")
        resp = api_client.delete(url)
        assert resp.status_code == status.HTTP_403_FORBIDDEN

    @pytest.mark.django_db
    def test_parent_archived_rejected(self, api_key_client, workspace, project, create_user):
        """A02: cannot set an archived page as parent."""
        from django.utils import timezone
        parent = Page.objects.create(
            name="Archived Parent", workspace=workspace, owned_by=create_user,
            created_by=create_user, updated_by=create_user,
            archived_at=timezone.now().date(),
        )
        ProjectPage.objects.create(
            workspace=workspace, project=project, page=parent,
            created_by=create_user, updated_by=create_user,
        )
        url = _url(workspace.slug, project.id)
        resp = api_key_client.post(url, {
            "name": "Child", "description_html": "<p>c</p>",
            "parent": str(parent.id),
        }, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    @pytest.mark.django_db
    def test_parent_locked_rejected(self, api_key_client, workspace, project, create_user):
        """A02: cannot set a locked page as parent."""
        parent = Page.objects.create(
            name="Locked Parent", workspace=workspace, owned_by=create_user,
            created_by=create_user, updated_by=create_user, is_locked=True,
        )
        ProjectPage.objects.create(
            workspace=workspace, project=project, page=parent,
            created_by=create_user, updated_by=create_user,
        )
        url = _url(workspace.slug, project.id)
        resp = api_key_client.post(url, {
            "name": "Child", "description_html": "<p>c</p>",
            "parent": str(parent.id),
        }, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    @pytest.mark.django_db
    def test_parent_private_rejected(self, api_key_client, workspace, project, create_user):
        """A02: cannot set a private page as parent."""
        parent = Page.objects.create(
            name="Private Parent", workspace=workspace, owned_by=create_user,
            created_by=create_user, updated_by=create_user,
            access=Page.PRIVATE_ACCESS,
        )
        ProjectPage.objects.create(
            workspace=workspace, project=project, page=parent,
            created_by=create_user, updated_by=create_user,
        )
        url = _url(workspace.slug, project.id)
        resp = api_key_client.post(url, {
            "name": "Child", "description_html": "<p>c</p>",
            "parent": str(parent.id),
        }, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST


# ---------------------------------------------------------------------------
# A04: External ID dedup — no private page ID leak
# ---------------------------------------------------------------------------


@pytest.mark.contract
class TestExternalIdDedup:

    @pytest.mark.django_db
    def test_duplicate_external_id_returns_409(self, api_key_client, workspace, project):
        url = _url(workspace.slug, project.id)
        resp1 = api_key_client.post(url, {
            "name": "First", "description_html": "<p>a</p>",
            "external_id": "ext-1", "external_source": "test",
        }, format="json")
        assert resp1.status_code == status.HTTP_201_CREATED

        resp2 = api_key_client.post(url, {
            "name": "Second", "description_html": "<p>b</p>",
            "external_id": "ext-1", "external_source": "test",
        }, format="json")
        assert resp2.status_code == status.HTTP_409_CONFLICT

    @pytest.mark.django_db
    def test_private_page_external_id_not_leaked(
        self, api_client, workspace, project, create_user, member_user
    ):
        """A04: external_id conflict from a private page the caller can't see
        must not leak the private page's ID."""
        priv = Page.objects.create(
            name="Private", description_html="<p>s</p>",
            workspace=workspace, owned_by=create_user,
            created_by=create_user, updated_by=create_user,
            access=Page.PRIVATE_ACCESS,
            external_id="hidden-ext", external_source="test",
        )
        ProjectPage.objects.create(
            workspace=workspace, project=project, page=priv,
            created_by=create_user, updated_by=create_user,
        )

        member, token = member_user
        api_client.credentials(HTTP_X_API_KEY=token.token)
        url = _url(workspace.slug, project.id)
        resp = api_client.post(url, {
            "name": "Collider", "description_html": "<p>d</p>",
            "external_id": "hidden-ext", "external_source": "test",
        }, format="json")
        # Should succeed (no visible duplicate) or at minimum not expose the private page's ID
        if resp.status_code == status.HTTP_409_CONFLICT:
            assert str(priv.id) not in resp.json().get("id", "")
        else:
            assert resp.status_code == status.HTTP_201_CREATED


# ---------------------------------------------------------------------------
# A05: timezone-aware timestamps
# ---------------------------------------------------------------------------


@pytest.mark.contract
class TestTimezoneAwareness:

    @pytest.mark.django_db
    def test_archive_returns_timezone_aware_timestamp(
        self, api_key_client, workspace, project, page
    ):
        """A05: archive response must contain a timezone-aware ISO timestamp."""
        url = _url(workspace.slug, project.id, f"{page.id}/archive/")
        resp = api_key_client.post(url)
        assert resp.status_code == status.HTTP_200_OK
        archived_at = resp.json().get("archived_at", "")
        # Timezone-aware ISO format ends with +HH:MM or Z
        assert "+" in archived_at or archived_at.endswith("Z"), (
            f"archived_at not timezone-aware: {archived_at}"
        )


# ---------------------------------------------------------------------------
# A01 extended: soft-deleted link, inactive member, revoked key
# ---------------------------------------------------------------------------


@pytest.mark.contract
class TestPageSecurityEdgeCases:

    @pytest.mark.django_db
    def test_soft_deleted_project_page_link_hides_page(
        self, api_key_client, workspace, project, page
    ):
        """A01: a page with a soft-deleted ProjectPage link is invisible."""
        from django.utils import timezone
        ProjectPage.objects.filter(
            project=project, page=page
        ).update(deleted_at=timezone.now())
        url = _url(workspace.slug, project.id)
        resp = api_key_client.get(url)
        results = resp.json().get("results", resp.json())
        ids = {str(r["id"]) for r in results} if isinstance(results, list) else set()
        assert str(page.id) not in ids

    @pytest.mark.django_db
    def test_inactive_member_cannot_list_pages(
        self, api_client, workspace, project, page, member_user
    ):
        """A01: inactive project member gets no pages."""
        member, token = member_user
        ProjectMember.objects.filter(project=project, member=member).update(is_active=False)
        api_client.credentials(HTTP_X_API_KEY=token.token)
        url = _url(workspace.slug, project.id)
        resp = api_client.get(url)
        assert resp.status_code in (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND)

    @pytest.mark.django_db
    def test_revoked_api_key_rejected(self, api_client, workspace, project):
        """A01: revoked API key gets 401/403."""
        api_client.credentials(HTTP_X_API_KEY="nonexistent-key-99999")
        url = _url(workspace.slug, project.id)
        resp = api_client.get(url)
        assert resp.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN)

    @pytest.mark.django_db
    def test_put_method_not_allowed(self, api_key_client, workspace, project, page):
        """A05: PUT is not allowed — only PATCH for updates."""
        url = _url(workspace.slug, project.id, f"{page.id}/")
        resp = api_key_client.put(url, {"name": "PUT attempt"}, format="json")
        assert resp.status_code == status.HTTP_405_METHOD_NOT_ALLOWED


# ---------------------------------------------------------------------------
# A03 extended: binary reset on HTML write
# ---------------------------------------------------------------------------


@pytest.mark.contract
class TestPageBinaryReset:

    @pytest.mark.django_db
    def test_patch_description_html_clears_binary(
        self, api_key_client, workspace, project, page
    ):
        """A03: writing description_html via API clears description_binary
        so the collaboration service reconverts from HTML on next editor open."""
        # Simulate a page that has been edited in the UI (has binary data)
        Page.objects.filter(pk=page.id).update(description_binary=b"\x01\x02\x03")
        page.refresh_from_db()
        assert page.description_binary is not None

        url = _url(workspace.slug, project.id, f"{page.id}/")
        resp = api_key_client.patch(url, {
            "description_html": "<p>API-written content</p>",
        }, format="json")
        assert resp.status_code == status.HTTP_200_OK

        page.refresh_from_db()
        assert page.description_binary is None
        assert page.description_json == {}
        assert "API-written content" in page.description_html

    @pytest.mark.django_db
    def test_patch_name_only_preserves_binary(
        self, api_key_client, workspace, project, page
    ):
        """A03: patching only metadata does NOT clear binary data."""
        Page.objects.filter(pk=page.id).update(description_binary=b"\x01\x02\x03")
        page.refresh_from_db()
        assert page.description_binary is not None

        url = _url(workspace.slug, project.id, f"{page.id}/")
        resp = api_key_client.patch(url, {"name": "Renamed only"}, format="json")
        assert resp.status_code == status.HTTP_200_OK

        page.refresh_from_db()
        assert page.description_binary is not None
