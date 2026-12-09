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
# Export requests held for staff release
# --------------------------------------------------------------------------


@pytest.fixture
def release_module():
    from research_environment_api.modules.sharing_management import export_release

    return export_release


HELD = {
    "state": "pending_release",
    "code": "export_held",
    "export_id": "id-9",
    "filename": "m.pt",
    "size": 10,
    "format": "pytorch",
    "hold_expires_at": "2026-12-22T00:00:00Z",
}


def test_held_export_answers_202_without_a_link(api, mocker, export_module):
    mocker.patch.object(export_module, "export_object", return_value=HELD)
    response = api.post("/sharing/bucket/export", json=BODY, headers=AUTH)
    assert response.status_code == 202
    body = response.get_json()
    assert body["state"] == "pending_release" and body["code"] == "export_held"
    assert "signed_url" not in body


def test_released_repeat_answers_200(api, mocker, export_module):
    released = dict(HELD, state="released", code="export_released")
    mocker.patch.object(export_module, "export_object", return_value=released)
    response = api.post("/sharing/bucket/export", json=BODY, headers=AUTH)
    assert response.status_code == 200
    assert response.get_json()["state"] == "released"


def test_requester_routes(api, mocker, release_module):
    view = dict(HELD, bucket_name="b", object_name="m.pt", requested_at="t")
    listing = mocker.patch.object(release_module, "list_requests", return_value=[view])
    response = api.get(
        "/sharing/export/requests?user_email=u@example.org", headers=AUTH
    )
    assert response.status_code == 200
    assert response.get_json()["exports"][0]["export_id"] == "id-9"
    listing.assert_called_once_with("u@example.org")

    one = mocker.patch.object(release_module, "get_request", return_value=view)
    response = api.get(
        "/sharing/export/requests/id-9?user_email=u@example.org", headers=AUTH
    )
    assert response.status_code == 200
    one.assert_called_once_with("id-9", "u@example.org")

    assert api.get("/sharing/export/requests/id-9", headers=AUTH).status_code == 400

    link = mocker.patch.object(
        release_module,
        "issue_link",
        return_value={
            "state": "released",
            "export_id": "id-9",
            "signed_url": "https://x",
            "expires_at": "t",
            "expires_in": 900,
            "filename": "m.pt",
            "size": 10,
            "format": "pytorch",
            "crc32c": None,
            "md5_hash": None,
        },
    )
    response = api.post(
        "/sharing/export/requests/id-9/link",
        json={"user_email": "u@example.org"},
        headers=AUTH,
    )
    assert response.status_code == 200
    assert response.get_json()["signed_url"] == "https://x"
    link.assert_called_once_with("id-9", "u@example.org")


@pytest.mark.parametrize(
    "error, status",
    [
        (exceptions.ExportNotReleasedError(state="pending_release"), 409),
        (exceptions.ObjectChangedError(), 409),
        (exceptions.InsufficientPermissionsError(), 403),
    ],
)
def test_link_refusals(api, mocker, release_module, error, status):
    mocker.patch.object(release_module, "issue_link", side_effect=error)
    response = api.post(
        "/sharing/export/requests/id-9/link",
        json={"user_email": "u@example.org"},
        headers=AUTH,
    )
    assert response.status_code == status
    assert response.get_json()["error"] == error.code


REVIEW = dict(
    HELD,
    bucket_name="b",
    object_name="m.pt",
    requested_at="t",
    user_email="u@example.org",
    history={"pending_release": 1},
    actions=[],
    check_summary={"text_bytes": 1},
    check={
        "mode": "advisory",
        "advisory": True,
        "finding": "too_much_text",
        "message": "The file carries more text than a model file of this type "
        "usually does.",
        "detail": "too much text in the file (strings)",
        "runs_code_on_load": False,
        "load_warning": None,
    },
)


def test_staff_routes(api, mocker, release_module):
    listing = mocker.patch.object(
        release_module,
        "staff_list",
        return_value={"exports": [REVIEW], "total": 7, "next_cursor": "c2"},
    )
    response = api.get(
        "/sharing/export/review?staff_email=s@example.org&state=released&limit=5",
        headers=AUTH,
    )
    assert response.status_code == 200
    body = response.get_json()
    assert body["exports"][0]["user_email"] == "u@example.org"
    # What the content checks found reaches the reviewer whole.
    assert body["exports"][0]["check"] == REVIEW["check"]
    assert body["total"] == 7 and body["next_cursor"] == "c2"
    listing.assert_called_once_with("s@example.org", "released", 5, None)

    mocker.patch.object(release_module, "staff_get", return_value=REVIEW)
    response = api.get(
        "/sharing/export/review/id-9?staff_email=s@example.org", headers=AUTH
    )
    assert response.status_code == 200

    release = mocker.patch.object(
        release_module, "release", return_value=dict(REVIEW, state="released")
    )
    response = api.post(
        "/sharing/export/review/id-9/release",
        json={"staff_email": "s@example.org", "note": "ok"},
        headers=AUTH,
    )
    assert response.status_code == 200
    release.assert_called_once_with("s@example.org", "id-9", "ok")

    deny = mocker.patch.object(
        release_module, "deny", return_value=dict(REVIEW, state="denied")
    )
    response = api.post(
        "/sharing/export/review/id-9/deny",
        json={"staff_email": "s@example.org", "deny_reason": "policy"},
        headers=AUTH,
    )
    assert response.status_code == 200
    deny.assert_called_once_with("s@example.org", "id-9", "policy", None, None)

    mocker.patch.object(
        release_module,
        "inspect",
        return_value={"signed_url": "https://y", "expires_at": "t", "expires_in": 300},
    )
    response = api.post(
        "/sharing/export/review/id-9/inspect",
        json={"staff_email": "s@example.org"},
        headers=AUTH,
    )
    assert response.status_code == 200 and response.get_json()["expires_in"] == 300


@pytest.mark.parametrize(
    "path", ["/release", "/deny", "/inspect"], ids=["release", "deny", "inspect"]
)
def test_staff_email_is_required(api, path):
    response = api.post(f"/sharing/export/review/id-9{path}", json={}, headers=AUTH)
    assert response.status_code == 400
    assert response.get_json()["error"] == "staff_email_required"


@pytest.mark.parametrize(
    "error, status",
    [
        (exceptions.NotStaffError(), 403),
        (exceptions.SelfReleaseError(), 403),
        (exceptions.NotPendingError(state="released"), 409),
    ],
)
def test_staff_refusals(api, mocker, release_module, error, status):
    mocker.patch.object(release_module, "release", side_effect=error)
    response = api.post(
        "/sharing/export/review/id-9/release",
        json={"staff_email": "s@example.org"},
        headers=AUTH,
    )
    assert response.status_code == status
    assert response.get_json()["error"] == error.code


@pytest.mark.parametrize(
    "path", ["/sharing/export/review", "/sharing/export/review/id-9"]
)
def test_staff_get_routes_check_the_address(api, mocker, release_module, path):
    listing = mocker.patch.object(release_module, "staff_list")
    one = mocker.patch.object(release_module, "staff_get")
    missing = api.get(path, headers=AUTH)
    assert missing.status_code == 400
    assert missing.get_json()["error"] == "staff_email_required"
    # The schema error is a 400 in the app (wsgi.py); here it propagates.
    with pytest.raises(marshmallow.ValidationError):
        api.get(f"{path}?staff_email=reviewer", headers=AUTH)
    assert not listing.called and not one.called


def test_bad_cursor_answers_404(api, mocker, release_module):
    mocker.patch.object(
        release_module,
        "staff_list",
        side_effect=exceptions.NotFoundError("The cursor is not valid."),
    )
    response = api.get(
        "/sharing/export/review?staff_email=s@example.org&cursor=x", headers=AUTH
    )
    assert response.status_code == 404
    assert response.get_json()["error"] == "not_found"


@pytest.mark.parametrize("field", ["note", "requester_note"])
def test_notes_are_at_most_1000_characters(api, mocker, release_module, field):
    deny = mocker.patch.object(release_module, "deny", return_value=REVIEW)
    body = {"staff_email": "s@example.org", "deny_reason": "policy"}
    with pytest.raises(marshmallow.ValidationError):
        api.post(
            "/sharing/export/review/id-9/deny",
            json=dict(body, **{field: "x" * 1001}),
            headers=AUTH,
        )
    assert not deny.called
    response = api.post(
        "/sharing/export/review/id-9/deny",
        json=dict(body, **{field: "x" * 1000}),
        headers=AUTH,
    )
    assert response.status_code == 200


def test_expired_reason_is_shown(api, mocker, release_module):
    view = dict(HELD, state="expired", expired_reason="link_window")
    mocker.patch.object(release_module, "get_request", return_value=view)
    response = api.get(
        "/sharing/export/requests/id-9?user_email=u@example.org", headers=AUTH
    )
    assert response.get_json()["expired_reason"] == "link_window"


def test_staff_routes_need_a_token(client):
    assert (
        client.get("/sharing/export/review?staff_email=s@example.org").status_code
        == 401
    )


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


@pytest.mark.parametrize("error", ["Forbidden", "PermissionDenied"])
def test_unreadable_bucket_is_not_found(api, shared_bucket, error):
    """A bucket the service has no access to is not one of its shared buckets:
    answered like a bucket that does not exist, not a 500."""
    from google.api_core import exceptions as google_exceptions

    shared_bucket.storage.get_bucket.side_effect = getattr(google_exceptions, error)(
        "denied"
    )
    response = api.get(CONTENT, headers=AUTH)
    assert response.status_code == 404
    assert response.get_json()["error"] == "not_found"


@pytest.mark.parametrize(
    "reason", ["rateLimitExceeded", "userRateLimitExceeded", "storageQuotaExceeded"]
)
def test_a_storage_usage_limit_is_503_not_404(api, shared_bucket, reason):
    """Object storage answers 403 for its usage limits as well as for access.
    A usage limit is a dependency failure, not an answer about the bucket."""
    from google.api_core import exceptions as google_exceptions

    shared_bucket.storage.get_bucket.side_effect = google_exceptions.Forbidden(
        "refused", errors=[{"reason": reason, "domain": "usageLimits"}]
    )
    response = api.get(CONTENT, headers=AUTH)
    assert response.status_code == 503
    assert response.get_json()["error"] == "dependency_unavailable"
    # The diagnostic detail stays out of the answer.
    assert "detail" not in response.get_json()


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


def test_a_bare_username_is_not_the_owner(shared_bucket, mocker):
    """ "owner" is the form the bucket's owner label holds; a request naming
    its user that way names nobody and holds no binding."""
    from research_environment_api.modules.sharing_management import access

    mocker.patch.object(access, "has_active_share", return_value=False)
    assert access.granted_roles(shared_bucket.bucket.bindings, "owner") == set()
    assert (
        access.user_role(shared_bucket.bucket, shared_bucket.bucket.bindings, "owner")
        is None
    )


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
