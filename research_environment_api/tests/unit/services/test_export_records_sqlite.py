"""Export records, limits and repeat lookups against a real SQL database
(SQLite in memory; the per-user lock is a PostgreSQL advisory lock and is
skipped here, see the integration tests for PostgreSQL)."""

import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import UUID, create_engine
from sqlalchemy.ext.compiler import compiles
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

USER = "user@example.org"


@compiles(UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    return "CHAR(32)"


@pytest.fixture
def engine(mocker):
    engine = create_engine("sqlite://")
    models.ExportRecord.__table__.create(engine)
    mocker.patch.object(
        core_app, "database_session", side_effect=lambda: Session(engine)
    )
    return engine


@pytest.fixture
def cfg(monkeypatch):
    for name in ("MODEL_EXPORT_USER_LIMIT_BYTES", "MODEL_EXPORT_USER_REFUSAL_LIMIT"):
        monkeypatch.delenv(name, raising=False)
    return replace(
        export_config.load(),
        user_limit_bytes=100,
        user_limit_count=0,
        user_refusal_limit=2,
        validation_slot_wait_seconds=5,
        validator_timeout_seconds=60,
        copy_allowance_seconds=600,
    )


def record(size=10, generation=7, created_at=None, **fields):
    r = export._Record(
        export_id=uuid.uuid4(),
        user_email=USER,
        bucket_name="b",
        object_name="m.pt",
        object_generation=generation,
        size_bytes=size,
    )
    if created_at is not None:
        r.created_at = created_at
    for name, value in fields.items():
        setattr(r, name, value)
    return r


def store(**fields):
    export._store_final(record(**fields))


class TestRefusalBudget:
    @pytest.mark.parametrize(
        "reason",
        ["not_checkable", "quota_exceeded", "export_unavailable", "export_busy"],
    )
    def test_reasons_that_reflect_our_limits_do_not_count(self, engine, cfg, reason):
        for _ in range(3):
            store(decision="refused", reason=reason)
        export._check_refusal_budget(record(), cfg)

    @pytest.mark.parametrize("reason", export.COUNTED_REFUSALS)
    def test_findings_count(self, engine, cfg, reason):
        store(decision="refused", reason=reason)
        store(decision="refused", reason=reason)
        with pytest.raises(QuotaExceededError):
            export._check_refusal_budget(record(), cfg)


class TestStalePending:
    def stale_moment(self, cfg):
        age = (
            cfg.validation_slot_wait_seconds
            + cfg.validator_timeout_seconds
            + cfg.copy_allowance_seconds
            + 1
        )
        return datetime.now(timezone.utc) - timedelta(seconds=age)

    def test_stale_pending_row_does_not_block_a_repeat(self, engine, cfg):
        store(decision="pending", created_at=self.stale_moment(cfg))
        assert export._previous_export(record(), cfg) == (None, False)

    def test_recent_pending_row_blocks(self, engine, cfg):
        store(decision="pending")
        assert export._previous_export(record(), cfg)[1] is True

    def test_stale_pending_row_does_not_count(self, engine, cfg):
        store(decision="pending", size=90, created_at=self.stale_moment(cfg))
        export._reserve(record(size=50), cfg)  # 50 <= 100: the stale 90 is ignored
        with pytest.raises(QuotaExceededError):
            export._reserve(record(size=60), cfg)  # the new pending 50 counts


def test_reissue_lookup(engine, cfg):
    store(
        decision="allowed",
        export_bucket="exports",
        export_object="exports/x/m.pt",
        export_generation=3,
    )
    previous, in_progress = export._previous_export(record(), cfg)
    assert previous.export_object == "exports/x/m.pt" and not in_progress
    assert export._previous_export(record(generation=8), cfg) == (None, False)
