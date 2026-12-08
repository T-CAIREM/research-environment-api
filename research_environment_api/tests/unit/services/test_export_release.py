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
            source.blob.side_effect = lambda object_name: bucket.blobs[object_name]
            return source
        assert name == EXPORT_BUCKET
        holder = MagicMock()
        holder.blob.side_effect = lambda object_name: copies.setdefault(
            object_name, FakeCopy(object_name)
        )

        def get_blob(object_name, generation=None):
            copy = copies.get(object_name)
            if copy is None or copy.generation != generation:
                return None
            return copy

        holder.get_blob.side_effect = get_blob
        return holder

    env.bucket.side_effect = export_bucket
    # The copy task runs at once, as Celery's eager mode would.
    mocker.patch(
        "research_environment_api.background.tasks.copy_held_export.delay",
        side_effect=lambda export_id: export_release.complete_copy(export_id),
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
        monkeypatch.setenv("MODEL_EXPORT_RELEASE_MODE", "automatic")
        assert held(bucket, path="models/b.safetensors")["state"] == "checking"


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

    def test_self_release_is_refused(self, hold, bucket):
        export_id = held(bucket)["export_id"]
        with pytest.raises(exceptions.SelfReleaseError):
            export_release.release(OWNER, export_id)
        with pytest.raises(exceptions.SelfReleaseError):
            export_release.release(OWNER.upper(), export_id)

    def test_same_username_is_the_same_person(self, hold, bucket, monkeypatch):
        export_id = held(bucket)["export_id"]
        alias = OWNER.split("@")[0] + "@another.example"
        monkeypatch.setenv("MODEL_EXPORT_STAFF", alias)
        with pytest.raises(exceptions.SelfReleaseError):
            export_release.release(alias, export_id)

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
        assert link["expires_in"] == 300
        assert next(iter(copies.values())).signed["expiration"] == timedelta(
            seconds=300
        )
        (action,) = rows(engine, models.ExportActionRecord)
        assert (action.action, action.actor) == ("inspect", STAFF)
        assert rows(engine)[0].decision == "pending_release"

    def test_staff_list_and_view(self, hold, bucket):
        first = held(bucket, path="models/a.safetensors")["export_id"]
        second = held(bucket, path="models/b.safetensors")["export_id"]
        listed = export_release.staff_list(STAFF, None)
        assert [v["export_id"] for v in listed] == [first, second]
        view = listed[0]
        assert view["user_email"] == OWNER
        assert view["check_summary"]["payload_result"] == "no text found"
        assert view["history"]["pending_release"] == 2
        assert view["crc32c"] == "crc==" and view["object_generation"] == GENERATION
        export_release.release(STAFF, first)
        assert [v["export_id"] for v in export_release.staff_list(STAFF, None)] == [
            second
        ]
        released = export_release.staff_list(STAFF, "released")
        assert [v["export_id"] for v in released] == [first]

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
        assert (action.action, action.actor) == ("expire", "system")
        assert [e["transition"] for e in events(caplog_events)] == [
            "requested",
            "expired",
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
        with pytest.raises(exceptions.ExportUnavailableError):
            export_release.issue_link(released, OWNER)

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
            "research_environment_api.background.tasks.copy_held_export.delay"
        )

    def test_request_is_checking_until_the_copy_is_made(
        self, queued, bucket, engine, copies
    ):
        result = held(bucket)
        assert result["state"] == "checking"
        queued.assert_called_once_with(result["export_id"])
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
            "research_environment_api.background.tasks.copy_held_export.delay",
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
        assert actions == ["expire", "link", "release"]
        assert [e["transition"] for e in events(caplog_events)][-1] == "expired"
