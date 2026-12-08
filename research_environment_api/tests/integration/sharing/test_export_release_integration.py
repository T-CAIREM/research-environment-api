"""Exports held for staff release against PostgreSQL (migrated to head): the
state machine (checking → pending_release → released | denied | expired),
the staff and requester routes, the actions table and the volume limit."""

import json
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from research_environment_api.modules.app import app as core_app
from research_environment_api.modules.sharing_management import (
    export,
    export_config,
    export_release,
    models,
)
from research_environment_api.modules.sharing_management.exceptions import (
    NotPendingError,
    QuotaExceededError,
    SelfReleaseError,
)

USER = "hold-user@example.com"
STAFF = "hold-staff@example.com"
SECOND_STAFF = "hold-staff-2@example.com"


@pytest.fixture
def sessions(app, db_engine, mocker, monkeypatch):
    mocker.patch.object(
        core_app, "database_session", side_effect=lambda: Session(db_engine)
    )
    monkeypatch.setenv("MODEL_EXPORT_BUCKET", "audit-bucket")
    monkeypatch.setenv("API_CALLER_ALLOWLIST_MODE", "enforce")
    monkeypatch.setenv("API_ALLOWED_CALLERS", "portal@example.com")
    monkeypatch.setenv("MODEL_EXPORT_STAFF", f"{STAFF},{SECOND_STAFF},{USER}")
    monkeypatch.setenv("MODEL_EXPORT_RELEASE_MODE", "hold_all")
    yield
    with Session(db_engine) as session, session.begin():
        ids = [
            r.id
            for r in session.query(models.ExportRecord).filter(export.user_filter(USER))
        ]
        session.query(models.ExportActionRecord).filter(
            models.ExportActionRecord.export_id.in_(ids)
        ).delete(synchronize_session=False)
        session.query(models.ExportRecord).filter(
            models.ExportRecord.id.in_(ids)
        ).delete(synchronize_session=False)


def stored(decision="pending_release", hold_seconds=3600, name="m.pt", size=10):
    record = export._Record(
        export_id=uuid.uuid4(),
        user_email=USER,
        bucket_name="shared-bucket",
        object_name=f"models/{name}",
        object_generation=7,
        size_bytes=size,
        crc32c="crc==",
        format="pytorch",
        decision=decision,
        content_check="passed",
        project_number="123456789",
        check_summary=json.dumps({"text_bytes": 5, "fully_checked": True}),
    )
    if decision != export.PENDING:
        record.export_bucket = "audit-bucket"
        record.export_object = f"exports/x/{record.export_id}/{name}"
        record.export_generation = 42
        record.hold_expires_at = datetime.now(timezone.utc) + timedelta(
            seconds=hold_seconds
        )
    export._store_final(record)
    return str(record.export_id)


def test_release_and_deny(sessions, db_engine):
    first = stored(name="a.pt")
    second = stored(name="b.pt")
    with pytest.raises(SelfReleaseError):
        export_release.release(USER, first)
    view = export_release.release(STAFF, first, note="checked")
    assert view["state"] == "released" and view["reviewed_by"] == STAFF
    with pytest.raises(NotPendingError):
        export_release.release(STAFF, first)
    view = export_release.deny(STAFF, second, "contains_data")
    assert view["state"] == "denied"
    with Session(db_engine) as session:
        actions = session.query(models.ExportActionRecord).all()
        mine = sorted(
            (a.action, a.actor) for a in actions if str(a.export_id) in (first, second)
        )
    assert mine == [("deny", STAFF), ("release", STAFF)]
    assert export_release.get_request(second, USER)["deny_reason"] == "contains_data"


def test_expiry(sessions, db_engine):
    export_id = stored(hold_seconds=-1)
    assert export_release.expire_holds() >= 1
    assert export_release.get_request(export_id, USER)["state"] == "expired"
    with pytest.raises(NotPendingError):
        export_release.release(STAFF, export_id)


def test_copy_task_moves_checking_to_pending_release(sessions, mocker):
    export_id = stored(decision=export.PENDING)
    assert export_release.get_request(export_id, USER)["state"] == "checking"
    mocker.patch.object(
        export,
        "_copy_to_export_bucket",
        return_value=SimpleNamespace(name="exports/copy", generation=42),
    )
    mocker.patch.object(core_app.config, "google_cloud_storage_client")
    assert export_release.complete_copy(export_id) == "pending_release"
    view = export_release.staff_get(STAFF, export_id)
    assert view["state"] == "pending_release"
    assert view["hold_expires_at"] is not None
    assert view["check_summary"] == {"text_bytes": 5, "fully_checked": True}
    assert view["history"]["pending_release"] >= 1


def test_held_requests_count_towards_the_volume_limit(sessions):
    stored(size=60)
    cfg = replace(export_config.load(), user_limit_bytes_held=100, user_limit_count=0)
    with pytest.raises(QuotaExceededError):
        export._reserve(
            export._Record(
                export_id=uuid.uuid4(),
                user_email=USER,
                bucket_name="shared-bucket",
                object_name="models/c.pt",
                size_bytes=50,
            ),
            cfg,
        )


def test_two_spellings_share_the_limits(sessions, db_engine):
    stored(size=60)
    spelled = " " + USER.upper()
    cfg = replace(export_config.load(), user_limit_bytes_held=100, user_limit_count=0)
    with pytest.raises(QuotaExceededError):
        export._reserve(
            export._Record(
                export_id=uuid.uuid4(),
                user_email=spelled,
                bucket_name="shared-bucket",
                object_name="models/c.pt",
                size_bytes=50,
            ),
            cfg,
        )
    with Session(db_engine) as session:
        keys = {
            row.user_key
            for row in session.query(models.ExportRecord).filter(
                export.user_filter(spelled)
            )
        }
    assert keys == {"hold-user"}


def test_staff_and_requester_routes(sessions, client):
    export_id = stored()
    listed = client.get(f"/sharing/export/review?staff_email={STAFF}")
    assert listed.status_code == 200
    assert export_id in [e["export_id"] for e in listed.get_json()["exports"]]

    assert client.get(
        "/sharing/export/review?staff_email=x@example.com"
    ).status_code == (403)
    one = client.get(f"/sharing/export/review/{export_id}?staff_email={STAFF}")
    assert one.status_code == 200 and one.get_json()["user_email"] == USER

    bad = client.post(
        f"/sharing/export/review/{export_id}/deny",
        json={"staff_email": STAFF, "deny_reason": "because"},
    )
    assert bad.status_code == 400 and bad.get_json()["error"] == "invalid_deny_reason"

    released = client.post(
        f"/sharing/export/review/{export_id}/release", json={"staff_email": STAFF}
    )
    assert released.status_code == 200
    assert released.get_json()["state"] == "released"
    again = client.post(
        f"/sharing/export/review/{export_id}/release", json={"staff_email": STAFF}
    )
    assert again.status_code == 409 and again.get_json()["error"] == "not_pending"

    mine = client.get(f"/sharing/export/requests?user_email={USER}")
    assert mine.status_code == 200
    states = {e["export_id"]: e["state"] for e in mine.get_json()["exports"]}
    assert states[export_id] == "released"
    other = client.get(f"/sharing/export/requests/{export_id}?user_email=x@example.com")
    assert other.status_code == 404


# --------------------------------------------------------------------------
# Concurrency on PostgreSQL (threads, one session each)
# --------------------------------------------------------------------------


def race(*calls):
    """Run the calls at the same moment; return (results, errors)."""
    import threading

    barrier = threading.Barrier(len(calls))
    results, errors = [], []

    def run(call):
        barrier.wait()
        try:
            results.append(call())
        except Exception as error:  # collected for the assertions
            errors.append(error)

    threads = [threading.Thread(target=run, args=(call,)) for call in calls]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    return results, errors


def test_release_and_deny_race(sessions, db_engine):
    for _ in range(3):
        export_id = stored(name=f"race-{uuid.uuid4().hex[:6]}.pt")
        results, errors = race(
            lambda: export_release.release(STAFF, export_id),
            lambda: export_release.deny(SECOND_STAFF, export_id, "policy"),
        )
        assert len(results) == 1 and len(errors) == 1
        assert isinstance(errors[0], NotPendingError)
        with Session(db_engine) as session:
            row = session.get(models.ExportRecord, uuid.UUID(export_id))
            actions = (
                session.query(models.ExportActionRecord)
                .filter_by(export_id=row.id)
                .all()
            )
        assert row.decision == results[0]["state"]
        assert len(actions) == 1


def test_expiry_race(sessions, db_engine):
    export_id = stored(hold_seconds=-1)
    results, errors = race(
        lambda: export_release.expire_holds(export_id=export_id),
        lambda: export_release.expire_holds(export_id=export_id),
        lambda: export_release.release(STAFF, export_id),
    )
    with Session(db_engine) as session:
        row = session.get(models.ExportRecord, uuid.UUID(export_id))
        actions = [
            a.action
            for a in session.query(models.ExportActionRecord).filter_by(
                export_id=row.id
            )
        ]
    assert row.decision == "expired"
    assert actions == ["expire_hold"]
    # Whichever call got the row first expired it (the release looks first
    # too); the others found nothing due or a record no longer pending.
    assert sum(r for r in results if isinstance(r, int)) <= 1
    assert all(isinstance(e, NotPendingError) for e in errors)


def test_parallel_first_requests_make_one_record(sessions, db_engine):
    cfg = export_config.load()
    assert cfg.holds_for_release

    def request():
        return export._reserve(
            export._Record(
                export_id=uuid.uuid4(),
                user_email=USER,
                bucket_name="shared-bucket",
                object_name="models/parallel.pt",
                object_generation=11,
                size_bytes=10,
            ),
            cfg,
        )

    results, errors = race(request, request, request)
    assert errors == []
    assert sum(1 for r in results if r is None) == 1  # one inserted
    with Session(db_engine) as session:
        made = (
            session.query(models.ExportRecord)
            .filter_by(user_email=USER, object_name="models/parallel.pt")
            .all()
        )
    assert len(made) == 1
    assert {str(r.id) for r in results if r is not None} == {str(made[0].id)}


def test_copy_delivered_twice_at_once(sessions, db_engine, mocker, app):
    export_id = stored(decision=export.PENDING, name="twice.pt")
    mocker.patch.object(core_app.config, "google_cloud_storage_client")
    mocker.patch.object(
        export,
        "_copy_to_export_bucket",
        return_value=SimpleNamespace(name="exports/twice", generation=42),
    )
    emitted = mocker.spy(export_release, "emit")
    results, errors = race(
        lambda: export_release.complete_copy(export_id),
        lambda: export_release.complete_copy(export_id),
    )
    assert errors == []
    assert sorted(results) in (
        ["moved", "pending_release"],
        ["pending_release", "pending_release"],
    )
    assert [c.args[0] for c in emitted.call_args_list] == ["requested"]
    with Session(db_engine) as session:
        row = session.get(models.ExportRecord, uuid.UUID(export_id))
    assert row.decision == "pending_release" and row.export_object == "exports/twice"
