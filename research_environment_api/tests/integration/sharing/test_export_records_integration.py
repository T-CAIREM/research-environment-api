"""Export records and the per-user limit against a real Postgres (migrated to
head): the advisory-lock reservation, pending rows counting, and the final
update of the same row."""

import uuid
from dataclasses import replace

import pytest
from sqlalchemy.orm import Session

from research_environment_api.modules.app import app as core_app
from research_environment_api.modules.sharing_management import (
    export,
    export_config,
    models,
)
from research_environment_api.modules.sharing_management.exceptions import (
    QuotaExceededError,
)

USER = "quota-user@example.com"


@pytest.fixture
def sessions(db_engine, mocker):
    mocker.patch.object(
        core_app, "database_session", side_effect=lambda: Session(db_engine)
    )
    yield
    with Session(db_engine) as session, session.begin():
        session.query(models.ExportRecord).filter_by(user_email=USER).delete()


def record(size):
    return export._Record(
        export_id=uuid.uuid4(),
        user_email=USER,
        bucket_name="b",
        object_name="m.pt",
        size_bytes=size,
    )


def test_limit_counts_pending_and_allowed_rows(sessions, db_engine):
    cfg = replace(
        export_config.load(),
        release_mode="auto",
        user_limit_bytes=100,
        user_limit_count=0,
    )

    first = record(60)
    export._reserve(first, cfg)

    with pytest.raises(QuotaExceededError) as error:
        export._reserve(record(50), cfg)
    assert error.value.extra["retry_after_seconds"] > 0

    # A refused outcome frees the reservation; the same row is updated.
    first.decision = "refused"
    first.reason = "signature_mismatch"
    export._store_final(first)
    with Session(db_engine) as session:
        rows = session.query(models.ExportRecord).filter_by(user_email=USER).all()
        assert [(r.id, r.decision) for r in rows] == [(first.export_id, "refused")]

    second = record(50)
    export._reserve(second, cfg)
    second.decision = "allowed"
    export._store_final(second)

    with pytest.raises(QuotaExceededError):
        export._reserve(record(51), cfg)


def test_count_limit(sessions):
    cfg = replace(
        export_config.load(),
        release_mode="auto",
        user_limit_bytes=0,
        user_limit_count=2,
    )
    export._reserve(record(1), cfg)
    export._reserve(record(1), cfg)
    with pytest.raises(QuotaExceededError):
        export._reserve(record(1), cfg)


def test_bucket_limit(sessions):
    cfg = replace(
        export_config.load(),
        release_mode="auto",
        user_limit_bytes=0,
        user_limit_count=0,
        bucket_limit_bytes=100,
    )
    export._reserve(record(80), cfg)
    with pytest.raises(QuotaExceededError):
        export._reserve(record(30), cfg)


def refuse(reason):
    refused = record(1)
    refused.decision = "refused"
    refused.reason = reason
    export._store_final(refused)


def test_refusal_budget(sessions):
    cfg = replace(export_config.load(), user_refusal_limit=2, content_checks="enforce")
    for reason in ("signature_mismatch", "quota_exceeded", "content_refused"):
        refuse(reason)
    # quota_exceeded does not count: two counted refusals reach the budget.
    with pytest.raises(QuotaExceededError):
        export._check_refusal_budget(record(1), cfg)


def test_refusal_budget_without_the_enforced_checks(sessions):
    """With the content checks advisory nothing is refused on content, so
    content refusals of the window do not count; the rest do."""
    cfg = replace(export_config.load(), user_refusal_limit=2, content_checks="advisory")
    for _ in range(3):
        refuse("content_refused")
    export._check_refusal_budget(record(1), cfg)
    refuse("not_found")
    refuse("too_large")
    with pytest.raises(QuotaExceededError):
        export._check_refusal_budget(record(1), cfg)


def test_check_columns_round_trip(sessions, db_engine):
    """The columns of the migration: what the content checks did with the
    file is written and read back."""
    held = record(10)
    held.decision = "pending_release"
    held.content_check = "finding"
    held.check_mode = "advisory"
    held.check_finding = "too_much_text"
    held.check_detail = "too much text in the file (strings)"
    export._store_final(held)
    with Session(db_engine) as session:
        row = session.get(models.ExportRecord, held.export_id)
        assert row.check_mode == "advisory"
        assert row.check_finding == "too_much_text"
        assert row.check_detail == "too much text in the file (strings)"


def test_previous_export_lookup(sessions):
    cfg = export_config.load()
    done = record(10)
    done.object_generation = 7
    done.decision = "allowed"
    done.export_bucket = "exports"
    done.export_object = "exports/x/m.pt"
    done.export_generation = 3
    export._store_final(done)
    probe = record(10)
    probe.object_generation = 7
    found, in_progress = export._previous_export(probe, cfg)
    assert found.id == done.export_id and not in_progress
    probe.object_generation = 8
    assert export._previous_export(probe, cfg) == (None, False)
