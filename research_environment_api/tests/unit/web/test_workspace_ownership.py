"""Workspace and workbench routes act only on the acting user's own projects."""

import json

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from google.api_core import exceptions as google_exceptions

from research_environment_api.modules.workspace_management import ownership

RECORD_LOOKUP = ownership._creation_record_state
COLLABORATOR_LOOKUP = ownership._is_recorded_collaborator

WORKSPACES_FOLDER = "111"
SHARING_FOLDER = "222"
OWNER = "owner@example.org"
OTHER = "other@example.org"
AUTH = {"Authorization": "Bearer t"}
NOTIFICATION_ID = "0b7e6a0e-8a63-4a59-9f4e-2a8c2d3d9a11"


def project(
    project_id="ws-owner-1",
    owner="owner",
    parent=f"folders/{WORKSPACES_FOLDER}",
    state="ACTIVE",
    labels=None,
):
    return SimpleNamespace(
        project_id=project_id,
        name="projects/123456",
        parent=parent,
        labels={"cloud_identity_username": owner, **(labels or {})},
        state=SimpleNamespace(name=state),
    )


@pytest.fixture
def projects(mock_config):
    """project id -> project returned by Resource Manager."""
    known = {
        "ws-owner-1": project(),
        "share-owner-1": project(
            "share-owner-1",
            parent=f"folders/{SHARING_FOLDER}",
            labels={"type": "data-sharing"},
        ),
    }

    def get_project(name):
        project_id = name.split("/", 1)[1]
        if project_id not in known:
            raise google_exceptions.NotFound(project_id)
        return known[project_id]

    client = MagicMock()
    client.get_project.side_effect = get_project
    mock_config.google_cloud_resource_client = client
    mock_config.workbenches_parent_project_id = WORKSPACES_FOLDER
    mock_config.sharing_folder_id = SHARING_FOLDER
    return known


@pytest.fixture(autouse=True)
def no_collaborator_records(mocker):
    """No user is a recorded collaborator unless a test says so."""
    return mocker.patch.object(
        ownership, "_is_recorded_collaborator", return_value=False
    )


@pytest.fixture(autouse=True)
def creation_records(mocker, monkeypatch):
    """project id -> email recorded as its creator by the API. Most tests run
    with the record enforced; TestCreationRecord covers the modes."""
    monkeypatch.setenv("WORKSPACE_OWNER_RECORD_MODE", "enforce")
    records = {"ws-owner-1": OWNER, "share-owner-1": OWNER}

    def state(project_id, email, build_type):
        if project_id not in records:
            return ownership.MISSING
        if records[project_id] is LookupError:
            return ownership.LOOKUP_FAILED
        return (
            ownership.MATCH
            if records[project_id].lower() == email.lower()
            else ownership.DIFFERENT
        )

    mocker.patch.object(ownership, "_creation_record_state", side_effect=state)
    return records


# --------------------------------------------------------------------------
# The helper
# --------------------------------------------------------------------------


class TestRequireWorkspaceOwner:
    def test_owner(self, projects):
        assert (
            ownership.require_workspace_owner("ws-owner-1", OWNER).project_id
            == "ws-owner-1"
        )

    def test_other_user(self, projects):
        with pytest.raises(ownership.NotWorkspaceOwnerError):
            ownership.require_workspace_owner("ws-owner-1", OTHER)

    @pytest.mark.parametrize(
        "change",
        [
            {"parent": "folders/999"},
            {"state": "DELETE_REQUESTED"},
        ],
    )
    def test_not_an_active_workspace(self, projects, change):
        projects["ws-owner-1"] = project(**change)
        with pytest.raises(ownership.WorkspaceNotFoundError):
            ownership.require_workspace_owner("ws-owner-1", OWNER)

    def test_unknown_or_malformed_project(self, projects):
        for project_id in ("missing", "", "a/b"):
            with pytest.raises(ownership.WorkspaceNotFoundError):
                ownership.require_workspace_owner(project_id, OWNER)

    def test_permission_denied_reads_as_not_found(self, projects, mock_config):
        mock_config.google_cloud_resource_client.get_project.side_effect = (
            google_exceptions.PermissionDenied("x")
        )
        with pytest.raises(ownership.WorkspaceNotFoundError):
            ownership.require_workspace_owner("ws-owner-1", OWNER)

    def test_lookup_failure_refuses_and_is_not_cached(self, projects, mock_config):
        get_project = mock_config.google_cloud_resource_client.get_project
        ok = get_project.side_effect
        get_project.side_effect = google_exceptions.ServiceUnavailable("x")
        with pytest.raises(ownership.OwnershipCheckUnavailableError):
            ownership.require_workspace_owner("ws-owner-1", OWNER)
        get_project.side_effect = ok
        assert ownership.require_workspace_owner("ws-owner-1", OWNER)

    def test_sharing_project_is_not_a_workspace(self, projects):
        with pytest.raises(ownership.WorkspaceNotFoundError):
            ownership.require_workspace_owner("share-owner-1", OWNER)


class TestRequireSharedWorkspaceOwner:
    def test_owner(self, projects):
        assert ownership.require_shared_workspace_owner("share-owner-1", OWNER)

    def test_other_user(self, projects):
        with pytest.raises(ownership.NotWorkspaceOwnerError):
            ownership.require_shared_workspace_owner("share-owner-1", OTHER)

    def test_needs_the_sharing_label(self, projects):
        projects["share-owner-1"] = project(
            "share-owner-1", parent=f"folders/{SHARING_FOLDER}"
        )
        with pytest.raises(ownership.WorkspaceNotFoundError):
            ownership.require_shared_workspace_owner("share-owner-1", OWNER)

    def test_workspace_is_not_a_sharing_project(self, projects):
        with pytest.raises(ownership.WorkspaceNotFoundError):
            ownership.require_shared_workspace_owner("ws-owner-1", OWNER)


class TestRequireBillingAccountUser:
    def test_role_needed(self, mocker):
        from research_environment_api.modules.billing_management import services

        role = mocker.patch.object(services, "_billing_account_role_for")
        role.return_value = "owner"
        ownership.require_billing_account_user("ABC-123", OWNER)
        assert role.call_args.args == (OWNER, "billingAccounts/ABC-123")
        role.return_value = None
        with pytest.raises(ownership.NotBillingAccountUserError):
            ownership.require_billing_account_user("ABC-123", OWNER)
        role.side_effect = google_exceptions.PermissionDenied("x")
        with pytest.raises(ownership.NotBillingAccountUserError):
            ownership.require_billing_account_user("ABC-123", OWNER)
        role.side_effect = google_exceptions.ServiceUnavailable("x")
        with pytest.raises(ownership.OwnershipCheckUnavailableError):
            ownership.require_billing_account_user("ABC-123", OWNER)
        with pytest.raises(ownership.NotBillingAccountUserError):
            ownership.require_billing_account_user("billingAccounts/x", OWNER)


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------


@pytest.fixture
def keep_swagger_file(mocker):
    mocker.patch("research_environment_api.web.app.persist_apispec")


@pytest.fixture
def app(keep_swagger_file, app):
    return app


@pytest.fixture
def api(client, mocker, projects):
    from research_environment_api.web import decorators

    mocker.patch.object(
        decorators.id_token,
        "verify_oauth2_token",
        return_value={"aud": decorators.AUDIENCE, "sub": "1"},
    )
    return client


@pytest.fixture
def scheduled(mocker):
    from research_environment_api.modules.workbench_management import services as wb
    from research_environment_api.modules.workspace_management import services as ws

    names = {
        "workbench_create": (wb, "schedule_workbench_create"),
        "workbench_stop": (wb, "schedule_workbench_stop"),
        "workbench_start": (wb, "schedule_workbench_start"),
        "workbench_update": (wb, "schedule_workbench_update"),
        "workbench_destroy": (wb, "schedule_workbench_destroy"),
        "certificate": (wb, "schedule_workbench_ssl_certificate_renewal"),
        "workspace_delete": (ws, "delete_workspace"),
        "shared_workspace_delete": (ws, "delete_shared_workspace"),
        "billing": (ws, "update_workspace_billing_account"),
    }
    return {
        key: mocker.patch.object(module, attr, return_value="workflow-1")
        for key, (module, attr) in names.items()
    }


def workbench_body(user_email, project_id="ws-owner-1", **extra):
    return {
        "workbench_type": "jupyter",
        "workspace_project_id": project_id,
        "user_email": user_email,
        "workbench_resource_id": "jupyter-abc",
        **extra,
    }


ROUTES = [
    ("put", "/workbench/stop", "workbench_stop", {}),
    ("put", "/workbench/start", "workbench_start", {}),
    ("put", "/workbench/update", "workbench_update", {"machine_type": "n1-standard-1"}),
    ("delete", "/workbench/destroy", "workbench_destroy", {}),
]


class TestWorkbenchRoutes:
    @pytest.mark.parametrize("method, path, key, extra", ROUTES)
    def test_owner_is_allowed(self, api, scheduled, method, path, key, extra):
        response = getattr(api, method)(
            path, json=workbench_body(OWNER, **extra), headers=AUTH
        )
        assert response.status_code == 200
        scheduled[key].assert_called_once()

    @pytest.mark.parametrize("method, path, key, extra", ROUTES)
    def test_other_user_is_refused(self, api, scheduled, method, path, key, extra):
        """A collaborator or any other user sending the owner's project id."""
        response = getattr(api, method)(
            path, json=workbench_body(OTHER, **extra), headers=AUTH
        )
        assert response.status_code == 403
        assert response.get_json()["error"] == "not_authorized"
        scheduled[key].assert_not_called()

    @pytest.mark.parametrize("method, path, key, extra", ROUTES)
    def test_unknown_project_is_not_found(
        self, api, scheduled, method, path, key, extra
    ):
        body = workbench_body(OWNER, project_id="missing", **extra)
        response = getattr(api, method)(path, json=body, headers=AUTH)
        assert response.status_code == 404
        scheduled[key].assert_not_called()

    def test_certificate_renewal(self, api, scheduled):
        body = {
            "workspace_project_id": "ws-owner-1",
            "workbench_resource_id": "rstudio-abc",
        }
        refused = api.put(
            "/workbench/renew-ssl-certificate",
            json={**body, "user_email": OTHER},
            headers=AUTH,
        )
        assert refused.status_code == 403
        scheduled["certificate"].assert_not_called()
        allowed = api.put(
            "/workbench/renew-ssl-certificate",
            json={**body, "user_email": OWNER},
            headers=AUTH,
        )
        assert allowed.status_code == 200

    def test_create_in_another_users_workspace(self, api, scheduled, mocker):
        from research_environment_api.modules.workbench_management import services

        gpu = mocker.patch.object(services, "validate_gpu_accelerator")
        body = {
            "workbench_type": "jupyter",
            "workspace_project_id": "ws-owner-1",
            "user_email": OTHER,
            "dataset_identifier": "ds",
            "bucket_name": "b",
            "machine_type": "n1-standard-1",
            "memory": 3.75,
            "cpu": 1,
            "disk_size": 100,
            "user_groups": [],
            "region": "us-central1",
            "gpu_accelerator_type": "nvidia-tesla-t4",
        }
        response = api.post("/workbench/create", json=body, headers=AUTH)
        assert response.status_code == 403
        scheduled["workbench_create"].assert_not_called()
        gpu.assert_not_called()


class TestWorkspaceRoutes:
    def test_delete_workspace(self, api, scheduled):
        body = {"workspace_project_id": "ws-owner-1", "billing_account_id": "A"}
        refused = api.delete(
            "/workspace/delete", json={**body, "user_email": OTHER}, headers=AUTH
        )
        assert refused.status_code == 403
        scheduled["workspace_delete"].assert_not_called()
        allowed = api.delete(
            "/workspace/delete", json={**body, "user_email": OWNER}, headers=AUTH
        )
        assert allowed.status_code == 201
        scheduled["workspace_delete"].assert_called_once()

    def test_delete_workspace_refuses_a_sharing_project(self, api, scheduled):
        body = {
            "workspace_project_id": "share-owner-1",
            "billing_account_id": "A",
            "user_email": OWNER,
        }
        assert (
            api.delete("/workspace/delete", json=body, headers=AUTH).status_code == 404
        )
        scheduled["workspace_delete"].assert_not_called()

    def test_delete_shared_workspace(self, api, scheduled):
        body = {"workspace_project_id": "share-owner-1", "billing_account_id": "A"}
        refused = api.delete(
            "/workspace/shared/delete", json={**body, "user_email": OTHER}, headers=AUTH
        )
        assert refused.status_code == 403
        scheduled["shared_workspace_delete"].assert_not_called()
        allowed = api.delete(
            "/workspace/shared/delete", json={**body, "user_email": OWNER}, headers=AUTH
        )
        assert allowed.status_code == 200

    def test_quota_lookup(self, api, mocker):
        from research_environment_api.modules.monitoring_management import services

        mocker.patch.object(services, "check_google_quotas", return_value=[])
        refused = api.get(
            "/workspace/quotas/ws-owner-1",
            query_string={"user_email": OTHER},
            headers=AUTH,
        )
        assert refused.status_code == 403
        allowed = api.get(
            "/workspace/quotas/ws-owner-1",
            query_string={"user_email": OWNER},
            headers=AUTH,
        )
        assert allowed.status_code == 200

    def test_billing_change(self, api, scheduled, mocker):
        from research_environment_api.modules.billing_management import services

        role = mocker.patch.object(
            services, "_billing_account_role_for", return_value="owner"
        )
        body = {"workspace_project_id": "ws-owner-1", "billing_account_id": "ABC"}
        refused = api.post(
            "/workspace/update_billing",
            json={**body, "user_email": OTHER},
            headers=AUTH,
        )
        assert refused.status_code == 403
        role.return_value = None
        refused = api.post(
            "/workspace/update_billing",
            json={**body, "user_email": OWNER},
            headers=AUTH,
        )
        assert refused.status_code == 403
        scheduled["billing"].assert_not_called()
        role.return_value = "shared_user"
        allowed = api.post(
            "/workspace/update_billing",
            json={**body, "user_email": OWNER},
            headers=AUTH,
        )
        assert allowed.status_code == 200
        scheduled["billing"].assert_called_once_with("ws-owner-1", "ABC")

    def test_lookup_failure_is_503(self, api, scheduled, mock_config):
        mock_config.google_cloud_resource_client.get_project.side_effect = (
            google_exceptions.ServiceUnavailable("x")
        )
        body = {
            "workspace_project_id": "ws-owner-1",
            "billing_account_id": "A",
            "user_email": OWNER,
        }
        response = api.delete("/workspace/delete", json=body, headers=AUTH)
        assert response.status_code == 503
        assert response.get_json()["error"] == "ownership_check_unavailable"
        scheduled["workspace_delete"].assert_not_called()


class TestSharedBucketCreation:
    def test_bucket_only_in_own_sharing_project(self, api, mocker):
        from research_environment_api.modules.sharing_management import services

        create = mocker.patch.object(services, "create_shared_bucket")
        body = {
            "region": "us-central1",
            "workspace_project_id": "share-owner-1",
            "user_defined_bucket_name": "models",
        }
        refused = api.post(
            "/sharing/bucket/create", json={**body, "user_email": OTHER}, headers=AUTH
        )
        assert refused.status_code == 403
        create.assert_not_called()
        allowed = api.post(
            "/sharing/bucket/create", json={**body, "user_email": OWNER}, headers=AUTH
        )
        assert allowed.status_code == 201
        create.assert_called_once()


class TestWorkflowRoute:
    @pytest.fixture
    def workflow(self, mocker):
        from research_environment_api.background.enums import BuildType
        from research_environment_api.modules.monitoring_management import monitoring

        record = SimpleNamespace(
            id="0b7e6a0e-8a63-4a59-9f4e-2a8c2d3d9a11",
            invoker_email=OWNER,
            workbench_id=None,
            build_type=BuildType.WORKSPACE_CREATION,
            build_status=None,
            workspace_id="ws-owner-1",
            build_error_information=None,
        )
        mocker.patch.object(monitoring, "get_workflow", return_value=record)
        return record

    def test_read_by_the_user_it_was_started_for(self, api, workflow):
        response = api.get(
            f"/workflow/{workflow.id}", query_string={"user_email": OWNER}, headers=AUTH
        )
        assert response.status_code == 200

    @pytest.mark.parametrize(
        "asking, found",
        [
            (OWNER.upper(), True),
            (f" {OWNER} ", True),
            ("owner@other.example", False),
        ],
    )
    def test_invoker_is_compared_by_identity(self, api, workflow, asking, found):
        response = api.get(
            f"/workflow/{workflow.id}",
            query_string={"user_email": asking},
            headers=AUTH,
        )
        assert response.status_code == (200 if found else 404)

    def test_other_user_gets_not_found(self, api, workflow):
        response = api.get(
            f"/workflow/{workflow.id}", query_string={"user_email": OTHER}, headers=AUTH
        )
        assert response.status_code == 404
        assert response.get_json()["error"] == "not_found"

    def test_malformed_or_unknown_id(self, api, mocker):
        from sqlalchemy.exc import NoResultFound

        from research_environment_api.modules.monitoring_management import monitoring

        mocker.patch.object(monitoring, "get_workflow", side_effect=NoResultFound())
        assert api.get("/workflow/not-a-uuid", headers=AUTH).status_code == 404
        assert (
            api.get(
                "/workflow/0b7e6a0e-8a63-4a59-9f4e-2a8c2d3d9a11", headers=AUTH
            ).status_code
            == 404
        )


class TestSharedWorkspaceBilling:
    def test_owner_of_a_sharing_workspace_can_change_its_billing(
        self, api, scheduled, mocker
    ):
        from research_environment_api.modules.billing_management import services

        mocker.patch.object(services, "_billing_account_role_for", return_value="owner")
        body = {"workspace_project_id": "share-owner-1", "billing_account_id": "ABC"}
        allowed = api.post(
            "/workspace/update_billing",
            json={**body, "user_email": OWNER},
            headers=AUTH,
        )
        assert allowed.status_code == 200
        scheduled["billing"].assert_called_once_with("share-owner-1", "ABC")
        refused = api.post(
            "/workspace/update_billing",
            json={**body, "user_email": OTHER},
            headers=AUTH,
        )
        assert refused.status_code == 403


class TestWorkspaceCreationBilling:
    @pytest.fixture
    def created(self, mocker):
        from research_environment_api.modules.workspace_management import services

        return {
            "workspace": mocker.patch.object(
                services, "create_workspace", return_value="workflow-1"
            ),
            "shared": mocker.patch.object(
                services, "create_shared_workspace", return_value="workflow-2"
            ),
        }

    @pytest.mark.parametrize(
        "path, key, extra",
        [
            ("/workspace/create", "workspace", {"user_groups": []}),
            ("/workspace/shared/create", "shared", {}),
        ],
    )
    def test_needs_a_role_on_the_billing_account(
        self, api, created, mocker, path, key, extra
    ):
        from research_environment_api.modules.billing_management import services

        role = mocker.patch.object(
            services, "_billing_account_role_for", return_value=None
        )
        body = {"user_email": OWNER, "billing_account_id": "ABC", **extra}
        assert api.post(path, json=body, headers=AUTH).status_code == 403
        created[key].assert_not_called()
        # A billing account shared with the user (billing.user binding) works.
        role.return_value = "shared_user"
        response = api.post(path, json=body, headers=AUTH)
        assert response.status_code in (200, 201)
        created[key].assert_called_once()
        assert role.call_args.args == (OWNER, "billingAccounts/ABC")


class TestCollaboratorRoutes:
    @pytest.fixture
    def collab(self, mocker):
        from research_environment_api.modules.workbench_management import services

        return {
            name: mocker.patch.object(services, name, return_value=[])
            for name in (
                "add_collaborators_to_workbench",
                "remove_collaborators_from_workbench",
                "get_workbench_collaborators",
                "get_workbench_notifications",
                "clear_all_notifications",
                "mark_notification_as_viewed",
                "get_collaborator_record_workspace",
            )
        }

    def body(self, user_email=None, collaborators=("c@example.org",)):
        body = {
            "workspace_project_id": "ws-owner-1",
            "service_account_name": "sa-1",
            "collaborators": list(collaborators),
        }
        if user_email:
            body["user_email"] = user_email
        return body

    def test_add_needs_the_owner(self, api, collab):
        assert (
            api.post(
                "/workbench/collaborators", json=self.body(OTHER), headers=AUTH
            ).status_code
            == 403
        )
        collab["add_collaborators_to_workbench"].assert_not_called()
        assert (
            api.post(
                "/workbench/collaborators", json=self.body(OWNER), headers=AUTH
            ).status_code
            == 200
        )

    def test_remove_by_owner_or_self(self, api, collab):
        remove = collab["remove_collaborators_from_workbench"]
        refused = api.delete(
            "/workbench/collaborators",
            json=self.body(OTHER, ["c@example.org"]),
            headers=AUTH,
        )
        assert refused.status_code == 403
        remove.assert_not_called()
        leave = api.delete(
            "/workbench/collaborators",
            json=self.body(OTHER, [OTHER.upper()]),
            headers=AUTH,
        )
        assert leave.status_code == 200
        owner = api.delete(
            "/workbench/collaborators",
            json=self.body(OWNER, ["c@example.org"]),
            headers=AUTH,
        )
        assert owner.status_code == 200
        assert remove.call_count == 2
        other_domain = api.delete(
            "/workbench/collaborators",
            json=self.body(OTHER, ["other@another.example"]),
            headers=AUTH,
        )
        assert other_domain.status_code == 403
        assert remove.call_count == 2

    def test_without_user_email_unchanged(self, api, collab):
        assert (
            api.post(
                "/workbench/collaborators", json=self.body(), headers=AUTH
            ).status_code
            == 200
        )

    @pytest.mark.parametrize(
        "path", ["/workbench/collaborators", "/workbench/notifications"]
    )
    def test_reads_need_the_owner(self, api, collab, path):
        query = {"workspace_project_id": "ws-owner-1", "service_account_name": "sa-1"}
        assert (
            api.get(
                path, query_string={**query, "user_email": OTHER}, headers=AUTH
            ).status_code
            == 403
        )
        assert (
            api.get(
                path, query_string={**query, "user_email": OWNER}, headers=AUTH
            ).status_code
            == 200
        )

    def test_clear_notifications_needs_the_owner(self, api, collab):
        body = {"workspace_project_id": "ws-owner-1", "service_account_name": "sa-1"}
        assert (
            api.delete(
                "/workbench/notifications",
                json={**body, "user_email": OTHER},
                headers=AUTH,
            ).status_code
            == 403
        )
        collab["clear_all_notifications"].assert_not_called()

    def test_mark_viewed_needs_the_owner_of_the_record(self, api, collab):
        collab["get_collaborator_record_workspace"].return_value = "ws-owner-1"
        collab["mark_notification_as_viewed"].return_value = True
        body = {"notification_id": "0b7e6a0e-8a63-4a59-9f4e-2a8c2d3d9a11"}
        assert (
            api.post(
                "/workbench/mark-notification-viewed",
                json={**body, "user_email": OTHER},
                headers=AUTH,
            ).status_code
            == 403
        )
        collab["mark_notification_as_viewed"].assert_not_called()
        assert (
            api.post(
                "/workbench/mark-notification-viewed",
                json={**body, "user_email": OWNER},
                headers=AUTH,
            ).status_code
            == 200
        )
        collab["get_collaborator_record_workspace"].return_value = None
        assert (
            api.post(
                "/workbench/mark-notification-viewed",
                json={**body, "user_email": OWNER},
                headers=AUTH,
            ).status_code
            == 404
        )

    @pytest.mark.parametrize(
        "body",
        [
            {"notification_id": NOTIFICATION_ID, "user_email": {"a": 1}},
            {"notification_id": NOTIFICATION_ID, "user_email": [OWNER]},
            {"notification_id": NOTIFICATION_ID, "user_email": 7},
            {"notification_id": NOTIFICATION_ID, "user_email": "owner"},
            {"notification_id": {"a": 1}, "user_email": OWNER},
            {"notification_id": "not-a-uuid"},
            {"user_email": OWNER},
        ],
    )
    def test_mark_viewed_rejects_a_malformed_body(self, api, collab, body):
        """The route loads its body through a schema like its siblings; the
        app-wide handler in wsgi.py turns the failure into a 400."""
        import marshmallow

        collab["get_collaborator_record_workspace"].return_value = "ws-owner-1"
        with pytest.raises(marshmallow.ValidationError):
            api.post("/workbench/mark-notification-viewed", json=body, headers=AUTH)
        collab["mark_notification_as_viewed"].assert_not_called()


class TestCreationRecord:
    """The label decides by default; a missing or different creation record is
    logged. With WORKSPACE_OWNER_RECORD_MODE=enforce the record must name the
    user."""

    def events(self, caplog):
        return [
            json.loads(r.getMessage())
            for r in caplog.records
            if ownership.RECORD_EVENT in r.getMessage()
        ]

    def test_default_is_log(self, projects, creation_records, monkeypatch, caplog):
        monkeypatch.delenv("WORKSPACE_OWNER_RECORD_MODE")
        creation_records.pop("ws-owner-1")
        assert ownership.require_workspace_owner("ws-owner-1", OWNER)
        creation_records["share-owner-1"] = OTHER
        assert ownership.require_shared_workspace_owner("share-owner-1", OWNER)
        events = self.events(caplog)
        assert events == [
            {
                "event": "workspace_owner_record_mismatch",
                "project_number": "123456",
                "kind": "workspace",
                "outcome": "missing",
                "mode": "log",
                "decision": "allowed",
            },
            {
                "event": "workspace_owner_record_mismatch",
                "project_number": "123456",
                "kind": "shared_workspace",
                "outcome": "different",
                "mode": "log",
                "decision": "allowed",
            },
        ]
        logged = " ".join(r.getMessage() for r in caplog.records)
        assert OWNER not in logged and OTHER not in logged

    def test_event_names_the_project_by_number_only(
        self, projects, creation_records, caplog
    ):
        """A workspace project id starts with its owner's username; the event
        carries the project number and nothing derived from the user."""
        from research_environment_api.modules.workspace_management import entities

        email = "jane.q.public.researcher@example.org"
        created = entities.WorkspaceCreation(
            user_email=email, user_groups=[], billing_account_id="ABC"
        )
        project_id = created.workspace_project_id
        assert project_id.startswith("jane.q.public.r-")
        projects[project_id] = project(project_id, owner="jane.q.public.researcher")
        with pytest.raises(ownership.NotWorkspaceOwnerError):
            ownership.require_workspace_owner(project_id, email)
        (event,) = self.events(caplog)
        assert event == {
            "event": "workspace_owner_record_mismatch",
            "project_number": "123456",
            "kind": "workspace",
            "outcome": "missing",
            "mode": "enforce",
            "decision": "refused",
        }
        logged = " ".join(r.getMessage() for r in caplog.records)
        assert "jane" not in logged and project_id not in logged

    def test_event_without_a_project_number(self, projects, creation_records, caplog):
        projects["ws-owner-1"].name = "projects/ws-owner-1"
        creation_records.pop("ws-owner-1")
        with pytest.raises(ownership.NotWorkspaceOwnerError):
            ownership.require_workspace_owner("ws-owner-1", OWNER)
        (event,) = self.events(caplog)
        assert "project_number" not in event and "project_id" not in event
        assert "ws-owner-1" not in json.dumps(event)

    def test_matching_record_logs_nothing(self, projects, monkeypatch, caplog):
        monkeypatch.delenv("WORKSPACE_OWNER_RECORD_MODE")
        assert ownership.require_workspace_owner("ws-owner-1", OWNER)
        assert self.events(caplog) == []

    def test_enforce_refuses_without_the_record(self, projects, creation_records):
        creation_records["ws-owner-1"] = OTHER
        with pytest.raises(ownership.NotWorkspaceOwnerError):
            ownership.require_workspace_owner("ws-owner-1", OWNER)
        creation_records.pop("ws-owner-1")
        with pytest.raises(ownership.NotWorkspaceOwnerError):
            ownership.require_workspace_owner("ws-owner-1", OWNER)

    def test_unknown_mode_is_enforce(self, projects, creation_records, monkeypatch):
        monkeypatch.setenv("WORKSPACE_OWNER_RECORD_MODE", "enforcing")
        creation_records.pop("ws-owner-1")
        with pytest.raises(ownership.NotWorkspaceOwnerError):
            ownership.require_workspace_owner("ws-owner-1", OWNER)

    def test_log_mode_with_the_database_down(
        self, projects, mocker, monkeypatch, caplog
    ):
        """The record lookup itself fails (no stand-in result): in log mode
        the labelled owner is admitted and the failure is logged."""
        mocker.patch.object(ownership, "_creation_record_state", RECORD_LOOKUP)
        mocker.patch.object(
            ownership.app, "database_session", side_effect=RuntimeError("down")
        )
        monkeypatch.delenv("WORKSPACE_OWNER_RECORD_MODE", raising=False)
        assert ownership.require_workspace_owner("ws-owner-1", OWNER)
        event = self.events(caplog)[-1]
        assert event["outcome"] == "lookup_failed" and event["decision"] == "allowed"
        with pytest.raises(ownership.NotWorkspaceOwnerError):
            ownership.require_workspace_owner("ws-owner-1", OTHER)

    def test_lookup_failure(self, projects, mocker, monkeypatch, caplog):
        ownership._creation_record_state.side_effect = (
            lambda *args: ownership.LOOKUP_FAILED
        )
        monkeypatch.delenv("WORKSPACE_OWNER_RECORD_MODE")
        assert ownership.require_workspace_owner("ws-owner-1", OWNER)
        assert self.events(caplog)[-1]["outcome"] == "lookup_failed"
        monkeypatch.setenv("WORKSPACE_OWNER_RECORD_MODE", "enforce")
        with pytest.raises(ownership.OwnershipCheckUnavailableError):
            ownership.require_workspace_owner("ws-owner-1", OWNER)


class TestStopWithoutACreationRecord:
    """With the creation record enforced, the labelled owner of a workspace
    that has no creation record may stop its workbenches. Every other action,
    and every other record outcome, is decided as for any owner check."""

    def call(self, api, method, path, user_email=OWNER, **extra):
        return getattr(api, method)(
            path, json=workbench_body(user_email, **extra), headers=AUTH
        )

    def test_stop_is_accepted_and_logged(
        self, api, scheduled, creation_records, caplog
    ):
        creation_records.pop("ws-owner-1")
        assert self.call(api, "put", "/workbench/stop").status_code == 200
        scheduled["workbench_stop"].assert_called_once()
        events = [
            json.loads(r.getMessage())
            for r in caplog.records
            if ownership.RECORD_EVENT in r.getMessage()
        ]
        assert events == [
            {
                "event": "workspace_owner_record_mismatch",
                "project_number": "123456",
                "kind": "workspace",
                "outcome": "missing",
                "mode": "enforce",
                "decision": "allowed",
            }
        ]

    @pytest.mark.parametrize(
        "method, path, key, extra", [r for r in ROUTES if r[1] != "/workbench/stop"]
    )
    def test_other_actions_need_the_record(
        self, api, scheduled, creation_records, method, path, key, extra
    ):
        creation_records.pop("ws-owner-1")
        response = self.call(api, method, path, **extra)
        assert response.status_code == 403
        assert response.get_json()["error"] == "not_authorized"
        scheduled[key].assert_not_called()

    def test_certificate_renewal_and_workspace_deletion_need_the_record(
        self, api, scheduled, creation_records
    ):
        creation_records.pop("ws-owner-1")
        renewal = api.put(
            "/workbench/renew-ssl-certificate",
            json={
                "workspace_project_id": "ws-owner-1",
                "workbench_resource_id": "rstudio-abc",
                "user_email": OWNER,
            },
            headers=AUTH,
        )
        deletion = api.delete(
            "/workspace/delete",
            json={
                "workspace_project_id": "ws-owner-1",
                "billing_account_id": "A",
                "user_email": OWNER,
            },
            headers=AUTH,
        )
        assert (renewal.status_code, deletion.status_code) == (403, 403)
        scheduled["certificate"].assert_not_called()
        scheduled["workspace_delete"].assert_not_called()

    def test_stop_by_a_user_the_label_does_not_name(
        self, api, scheduled, creation_records
    ):
        creation_records.pop("ws-owner-1")
        assert self.call(api, "put", "/workbench/stop", OTHER).status_code == 403
        scheduled["workbench_stop"].assert_not_called()

    def test_stop_with_a_record_naming_someone_else(
        self, api, scheduled, creation_records
    ):
        creation_records["ws-owner-1"] = OTHER
        assert self.call(api, "put", "/workbench/stop").status_code == 403
        scheduled["workbench_stop"].assert_not_called()

    def test_stop_with_a_failed_record_lookup(self, api, scheduled, creation_records):
        creation_records["ws-owner-1"] = LookupError
        response = self.call(api, "put", "/workbench/stop")
        assert response.status_code == 503
        assert response.get_json()["error"] == "ownership_check_unavailable"
        scheduled["workbench_stop"].assert_not_called()

    def test_stop_in_a_sharing_project_or_unknown_project(
        self, api, scheduled, creation_records
    ):
        creation_records.clear()
        for project_id in ("share-owner-1", "missing"):
            response = self.call(api, "put", "/workbench/stop", project_id=project_id)
            assert response.status_code == 404
        scheduled["workbench_stop"].assert_not_called()

    def test_log_mode_is_unchanged(self, api, scheduled, creation_records, monkeypatch):
        monkeypatch.setenv("WORKSPACE_OWNER_RECORD_MODE", "log")
        creation_records.pop("ws-owner-1")
        assert self.call(api, "put", "/workbench/stop").status_code == 200
        assert self.call(api, "delete", "/workbench/destroy").status_code == 200


class TestUsernameComparison:
    """The acting user, the owner label and the creator in the creation record
    are compared with identities.same_identity: an address in the
    organisation's domain (example.org in these tests) by its username, any
    other address whole, a label as a username; all stripped and
    lower-cased."""

    def test_username_of(self):
        assert ownership.username_of("Jane.Doe@Example.org") == "jane.doe"
        assert ownership.username_of("jane.doe") == "jane.doe"
        assert ownership.username_of("") == ownership.username_of(None) == ""
        assert ownership.username_of("jane@other.example") == "jane@other.example"

    @pytest.mark.parametrize(
        "recorded, state",
        [
            ("owner@example.org", ownership.MATCH),
            (" Owner@EXAMPLE.org ", ownership.MATCH),
            ("owner@former-domain.example", ownership.DIFFERENT),
            ("OWNER@Example.Org", ownership.MATCH),
            ("owner.x@example.org", ownership.DIFFERENT),
            ("other@example.org", ownership.DIFFERENT),
            ("", ownership.DIFFERENT),
            (None, ownership.DIFFERENT),
        ],
    )
    def test_record_names_the_user_by_username(self, mock_db_session, recorded, state):
        from research_environment_api.background.enums import BuildType

        mock_db_session.query.return_value.filter.return_value = [(recorded,)]
        assert RECORD_LOOKUP("p", OWNER, BuildType.WORKSPACE_CREATION) == state

    def test_case_of_an_organisation_address_does_not_matter(
        self, projects, mocker, mock_db_session
    ):
        mocker.patch.object(ownership, "_creation_record_state", RECORD_LOOKUP)
        mock_db_session.query.return_value.filter.return_value = [
            ("owner@example.org",)
        ]
        assert ownership.require_workspace_owner("ws-owner-1", " Owner@Example.ORG ")
        with pytest.raises(ownership.NotWorkspaceOwnerError):
            ownership.require_workspace_owner("ws-owner-1", "owner2@example.org")

    def test_other_domain_with_the_same_username_is_another_user(self, projects):
        """The label holds a username of the organisation's domain; the same
        username in another domain does not own the workspace."""
        with pytest.raises(ownership.NotWorkspaceOwnerError):
            ownership.require_workspace_owner("ws-owner-1", "owner@other.example")

    @pytest.mark.parametrize("mode", ["log", "enforce"])
    def test_a_bare_username_owns_nothing(
        self, projects, mocker, mock_db_session, monkeypatch, mode
    ):
        """The acting user is named by address. "owner" is the form the owner
        label holds, and the creation record reduces to it as well, so a
        request naming it would otherwise pass both factors."""
        monkeypatch.setenv("WORKSPACE_OWNER_RECORD_MODE", mode)
        mocker.patch.object(ownership, "_creation_record_state", RECORD_LOOKUP)
        mock_db_session.query.return_value.filter.return_value = [
            ("owner@example.org",)
        ]
        with pytest.raises(ownership.NotWorkspaceOwnerError):
            ownership.require_workspace_owner("ws-owner-1", "owner")
        with pytest.raises(ownership.NotWorkspaceOwnerError):
            ownership.require_shared_workspace_owner("share-owner-1", "owner")

    def test_a_bare_username_is_not_a_recorded_collaborator(self, mock_db_session):
        mock_db_session.query.return_value.filter.return_value.all.return_value = [
            ("owner@example.org",)
        ]
        assert COLLABORATOR_LOOKUP("ws-owner-1", "owner@example.org") is True
        assert COLLABORATOR_LOOKUP("ws-owner-1", "owner") is False

    def test_empty_username_owns_nothing(self, projects):
        projects["ws-owner-1"].labels.pop("cloud_identity_username")
        for email in ("@example.org", "", None):
            with pytest.raises(ownership.NotWorkspaceOwnerError):
                ownership.require_workspace_owner("ws-owner-1", email)


class TestActingUserRequired:
    """ACTING_USER_REQUIRED makes the optional acting-user field required."""

    WORKBENCH = {"workspace_project_id": "ws-owner-1", "service_account_name": "sa-1"}
    NOTIFICATION = {"notification_id": "0b7e6a0e-8a63-4a59-9f4e-2a8c2d3d9a11"}
    WORKFLOW = "/workflow/0b7e6a0e-8a63-4a59-9f4e-2a8c2d3d9a11"
    BILLING = {"workspace_project_id": "ws-owner-1", "billing_account_id": "ABC"}

    @pytest.fixture
    def routes(self, api, scheduled, mocker):
        """name -> callable(user_email or None) -> response, with every
        service behind the routes replaced."""
        from research_environment_api.background.enums import BuildType
        from research_environment_api.modules.billing_management import (
            services as billing,
        )
        from research_environment_api.modules.monitoring_management import (
            monitoring,
            services as monitoring_services,
        )
        from research_environment_api.modules.sharing_management import (
            services as sharing,
        )
        from research_environment_api.modules.workbench_management import services

        for name in (
            "add_collaborators_to_workbench",
            "remove_collaborators_from_workbench",
            "get_workbench_collaborators",
            "get_workbench_notifications",
            "clear_all_notifications",
        ):
            mocker.patch.object(services, name, return_value=[])
        mocker.patch.object(services, "mark_notification_as_viewed", return_value=True)
        mocker.patch.object(
            services, "get_collaborator_record_workspace", return_value="ws-owner-1"
        )
        mocker.patch.object(monitoring_services, "check_google_quotas", return_value=[])
        mocker.patch.object(billing, "_billing_account_role_for", return_value="owner")
        self.delete_bucket = mocker.patch.object(sharing, "delete_shared_bucket")
        mocker.patch.object(
            monitoring,
            "get_workflow",
            return_value=SimpleNamespace(
                id=self.WORKFLOW.rsplit("/", 1)[1],
                invoker_email=OWNER,
                workbench_id=None,
                build_type=BuildType.WORKSPACE_CREATION,
                build_status=None,
                workspace_id="ws-owner-1",
                build_error_information=None,
            ),
        )

        def named(body, user_email):
            return {**body, **({"user_email": user_email} if user_email else {})}

        def json_call(method, path, body):
            return lambda user_email: getattr(api, method)(
                path, json=named(body, user_email), headers=AUTH
            )

        def query_call(path, query):
            return lambda user_email: api.get(
                path, query_string=named(query, user_email), headers=AUTH
            )

        collaborators = {**self.WORKBENCH, "collaborators": ["c@example.org"]}
        return {
            "add collaborators": json_call(
                "post", "/workbench/collaborators", collaborators
            ),
            "remove collaborators": json_call(
                "delete", "/workbench/collaborators", collaborators
            ),
            "list collaborators": query_call(
                "/workbench/collaborators", self.WORKBENCH
            ),
            "list notifications": query_call(
                "/workbench/notifications", self.WORKBENCH
            ),
            "clear notifications": json_call(
                "delete", "/workbench/notifications", self.WORKBENCH
            ),
            "mark notification viewed": json_call(
                "post", "/workbench/mark-notification-viewed", self.NOTIFICATION
            ),
            "quotas": query_call("/workspace/quotas/ws-owner-1", {}),
            "billing change": json_call(
                "post", "/workspace/update_billing", self.BILLING
            ),
            "workflow": query_call(self.WORKFLOW, {}),
            "bucket deletion": json_call(
                "delete", "/sharing/bucket/delete", {"bucket_name": "b"}
            ),
        }

    ROUTE_NAMES = (
        "add collaborators",
        "remove collaborators",
        "list collaborators",
        "list notifications",
        "clear notifications",
        "mark notification viewed",
        "quotas",
        "billing change",
        "workflow",
        "bucket deletion",
    )

    def test_every_route_with_the_optional_field_is_listed(self, routes):
        assert set(routes) == set(self.ROUTE_NAMES)

    @pytest.mark.parametrize("name", ROUTE_NAMES)
    @pytest.mark.parametrize("value", [None, "", "0", "false", "off", "no"])
    def test_off_by_default_the_field_stays_optional(
        self, routes, monkeypatch, name, value
    ):
        if value is None:
            monkeypatch.delenv("ACTING_USER_REQUIRED", raising=False)
        else:
            monkeypatch.setenv("ACTING_USER_REQUIRED", value)
        assert routes[name](None).status_code == 200
        assert routes[name](OWNER).status_code == 200

    @pytest.mark.parametrize("name", ROUTE_NAMES)
    @pytest.mark.parametrize("value", ["1", "true", "ON", "yes", "enforce"])
    def test_on_a_request_without_the_field_is_refused(
        self, routes, scheduled, monkeypatch, name, value
    ):
        monkeypatch.setenv("ACTING_USER_REQUIRED", value)
        response = routes[name](None)
        assert response.status_code == 400
        assert response.get_json() == {
            "error": "acting_user_required",
            "message": "The request must name the acting user (user_email).",
        }
        scheduled["billing"].assert_not_called()
        self.delete_bucket.assert_not_called()
        assert routes[name](OWNER).status_code == 200

    def test_on_the_named_user_is_still_checked(self, routes, monkeypatch):
        monkeypatch.setenv("ACTING_USER_REQUIRED", "true")
        assert routes["add collaborators"](OTHER).status_code == 403
        assert routes["quotas"](OTHER).status_code == 403
        assert routes["workflow"](OTHER).status_code == 404


def test_creation_record_lookup(mock_db_session):
    from research_environment_api.background.enums import BuildType

    query = mock_db_session.query.return_value
    query.filter.return_value = [(OWNER.upper(),), ("someone@example.org",)]
    assert RECORD_LOOKUP("p", OWNER, BuildType.WORKSPACE_CREATION) == ownership.MATCH
    query.filter.return_value = [("someone@example.org",)]
    assert (
        RECORD_LOOKUP("p", OWNER, BuildType.WORKSPACE_CREATION) == ownership.DIFFERENT
    )
    query.filter.return_value = []
    assert RECORD_LOOKUP("p", OWNER, BuildType.WORKSPACE_CREATION) == ownership.MISSING


def test_record_lookup_failure(mocker, mock_config):
    from research_environment_api.background.enums import BuildType

    mocker.patch.object(
        ownership.app, "database_session", side_effect=RuntimeError("db")
    )
    assert (
        RECORD_LOOKUP("p", OWNER, BuildType.WORKSPACE_CREATION)
        == ownership.LOOKUP_FAILED
    )


class TestMemberConnectsBilling:
    """A recorded collaborator in a research workspace may connect their own
    billing account while the workspace has none; everything else on the
    billing route stays owner-only."""

    BODY = {"workspace_project_id": "ws-owner-1", "billing_account_id": "MINE"}

    @pytest.fixture
    def member(self, mocker, mock_config):
        from research_environment_api.modules.billing_management import services

        state = {"members": {OTHER}, "billing": "", "roles": {"MINE": "owner"}}
        mocker.patch.object(
            ownership,
            "_is_recorded_collaborator",
            side_effect=lambda project_id, email: email in state["members"],
        )
        mock_config.google_cloud_billing_client.get_project_billing_info.side_effect = (
            lambda name: SimpleNamespace(billing_account_name=state["billing"])
        )
        mocker.patch.object(
            services,
            "_billing_account_role_for",
            side_effect=lambda email, account: state["roles"].get(
                account.split("/")[-1]
            ),
        )
        return state

    def post(self, api, **body):
        return api.post(
            "/workspace/update_billing",
            json={**self.BODY, "user_email": OTHER, **body},
            headers=AUTH,
        )

    def test_member_connects_own_account_to_unbilled_workspace(
        self, api, scheduled, member
    ):
        assert self.post(api).status_code == 200
        scheduled["billing"].assert_called_once_with("ws-owner-1", "MINE")

    def test_member_cannot_change_an_existing_account(self, api, scheduled, member):
        member["billing"] = "billingAccounts/OWNERS"
        response = self.post(api)
        assert response.status_code == 403
        assert response.get_json()["error"] == "not_authorized"
        scheduled["billing"].assert_not_called()

    def test_member_cannot_attach_someone_elses_account(self, api, scheduled, member):
        assert self.post(api, billing_account_id="THEIRS").status_code == 403
        scheduled["billing"].assert_not_called()

    def test_non_member_is_refused(self, api, scheduled, member):
        member["members"] = set()
        assert self.post(api).status_code == 403
        scheduled["billing"].assert_not_called()

    def test_not_for_sharing_workspaces(self, api, scheduled, member):
        assert self.post(api, workspace_project_id="share-owner-1").status_code == 403
        scheduled["billing"].assert_not_called()

    def test_lookup_failures_refuse(self, api, scheduled, member, mock_config, mocker):
        mock_config.google_cloud_billing_client.get_project_billing_info.side_effect = (
            RuntimeError("billing down")
        )
        assert self.post(api).status_code == 503
        ownership._is_recorded_collaborator.side_effect = (
            ownership.OwnershipCheckUnavailableError()
        )
        assert self.post(api).status_code == 503
        scheduled["billing"].assert_not_called()

    def test_owner_may_still_change_an_existing_account(
        self, api, scheduled, member, mock_config
    ):
        member["billing"] = "billingAccounts/OLD"
        response = api.post(
            "/workspace/update_billing",
            json={**self.BODY, "user_email": OWNER},
            headers=AUTH,
        )
        assert response.status_code == 200
        mock_config.google_cloud_billing_client.get_project_billing_info.assert_not_called()

    def billing_reads(self, mock_config, member, states):
        """The workspace's billing account as each successive read finds it."""
        states = list(states)
        read = mock_config.google_cloud_billing_client.get_project_billing_info

        def next_state(name):
            state = states.pop(0)
            if isinstance(state, Exception):
                raise state
            return SimpleNamespace(billing_account_name=state)

        read.side_effect = next_state
        return read

    def test_billing_is_read_again_just_before_the_write(
        self, api, scheduled, member, mock_config, mocker
    ):
        from research_environment_api.modules.billing_management import services

        order = mocker.MagicMock()
        read = self.billing_reads(mock_config, member, ["", ""])
        order.attach_mock(read, "billing_read")
        order.attach_mock(services._billing_account_role_for, "account_role")
        order.attach_mock(scheduled["billing"], "write")
        assert self.post(api).status_code == 200
        assert [c[0] for c in order.mock_calls] == [
            "billing_read",
            "account_role",
            "billing_read",
            "write",
        ]

    def test_account_connected_meanwhile_refuses_the_member(
        self, api, scheduled, member, mock_config
    ):
        """The owner connects an account after the member's request was
        checked and before it is written: the member's request is refused."""
        self.billing_reads(mock_config, member, ["", "billingAccounts/OWNERS"])
        response = self.post(api)
        assert response.status_code == 409
        assert response.get_json() == {
            "error": "billing_changed",
            "message": "The workspace's billing account has just changed; "
            "refresh and try again.",
        }
        scheduled["billing"].assert_not_called()

    def test_failed_second_read_refuses(self, api, scheduled, member, mock_config):
        self.billing_reads(mock_config, member, ["", RuntimeError("billing down")])
        response = self.post(api)
        assert response.status_code == 503
        assert response.get_json()["error"] == "ownership_check_unavailable"
        scheduled["billing"].assert_not_called()


def test_collaborator_record_lookup(mock_db_session):
    query = mock_db_session.query.return_value
    query.filter.return_value.all.return_value = [(OTHER,)]
    assert COLLABORATOR_LOOKUP("ws-owner-1", OTHER) is True
    assert COLLABORATOR_LOOKUP("ws-owner-1", OTHER.upper()) is True
    assert COLLABORATOR_LOOKUP("ws-owner-1", "other@another.example") is False
    query.filter.return_value.all.return_value = [("Other@Example.org",)]
    assert COLLABORATOR_LOOKUP("ws-owner-1", OTHER) is True
    query.filter.return_value.all.return_value = []
    assert COLLABORATOR_LOOKUP("ws-owner-1", OTHER) is False


def test_collaborator_record_lookup_failure(mocker, mock_config):
    mocker.patch.object(
        ownership.app, "database_session", side_effect=RuntimeError("db")
    )
    with pytest.raises(ownership.OwnershipCheckUnavailableError):
        COLLABORATOR_LOOKUP("ws-owner-1", OTHER)


def test_missing_acting_user_is_logged_once_per_interval(mocker, caplog):
    import logging

    caplog.set_level(logging.WARNING)
    ownership._missing_acting_user.clear()
    clock = mocker.patch.object(ownership.time, "monotonic", return_value=1000.0)
    for _ in range(50):
        assert ownership.require_acting_user(None, "Workflow lookup") is None
    ownership.require_acting_user(None, "Quota lookup")
    lines = [
        r.getMessage() for r in caplog.records if "without user_email" in r.getMessage()
    ]
    assert lines == [
        "Workflow lookup without user_email (1 since the last line)",
        "Quota lookup without user_email (1 since the last line)",
    ]
    clock.return_value = 1000.0 + ownership.MISSING_ACTING_USER_LOG_SECONDS
    ownership.require_acting_user(None, "Workflow lookup")
    lines = [
        r.getMessage() for r in caplog.records if "without user_email" in r.getMessage()
    ]
    assert lines[-1] == "Workflow lookup without user_email (50 since the last line)"
    ownership._missing_acting_user.clear()
