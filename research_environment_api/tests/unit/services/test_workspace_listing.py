"""Shared workspaces are listed from the sharing folder, not from project
search, so a sharing project created a moment ago is in the listing at once.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from google.api_core import exceptions as google_exceptions

from research_environment_api.modules.workspace_management import services

SHARING_FOLDER = "222"
OWNER = "owner@example.org"
USERNAME = "owner"


def project(
    project_id="share-owner-1",
    owner=USERNAME,
    state="ACTIVE",
    labels=None,
):
    return SimpleNamespace(
        project_id=project_id,
        name="projects/123456",
        parent=f"folders/{SHARING_FOLDER}",
        labels={
            "cloud_identity_username": owner,
            "type": "data-sharing",
            **(labels or {}),
        },
        state=SimpleNamespace(name=state),
    )


@pytest.fixture
def resource_client(mock_config):
    """Resource Manager: list_projects by folder sees everything, search sees
    nothing (as it does for the first minutes of a project's life)."""
    client = MagicMock()
    client.search_projects.side_effect = AssertionError("search is not consistent")
    client.list_projects.return_value = []
    mock_config.google_cloud_resource_client = client
    mock_config.sharing_folder_id = SHARING_FOLDER
    return client


class TestSharingProjectList:
    def test_lists_the_configured_folder(self, resource_client):
        resource_client.list_projects.return_value = [project()]
        assert [
            p.project_id for p in services._list_active_shared_google_projects(USERNAME)
        ] == ["share-owner-1"]
        assert resource_client.list_projects.call_args.kwargs == {
            "parent": f"folders/{SHARING_FOLDER}"
        }

    def test_a_folder_id_already_in_resource_form(self, resource_client, mock_config):
        mock_config.sharing_folder_id = f"folders/{SHARING_FOLDER}"
        services._list_active_shared_google_projects(USERNAME)
        assert resource_client.list_projects.call_args.kwargs == {
            "parent": f"folders/{SHARING_FOLDER}"
        }

    @pytest.mark.parametrize(
        "change",
        [
            {"owner": "other"},
            {"state": "DELETE_REQUESTED"},
            {"labels": {"type": "something-else"}},
        ],
    )
    def test_what_is_left_out(self, resource_client, change):
        resource_client.list_projects.return_value = [project(**change)]
        assert services._list_active_shared_google_projects(USERNAME) == []

    def test_the_owner_is_compared_by_identity(self, resource_client):
        resource_client.list_projects.return_value = [project()]
        for named in (OWNER, " Owner@Example.ORG ", "Owner"):
            assert services._list_active_shared_google_projects(named)
        assert services._list_active_shared_google_projects("owner@other.example") == []


class TestSingleSharingProject:
    def test_read_by_name(self, resource_client):
        resource_client.get_project.return_value = project()
        found = services.get_active_shared_google_project("share-owner-1")
        assert found.project_id == "share-owner-1"
        assert resource_client.get_project.call_args.kwargs == {
            "name": "projects/share-owner-1"
        }

    @pytest.mark.parametrize(
        "change", [{"state": "DELETE_REQUESTED"}, {"labels": {"type": "other"}}]
    )
    def test_not_an_active_sharing_project(self, resource_client, change):
        resource_client.get_project.return_value = project(**change)
        assert services.get_active_shared_google_project("share-owner-1") is None

    @pytest.mark.parametrize("error", ["NotFound", "PermissionDenied"])
    def test_gone(self, resource_client, error):
        resource_client.get_project.side_effect = getattr(google_exceptions, error)("x")
        assert services.get_active_shared_google_project("share-owner-1") is None


def test_a_share_of_a_deleted_project_is_skipped(
    resource_client, mocker, mock_db_session
):
    """A share row whose project is gone leaves the rest of the listing
    standing."""
    mocker.patch.object(
        services.monitoring_services, "list_active_workflows", return_value=[]
    )
    built = mocker.patch.object(
        services,
        "_build_shared_workspace_entity",
        side_effect=lambda gcp_project, **kw: SimpleNamespace(
            gcp_project_id=gcp_project.project_id
        ),
    )
    query = mock_db_session.query.return_value.filter_by.return_value
    query.distinct.return_value.all.return_value = [
        SimpleNamespace(project_id="share-gone"),
        SimpleNamespace(project_id="share-owner-2"),
    ]
    resource_client.list_projects.return_value = [project()]
    resource_client.get_project.side_effect = lambda name: (
        project("share-owner-2")
        if name == "projects/share-owner-2"
        else (_ for _ in ()).throw(google_exceptions.NotFound("x"))
    )

    listed = services.list_active_shared_workspaces(
        services.entities.SharedWorkspaceListQuery(email=OWNER)
    )

    assert len(listed) == 2
    assert [call.kwargs["gcp_project"].project_id for call in built.call_args_list] == [
        "share-owner-1",
        "share-owner-2",
    ]
