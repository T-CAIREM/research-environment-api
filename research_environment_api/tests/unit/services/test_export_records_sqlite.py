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
    ValidationFailuresExceededError,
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
    for name in (
        "MODEL_EXPORT_USER_LIMIT_BYTES",
        "MODEL_EXPORT_USER_REFUSAL_LIMIT",
        "MODEL_EXPORT_VALIDATOR_FAILURE_LIMIT",
    ):
        monkeypatch.delenv(name, raising=False)
    return replace(
        export_config.load(),
        user_limit_bytes=100,
        user_limit_count=0,
        user_refusal_limit=2,
        validator_failure_limit=2,
        validation_slot_wait_seconds=5,
        validator_timeout_seconds=60,
        copy_allowance_seconds=600,
        release_mode="auto",
        # The budgets below are those of the enforced checks; the advisory
        # ones are in TestAdvisoryBudgets.
        content_checks="enforce",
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
        [
            "not_checkable",
            "quota_exceeded",
            "export_unavailable",
            "export_busy",
            "validator_failed",
            "validation_failures_exceeded",
        ],
    )
    def test_budget_counts_findings_only(self, engine, cfg, reason):
        for _ in range(3):
            store(decision="refused", reason=reason)
        export._check_refusal_budget(record(), cfg)

    @pytest.mark.parametrize("reason", export.COUNTED_REFUSALS)
    def test_findings_count(self, engine, cfg, reason):
        store(decision="refused", reason=reason)
        store(decision="refused", reason=reason)
        with pytest.raises(QuotaExceededError):
            export._check_refusal_budget(record(), cfg)


class TestFailureBudget:
    """Checks that did not finish (stored reason validator_failed) are counted
    per user per window, apart from the refusal budget."""

    def fail(self, **fields):
        store(decision="refused", reason=export.VALIDATOR_FAILURE, **fields)

    def test_default_is_two_per_window(self, cfg):
        assert export_config.load().validator_failure_limit == 2

    def test_limit_reached(self, engine, cfg):
        self.fail()
        export._check_failure_budget(record(), cfg)
        self.fail()
        with pytest.raises(ValidationFailuresExceededError) as error:
            export._check_failure_budget(record(), cfg)
        assert error.value.status == 429
        assert error.value.code == "validation_failures_exceeded"
        # The refusal budget is separate.
        export._check_refusal_budget(record(), cfg)

    @pytest.mark.parametrize(
        "reason", ["not_checkable", "content_refused", "signature_mismatch"]
    )
    def test_counts_only_validator_failures(self, engine, cfg, reason):
        for _ in range(3):
            store(decision="refused", reason=reason)
        export._check_failure_budget(record(), cfg)

    def test_per_user(self, engine, cfg):
        self.fail(user_email="someone-else@example.org")
        self.fail(user_email="someone-else@example.org")
        export._check_failure_budget(record(), cfg)

    def test_window(self, engine, cfg):
        now = datetime.now(timezone.utc)
        outside = now - timedelta(seconds=cfg.user_limit_window_seconds + 60)
        self.fail(created_at=outside)
        self.fail(created_at=outside)
        export._check_failure_budget(record(), cfg)
        # Retry once the older of the two failures in the window has left it.
        self.fail(
            created_at=now - timedelta(seconds=cfg.user_limit_window_seconds - 300)
        )
        self.fail(created_at=now - timedelta(seconds=10))
        with pytest.raises(ValidationFailuresExceededError) as error:
            export._check_failure_budget(record(), cfg)
        assert 290 <= error.value.extra["retry_after_seconds"] <= 300

    def test_zero_is_no_limit(self, engine, cfg):
        for _ in range(5):
            self.fail()
        export._check_failure_budget(record(), replace(cfg, validator_failure_limit=0))

    def test_failure_budget_exceeded_rows_are_not_failures(self, engine, cfg):
        """The 429 answers themselves leave the count where it is."""
        self.fail()
        for _ in range(3):
            store(decision="refused", reason="validation_failures_exceeded")
        export._check_failure_budget(record(), cfg)


class TestAdvisoryBudgets:
    """Where the content checks do not refuse, neither budget counts what
    they would have refused; what can still be refused still counts.

    These modes only load with exports held for release (test_export_config),
    which is what ``light`` here is."""

    @staticmethod
    def light(cfg, mode):
        return replace(cfg, content_checks=mode, release_mode="hold_all")

    @pytest.mark.parametrize("mode", ["advisory", "off"])
    def test_content_refusals_do_not_count(self, engine, cfg, mode):
        light = self.light(cfg, mode)
        for _ in range(5):
            store(decision="refused", reason="content_refused")
        export._check_refusal_budget(record(), light)
        assert "content_refused" not in export.counted_refusals(light)

    @pytest.mark.parametrize("mode", ["advisory", "off"])
    @pytest.mark.parametrize(
        "reason", ["format_not_allowed", "too_large", "not_found", "not_authorized"]
    )
    def test_other_refusals_still_count(self, engine, cfg, mode, reason):
        light = self.light(cfg, mode)
        store(decision="refused", reason=reason)
        store(decision="refused", reason=reason)
        with pytest.raises(QuotaExceededError):
            export._check_refusal_budget(record(), light)

    @pytest.mark.parametrize("mode", ["advisory", "off"])
    def test_failure_budget_does_not_apply(self, engine, cfg, mode):
        for _ in range(5):
            store(decision="refused", reason=export.VALIDATOR_FAILURE)
        export._check_failure_budget(record(), self.light(cfg, mode))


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


class TestOneUserTwoSpellings:
    """Per-user lookups match the identity key stored on each record, so two
    spellings of one address share every limit."""

    SPELLED = "User@Example.ORG"

    def test_identity_key_is_stored(self, engine, cfg):
        store(user_email=self.SPELLED)
        with Session(engine) as session:
            assert session.query(models.ExportRecord).one().user_key == "user"

    def test_refusal_budget(self, engine, cfg):
        store(decision="refused", reason="format_not_allowed")
        store(decision="refused", reason="format_not_allowed", user_email=self.SPELLED)
        with pytest.raises(QuotaExceededError):
            export._check_refusal_budget(record(user_email=" user@example.org"), cfg)

    def test_failure_budget(self, engine, cfg):
        store(decision="refused", reason=export.VALIDATOR_FAILURE)
        store(
            decision="refused",
            reason=export.VALIDATOR_FAILURE,
            user_email=self.SPELLED,
        )
        with pytest.raises(ValidationFailuresExceededError):
            export._check_failure_budget(record(), cfg)

    def test_volume(self, engine, cfg):
        store(decision="allowed", size=60, user_email=self.SPELLED)
        with pytest.raises(QuotaExceededError):
            export._reserve(record(size=60), cfg)

    def test_count(self, engine, cfg):
        cfg = replace(cfg, user_limit_bytes=0, user_limit_count=1)
        store(decision="allowed", user_email=self.SPELLED)
        with pytest.raises(QuotaExceededError):
            export._reserve(record(), cfg)

    def test_previous_export(self, engine, cfg):
        store(
            decision="allowed",
            user_email=self.SPELLED,
            export_bucket="exports",
            export_object="exports/x/m.pt",
            export_generation=3,
        )
        previous, _ = export._previous_export(record(), cfg)
        assert previous is not None and previous.export_object == "exports/x/m.pt"

    def test_rows_stored_without_a_key_match_by_address(self, engine, cfg):
        store(decision="refused", reason="format_not_allowed", user_email=self.SPELLED)
        store(decision="refused", reason="format_not_allowed")
        with Session(engine) as session, session.begin():
            for row in session.query(models.ExportRecord):
                row.user_key = None
        with pytest.raises(QuotaExceededError):
            export._check_refusal_budget(record(), cfg)

    def test_other_users_do_not_count(self, engine, cfg):
        store(decision="allowed", size=60, user_email="user@elsewhere.org")
        store(decision="allowed", size=60, user_email="someone@example.org")
        export._reserve(record(size=60), cfg)
