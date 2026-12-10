"""The hierarchy-index listing: the filter it sends, the pages it follows, the
shape it hands back, and what it does with an answer it cannot use.
"""

from unittest.mock import MagicMock

import pytest

from research_environment_api.library.google import resource_manager

FOLDER = "111"


def body(projects=None, next_page_token=None):
    answer = {"projects": projects if projects is not None else []}
    if next_page_token:
        answer["nextPageToken"] = next_page_token
    return answer


def entry(project_id="ws-owner-1", number="654321", labels=None, **extra):
    return {
        "projectId": project_id,
        "projectNumber": number,
        "name": "A display name",
        "lifecycleState": "ACTIVE",
        "parent": {"type": "folder", "id": FOLDER},
        "labels": ({"cloud_identity_username": "owner"} if labels is None else labels),
        **extra,
    }


def answer(status_code=200, json_body=None, raises=None):
    response = MagicMock()
    response.status_code = status_code
    if raises is not None:
        response.json.side_effect = raises
    else:
        response.json.return_value = json_body
    return response


@pytest.fixture
def client(mocker):
    """The client with its session replaced; the credentials are only scoped."""
    session = MagicMock()
    mocker.patch.object(resource_manager, "AuthorizedSession", return_value=session)
    credentials = MagicMock()
    built = resource_manager.ResourceManagerV1Client(credentials=credentials)
    credentials.with_scopes.assert_called_once_with([resource_manager.READ_ONLY_SCOPE])
    built.session = session
    return built


class TestTheRequest:
    def test_the_filter_names_the_parent_so_the_fresh_index_answers(self, client):
        """Both parent terms, which is what reaches the alternate index; a
        filter without them answers from the index that is stale."""
        client.session.get.return_value = answer(json_body=body())
        client.list_projects_in_folder(FOLDER)
        sent = client.session.get.call_args.kwargs["params"]
        assert sent["filter"] == f"parent.type:folder parent.id:{FOLDER}"

    def test_a_label_is_narrowed_in_the_filter(self, client):
        client.session.get.return_value = answer(json_body=body())
        client.list_projects_in_folder(
            FOLDER, label=("cloud_identity_username", "owner")
        )
        sent = client.session.get.call_args.kwargs["params"]
        assert sent["filter"] == (
            f"parent.type:folder parent.id:{FOLDER} labels.cloud_identity_username:owner"
        )

    def test_the_page_is_large_and_the_call_is_bounded(self, client):
        client.session.get.return_value = answer(json_body=body())
        client.list_projects_in_folder(FOLDER)
        call = client.session.get.call_args
        assert call.args == (resource_manager.PROJECTS_URL,)
        assert call.kwargs["params"]["pageSize"] == resource_manager.PAGE_SIZE
        assert call.kwargs["timeout"] == (
            resource_manager.CONNECT_TIMEOUT_SECONDS,
            resource_manager.REQUEST_TIMEOUT_SECONDS,
        )

    def test_pages_are_followed_to_the_end(self, client):
        """The service pages over the folder's projects, not over the matches,
        so a page token comes back even when few match."""
        client.session.get.side_effect = [
            answer(json_body=body([entry("ws-1")], next_page_token="t1")),
            answer(json_body=body([], next_page_token="t2")),
            answer(json_body=body([entry("ws-2")])),
        ]
        listed = client.list_projects_in_folder(FOLDER)
        assert [p.project_id for p in listed] == ["ws-1", "ws-2"]
        assert [
            call.kwargs["params"].get("pageToken")
            for call in client.session.get.call_args_list
        ] == [None, "t1", "t2"]

    def test_a_page_token_that_never_clears_does_not_loop(self, client):
        client.session.get.return_value = answer(
            json_body=body([entry()], next_page_token="always")
        )
        with pytest.raises(resource_manager.ProjectListingError):
            client.list_projects_in_folder(FOLDER)
        assert client.session.get.call_count == resource_manager.MAX_PAGES


class TestTheShapeItHandsBack:
    @pytest.fixture
    def listed(self, client):
        client.session.get.return_value = answer(json_body=body([entry()]))
        return client.list_projects_in_folder(FOLDER)[0]

    def test_the_fields_the_rest_of_the_app_reads(self, listed):
        assert listed.project_id == "ws-owner-1"
        # The resource name the billing read takes, built from the number --
        # the v1 body's "name" is the display name.
        assert listed.name == "projects/654321"
        assert listed.display_name == "A display name"
        assert listed.parent == f"folders/{FOLDER}"
        assert listed.labels["cloud_identity_username"] == "owner"

    def test_the_state_reads_as_a_v3_project_state_does(self, listed):
        assert getattr(listed.state, "name", str(listed.state)) == "ACTIVE"

    def test_a_label_it_does_not_hold_is_empty_and_does_not_raise(self, listed):
        """A v3 project's label map answers "" for a missing key, and code
        that reads labels["region"] on a listed project relies on it."""
        assert listed.labels["region"] == ""
        assert listed.labels.get("region") is None

    def test_an_organisation_parent(self, client):
        client.session.get.return_value = answer(
            json_body=body([entry(**{"parent": {"type": "organization", "id": "9"}})])
        )
        assert client.list_projects_in_folder(FOLDER)[0].parent == "organizations/9"

    @pytest.mark.parametrize("parent", [{}, {"type": "folder"}, {"id": FOLDER}, None])
    def test_a_project_with_no_usable_parent_has_none(self, client, parent):
        """It is left for the caller's parent check to drop, not guessed at."""
        client.session.get.return_value = answer(
            json_body=body([entry(**{"parent": parent})])
        )
        assert client.list_projects_in_folder(FOLDER)[0].parent == ""

    def test_every_lifecycle_state_comes_back(self, client):
        """The filter does not restrict the state, so the caller's own ACTIVE
        check is what drops a project being deleted."""
        client.session.get.return_value = answer(
            json_body=body(
                [
                    entry("ws-1", **{"lifecycleState": "ACTIVE"}),
                    entry("ws-2", **{"lifecycleState": "DELETE_REQUESTED"}),
                ]
            )
        )
        assert [p.state for p in client.list_projects_in_folder(FOLDER)] == [
            "ACTIVE",
            "DELETE_REQUESTED",
        ]


class TestAnAnswerItCannotUse:
    """Anything unusable ends the listing, so the caller falls back to a
    complete answer rather than acting on a short one."""

    @pytest.mark.parametrize("status_code", [400, 401, 403, 404, 429, 500, 503])
    def test_a_refusal_carries_its_status_and_no_body(self, client, status_code):
        client.session.get.return_value = answer(status_code=status_code)
        with pytest.raises(resource_manager.ProjectListingError) as failure:
            client.list_projects_in_folder(FOLDER)
        assert failure.value.status_code == status_code
        assert str(status_code) not in str(failure.value)

    def test_a_transport_error_names_only_its_class(self, client):
        client.session.get.side_effect = OSError("connection reset to host x")
        with pytest.raises(resource_manager.ProjectListingError) as failure:
            client.list_projects_in_folder(FOLDER)
        assert str(failure.value) == "OSError"
        assert failure.value.status_code is None

    def test_an_answer_that_is_not_json(self, client):
        client.session.get.return_value = answer(raises=ValueError("not json"))
        with pytest.raises(resource_manager.ProjectListingError):
            client.list_projects_in_folder(FOLDER)

    @pytest.mark.parametrize("malformed", [[], "projects", 7, None])
    def test_an_answer_that_is_not_an_object(self, client, malformed):
        client.session.get.return_value = answer(json_body=malformed)
        with pytest.raises(resource_manager.ProjectListingError):
            client.list_projects_in_folder(FOLDER)

    @pytest.mark.parametrize("projects", ["a string", 7, [entry(), "not a project"]])
    def test_an_answer_whose_projects_are_not_projects(self, client, projects):
        client.session.get.return_value = answer(json_body={"projects": projects})
        with pytest.raises(resource_manager.ProjectListingError):
            client.list_projects_in_folder(FOLDER)

    @pytest.mark.parametrize(
        "missing", [{"projectId": ""}, {"projectNumber": ""}, {"projectNumber": None}]
    )
    def test_a_project_without_an_id_or_a_number_is_not_quietly_dropped(
        self, client, missing
    ):
        """Dropping it would hand back a listing quietly short of a workspace,
        which is the fault this path exists to fix."""
        client.session.get.return_value = answer(json_body=body([entry(**missing)]))
        with pytest.raises(resource_manager.ProjectListingError):
            client.list_projects_in_folder(FOLDER)

    def test_an_empty_folder_is_an_answer_and_not_a_failure(self, client):
        client.session.get.return_value = answer(json_body={})
        assert client.list_projects_in_folder(FOLDER) == []
