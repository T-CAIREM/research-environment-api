"""HTTP shape of the sharing routes: export, settings, refusal codes."""

import marshmallow
import pytest

from research_environment_api.modules.sharing_management import entities, exceptions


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


@pytest.fixture
def export_module():
    from research_environment_api.modules.sharing_management import export

    return export


@pytest.fixture
def services_module():
    from research_environment_api.modules.sharing_management import services

    return services


AUTH = {"Authorization": "Bearer t"}
BODY = {
    "bucket_name": "b",
    "full_path": "m/model.pt",
    "user_email": "user@example.org",
    "generation": 5,
}


def test_export_success(api, mocker, export_module):
    payload = {
        "export_id": "id-1",
        "signed_url": "https://storage.googleapis.com/x",
        "expires_at": "2026-12-08T15:00:00Z",
        "expires_in": 900,
        "filename": "model.pt",
        "size": 10,
        "format": "pytorch",
        "crc32c": "c==",
        "md5_hash": None,
    }
    run = mocker.patch.object(export_module, "export_object", return_value=payload)
    response = api.post("/sharing/bucket/export", json=BODY, headers=AUTH)
    assert response.status_code == 200
    assert response.get_json() == payload
    sent = run.call_args.args[0]
    assert isinstance(sent, entities.ExportSharedBucketObject)
    assert (sent.full_path, sent.generation, sent.caller) == (
        "m/model.pt",
        5,
        "portal@example.org",
    )


@pytest.mark.parametrize(
    "error, status",
    [
        (exceptions.InsufficientPermissionsError, 403),
        (exceptions.NotASharedBucketError, 403),
        (exceptions.NotFoundError, 404),
        (exceptions.FormatNotAllowedError, 422),
        (exceptions.SignatureMismatchError, 422),
        (exceptions.ContentRefusedError, 422),
        (exceptions.TooLargeError, 413),
        (exceptions.QuotaExceededError, 429),
        (exceptions.ExportUnavailableError, 503),
        (exceptions.ExportBusyError, 503),
    ],
)
def test_export_refusals(api, mocker, export_module, error, status):
    mocker.patch.object(
        export_module,
        "export_object",
        side_effect=error(detail="internal detail", export_id="id-2"),
    )
    response = api.post("/sharing/bucket/export", json=BODY, headers=AUTH)
    assert response.status_code == status
    body = response.get_json()
    assert body["error"] == error.code
    assert body["export_id"] == "id-2"
    assert body["message"]
    assert "detail" not in body


@pytest.mark.parametrize(
    "error, reason",
    [
        (
            exceptions.ContentRefusedError(reason="keeps_training_data"),
            "keeps_training_data",
        ),
        (exceptions.SignatureMismatchError(), "not_a_model_layout"),
        (exceptions.NotCheckableError(), "unsupported_layout"),
        (exceptions.ValidatorFailedError(), "check_did_not_finish"),
    ],
)
def test_file_refusals_carry_a_reason(api, mocker, export_module, error, reason):
    error.extra.update(detail="internal detail", export_id="id-3")
    mocker.patch.object(export_module, "export_object", side_effect=error)
    body = api.post("/sharing/bucket/export", json=BODY, headers=AUTH).get_json()
    assert body["reason"] == reason
    assert body["reason"] in exceptions.REFUSAL_REASONS
    assert "detail" not in body


def test_quota_refusal_sets_retry_after(api, mocker, export_module):
    mocker.patch.object(
        export_module,
        "export_object",
        side_effect=exceptions.QuotaExceededError(
            retry_after_seconds=120, export_id="x"
        ),
    )
    response = api.post("/sharing/bucket/export", json=BODY, headers=AUTH)
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "120"
    assert response.get_json()["retry_after_seconds"] == 120


@pytest.mark.parametrize(
    "body",
    [
        {k: v for k, v in BODY.items() if k != "full_path"},
        {**BODY, "user_email": "not-an-email"},
        {**BODY, "full_path": ""},
    ],
)
def test_export_bad_body(api, mocker, export_module, body):
    # The app-wide handler in wsgi.py turns this into a 400.
    run = mocker.patch.object(export_module, "export_object")
    with pytest.raises(marshmallow.ValidationError):
        api.post("/sharing/bucket/export", json=body, headers=AUTH)
    run.assert_not_called()


def test_export_settings(api, mocker, export_module):
    mocker.patch.object(
        export_module,
        "export_settings",
        return_value={
            "enabled": True,
            "allowed_extensions": [".pt"],
            "max_bytes": 5,
            "link_expiry_seconds": 900,
        },
    )
    response = api.get("/sharing/export/settings", headers=AUTH)
    assert response.status_code == 200
    assert response.get_json()["allowed_extensions"] == [".pt"]


def test_export_settings_needs_a_token(client):
    assert client.get("/sharing/export/settings").status_code == 401


def test_listing_shape(api, mocker, services_module):
    mocker.patch.object(
        services_module,
        "get_shared_bucket_content",
        return_value=[
            entities.SharedBucketObject(
                type=entities.BucketObjectType.FILE,
                name="model.pt",
                full_path="model.pt",
                size="10 B",
                modification_time="2026-12-08",
                size_bytes=10,
                generation=7,
                exportable=True,
            ),
            entities.SharedBucketObject(
                type=entities.BucketObjectType.DIRECTORY, name="runs", full_path="runs/"
            ),
        ],
    )
    response = api.get(
        "/sharing/b",
        query_string={"subdir": "", "user_email": "u@example.org"},
        headers=AUTH,
    )
    assert response.status_code == 200
    file_item, dir_item = response.get_json()
    assert file_item["exportable"] is True and file_item["export_refusal"] is None
    assert file_item["size_bytes"] == 10 and file_item["generation"] == 7
    assert dir_item["exportable"] is False


def test_existing_routes_return_codes_not_500(api, mocker, services_module):
    mocker.patch.object(
        services_module,
        "generate_signed_url",
        side_effect=exceptions.InsufficientPermissionsError,
    )
    response = api.post(
        "/sharing/bucket/generate_signed_url",
        json={
            "filename": "a.pt",
            "size": 1,
            "bucket_name": "b",
            "user_email": "u@example.org",
        },
        headers=AUTH,
    )
    assert response.status_code == 403
    assert response.get_json()["error"] == "not_authorized"


def test_delete_passes_optional_user_email(api, mocker, services_module):
    run = mocker.patch.object(services_module, "delete_shared_bucket")
    api.delete("/sharing/bucket/delete", json={"bucket_name": "b"}, headers=AUTH)
    api.delete(
        "/sharing/bucket/delete",
        json={"bucket_name": "b", "user_email": "o@example.org"},
        headers=AUTH,
    )
    assert [c.args[0].user_email for c in run.call_args_list] == [None, "o@example.org"]


# --------------------------------------------------------------------------
# Failures of the services the sharing routes depend on
# --------------------------------------------------------------------------


@pytest.fixture
def shared_bucket(mock_config):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from research_environment_api.modules.sharing_management import access
    from research_environment_api.tests.helpers.fake_storage import (
        SHARING_FOLDER,
        FakeBucket,
        standard_bindings,
    )

    access._clear_project_cache()
    bucket = FakeBucket(bindings=standard_bindings())
    storage = MagicMock()
    storage.get_bucket.return_value = bucket
    mock_config.google_cloud_storage_client = storage
    mock_config.sharing_folder_id = SHARING_FOLDER
    resource = MagicMock()
    resource.get_project.return_value = SimpleNamespace(
        project_id="sharing-project",
        parent=f"folders/{SHARING_FOLDER}",
        labels={"type": "data-sharing"},
        state=SimpleNamespace(name="ACTIVE"),
    )
    mock_config.google_cloud_resource_client = resource
    yield SimpleNamespace(bucket=bucket, storage=storage, resource=resource)
    access._clear_project_cache()


CONTENT = (
    "/sharing/shared-bucket-us-central1-abcde?subdir=&user_email=owner@example.org"
)


def test_project_lookup_failure_is_503(api, shared_bucket):
    from google.api_core import exceptions as google_exceptions

    shared_bucket.resource.get_project.side_effect = (
        google_exceptions.ServiceUnavailable("down")
    )
    response = api.get(CONTENT, headers=AUTH)
    assert response.status_code == 503
    assert response.get_json()["error"] == "ownership_check_unavailable"


@pytest.mark.parametrize("missing", ["NotFound", "PermissionDenied"])
def test_project_not_found_is_not_a_shared_bucket(api, shared_bucket, missing):
    from google.api_core import exceptions as google_exceptions

    shared_bucket.resource.get_project.side_effect = getattr(
        google_exceptions, missing
    )("x")
    response = api.get(CONTENT, headers=AUTH)
    assert response.status_code == 403
    assert response.get_json()["error"] == "not_a_shared_bucket"


def test_share_table_failure_is_503(api, shared_bucket, mocker):
    from research_environment_api.modules.app import app as core_app

    mocker.patch.object(
        core_app, "database_session", side_effect=RuntimeError("database down")
    )
    response = api.get(CONTENT, headers=AUTH)
    assert response.status_code == 503
    assert response.get_json()["error"] == "ownership_check_unavailable"


@pytest.mark.parametrize(
    "error",
    [
        "ServiceUnavailable",
        "InternalServerError",
        "TooManyRequests",
        "DeadlineExceeded",
    ],
)
def test_storage_failure_is_503(api, shared_bucket, error):
    from google.api_core import exceptions as google_exceptions

    shared_bucket.storage.get_bucket.side_effect = getattr(google_exceptions, error)(
        "x"
    )
    response = api.get(CONTENT, headers=AUTH)
    assert response.status_code == 503
    assert response.get_json()["error"] == "dependency_unavailable"


def test_database_error_in_a_service_is_503(api, mocker, services_module):
    from sqlalchemy.exc import OperationalError

    mocker.patch.object(
        services_module,
        "get_shared_bucket_content",
        side_effect=OperationalError("select", {}, Exception("gone")),
    )
    response = api.get(CONTENT, headers=AUTH)
    assert response.status_code == 503
    assert response.get_json()["error"] == "dependency_unavailable"


@pytest.mark.parametrize(
    "email", ["owner@example.org", "Owner@Example.ORG", " owner@example.org "]
)
def test_owner_in_any_case(shared_bucket, mocker, email):
    from research_environment_api.modules.sharing_management import access

    mocker.patch.object(access, "has_active_share", return_value=False)
    role = access.user_role(
        shared_bucket.bucket, shared_bucket.bucket.bindings, email.strip()
    )
    assert role == access.BucketRole.OWNER


def test_same_username_in_another_domain_is_not_the_owner(shared_bucket, mocker):
    from research_environment_api.modules.sharing_management import access

    mocker.patch.object(access, "has_active_share", return_value=False)
    shared_bucket.bucket.bindings.append(
        {"role": "roles/storage.admin", "members": {"user:owner@other.example"}}
    )
    role = access.user_role(
        shared_bucket.bucket, shared_bucket.bucket.bindings, "owner@other.example"
    )
    assert role is None
