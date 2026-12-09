"""Shared workspaces are listed from the sharing folder, not from project
search, so a sharing project created a moment ago is in the listing at once.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from google.api_core import exceptions as google_exceptions

from research_environment_api.modules.workspace_management import ownership, services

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
            p.project_id for p in services._list_active_shared_google_projects(OWNER)
        ] == ["share-owner-1"]
        assert resource_client.list_projects.call_args.kwargs == {
            "parent": f"folders/{SHARING_FOLDER}"
        }
        # One listing call answers the request.
        assert resource_client.list_projects.call_count == 1

    def test_a_folder_id_already_in_resource_form(self, resource_client, mock_config):
        mock_config.sharing_folder_id = f"folders/{SHARING_FOLDER}"
        services._list_active_shared_google_projects(OWNER)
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
        assert services._list_active_shared_google_projects(OWNER) == []

    def test_the_owner_is_compared_by_identity(self, resource_client):
        resource_client.list_projects.return_value = [project()]
        for named in (OWNER, " Owner@Example.ORG "):
            assert services._list_active_shared_google_projects(named)
        assert services._list_active_shared_google_projects("owner@other.example") == []

    @pytest.mark.parametrize("named", [USERNAME, "Owner", "", None])
    def test_a_caller_not_named_by_address_lists_nothing(self, resource_client, named):
        """The caller is named by an address: a bare username is the stored
        form of an owner label and names nobody here, as in the ownership
        checks (identities.acting_identity_key)."""
        resource_client.list_projects.return_value = [project()]
        assert services._list_active_shared_google_projects(named) == []

    def test_the_listing_asks_for_the_callers_own_address(
        self, resource_client, mocker, mock_db_session
    ):
        """The whole route, not the helper: the address reaches the owner
        comparison, so the same local part in another domain lists nothing.
        Before, the query's split-off username was passed and matched."""
        mocker.patch.object(
            services.monitoring_services, "list_active_workflows", return_value=[]
        )
        mocker.patch.object(
            services, "_build_shared_workspace_entity", return_value=None
        )
        query = mock_db_session.query.return_value.filter_by.return_value
        query.distinct.return_value.all.return_value = []
        resource_client.list_projects.return_value = [project()]

        listed = services.list_active_shared_workspaces(
            services.entities.SharedWorkspaceListQuery(email="owner@other.example")
        )
        assert listed == []


class TestFolderListingFailures:
    """Neither a setting with no value nor a failed listing is a 500."""

    @pytest.mark.parametrize("unset", ["", "   ", "folders/", None])
    def test_a_folder_setting_with_no_value_is_a_configuration_error(
        self, resource_client, mock_config, unset
    ):
        mock_config.sharing_folder_id = unset
        with pytest.raises(ownership.WorkspacesNotConfiguredError) as refusal:
            services._list_active_shared_google_projects(OWNER)
        assert refusal.value.status == 503
        assert refusal.value.code == "workspaces_not_configured"
        resource_client.list_projects.assert_not_called()

    @pytest.mark.parametrize(
        "error", ["PermissionDenied", "ServiceUnavailable", "InvalidArgument"]
    )
    def test_a_failed_listing_is_retryable(self, resource_client, error):
        resource_client.list_projects.side_effect = getattr(google_exceptions, error)(
            "x"
        )
        with pytest.raises(ownership.WorkspaceListUnavailableError) as refusal:
            services._list_active_shared_google_projects(OWNER)
        assert refusal.value.status == 503
        assert refusal.value.code == "workspace_list_unavailable"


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

    @pytest.mark.parametrize("parent", ["folders/999", "organizations/1", ""])
    def test_a_labelled_project_outside_the_folder_is_not_one(
        self, resource_client, parent
    ):
        """A project named by a share row is this deployment's sharing project
        only inside the configured folder, as for a shared bucket."""
        outside = project()
        outside.parent = parent
        resource_client.get_project.return_value = outside
        assert services.get_active_shared_google_project("share-owner-1") is None

    def test_a_folder_id_already_in_resource_form_still_matches(
        self, resource_client, mock_config
    ):
        mock_config.sharing_folder_id = f"folders/{SHARING_FOLDER}"
        resource_client.get_project.return_value = project()
        assert services.get_active_shared_google_project("share-owner-1") is not None

    @pytest.mark.parametrize("malformed", ["a/b", "projects/x", "/", "", None])
    def test_a_project_id_that_is_not_one_is_skipped(self, resource_client, malformed):
        """A malformed id would name another resource; nothing is read for it,
        so one bad share row cannot end the whole listing."""
        assert services.get_active_shared_google_project(malformed) is None
        resource_client.get_project.assert_not_called()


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


def test_a_share_row_with_a_malformed_project_id_is_skipped(
    resource_client, mocker, mock_db_session
):
    """One unusable id in the share table leaves the rest of the listing
    standing: it is not read, so it cannot end the request."""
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
        SimpleNamespace(project_id="share/owner/3"),
        SimpleNamespace(project_id="share-owner-2"),
    ]
    resource_client.list_projects.return_value = [project()]
    resource_client.get_project.side_effect = lambda name: project("share-owner-2")

    listed = services.list_active_shared_workspaces(
        services.entities.SharedWorkspaceListQuery(email=OWNER)
    )

    assert [entity.gcp_project_id for entity in listed] == [
        "share-owner-1",
        "share-owner-2",
    ]
    # The malformed id was never read; only the usable one was.
    assert [
        call.kwargs["name"] for call in resource_client.get_project.call_args_list
    ] == ["projects/share-owner-2"]
    assert built.call_count == 2
