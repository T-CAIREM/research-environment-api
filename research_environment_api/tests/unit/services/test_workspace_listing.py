"""Workspaces, ordinary and shared, are listed from the hierarchy and never
from project search, so one created a moment ago is in the listing at once and
one that is gone is out of it at once.

Ordinary workspaces come from the hierarchy index, with the folder's own
listing as the fallback; shared workspaces come from the small sharing
folder's listing.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from google.api_core import exceptions as google_exceptions

from research_environment_api.background import enums
from research_environment_api.library.google import resource_manager
from research_environment_api.modules.workspace_management import ownership, services

SHARING_FOLDER = "222"
WORKSPACES_FOLDER = "111"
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


def workspace(
    project_id="ws-owner-1",
    owner=USERNAME,
    state="ACTIVE",
    labels=None,
    parent=None,
):
    """A workspace in the shape the hierarchy index hands back."""
    return resource_manager.ListedProject(
        project_id=project_id,
        name="projects/654321",
        parent=f"folders/{WORKSPACES_FOLDER}" if parent is None else parent,
        labels=resource_manager.Labels(
            {
                "cloud_identity_username": owner,
                "region": "northamerica-northeast2",
                **(labels or {}),
            }
        ),
        state=state,
    )


@pytest.fixture
def resource_client(mock_config):
    """Resource Manager: the folder listing sees everything, search sees
    nothing (as it does for the first hours of a project's life)."""
    client = MagicMock()
    client.search_projects.side_effect = AssertionError("search is not consistent")
    client.list_projects.return_value = []
    mock_config.google_cloud_resource_client = client
    mock_config.sharing_folder_id = SHARING_FOLDER
    mock_config.workbenches_parent_project_id = WORKSPACES_FOLDER
    return client


@pytest.fixture
def index_client(mock_config):
    """The hierarchy-index listing, which answers the workspaces folder."""
    client = MagicMock()
    client.list_projects_in_folder.return_value = []
    mock_config.google_cloud_resource_v1_client = client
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


class TestWorkspaceList:
    """The ordinary workspace listing, which used project search."""

    def test_the_index_answers_and_the_folder_is_not_listed(
        self, index_client, resource_client
    ):
        index_client.list_projects_in_folder.return_value = [workspace()]
        assert [
            p.project_id for p in services._list_active_google_projects(USERNAME)
        ] == ["ws-owner-1"]
        assert index_client.list_projects_in_folder.call_args.kwargs == {
            "folder_id": WORKSPACES_FOLDER,
            "label": ("cloud_identity_username", USERNAME),
        }
        assert index_client.list_projects_in_folder.call_count == 1
        resource_client.list_projects.assert_not_called()
        resource_client.search_projects.assert_not_called()

    def test_a_workspace_search_cannot_see_yet_is_listed(
        self, index_client, resource_client
    ):
        """The bug this replaces: every search form answered nothing for a
        workspace created hours before. The fixture makes any search fail, so
        a listing that needed one could not pass."""
        index_client.list_projects_in_folder.return_value = [workspace("ws-owner-new")]
        assert [
            p.project_id for p in services._list_active_google_projects(USERNAME)
        ] == ["ws-owner-new"]

    def test_a_folder_id_already_in_resource_form(
        self, index_client, resource_client, mock_config
    ):
        mock_config.workbenches_parent_project_id = f"folders/{WORKSPACES_FOLDER}"
        services._list_active_google_projects(USERNAME)
        assert (
            index_client.list_projects_in_folder.call_args.kwargs["folder_id"]
            == WORKSPACES_FOLDER
        )

    @pytest.mark.parametrize(
        "change",
        [
            {"owner": "other"},
            {"state": "DELETE_REQUESTED"},
            {"labels": {"cloud_identity_username": ""}},
            {"parent": f"folders/{SHARING_FOLDER}"},
            {"parent": ""},
        ],
    )
    def test_the_conditions_are_applied_to_what_comes_back(
        self, index_client, resource_client, change
    ):
        """The index's label term ignores case and takes a prefix, it does not
        filter the state, and a filter that lost its parent restriction would
        answer from outside the folder, so none of it is taken on trust."""
        index_client.list_projects_in_folder.return_value = [workspace(**change)]
        assert services._list_active_google_projects(USERNAME) == []

    def test_a_deleted_workspace_is_gone_from_the_listing(
        self, index_client, resource_client
    ):
        """Only what the hierarchy holds is listed, so a workspace it no
        longer holds disappears at once."""
        index_client.list_projects_in_folder.return_value = []
        assert services._list_active_google_projects(USERNAME) == []

    @pytest.mark.parametrize("named", [USERNAME, "Owner", " owner "])
    def test_the_owner_label_matches_whatever_the_case(
        self, index_client, resource_client, named
    ):
        """The label term ignores case, and so does the check on the answer.
        The caller's username is the only side whose case can vary, since a
        label value cannot hold an upper-case letter."""
        index_client.list_projects_in_folder.return_value = [workspace()]
        assert services._list_active_google_projects(named)

    def test_the_listing_is_asked_for_the_label_as_it_is_stored(
        self, index_client, resource_client
    ):
        """A label value is lower-case, so that is the form asked for: the
        answer must not depend on the listing ignoring case."""
        index_client.list_projects_in_folder.return_value = [workspace()]
        assert services._list_active_google_projects(f"  {USERNAME.upper()} ")
        assert index_client.list_projects_in_folder.call_args.kwargs["label"] == (
            "cloud_identity_username",
            USERNAME,
        )

    def test_a_wildcard_username_cannot_list_another_owners_workspace(
        self, index_client, resource_client
    ):
        """A trailing "*" makes the index's label term a prefix match, and the
        request field a username arrives in accepts "*". The exact comparison
        on the answer is what stops it listing someone else's workspace."""
        index_client.list_projects_in_folder.return_value = [
            workspace("ws-owner-1", owner="owner"),
            workspace("ws-other-1", owner="ownerly"),
        ]
        assert [
            p.project_id for p in services._list_active_google_projects("own*")
        ] == []
        assert [
            p.project_id for p in services._list_active_google_projects("owner")
        ] == ["ws-owner-1"]

    @pytest.mark.parametrize("named", ["", "   ", None])
    def test_a_caller_who_names_no_username_lists_nothing_and_asks_nothing(
        self, index_client, resource_client, named
    ):
        index_client.list_projects_in_folder.return_value = [workspace()]
        assert services._list_active_google_projects(named) == []
        index_client.list_projects_in_folder.assert_not_called()
        resource_client.list_projects.assert_not_called()

    def test_every_owner_for_the_views_that_act_on_all_workspaces(
        self, index_client, resource_client
    ):
        index_client.list_projects_in_folder.return_value = [
            workspace("ws-owner-1"),
            workspace("ws-other-1", owner="other"),
            workspace("ws-gone", state="DELETE_REQUESTED"),
        ]
        assert [p.project_id for p in services._list_all_active_google_projects()] == [
            "ws-owner-1",
            "ws-other-1",
        ]
        assert index_client.list_projects_in_folder.call_args.kwargs == {
            "folder_id": WORKSPACES_FOLDER,
            "label": None,
        }

    @pytest.mark.parametrize("unset", ["", "   ", "folders/", None])
    def test_a_folder_setting_with_no_value_is_a_configuration_error(
        self, index_client, resource_client, mock_config, unset
    ):
        mock_config.workbenches_parent_project_id = unset
        with pytest.raises(ownership.WorkspacesNotConfiguredError) as refusal:
            services._list_active_google_projects(USERNAME)
        assert refusal.value.status == 503
        assert refusal.value.code == "workspaces_not_configured"
        index_client.list_projects_in_folder.assert_not_called()
        resource_client.list_projects.assert_not_called()


class TestTheFallbackWhenTheIndexCannotBeRead:
    """A failed index listing falls back to the folder's own listing, which is
    the same hierarchy -- a slower complete answer, not a degraded one."""

    @pytest.mark.parametrize(
        "error",
        [
            resource_manager.ProjectListingError("refused", status_code=403),
            resource_manager.ProjectListingError("not JSON"),
            OSError("connection reset"),
            RuntimeError("anything at all"),
        ],
    )
    def test_the_folder_listing_answers_instead(
        self, index_client, resource_client, error
    ):
        index_client.list_projects_in_folder.side_effect = error
        resource_client.list_projects.return_value = [workspace()]
        assert [
            p.project_id for p in services._list_active_google_projects(USERNAME)
        ] == ["ws-owner-1"]
        assert resource_client.list_projects.call_args.kwargs == {
            "parent": f"folders/{WORKSPACES_FOLDER}"
        }

    def test_a_process_that_could_not_build_the_index_client_still_lists(
        self, mock_config, resource_client
    ):
        mock_config.google_cloud_resource_v1_client = None
        resource_client.list_projects.return_value = [workspace()]
        assert [
            p.project_id for p in services._list_active_google_projects(USERNAME)
        ] == ["ws-owner-1"]

    def test_the_fallback_applies_the_same_conditions(
        self, index_client, resource_client
    ):
        index_client.list_projects_in_folder.side_effect = OSError("x")
        resource_client.list_projects.return_value = [
            workspace("ws-owner-1"),
            workspace("ws-other-1", owner="other"),
        ]
        assert [
            p.project_id for p in services._list_active_google_projects(USERNAME)
        ] == ["ws-owner-1"]

    def test_only_both_failing_refuses_the_request(self, index_client, resource_client):
        index_client.list_projects_in_folder.side_effect = OSError("x")
        resource_client.list_projects.side_effect = (
            google_exceptions.ServiceUnavailable("x")
        )
        with pytest.raises(ownership.WorkspaceListUnavailableError) as refusal:
            services._list_active_google_projects(USERNAME)
        assert refusal.value.status == 503
        assert refusal.value.code == "workspace_list_unavailable"

    def test_a_failed_listing_is_not_an_empty_list(self, index_client, resource_client):
        """It must not read as "you have no workspaces": it is a retryable
        503, which the portal shows as its own message."""
        index_client.list_projects_in_folder.side_effect = OSError("x")
        resource_client.list_projects.side_effect = OSError("x")
        with pytest.raises(ownership.WorkspaceListUnavailableError):
            services._list_all_active_google_projects()


class TestWhichPathAnsweredIsInTheLog:
    @pytest.fixture
    def logged(self, mocker):
        return mocker.patch.object(services, "logger")

    def test_the_index_answering_is_recorded(
        self, index_client, resource_client, logged
    ):
        services._list_all_active_google_projects()
        assert logged.info.call_args.args[0].endswith("the hierarchy index")
        logged.warning.assert_not_called()

    def test_the_fallback_answering_is_recorded_with_the_error(
        self, index_client, resource_client, logged
    ):
        index_client.list_projects_in_folder.side_effect = (
            resource_manager.ProjectListingError("refused", status_code=403)
        )
        services._list_all_active_google_projects()
        detail = logged.warning.call_args.args[-1]
        assert detail == "ProjectListingError status_code=403"
        assert logged.info.call_args.args[0].endswith("by folder")

    def test_the_log_carries_the_class_and_status_and_no_message(
        self, index_client, resource_client, logged
    ):
        """A refused filter can quote the filter back, and the filter names
        the user whose workspaces were being listed."""
        index_client.list_projects_in_folder.side_effect = OSError(
            "connection reset by owner@example.org"
        )
        services._list_all_active_google_projects()
        detail = logged.warning.call_args.args[-1]
        assert detail == "OSError"
        assert "example.org" not in detail

    def test_a_refusal_of_the_folder_listing_is_an_error_not_a_warning(
        self, index_client, resource_client, logged
    ):
        """A revoked grant, a moved folder or a perimeter change will not
        clear itself, so it is not logged as an outage."""
        index_client.list_projects_in_folder.side_effect = OSError("x")
        resource_client.list_projects.side_effect = google_exceptions.PermissionDenied(
            "x"
        )
        with pytest.raises(ownership.WorkspaceListUnavailableError):
            services._list_all_active_google_projects()
        assert logged.error.call_args.args[-1] == "PermissionDenied code=403"

    def test_a_transient_failure_of_the_folder_listing_is_a_warning(
        self, index_client, resource_client, logged
    ):
        index_client.list_projects_in_folder.side_effect = OSError("x")
        resource_client.list_projects.side_effect = (
            google_exceptions.ServiceUnavailable("x")
        )
        with pytest.raises(ownership.WorkspaceListUnavailableError):
            services._list_all_active_google_projects()
        logged.error.assert_not_called()
        assert logged.warning.call_args.args[-1] == "ServiceUnavailable code=503"


def _workflow(build_type, workspace_id="ws-owner-new"):
    return SimpleNamespace(id="wf-1", build_type=build_type, workspace_id=workspace_id)


class TestAWorkspaceAppearsAndDisappearsOnTheNextListing:
    """The two sequences that matter to the user, through the route: there is
    nothing kept between requests, so each one is answered by the hierarchy as
    it stands."""

    @pytest.fixture
    def route(self, index_client, resource_client, mocker, mock_db_session):
        mocker.patch.object(services, "_get_collaborative_workspaces", return_value=[])
        mocker.patch.object(
            services,
            "_build_workspace_entity",
            side_effect=lambda project, *a, **kw: SimpleNamespace(
                gcp_project_id=project.project_id
            ),
        )
        workflows = mocker.patch.object(
            services.monitoring_services, "list_active_workflows"
        )

        def call(in_progress):
            workflows.return_value = in_progress
            return [
                entity.gcp_project_id
                for entity in services.list_active_workspaces(
                    services.entities.WorkspaceListQuery(email=OWNER)
                )
            ]

        return call

    def test_a_just_created_workspace_is_listed_the_moment_it_exists(
        self, index_client, route
    ):
        """While the creation runs the card comes from the workflow row; the
        first listing after the project exists holds the workspace, and the
        workflow row has stopped being in progress by then."""
        creating = [_workflow(enums.BuildType.WORKSPACE_CREATION)]
        index_client.list_projects_in_folder.side_effect = [
            [],
            [workspace("ws-owner-new")],
        ]
        assert route(creating) == ["ws-owner-new"]  # the "creating" scaffolding
        assert route([]) == ["ws-owner-new"]  # the workspace itself

    def test_a_just_deleted_workspace_leaves_the_listing_at_once(
        self, index_client, route
    ):
        """And it does not come back as a healthy card once the deletion
        workflow has stopped being in progress."""
        deleting = [_workflow(enums.BuildType.WORKSPACE_DELETION, "ws-owner-old")]
        index_client.list_projects_in_folder.side_effect = [
            [workspace("ws-owner-old")],
            [],
        ]
        assert route(deleting) == ["ws-owner-old"]
        assert route([]) == []

    def test_each_request_reads_the_hierarchy(self, index_client, route):
        index_client.list_projects_in_folder.return_value = [workspace()]
        route([])
        route([])
        assert index_client.list_projects_in_folder.call_count == 2
