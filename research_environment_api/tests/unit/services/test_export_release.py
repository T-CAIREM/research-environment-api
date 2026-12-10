"""Exports held for staff release: the hold, the duplicate and pending limits,
staff release, denial and inspection, expiry, and the link issued after
release. Records live in an in-memory SQL database; storage is faked as in
test_export_service.py."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import UUID, create_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from research_environment_api.modules.app import app as core_app
from research_environment_api.modules.sharing_management import (
    export,
    export_release,
    models,
)
from research_environment_api.modules.sharing_management import exceptions
from research_environment_api.tests.helpers.fake_storage import (
    OWNER,
    RO_SHAREE,
    STRANGER,
)
from research_environment_api.tests.unit.services.test_export_service import (  # noqa: F401
    EXPORT_BUCKET,
    GENERATION,
    add,
    bucket,
    copies,
    env,
    request,
    safetensors_bytes,
)

STAFF = "reviewer@example.org"
OTHER_STAFF = "second-reviewer@example.org"
PATH = "models/model.safetensors"


@compiles(UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    return "CHAR(32)"


@pytest.fixture
def engine(mocker):
    engine = create_engine("sqlite://")
    models.ExportRecord.__table__.create(engine)
    models.ExportActionRecord.__table__.create(engine)
    mocker.patch.object(
        core_app, "database_session", side_effect=lambda: Session(engine)
    )
    return engine


@pytest.fixture
def hold(env, engine, bucket, copies, monkeypatch, mocker):
    """Hold mode with staff configured, and an export bucket whose copies can
    be read back by name and generation."""
    monkeypatch.setenv("MODEL_EXPORT_RELEASE_MODE", "hold_all")
    monkeypatch.setenv("MODEL_EXPORT_STAFF", f"{STAFF},{OTHER_STAFF},{OWNER}")
    for name in (
        "MODEL_EXPORT_MAX_PENDING_PER_USER",
        "MODEL_EXPORT_USER_LIMIT_BYTES",
        "MODEL_EXPORT_USER_LIMIT_BYTES_HELD",
        "MODEL_EXPORT_USER_LIMIT_COUNT",
        "MODEL_EXPORT_RELEASE_HOLD_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    from unittest.mock import MagicMock

    from research_environment_api.tests.unit.services.test_export_service import (
        FakeCopy,
    )

    def export_bucket(name):
        if name == bucket.name:
            source = MagicMock()
            # A blob reference, as storage returns it without reading.
            source.blob.side_effect = lambda object_name: bucket.blobs.get(
                object_name
            ) or MagicMock(name=object_name)
            source.get_blob.side_effect = lambda object_name: bucket.blobs.get(
                object_name
            )
            return source
        assert name == EXPORT_BUCKET
        holder = MagicMock()
        holder.blob.side_effect = lambda object_name: copies.setdefault(
            object_name, FakeCopy(object_name)
        )

        def get_blob(object_name, generation=None):
            copy = copies.get(object_name)
            if copy is None or copy.generation is None:
                return None  # a rewrite that never finished leaves no object
            if generation is not None and copy.generation != generation:
                return None
            return copy

        holder.get_blob.side_effect = get_blob
        return holder

    env.bucket.side_effect = export_bucket
    # The copy task runs at once, as Celery's eager mode would.
    mocker.patch(
        "research_environment_api.background.tasks.copy_held_export.apply_async",
        side_effect=lambda args, **options: export_release.complete_copy(args[0]),
    )
    return env


def rows(engine, model=None):
    with Session(engine) as session:
        return session.query(model or models.ExportRecord).all()


def held(bucket, email=OWNER, path=PATH):
    if path not in bucket.blobs:
        add(bucket, path, safetensors_bytes())
    return export.export_object(request(email, path))


@pytest.fixture
def caplog_events(mocker):
    """The model_export_release log lines, parsed."""
    lines = []
    original = export.export_log.info

    def capture(message, *args, **kwargs):
        lines.append(message)
        return original(message, *args, **kwargs)

    mocker.patch.object(export.export_log, "info", side_effect=capture)
    return lines


def events(lines):
    return [json.loads(line) for line in lines if '"model_export_release"' in line]


class TestHold:
    def test_checked_export_is_held_without_a_link(
        self, hold, bucket, engine, copies, caplog_events
    ):
        result = held(bucket)
        assert result["state"] == "checking"
        assert result["code"] == "export_checking"
        assert "signed_url" not in result
        (row,) = rows(engine)
        assert str(row.id) == result["export_id"]
        assert row.decision == "pending_release"
        assert row.object_generation == GENERATION and row.crc32c == "crc=="
        assert row.export_object == next(iter(copies)) and row.export_generation == 42
        # The hold starts when the copy is in place and the request reviewable.
        held_for = export._aware(row.hold_expires_at) - export._aware(row.created_at)
        assert timedelta(days=14) <= held_for < timedelta(days=14, minutes=1)
        summary = json.loads(row.check_summary)
        assert summary["payload_result"] == "no text found"
        assert summary["text_bytes"] > 0
        assert events(caplog_events) == [
            {
                "event": "model_export_release",
                "transition": "requested",
                "export_id": result["export_id"],
                "project_number": str(bucket.project_number),
            }
        ]
        assert not any(c.signed for c in copies.values())

    def test_repeat_returns_the_held_request(self, hold, bucket, engine, copies):
        first = held(bucket)
        again = held(bucket)
        assert again["export_id"] == first["export_id"]
        assert again["state"] == "pending_release" and again["code"] == "export_held"
        assert len(rows(engine)) == 1 and len(copies) == 1

    def test_changed_object_is_a_new_request(self, hold, bucket, engine):
        first = held(bucket)
        add(bucket, PATH, safetensors_bytes(), generation=GENERATION + 1)
        second = held(bucket)
        assert second["export_id"] != first["export_id"]

    def test_pending_cap(self, hold, bucket, engine, monkeypatch):
        monkeypatch.setenv("MODEL_EXPORT_MAX_PENDING_PER_USER", "2")
        held(bucket, path="models/a.safetensors")
        held(bucket, path="models/b.safetensors")
        add(bucket, "models/c.safetensors", safetensors_bytes())
        with pytest.raises(exceptions.TooManyPendingError) as error:
            export.export_object(request(OWNER, "models/c.safetensors"))
        assert error.value.status == 429
        refused = [r for r in rows(engine) if r.decision == "refused"]
        assert [r.reason for r in refused] == ["too_many_pending"]
        assert refused[0].content_check is None  # refused before the check

    def test_held_requests_count_towards_the_volume_limit(
        self, hold, bucket, engine, monkeypatch
    ):
        size = len(safetensors_bytes())
        monkeypatch.setenv("MODEL_EXPORT_USER_LIMIT_BYTES_HELD", str(size + 1))
        held(bucket, path="models/a.safetensors")
        add(bucket, "models/b.safetensors", safetensors_bytes())
        with pytest.raises(exceptions.QuotaExceededError):
            export.export_object(request(OWNER, "models/b.safetensors"))

    def test_auto_mode_issues_the_link(self, hold, bucket, engine, monkeypatch):
        monkeypatch.setenv("MODEL_EXPORT_RELEASE_MODE", "auto")
        result = held(bucket)
        assert result["state"] == "allowed" and result["signed_url"]

    def test_hold_is_the_default(self, hold, bucket, engine, monkeypatch):
        monkeypatch.delenv("MODEL_EXPORT_RELEASE_MODE")
        assert held(bucket)["state"] == "checking"
        # Any other value is invalid: export is off, nothing is recorded.
        monkeypatch.setenv("MODEL_EXPORT_RELEASE_MODE", "automatic")
        with pytest.raises(exceptions.ExportUnavailableError):
            held(bucket, path="models/b.safetensors")


class TestReview:
    def test_release_then_link(self, hold, bucket, engine, copies, caplog_events):
        export_id = held(bucket)["export_id"]
        view = export_release.release(STAFF, export_id, note="fine")
        assert view["state"] == "released"
        assert view["reviewed_by"] == STAFF and view["review_note"] == "fine"
        assert [a["action"] for a in view["actions"]] == ["release"]
        assert [e["transition"] for e in events(caplog_events)] == [
            "requested",
            "released",
        ]

        link = export_release.issue_link(export_id, OWNER)
        assert link["signed_url"] == "https://storage.googleapis.com/signed"
        assert link["state"] == "released" and link["expires_in"] == 4 * 3600
        copy = next(iter(copies.values()))
        assert copy.signed["generation"] == 42
        actions = rows(engine, models.ExportActionRecord)
        assert sorted(a.action for a in actions) == ["link", "release"]
        assert rows(engine)[0].link_expires_at is not None

        again = export.export_object(request(OWNER, PATH))
        assert again["state"] == "released" and again["export_id"] == export_id

    def test_issued_link_is_logged_without_the_link(
        self, hold, bucket, engine, copies, caplog_events
    ):
        """One line per link, in the shape of every other state line: who
        asked (the identity key the records hold), for which generation, and
        until when. Never the URL or any part of its signature."""
        export_id = held(bucket)["export_id"]
        export_release.release(STAFF, export_id)
        link = export_release.issue_link(export_id, OWNER)
        line = [l for l in caplog_events if '"link_issued"' in l][-1]
        event = json.loads(line)
        assert event["event"] == "model_export_release"
        assert event["export_id"] == export_id
        assert event["user_key"] == OWNER.split("@")[0]
        assert event["export_generation"] == next(iter(copies.values())).generation
        assert event["link_expires_at"] == link["expires_at"]
        assert OWNER not in line
        assert link["signed_url"] not in line and "signed" not in line

    def test_self_release_is_refused(self, hold, bucket):
        export_id = held(bucket)["export_id"]
        with pytest.raises(exceptions.SelfReleaseError):
            export_release.release(OWNER, export_id)
        with pytest.raises(exceptions.SelfReleaseError):
            export_release.release(OWNER.upper(), export_id)

    def test_reviewer_is_compared_by_identity(self, hold, bucket, monkeypatch):
        """Same rule as everywhere (identities.same_identity): case and
        spaces do not matter; an address in another domain is another
        user."""
        export_id = held(bucket)["export_id"]
        monkeypatch.setenv("MODEL_EXPORT_STAFF", f" {OWNER.upper()} ")
        with pytest.raises(exceptions.SelfReleaseError):
            export_release.release(f" {OWNER.title()} ", export_id)
        alias = OWNER.split("@")[0] + "@another.example"
        monkeypatch.setenv("MODEL_EXPORT_STAFF", alias)
        assert export_release.release(alias, export_id)["state"] == "released"

    def test_deny(self, hold, bucket, engine, caplog_events):
        export_id = held(bucket)["export_id"]
        view = export_release.deny(STAFF, export_id, "contains_data", note="rows")
        assert view["state"] == "denied" and view["deny_reason"] == "contains_data"
        mine = export_release.get_request(export_id, OWNER)
        assert mine["state"] == "denied" and mine["deny_reason"] == "contains_data"
        assert "review_note" not in mine and "reviewed_by" not in mine
        with pytest.raises(exceptions.ExportDeniedError) as error:
            export.export_object(request(OWNER, PATH))
        assert error.value.extra["deny_reason"] == "contains_data"
        with pytest.raises(exceptions.ExportNotReleasedError) as error:
            export_release.issue_link(export_id, OWNER)
        assert error.value.extra["state"] == "denied"
        assert [e["transition"] for e in events(caplog_events)] == [
            "requested",
            "denied",
        ]

    def test_requester_may_deny_their_own(self, hold, bucket):
        export_id = held(bucket)["export_id"]
        assert export_release.deny(OWNER, export_id, "other")["state"] == "denied"

    def test_invalid_deny_reason(self, hold, bucket):
        export_id = held(bucket)["export_id"]
        with pytest.raises(exceptions.InvalidDenyReasonError):
            export_release.deny(STAFF, export_id, "because")

    def test_only_pending_requests_are_reviewed(self, hold, bucket):
        export_id = held(bucket)["export_id"]
        export_release.release(STAFF, export_id)
        with pytest.raises(exceptions.NotPendingError) as error:
            export_release.release(OTHER_STAFF, export_id)
        assert error.value.extra["state"] == "released"
        with pytest.raises(exceptions.NotPendingError):
            export_release.deny(OTHER_STAFF, export_id, "policy")

    @pytest.mark.parametrize(
        "staff, error",
        [
            (None, exceptions.StaffEmailRequiredError),
            ("", exceptions.StaffEmailRequiredError),
            (STRANGER, exceptions.NotStaffError),
        ],
    )
    def test_staff_only(self, hold, bucket, staff, error):
        export_id = held(bucket)["export_id"]
        for call in (
            lambda: export_release.release(staff, export_id),
            lambda: export_release.deny(staff, export_id, "policy"),
            lambda: export_release.inspect(staff, export_id),
            lambda: export_release.staff_get(staff, export_id),
            lambda: export_release.staff_list(staff, None),
        ):
            with pytest.raises(error):
                call()

    def test_no_staff_configured(self, hold, bucket, monkeypatch):
        export_id = held(bucket)["export_id"]
        monkeypatch.setenv("MODEL_EXPORT_STAFF", "")
        with pytest.raises(exceptions.NotStaffError):
            export_release.release(STAFF, export_id)

    def test_export_off_stops_review(self, hold, bucket, monkeypatch):
        export_id = held(bucket)["export_id"]
        monkeypatch.setenv("MODEL_EXPORT_BUCKET", "")
        with pytest.raises(exceptions.ExportUnavailableError):
            export_release.release(STAFF, export_id)
        with pytest.raises(exceptions.ExportUnavailableError):
            export_release.issue_link(export_id, OWNER)

    def test_inspection_link_is_recorded(self, hold, bucket, engine, copies):
        export_id = held(bucket)["export_id"]
        link = export_release.inspect(STAFF, export_id)
        assert link["expires_in"] == 4 * 3600
        assert next(iter(copies.values())).signed["expiration"] == timedelta(
            seconds=4 * 3600
        )
        (action,) = rows(engine, models.ExportActionRecord)
        assert (action.action, action.actor) == ("inspect", STAFF)
        assert rows(engine)[0].decision == "pending_release"

    def test_staff_list_and_view(self, hold, bucket):
        first = held(bucket, path="models/a.safetensors")["export_id"]
        second = held(bucket, path="models/b.safetensors")["export_id"]
        listed = export_release.staff_list(STAFF, None)
        assert listed["total"] == 2 and listed["next_cursor"] is None
        assert [v["export_id"] for v in listed["exports"]] == [first, second]
        page = export_release.staff_list(STAFF, None, limit=1)
        assert page["total"] == 2
        assert [v["export_id"] for v in page["exports"]] == [first]
        rest = export_release.staff_list(STAFF, None, 1, page["next_cursor"])
        assert [v["export_id"] for v in rest["exports"]] == [second]
        assert rest["next_cursor"] is None
        view = listed["exports"][0]
        assert view["user_email"] == OWNER
        assert view["check_summary"]["payload_result"] == "no text found"
        assert view["history"]["pending_release"] == 2
        assert view["crc32c"] == "crc==" and view["object_generation"] == GENERATION
        export_release.release(STAFF, first)
        pending = export_release.staff_list(STAFF, None)["exports"]
        assert [v["export_id"] for v in pending] == [second]
        released = export_release.staff_list(STAFF, "released")["exports"]
        assert [v["export_id"] for v in released] == [first]
        with pytest.raises(exceptions.NotPendingError) as error:
            export_release.deny(STAFF, first, "policy")
        assert error.value.extra["state"] == "released"
        assert error.value.extra["reviewed_by"] == STAFF
        assert error.value.extra["decided_at"]

    def test_requester_list(self, hold, bucket):
        export_id = held(bucket)["export_id"]
        (view,) = export_release.list_requests(OWNER)
        assert view["export_id"] == export_id and view["state"] == "pending_release"
        assert "user_email" not in view
        assert export_release.list_requests(RO_SHAREE) == []
        with pytest.raises(exceptions.NotFoundError):
            export_release.get_request(export_id, RO_SHAREE)
        with pytest.raises(exceptions.NotFoundError):
            export_release.get_request("not-an-id", OWNER)


class TestExpiry:
    def test_unreviewed_request_expires(self, hold, bucket, engine, caplog_events):
        export_id = held(bucket)["export_id"]
        with Session(engine) as session, session.begin():
            row = session.query(models.ExportRecord).one()
            row.hold_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        assert export_release.expire_holds() == 1
        assert rows(engine)[0].decision == "expired"
        (action,) = rows(engine, models.ExportActionRecord)
        assert (action.action, action.actor) == ("expire_hold", "system")
        assert [e["transition"] for e in events(caplog_events)] == [
            "requested",
            "hold_expired",
        ]
        with pytest.raises(exceptions.NotPendingError):
            export_release.release(STAFF, export_id)
        assert export_release.expire_holds() == 0

    def test_expired_request_frees_the_pending_cap(
        self, hold, bucket, engine, monkeypatch
    ):
        monkeypatch.setenv("MODEL_EXPORT_MAX_PENDING_PER_USER", "1")
        held(bucket, path="models/a.safetensors")
        with Session(engine) as session, session.begin():
            row = session.query(models.ExportRecord).one()
            row.hold_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        assert held(bucket, path="models/b.safetensors")["state"] == "checking"


class TestLinkAfterRelease:
    @pytest.fixture
    def released(self, hold, bucket):
        export_id = held(bucket)["export_id"]
        export_release.release(STAFF, export_id)
        return export_id

    def test_only_the_requester(self, released):
        with pytest.raises(exceptions.NotFoundError):
            export_release.issue_link(released, RO_SHAREE)

    def test_access_is_checked_again(self, released, bucket):
        bucket.bindings = [b for b in bucket.bindings if OWNER not in str(b)]
        with pytest.raises(exceptions.SharingError) as error:
            export_release.issue_link(released, OWNER)
        assert error.value.code == "not_authorized"

    def test_changed_source_object(self, released, bucket):
        add(bucket, PATH, safetensors_bytes(), generation=GENERATION + 1)
        with pytest.raises(exceptions.ObjectChangedError) as error:
            export_release.issue_link(released, OWNER)
        assert error.value.status == 409

    def test_deleted_source_object(self, released, bucket):
        del bucket.blobs[PATH]
        with pytest.raises(exceptions.ObjectChangedError):
            export_release.issue_link(released, OWNER)

    def test_missing_audit_copy(self, released, copies):
        copies.clear()
        with pytest.raises(exceptions.CopyDeletedError) as error:
            export_release.issue_link(released, OWNER)
        assert error.value.status == 410

    def test_pending_request_has_no_link(self, hold, bucket):
        export_id = held(bucket)["export_id"]
        with pytest.raises(exceptions.ExportNotReleasedError) as error:
            export_release.issue_link(export_id, OWNER)
        assert error.value.extra["state"] == "pending_release"


class TestCopyTask:
    @pytest.fixture
    def queued(self, hold, mocker):
        """The copy task is queued but not run."""
        return mocker.patch(
            "research_environment_api.background.tasks.copy_held_export.apply_async"
        )

    def test_request_is_checking_until_the_copy_is_made(
        self, queued, bucket, engine, copies
    ):
        result = held(bucket)
        assert result["state"] == "checking"
        assert queued.call_args.kwargs["args"] == [result["export_id"]]
        assert queued.call_args.kwargs["queue"] == "celery"
        assert not copies
        mine = export_release.get_request(result["export_id"], OWNER)
        assert mine["state"] == "checking"
        assert held(bucket)["export_id"] == result["export_id"]  # same request
        assert export_release.complete_copy(result["export_id"]) == "pending_release"
        assert export_release.get_request(result["export_id"], OWNER)["state"] == (
            "pending_release"
        )
        assert export_release.complete_copy(result["export_id"]) == "pending_release"
        assert len(copies) == 1

    def test_source_changed_before_the_copy(self, queued, bucket, engine):
        result = held(bucket)
        add(bucket, PATH, safetensors_bytes(), generation=GENERATION + 1)
        copy_of = bucket.blobs[PATH]

        def changed(*args, **kwargs):
            from google.api_core import exceptions as google_exceptions

            raise google_exceptions.PreconditionFailed("changed")

        from research_environment_api.tests.unit.services.test_export_service import (
            FakeCopy,
        )

        mocker_copy = FakeCopy.rewrite
        FakeCopy.rewrite = changed
        try:
            assert export_release.complete_copy(result["export_id"]) == "refused"
        finally:
            FakeCopy.rewrite = mocker_copy
        (row,) = rows(engine)
        assert row.decision == "refused" and row.reason == "not_found"
        view = export_release.get_request(result["export_id"], OWNER)
        assert view["state"] == "refused" and view["error"] == "not_found"
        assert copy_of.generation == GENERATION + 1

    def test_queue_failure_refuses_the_request(self, hold, bucket, engine, mocker):
        mocker.patch(
            "research_environment_api.background.tasks.copy_held_export.apply_async",
            side_effect=RuntimeError("broker down"),
        )
        with pytest.raises(exceptions.ExportUnavailableError):
            held(bucket)
        (row,) = rows(engine)
        assert row.decision == "refused" and row.reason == "export_unavailable"


class TestUnreleasedCopies:
    def test_copies_of_denied_and_expired_requests(
        self, hold, bucket, engine, monkeypatch, mocker
    ):
        denied = held(bucket, path="models/a.safetensors")["export_id"]
        export_release.deny(STAFF, denied, "policy")
        kept = held(bucket, path="models/b.safetensors")["export_id"]
        export_release.release(STAFF, kept)
        assert export_release.delete_unreleased_copies() == 0  # setting off
        monkeypatch.setenv("MODEL_EXPORT_UNRELEASED_COPY_DAYS", "1")
        assert export_release.delete_unreleased_copies() == 0  # too recent
        with Session(engine) as session, session.begin():
            for row in session.query(models.ExportRecord).all():
                if row.reviewed_at is not None:
                    row.reviewed_at = datetime.now(timezone.utc) - timedelta(days=2)
        deleted = []
        holder = core_app.config.google_cloud_storage_client.bucket(EXPORT_BUCKET)
        mocker.patch.object(
            core_app.config.google_cloud_storage_client,
            "bucket",
            return_value=holder,
        )
        holder.blob.side_effect = lambda name, generation=None: type(
            "Blob", (), {"delete": lambda self: deleted.append((name, generation))}
        )()
        assert export_release.delete_unreleased_copies() == 1
        assert len(deleted) == 1 and deleted[0][1] == 42
        actions = [
            (str(a.export_id), a.action)
            for a in rows(engine, models.ExportActionRecord)
        ]
        assert (denied, "delete_copy") in actions
        assert (kept, "delete_copy") not in actions
        assert export_release.delete_unreleased_copies() == 0  # done once


class TestReleasedLinkWindow:
    def test_released_request_expires_after_its_link_window(
        self, hold, bucket, engine, monkeypatch, caplog_events
    ):
        export_id = held(bucket)["export_id"]
        export_release.release(STAFF, export_id)
        view = export_release.get_request(export_id, OWNER)
        assert view["state"] == "released" and view["link_window_ends_at"]
        assert export_release.issue_link(export_id, OWNER)["signed_url"]
        monkeypatch.setenv("MODEL_EXPORT_RELEASED_LINK_WINDOW_SECONDS", "60")
        with Session(engine) as session, session.begin():
            row = session.query(models.ExportRecord).one()
            row.reviewed_at = datetime.now(timezone.utc) - timedelta(seconds=61)
        with pytest.raises(exceptions.ExportNotReleasedError) as error:
            export_release.issue_link(export_id, OWNER)
        assert error.value.extra["state"] == "expired"
        assert rows(engine)[0].decision == "expired"
        actions = sorted(a.action for a in rows(engine, models.ExportActionRecord))
        assert actions == ["expire_link_window", "link", "release"]
        assert [e["transition"] for e in events(caplog_events)][-1] == (
            "link_window_expired"
        )


class TestRealResponses:
    """The route answers built from what export_object returns."""

    @pytest.fixture
    def api(self, client, mocker):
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
        mocker.patch("research_environment_api.web.app.persist_apispec")
        return client

    def body(self):
        return {
            "bucket_name": "shared-bucket-us-central1-abcde",
            "full_path": PATH,
            "user_email": OWNER,
        }

    def test_fresh_hold_and_repeat_answer_202_checking(
        self, hold, bucket, engine, mocker, api
    ):
        add(bucket, PATH, safetensors_bytes())
        queued = mocker.patch(
            "research_environment_api.background.tasks.copy_held_export.apply_async"
        )
        auth = {"Authorization": "Bearer t"}
        first = api.post("/sharing/bucket/export", json=self.body(), headers=auth)
        assert first.status_code == 202
        body = first.get_json()
        assert body["state"] == "checking" and body["code"] == "export_checking"
        assert "signed_url" not in body
        again = api.post("/sharing/bucket/export", json=self.body(), headers=auth)
        assert again.status_code == 202
        assert again.get_json()["code"] == "export_checking"
        assert again.get_json()["export_id"] == body["export_id"]
        assert queued.call_count == 1
        export_release.complete_copy(body["export_id"])
        held_again = api.post("/sharing/bucket/export", json=self.body(), headers=auth)
        assert held_again.status_code == 202
        assert held_again.get_json()["code"] == "export_held"
        status = api.get(
            f"/sharing/export/requests/{body['export_id']}",
            query_string={"user_email": OWNER},
            headers=auth,
        )
        assert status.status_code == 200
        assert status.get_json()["state"] == "pending_release"

    def test_denied_generation_answers_409_with_the_denied_record(
        self, hold, bucket, engine, api
    ):
        export_id = held(bucket)["export_id"]
        export_release.deny(
            STAFF, export_id, "contains_data", note="internal", requester_note="rows"
        )
        before = len(rows(engine))
        response = api.post(
            "/sharing/bucket/export",
            json=self.body(),
            headers={"Authorization": "Bearer t"},
        )
        assert response.status_code == 409
        body = response.get_json()
        assert body["error"] == "export_denied" and body["export_id"] == export_id
        assert body["deny_reason"] == "contains_data" and body["deny_note"] == "rows"
        assert len(rows(engine)) == before

    def test_routes_before_the_migration(self, hold, api, mocker):
        from sqlalchemy.exc import ProgrammingError

        mocker.patch.object(
            core_app,
            "database_session",
            side_effect=ProgrammingError("select", {}, Exception("no column")),
        )
        auth = {"Authorization": "Bearer t"}
        for response in (
            api.get(f"/sharing/export/requests?user_email={OWNER}", headers=auth),
            api.get(f"/sharing/export/review?staff_email={STAFF}", headers=auth),
            api.post(
                "/sharing/export/review/00000000-0000-0000-0000-000000000001/release",
                json={"staff_email": STAFF},
                headers=auth,
            ),
        ):
            assert response.status_code == 503
            assert response.get_json()["error"] == "export_unavailable"


class TestCopyIdempotence:
    @pytest.fixture
    def queued(self, hold, mocker):
        return mocker.patch(
            "research_environment_api.background.tasks.copy_held_export.apply_async"
        )

    def reset_to_checking(self, engine):
        with Session(engine) as session, session.begin():
            row = session.query(models.ExportRecord).one()
            row.decision = "pending"
            row.export_object = None
            row.export_generation = None

    def test_duplicate_delivery_after_a_completed_copy(
        self, queued, bucket, engine, copies, caplog_events
    ):
        export_id = held(bucket)["export_id"]
        assert export_release.complete_copy(export_id) == "pending_release"
        (copy,) = copies.values()
        assert copy.metadata == {
            "export_id": export_id,
            "source_generation": str(GENERATION),
            "source_crc32c": "crc==",
            "format": "safetensors",
        }
        assert "user_email" not in copy.metadata
        calls = len(copy.rewrite_calls)
        # Delivered again: nothing to do.
        assert export_release.complete_copy(export_id) == "pending_release"
        # The worker died after the copy, before the record was written.
        self.reset_to_checking(engine)
        assert export_release.complete_copy(export_id) == "pending_release"
        assert len(copy.rewrite_calls) == calls
        assert rows(engine)[0].export_object == copy.name
        assert [e["transition"] for e in events(caplog_events)].count("requested") == 2

    def test_source_deleted_before_the_copy(
        self, queued, bucket, engine, caplog_events
    ):
        from google.api_core import exceptions as google_exceptions

        from research_environment_api.tests.unit.services.test_export_service import (
            FakeCopy,
        )

        export_id = held(bucket)["export_id"]
        del bucket.blobs[PATH]
        original = FakeCopy.rewrite

        def gone(self, source, token=None, **kwargs):
            raise google_exceptions.PreconditionFailed("source")

        FakeCopy.rewrite = gone
        try:
            assert export_release.complete_copy(export_id) == "refused"
        finally:
            FakeCopy.rewrite = original
        (row,) = rows(engine)
        assert (row.decision, row.reason, row.detail) == (
            "refused",
            "not_found",
            "source deleted",
        )
        assert [e["transition"] for e in events(caplog_events)] == ["copy_failed"]
        actions = [a.action for a in rows(engine, models.ExportActionRecord)]
        assert actions == ["copy_failed"]

    def test_record_moved_on_during_the_copy(
        self, queued, bucket, engine, mocker, copies, caplog_events
    ):
        export_id = held(bucket)["export_id"]
        original = export.copy_name

        def refuse_meanwhile(record):
            with Session(engine) as session, session.begin():
                session.query(models.ExportRecord).one().decision = "refused"
            return original(record)

        mocker.patch.object(export, "copy_name", side_effect=refuse_meanwhile)
        assert export_release.complete_copy(export_id) == "moved"
        (copy,) = copies.values()
        (row,) = rows(engine)
        # The finished copy is kept on the refused record and recorded.
        assert row.decision == "refused"
        assert (row.export_object, row.export_generation) == (
            copy.name,
            copy.generation,
        )
        (action,) = rows(engine, models.ExportActionRecord)
        assert (action.action, action.note) == ("copy_unattached", copy.name)
        (event,) = events(caplog_events)
        assert event["transition"] == "copy_unattached"
        assert event["object_name"] == copy.name

    def test_stalled_copy_is_queued_once_then_refused(
        self, queued, bucket, engine, monkeypatch, caplog_events
    ):
        export_id = held(bucket)["export_id"]
        monkeypatch.setenv("MODEL_EXPORT_HELD_COPY_ALLOWANCE_SECONDS", "60")
        assert export_release.sweep_stale_copies() == 0  # not stalled yet
        with Session(engine) as session, session.begin():
            row = session.query(models.ExportRecord).one()
            row.created_at = datetime.now(timezone.utc) - timedelta(seconds=120)
        assert export_release.sweep_stale_copies() == 1
        assert queued.call_count == 2  # the first queueing and the re-queue
        assert export_release.sweep_stale_copies() == 0  # re-queued recently
        with Session(engine) as session, session.begin():
            action = session.query(models.ExportActionRecord).one()
            action.created_at = datetime.now(timezone.utc) - timedelta(seconds=120)
        assert export_release.sweep_stale_copies() == 1
        (row,) = rows(engine)
        assert (row.decision, row.reason) == ("refused", "copy_not_completed")
        assert [e["transition"] for e in events(caplog_events)] == [
            "copy_requeued",
            "copy_failed",
        ]
        view = export_release.get_request(export_id, OWNER)
        assert view["state"] == "refused" and view["error"] == "copy_not_completed"


class TestPortalPoints:
    def test_requester_sees_only_the_requester_note(self, hold, bucket):
        export_id = held(bucket)["export_id"]
        staff = export_release.deny(
            STAFF, export_id, "policy", note="internal", requester_note="for you"
        )
        assert staff["review_note"] == "internal" and staff["deny_note"] == "for you"
        mine = export_release.get_request(export_id, OWNER)
        assert mine["deny_note"] == "for you"
        assert "review_note" not in mine and "internal" not in json.dumps(mine)

    def test_inspection_only_while_waiting_or_released(self, hold, bucket, copies):
        export_id = held(bucket)["export_id"]
        export_release.deny(STAFF, export_id, "policy")
        with pytest.raises(exceptions.NotInspectableError) as error:
            export_release.inspect(STAFF, export_id)
        assert error.value.extra["state"] == "denied"
        second = held(bucket, path="models/b.safetensors")["export_id"]
        copies.clear()
        with pytest.raises(exceptions.CopyDeletedError) as error:
            export_release.inspect(STAFF, second)
        assert error.value.status == 410

    def test_status_read_makes_no_cloud_call(self, hold, bucket, env):
        export_id = held(bucket)["export_id"]
        env.reset_mock()
        assert export_release.get_request(export_id, OWNER)["state"] == (
            "pending_release"
        )
        assert env.mock_calls == []

    def test_matching_request_under_the_lock(self, hold, bucket, engine):
        """A second first request that passed the unlocked look-up is
        answered from the first one inside the locked reservation."""
        held(bucket)
        cfg = export._load_config()
        twin = export._Record(
            export_id=__import__("uuid").uuid4(),
            user_email=OWNER.upper(),
            bucket_name="shared-bucket-us-central1-abcde",
            object_name=PATH,
            object_generation=GENERATION,
            size_bytes=10,
        )
        existing = export._reserve(twin, cfg)
        assert existing is not None and existing.decision == "pending_release"
        assert len(rows(engine)) == 1


class TestHourlyTask:
    def test_does_nothing_while_export_is_not_configured(self, monkeypatch, mocker):
        from research_environment_api.background import tasks

        monkeypatch.delenv("MODEL_EXPORT_BUCKET", raising=False)
        database = mocker.patch.object(core_app, "database_session")
        assert tasks.expire_held_exports() is None
        database.assert_not_called()

    def test_each_step_runs_even_if_one_fails(self, monkeypatch, mocker):
        from research_environment_api.background import tasks

        monkeypatch.setenv("MODEL_EXPORT_BUCKET", "audit")
        mocker.patch.object(export_release, "expire_holds", return_value=2)
        mocker.patch.object(export_release, "sweep_unfinished_checks", return_value=1)
        mocker.patch.object(
            export_release,
            "sweep_stale_copies",
            side_effect=exceptions.ExportUnavailableError(),
        )
        mocker.patch.object(export_release, "delete_unreleased_copies", return_value=0)
        assert tasks.expire_held_exports() == (2, 1, None, 0)

    def test_only_the_copy_task_is_acknowledged_late(self):
        from research_environment_api.background import tasks

        assert tasks.copy_held_export.acks_late is True
        assert tasks.copy_held_export.reject_on_worker_lost is True
        assert not tasks.expire_held_exports.acks_late
        assert not tasks.mark_monitoring_entry_for_stale_workbenches.acks_late


class TestOneRequesterTwoSpellings:
    def test_same_request_and_pending_cap(self, hold, bucket, monkeypatch):
        first = held(bucket)["export_id"]
        assert held(bucket, email="Owner@Example.ORG")["export_id"] == first
        monkeypatch.setenv("MODEL_EXPORT_MAX_PENDING_PER_USER", "1")
        with pytest.raises(exceptions.TooManyPendingError):
            held(bucket, email="OWNER@example.org", path="models/b.safetensors")
        listed = export_release.list_requests(" owner@EXAMPLE.org")
        states = sorted((v["state"], v.get("error")) for v in listed)
        assert states == [("pending_release", None), ("refused", "too_many_pending")]


class TestQueueOrder:
    @pytest.fixture
    def queued(self, hold, mocker):
        return mocker.patch(
            "research_environment_api.background.tasks.copy_held_export.apply_async"
        )

    def test_ordered_by_when_the_copy_was_in_place(self, queued, bucket):
        first = held(bucket, path="models/a.safetensors")["export_id"]
        second = held(bucket, path="models/b.safetensors")["export_id"]
        checking = export_release.staff_list(STAFF, "checking")["exports"]
        assert [v["export_id"] for v in checking] == [first, second]
        assert export_release.complete_copy(second) == "pending_release"
        assert export_release.complete_copy(first) == "pending_release"
        listed = export_release.staff_list(STAFF, None)["exports"]
        assert [v["export_id"] for v in listed] == [second, first]
        assert listed[0]["state_changed_at"] <= listed[1]["state_changed_at"]
        page = export_release.staff_list(STAFF, None, limit=1)
        rest = export_release.staff_list(STAFF, None, 1, page["next_cursor"])
        assert [v["export_id"] for v in rest["exports"]] == [first]

    @pytest.mark.parametrize("cursor", ["not-base64!", "bm8tc2VwYXJhdG9y"])
    def test_bad_cursor_is_not_found(self, hold, bucket, cursor):
        with pytest.raises(exceptions.NotFoundError):
            export_release.staff_list(STAFF, None, 50, cursor)


class TestExpiredReason:
    def test_unreviewed_and_link_window(self, hold, bucket, engine):
        unreviewed = held(bucket, path="models/a.safetensors")["export_id"]
        released = held(bucket, path="models/b.safetensors")["export_id"]
        export_release.release(STAFF, released)
        past = datetime.now(timezone.utc) - timedelta(days=30)
        with Session(engine) as session, session.begin():
            for row in session.query(models.ExportRecord):
                if row.decision == "pending_release":
                    row.hold_expires_at = past
                else:
                    row.reviewed_at = past
        assert export_release.expire_holds() == 2
        view = export_release.get_request(unreviewed, OWNER)
        assert (view["state"], view["expired_reason"]) == ("expired", "unreviewed")
        view = export_release.get_request(released, OWNER)
        assert (view["state"], view["expired_reason"]) == ("expired", "link_window")


class TestUnfinishedChecks:
    def pending(self, engine, age_seconds, **fields):
        moment = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
        record = export._Record(
            export_id=__import__("uuid").uuid4(),
            user_email=OWNER,
            bucket_name="b",
            object_name="m.pt",
            created_at=moment,
        )
        for name, value in fields.items():
            setattr(record, name, value)
        export._store_final(record)
        return str(record.export_id)

    def test_request_that_ended_during_the_check_is_refused(
        self, hold, engine, caplog_events
    ):
        # Slot wait 5 s + request budget 45 s + 300 s.
        old = self.pending(engine, 400)
        recent = self.pending(engine, 200)
        copying = self.pending(engine, 400, content_check="passed")
        assert export_release.sweep_unfinished_checks() == 1
        decisions = {str(r.id): (r.decision, r.reason) for r in rows(engine)}
        assert decisions[old] == ("refused", "check_did_not_finish")
        assert decisions[recent] == ("pending", None)
        assert decisions[copying] == ("pending", None)
        assert [e["transition"] for e in events(caplog_events)] == [
            "check_not_finished"
        ]
        (action,) = rows(engine, models.ExportActionRecord)
        assert action.action == "check_not_finished"
        assert export_release.sweep_unfinished_checks() == 0

    def test_auto_mode_allows_for_the_copy(self, hold, engine, monkeypatch):
        monkeypatch.setenv("MODEL_EXPORT_RELEASE_MODE", "auto")
        self.pending(engine, 400)
        assert export_release.sweep_unfinished_checks() == 0
        self.pending(engine, 400 + 1800)
        assert export_release.sweep_unfinished_checks() == 1


class TestSettingsReadOnce:
    def test_link_window_has_one_strict_reading(self, hold, monkeypatch):
        from research_environment_api.modules.sharing_management import (
            export_config,
        )

        monkeypatch.setenv("MODEL_EXPORT_RELEASED_LINK_WINDOW_SECONDS", "0")
        with pytest.raises(export_config.ConfigurationError):
            export_release.expire_holds()
        with pytest.raises(export_config.ConfigurationError):
            export_config.load()
        monkeypatch.setenv("MODEL_EXPORT_RELEASED_LINK_WINDOW_SECONDS", "120")
        assert export_release._link_window_seconds() == 120

    def test_empty_staff_list_is_logged_once(self, hold, monkeypatch, mocker):
        from research_environment_api.modules.sharing_management import (
            export_config,
        )

        monkeypatch.setenv("MODEL_EXPORT_STAFF", "")
        monkeypatch.setattr(export_config, "_warned", set())
        warning = mocker.patch.object(export_config.logger, "warning")
        export_config.load()
        export_config.load()
        assert warning.call_count == 1
        monkeypatch.setenv("MODEL_EXPORT_STAFF", STAFF)
        export_config.load()
        assert warning.call_count == 1


class TestEveryFileType:
    """MODEL_EXPORT_ALLOWED_EXTENSIONS=* with exports held for staff release:
    a file of any type is accepted, one no checker covers is not checked, and
    its record says so. It waits for a staff decision like any other."""

    NOTES = "notes/notes.txt"
    NO_EXTENSION = "notes/README"

    @pytest.fixture(autouse=True)
    def every_type(self, hold, monkeypatch):
        # After hold, which clears the variable through env.
        monkeypatch.setenv("MODEL_EXPORT_ALLOWED_EXTENSIONS", "*")

    def notes(self, bucket, path=None, size=400):
        path = path or self.NOTES
        add(bucket, path, b"a line of plain text\n" * (size // 21 + 1))
        return export.export_object(request(OWNER, path))

    def test_a_type_without_a_checker_is_held_and_says_it_was_not_checked(
        self, bucket, engine, copies
    ):
        result = self.notes(bucket)
        assert result["state"] == "checking"
        assert "signed_url" not in result
        (row,) = rows(engine)
        assert row.decision == "pending_release"
        assert row.content_check == "not_checked"
        assert row.check_finding == "no_checker_for_type"
        assert row.check_mode == "enforce"
        assert row.format is None
        # The audit copy is made as for any other held request.
        assert row.export_object == next(iter(copies)) and row.export_generation == 42
        assert row.hold_expires_at is not None

    def test_a_file_with_no_extension_is_held(self, bucket, engine):
        self.notes(bucket, path=self.NO_EXTENSION)
        (row,) = rows(engine)
        assert row.extension == "" and row.decision == "pending_release"
        assert row.check_finding == "no_checker_for_type"

    def test_the_reviewer_is_told_the_judgement_is_theirs(self, bucket, engine):
        export_id = self.notes(bucket)["export_id"]
        view = export_release.staff_get(STAFF, export_id)
        check = view["check"]
        assert check["finding"] == "no_checker_for_type"
        assert "no automatic check" in check["message"]
        assert "reviewer" in check["message"]
        assert check["runs_code_on_load"] is False
        assert view["state"] == "pending_release"

    def test_a_checked_type_is_unchanged(self, bucket, engine):
        held(bucket)
        (row,) = rows(engine)
        assert row.content_check == "passed" and row.format == "safetensors"
        assert row.check_finding == "passed"

    def test_no_link_without_a_staff_decision(self, bucket, engine):
        export_id = self.notes(bucket)["export_id"]
        with pytest.raises(exceptions.ExportNotReleasedError) as error:
            export_release.issue_link(export_id, OWNER)
        assert error.value.extra["state"] == "pending_release"

    def test_staff_release_then_link(self, bucket, engine, copies):
        export_id = self.notes(bucket)["export_id"]
        assert export_release.release(STAFF, export_id)["state"] == "released"
        link = export_release.issue_link(export_id, OWNER)
        assert link["signed_url"] == "https://storage.googleapis.com/signed"

    def test_staff_denial_still_works(self, bucket, engine):
        export_id = self.notes(bucket)["export_id"]
        view = export_release.deny(STAFF, export_id, "policy", note="no")
        assert view["state"] == "denied" and view["deny_reason"] == "policy"

    def test_it_is_in_the_review_queue(self, bucket, engine):
        self.notes(bucket)
        queue = export_release.staff_list(STAFF, "pending_release")
        assert queue["total"] == 1
        assert queue["exports"][0]["check"]["finding"] == "no_checker_for_type"

    def test_the_size_cap_still_applies(self, bucket, engine, monkeypatch):
        monkeypatch.setenv("MODEL_EXPORT_MAX_BYTES_HELD", "10")
        add(bucket, self.NOTES, b"a line of plain text\n" * 20)
        with pytest.raises(exceptions.TooLargeError):
            export.export_object(request(OWNER, self.NOTES))
        assert [r.reason for r in rows(engine)] == ["too_large"]

    def test_an_empty_file_is_still_refused(self, bucket, engine):
        add(bucket, self.NOTES, b"")
        with pytest.raises(exceptions.SignatureMismatchError):
            export.export_object(request(OWNER, self.NOTES))

    def test_the_pending_cap_still_applies(self, bucket, engine, monkeypatch):
        monkeypatch.setenv("MODEL_EXPORT_MAX_PENDING_PER_USER", "1")
        self.notes(bucket)
        add(bucket, "notes/second.txt", b"a line of plain text\n" * 20)
        with pytest.raises(exceptions.TooManyPendingError):
            export.export_object(request(OWNER, "notes/second.txt"))

    def test_a_repeat_returns_the_held_request(self, bucket, engine, copies):
        first = self.notes(bucket)
        again = self.notes(bucket)
        assert again["export_id"] == first["export_id"]
        assert again["code"] == "export_held"
        assert len(rows(engine)) == 1 and len(copies) == 1

    def test_the_unfinished_check_sweep_leaves_it_alone(self, bucket, engine):
        """Its record carries a check outcome, so it is not taken for a
        request that ended mid-check."""
        self.notes(bucket)
        assert export_release.sweep_unfinished_checks() == 0

    def test_the_listing_offers_every_file(self, bucket):
        assert export.quick_exportability("notes.txt", 10) == (True, None)
        assert export.quick_exportability("README", 10) == (True, None)
        assert export.quick_exportability("m.safetensors", 10) == (True, None)
        assert export.quick_exportability("notes.txt", 0) == (
            False,
            "signature_mismatch",
        )

    def test_the_settings_say_every_type_is_accepted(self):
        settings = export.export_settings()
        assert settings["every_type_accepted"] is True
        assert ".safetensors" in settings["checked_extensions"]
        # The field a client that knows nothing of the new one reads: still
        # only the checked types, so such a client offers nothing unchecked.
        assert settings["allowed_extensions"] == settings["checked_extensions"]
        assert "*" not in settings["allowed_extensions"]
