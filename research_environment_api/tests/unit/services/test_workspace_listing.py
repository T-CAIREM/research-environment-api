"""Workspaces, ordinary and shared, are listed from their configured folder
and not from project search, so one created a moment ago is in the listing at
once.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from google.api_core import exceptions as google_exceptions

from research_environment_api.background import enums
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
    return SimpleNamespace(
        project_id=project_id,
        name="projects/654321",
        parent=f"folders/{WORKSPACES_FOLDER}" if parent is None else parent,
        labels={
            "cloud_identity_username": owner,
            "region": "northamerica-northeast2",
            **(labels or {}),
        },
        state=SimpleNamespace(name=state),
    )


def listed(folder: str):
    """The request a folder listing is expected to make."""
    return {"request": {"parent": folder, "page_size": services.FOLDER_PAGE_SIZE}}


@pytest.fixture
def resource_client(mock_config):
    """Resource Manager: list_projects by folder sees everything, search sees
    nothing (as it does for the first hours of a project's life)."""
    client = MagicMock()
    client.search_projects.side_effect = AssertionError("search is not consistent")
    client.list_projects.return_value = []
    mock_config.google_cloud_resource_client = client
    mock_config.sharing_folder_id = SHARING_FOLDER
    mock_config.workbenches_parent_project_id = WORKSPACES_FOLDER
    return client


class TestSharingProjectList:
    def test_lists_the_configured_folder(self, resource_client):
        resource_client.list_projects.return_value = [project()]
        assert [
            p.project_id for p in services._list_active_shared_google_projects(OWNER)
        ] == ["share-owner-1"]
        assert resource_client.list_projects.call_args.kwargs == listed(
            f"folders/{SHARING_FOLDER}"
        )
        # One listing call answers the request.
        assert resource_client.list_projects.call_count == 1

    def test_a_folder_id_already_in_resource_form(self, resource_client, mock_config):
        mock_config.sharing_folder_id = f"folders/{SHARING_FOLDER}"
        services._list_active_shared_google_projects(OWNER)
        assert resource_client.list_projects.call_args.kwargs == listed(
            f"folders/{SHARING_FOLDER}"
        )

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

    def test_lists_the_configured_folder(self, resource_client):
        resource_client.list_projects.return_value = [workspace()]
        assert [
            p.project_id for p in services._list_active_google_projects(USERNAME)
        ] == ["ws-owner-1"]
        assert resource_client.list_projects.call_args.kwargs == listed(
            f"folders/{WORKSPACES_FOLDER}"
        )
        assert resource_client.list_projects.call_count == 1

    def test_a_workspace_search_cannot_see_yet_is_listed(self, resource_client):
        """The bug this replaces: search answered nothing for a workspace
        created hours before. The fixture makes any search fail, so a listing
        that needed one could not pass."""
        resource_client.list_projects.return_value = [workspace("ws-owner-new")]
        assert [
            p.project_id for p in services._list_active_google_projects(USERNAME)
        ] == ["ws-owner-new"]
        resource_client.search_projects.assert_not_called()

    def test_a_folder_id_already_in_resource_form(self, resource_client, mock_config):
        mock_config.workbenches_parent_project_id = f"folders/{WORKSPACES_FOLDER}"
        services._list_active_google_projects(USERNAME)
        assert resource_client.list_projects.call_args.kwargs == listed(
            f"folders/{WORKSPACES_FOLDER}"
        )

    @pytest.mark.parametrize(
        "change",
        [
            {"owner": "other"},
            {"state": "DELETE_REQUESTED"},
            {"labels": {"cloud_identity_username": ""}},
        ],
    )
    def test_what_is_left_out(self, resource_client, change):
        resource_client.list_projects.return_value = [workspace(**change)]
        assert services._list_active_google_projects(USERNAME) == []

    def test_a_deleted_workspace_is_gone_from_the_listing(self, resource_client):
        """Only the folder's active children are listed, so a workspace the
        hierarchy no longer holds disappears at once."""
        resource_client.list_projects.return_value = []
        assert services._list_active_google_projects(USERNAME) == []

    @pytest.mark.parametrize("named", [USERNAME, "Owner", " owner "])
    def test_the_owner_label_matches_as_the_search_query_did(
        self, resource_client, named
    ):
        """The query's labels.<key>:<value> term matched the whole value and
        ignored case; the same projects match here. The caller's username is
        the only side whose case can vary, since a label value cannot hold an
        upper-case letter."""
        resource_client.list_projects.return_value = [workspace()]
        assert services._list_active_google_projects(named)

    @pytest.mark.parametrize("named", ["own", "owner2", "", None])
    def test_a_username_the_label_does_not_hold_lists_nothing(
        self, resource_client, named
    ):
        """A shortened value matched nothing in the query either (it needed a
        trailing "*"), and an empty one made the query malformed."""
        resource_client.list_projects.return_value = [workspace()]
        assert services._list_active_google_projects(named) == []

    def test_every_owner_for_the_views_that_act_on_all_workspaces(
        self, resource_client
    ):
        resource_client.list_projects.return_value = [
            workspace("ws-owner-1"),
            workspace("ws-other-1", owner="other"),
        ]
        assert [p.project_id for p in services._list_all_active_google_projects()] == [
            "ws-owner-1",
            "ws-other-1",
        ]
        assert resource_client.list_projects.call_args.kwargs == listed(
            f"folders/{WORKSPACES_FOLDER}"
        )

    @pytest.mark.parametrize("unset", ["", "   ", "folders/", None])
    def test_a_folder_setting_with_no_value_is_a_configuration_error(
        self, resource_client, mock_config, unset
    ):
        mock_config.workbenches_parent_project_id = unset
        with pytest.raises(ownership.WorkspacesNotConfiguredError) as refusal:
            services._list_active_google_projects(USERNAME)
        assert refusal.value.status == 503
        assert refusal.value.code == "workspaces_not_configured"
        resource_client.list_projects.assert_not_called()

    @pytest.mark.parametrize(
        "error", ["PermissionDenied", "ServiceUnavailable", "InvalidArgument"]
    )
    def test_a_failed_listing_is_not_an_empty_list(self, resource_client, error):
        """A failed listing must not read as "you have no workspaces": it is
        a retryable 503, which the portal shows as its own message."""
        resource_client.list_projects.side_effect = getattr(google_exceptions, error)(
            "x"
        )
        with pytest.raises(ownership.WorkspaceListUnavailableError) as refusal:
            services._list_active_google_projects(USERNAME)
        assert refusal.value.status == 503
        assert refusal.value.code == "workspace_list_unavailable"


class TestFolderListingIsKeptBriefly:
    """A folder of several hundred projects takes about a second to list, so
    one listing answers the requests of the next few seconds."""

    def test_a_second_listing_is_answered_from_the_first(self, resource_client):
        resource_client.list_projects.return_value = [workspace()]
        for _ in range(3):
            assert services._list_active_google_projects(USERNAME)
        assert resource_client.list_projects.call_count == 1

    def test_each_folder_is_kept_on_its_own(self, resource_client):
        resource_client.list_projects.side_effect = [[workspace()], [project()]]
        assert services._list_active_google_projects(USERNAME)
        assert services._list_active_shared_google_projects(OWNER)
        assert resource_client.list_projects.call_count == 2

    def test_it_is_kept_for_seconds_only(self, resource_client, mocker):
        resource_client.list_projects.return_value = [workspace()]
        services._list_active_google_projects(USERNAME)
        moment = services.time.monotonic()
        mocker.patch.object(
            services.time,
            "monotonic",
            return_value=moment + services.FOLDER_LISTING_TTL_SECONDS + 1,
        )
        services._list_active_google_projects(USERNAME)
        assert resource_client.list_projects.call_count == 2
        assert services.FOLDER_LISTING_TTL_SECONDS <= 10

    def test_a_failed_listing_is_not_kept(self, resource_client):
        resource_client.list_projects.side_effect = [
            google_exceptions.ServiceUnavailable("x"),
            [workspace()],
        ]
        with pytest.raises(ownership.WorkspaceListUnavailableError):
            services._list_active_google_projects(USERNAME)
        assert services._list_active_google_projects(USERNAME)
        assert resource_client.list_projects.call_count == 2

    def test_a_fresh_listing_replaces_what_was_kept(self, resource_client):
        resource_client.list_projects.side_effect = [
            [workspace("ws-owner-1")],
            [workspace("ws-owner-1"), workspace("ws-owner-2")],
        ]
        assert len(services._list_active_google_projects(USERNAME)) == 1
        assert len(services._list_active_google_projects(USERNAME, fresh=True)) == 2
        # And the replacement is what the next ordinary listing reads.
        assert len(services._list_active_google_projects(USERNAME)) == 2
        assert resource_client.list_projects.call_count == 2

    def test_a_caller_cannot_change_what_the_next_one_reads(self, resource_client):
        """The listing every caller in the window is answered from is not the
        list any one of them is handed."""
        resource_client.list_projects.return_value = [workspace()]
        services._list_all_active_google_projects().clear()
        assert services._list_all_active_google_projects()
        assert resource_client.list_projects.call_count == 1


def _workflow(build_type, workspace_id="ws-owner-9"):
    return SimpleNamespace(id="wf-1", build_type=build_type, workspace_id=workspace_id)


class TestTheRouteReadsAfreshWhileAWorkspaceIsChanging:
    """A caller watching a workspace appear or disappear is answered from the
    hierarchy, never from what was kept."""

    @pytest.fixture
    def route(self, resource_client, mocker, mock_db_session):
        mocker.patch.object(services, "_get_collaborative_workspaces", return_value=[])
        mocker.patch.object(
            services,
            "_build_workspace_entity",
            side_effect=lambda project, *a, **kw: SimpleNamespace(
                gcp_project_id=project.project_id
            ),
        )

        def call(workflows):
            mocker.patch.object(
                services.monitoring_services,
                "list_active_workflows",
                return_value=workflows,
            )
            return services.list_active_workspaces(
                services.entities.WorkspaceListQuery(email=OWNER)
            )

        return call

    @pytest.mark.parametrize(
        "build_type",
        [
            enums.BuildType.WORKSPACE_CREATION,
            enums.BuildType.WORKSPACE_DELETION,
            enums.BuildType.SHARED_WORKSPACE_CREATION,
            enums.BuildType.SHARED_WORKSPACE_DELETION,
        ],
    )
    def test_a_workspace_being_created_or_destroyed_reads_afresh(
        self, resource_client, route, build_type
    ):
        resource_client.list_projects.return_value = [workspace()]
        route([])
        route([_workflow(build_type)])
        assert resource_client.list_projects.call_count == 2

    def test_a_workbench_workflow_does_not_change_the_hierarchy(
        self, resource_client, route
    ):
        """A workbench being built adds no project to the folder, so that
        caller's listing is answered from what was kept."""
        resource_client.list_projects.return_value = [workspace()]
        route([])
        route([_workflow(enums.BuildType.WORKBENCH_CREATION)])
        assert resource_client.list_projects.call_count == 1

    def test_a_just_finished_creation_is_listed(self, resource_client, route):
        """While the creation runs the listing is read afresh, so the first
        answer after the project exists holds it."""
        resource_client.list_projects.side_effect = [
            [],
            [workspace("ws-owner-new")],
        ]
        creating = [_workflow(enums.BuildType.WORKSPACE_CREATION, "ws-owner-new")]
        assert [entity.gcp_project_id for entity in route(creating)] == ["ws-owner-new"]
        assert [entity.gcp_project_id for entity in route(creating)] == ["ws-owner-new"]


class TestSingleWorkspace:
    def test_read_by_name(self, resource_client):
        resource_client.get_project.return_value = workspace()
        found = services.get_active_google_project("ws-owner-1", USERNAME)
        assert found.project_id == "ws-owner-1"
        assert resource_client.get_project.call_args.kwargs == {
            "name": "projects/ws-owner-1"
        }
        resource_client.search_projects.assert_not_called()

    @pytest.mark.parametrize(
        "change",
        [
            {"state": "DELETE_REQUESTED"},
            {"owner": "other"},
            {"parent": f"folders/{SHARING_FOLDER}"},
            {"parent": "organizations/1"},
            {"parent": ""},
        ],
    )
    def test_not_the_callers_active_workspace(self, resource_client, change):
        resource_client.get_project.return_value = workspace(**change)
        assert services.get_active_google_project("ws-owner-1", USERNAME) is None

    @pytest.mark.parametrize("error", ["NotFound", "PermissionDenied"])
    def test_gone(self, resource_client, error):
        resource_client.get_project.side_effect = getattr(google_exceptions, error)("x")
        assert services.get_active_google_project("ws-owner-1", USERNAME) is None

    @pytest.mark.parametrize("malformed", ["a/b", "projects/x", "/", "", None])
    def test_a_project_id_that_is_not_one_is_skipped(self, resource_client, malformed):
        assert services.get_active_google_project(malformed, USERNAME) is None
        resource_client.get_project.assert_not_called()
