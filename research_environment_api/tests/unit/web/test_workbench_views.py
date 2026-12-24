"""HTTP shape of the workbench routes.

The workbench routes call the sharing service (the shared-bucket mount
lookup), so a refusal of that package has to be answered here in the same
shape the sharing routes answer it, rather than reaching the app-wide
handler as a 500.
"""

from types import SimpleNamespace

import pytest

from research_environment_api.modules.sharing_management import exceptions


@pytest.fixture
def keep_swagger_file(mocker):
    mocker.patch("research_environment_api.web.app.persist_apispec")


@pytest.fixture
def app(keep_swagger_file, app):
    return app


@pytest.fixture
def api(client, mocker):
    from research_environment_api.web import decorators

    mocker.patch.object(
        decorators.id_token,
        "verify_oauth2_token",
        return_value={
            "aud": decorators.AUDIENCE,
            "email": "portal@example.org",
            "email_verified": True,
            "sub": "1",
        },
    )
    return client


AUTH = {"Authorization": "Bearer t"}
CREATE = {
    "workbench_type": "jupyter",
    "workspace_project_id": "proj-1",
    "user_email": "user@example.org",
    "dataset_identifier": "ds-1",
    "bucket_name": "b-1",
    "machine_type": "n1-standard-1",
    "memory": 3.75,
    "cpu": 1,
    "disk_size": 100,
    "user_groups": [],
    "region": "us-central1",
    "sharing_bucket_identifiers": ["shared-bucket-1"],
}


@pytest.fixture
def owned_workspace(mocker):
    from research_environment_api.modules.workspace_management import ownership

    mocker.patch.object(
        ownership,
        "require_workspace_owner",
        return_value=SimpleNamespace(name="projects/123456"),
    )


@pytest.fixture
def create(mocker, owned_workspace):
    from research_environment_api.modules.workbench_management import services

    return mocker.patch.object(services, "schedule_workbench_create")


@pytest.mark.parametrize(
    "error, code",
    [
        (exceptions.OwnershipCheckUnavailableError, "ownership_check_unavailable"),
        (exceptions.DependencyUnavailableError, "dependency_unavailable"),
    ],
)
def test_a_sharing_refusal_keeps_its_status_and_body(api, create, error, code):
    create.side_effect = error(detail="internal detail")
    response = api.post("/workbench/create", json=CREATE, headers=AUTH)
    assert response.status_code == 503
    body = response.get_json()
    assert body["error"] == code
    assert body["message"]
    # Diagnostic text is for the log, not for the caller.
    assert "detail" not in body


def test_a_dependency_failure_in_the_mount_lookup_is_503(api, create):
    """A raw failure of a service the lookup needs is answered the same way."""
    from google.api_core import exceptions as google_exceptions

    create.side_effect = google_exceptions.ServiceUnavailable("storage down")
    response = api.post("/workbench/create", json=CREATE, headers=AUTH)
    assert response.status_code == 503
    assert response.get_json()["error"] == "dependency_unavailable"


def test_a_workbench_create_still_answers_the_workflow_id(api, create):
    create.return_value = "11111111-2222-3333-4444-555555555555"
    response = api.post("/workbench/create", json=CREATE, headers=AUTH)
    assert response.status_code == 200
    assert response.get_json()["workflow_id"] == create.return_value


UPDATE = {
    "workbench_type": "jupyter",
    "workspace_project_id": "proj-1",
    "user_email": "user@example.org",
    "workbench_resource_id": "wb-1",
    "machine_type": "n1-standard-1",
}


def test_a_quota_refusal_returns_409_without_a_traceback(api, owned_workspace, mocker):
    """A resize the project's CPU quota forbids is a client refusal, not a 500."""
    from research_environment_api.background import schedulers
    from research_environment_api.modules.logger import logger
    from research_environment_api.modules.monitoring_management import exceptions
    from research_environment_api.modules.workbench_management import entities

    message = "Quota CPUS has been exceeded - estimated usage: 68, when limit is 32"
    workbench = SimpleNamespace(
        sharing_bucket_identifiers=[],
        region="us-central1",
        machine_type=entities.MachineType.N1_STANDARD_1,
        id="wb-1",
        dataset_identifier="ds-1",
        bucket_name="b-1",
        zone="us-central1-a",
    )
    mocker.patch.object(
        schedulers.services, "get_compute_engine_workbench", return_value=workbench
    )
    mocker.patch.object(
        schedulers, "specify_buckets_fusing_permissions", return_value={}
    )
    mocker.patch.object(schedulers.monitoring_services, "clear_quotas_cache")
    mocker.patch.object(
        schedulers.monitoring_services,
        "check_workbench_update_quotas",
        side_effect=exceptions.QuotaExceededError(message),
    )
    log_exception = mocker.patch.object(logger, "exception")
    log_warning = mocker.patch.object(logger, "warning")

    response = api.put("/workbench/update", json=UPDATE, headers=AUTH)

    assert response.status_code == 409
    assert response.get_json() == {"error": message}
    log_exception.assert_not_called()
    log_warning.assert_called_once()
    assert message in log_warning.call_args.args[1]
