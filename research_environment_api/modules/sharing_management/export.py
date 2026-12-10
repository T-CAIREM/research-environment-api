"""Model-file export from a shared bucket.

The mirror image of the upload flow (``services.generate_signed_url``): the
same request shape and the same bucket-binding authorisation, plus format
validation. An approved file is copied into the export bucket, which
researchers cannot reach, and the user gets a short-lived signed GET link for
that copy. The bytes checked, the bytes kept and the bytes downloaded are the
same object version.

Every request that passes body validation leaves one record (database row and
one JSON log line). A link is returned only after its record is committed.

A repeat request for the same user, object and generation inside the limit
window returns a fresh link for the copy already made, without counting
against the volume limits again (decision "reissued").

Limits per window (MODEL_EXPORT_USER_LIMIT_WINDOW_SECONDS): volume and count
of exports per user, volume per source bucket (optional), refused requests
per user, and checks that did not finish per user.

MODEL_EXPORT_CONTENT_CHECKS chooses what the checks of a file's content do.
With ``advisory`` (the default) nothing about the file's content refuses a
request: the request is refused only for a file type that is not accepted, a
file over the size limit, a file that is not there, a bucket that is not a
platform shared bucket, a caller without access, and the per-user limits.
The checks' outcome is kept on the record for the staff member who reviews
the request (export_findings); the requester is not told it. ``enforce``
refuses on a finding; ``off`` runs no content check.

MODEL_EXPORT_ALLOWED_EXTENSIONS chooses which file types are accepted. Its
``*`` entry (export_config.ANY_TYPE) accepts every type, a file with no
extension included; a type no checker covers is then not checked, and its
record says so for the reviewer (export_findings.NO_CHECKER_FOR_TYPE). That
holds only while exports wait for staff release: with links issued at once,
such a type is refused, since nothing would have judged the file
(accepts_every_type).

A MODEL_EXPORT_* variable with a value its setting does not accept turns
export off (export_unavailable) until it is corrected; the error is logged.
"""

import json
import logging
import os
import re
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

from google.api_core import exceptions as google_exceptions
from sqlalchemy import and_, func, or_, text

from research_environment_api.modules.app import app
from research_environment_api.modules.identities import identity_key
from research_environment_api.modules.logger import logger
from research_environment_api.modules.sharing_management import (
    access,
    entities,
    export_config,
    export_findings,
    export_runner,
    export_slots,
    export_validators,
    models,
)
from research_environment_api.modules.sharing_management.enums import ExportDecision
from research_environment_api.modules.sharing_management.exceptions import (
    DependencyUnavailableError,
    ExportUnavailableError,
    FormatNotAllowedError,
    InsufficientPermissionsError,
    NotASharedBucketError,
    NotFoundError,
    QuotaExceededError,
    SharingError,
    SignatureMismatchError,
    TooLargeError,
    TooManyPendingError,
    UncheckedTypeNotHeldError,
    ValidationFailuresExceededError,
    ValidatorFailedError,
)

PENDING = ExportDecision.PENDING.value
EXPORT_PREFIX = "exports"

# One JSON object per line on stdout, so the container log becomes jsonPayload
# in Cloud Logging. Filter: jsonPayload.event="model_export".
export_log = logging.getLogger("research_environment_api.model_export")
if not export_log.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter("%(message)s"))
    export_log.addHandler(_handler)
    export_log.setLevel(logging.INFO)
    export_log.propagate = False

_warned_extensions: set = set()


def effective_extensions(cfg: export_config.ExportConfig) -> list[str]:
    """Extensions a checker covers: the configured ones that have a validator,
    in configured order, or every extension the validators cover where every
    file type is configured (export_config.ANY_TYPE, which is not itself an
    extension and is left out)."""
    if cfg.every_type_allowed:
        return list(
            dict.fromkeys(
                extension
                for validator in export_validators.VALIDATORS
                for extension in validator.extensions
            )
        )
    result = []
    for extension in cfg.configured_extensions:
        if export_validators.validator_for(extension) is None:
            if extension not in _warned_extensions:
                logger.warning(
                    "Export extension %s is configured but has no validator; ignored",
                    extension,
                )
                _warned_extensions.add(extension)
            continue
        result.append(extension)
    return result


def accepts_every_type(cfg: export_config.ExportConfig) -> bool:
    """Whether a file of any type is accepted, a type no checker covers
    included.

    Fail closed: that needs every file type configured
    (export_config.ANY_TYPE) *and* exports held for staff release, because a
    file nothing checked must not reach a link without a staff decision. With
    exports released at once, a type no checker covers is refused
    (UncheckedTypeNotHeldError) and export_config.load warns that ANY_TYPE has
    no effect."""
    return cfg.every_type_allowed and cfg.holds_for_release


def extension_of(object_name: str) -> str:
    return os.path.splitext(object_name.rsplit("/", 1)[-1])[1].lower()


def _load_config() -> export_config.ExportConfig:
    """The configuration, or ExportUnavailableError when a variable holds a
    value its setting does not accept."""
    try:
        return export_config.load()
    except export_config.ConfigurationError as error:
        logger.error("Export configuration: %s", error)
        raise ExportUnavailableError(detail=f"configuration: {error}")


def quick_exportability(object_name: str, size: Optional[int]):
    """(exportable, refusal code) from the extension and size only, for the
    listing. The export endpoint runs the full check."""
    try:
        cfg = _load_config()
    except ExportUnavailableError:
        return False, ExportUnavailableError.code
    if not cfg.enabled:
        return False, ExportUnavailableError.code
    if not accepts_every_type(cfg):
        if extension_of(object_name) not in effective_extensions(cfg):
            return False, FormatNotAllowedError.code
    if not size or size <= 0:
        return False, SignatureMismatchError.code
    if size > cfg.size_cap:
        return False, TooLargeError.code
    return True, None


def export_settings() -> dict:
    try:
        cfg = _load_config()
    except ExportUnavailableError:
        # Settings that do not load: export is off and nothing is offered.
        return {
            "enabled": False,
            "allowed_extensions": [],
            "checked_extensions": [],
            "every_type_accepted": False,
            "max_bytes": 0,
            "link_expiry_seconds": 0,
            "release_mode": None,
        }
    checked = effective_extensions(cfg)
    return {
        "enabled": cfg.enabled,
        # Kept as it has always been: the types a client that knows only this
        # field may offer. It never widens, so such a client offers no file
        # whose type nothing checked.
        "allowed_extensions": checked,
        # The types an automatic content check covers.
        "checked_extensions": checked,
        # Every file type is accepted, those no check covers included.
        "every_type_accepted": accepts_every_type(cfg),
        "max_bytes": cfg.size_cap,
        "link_expiry_seconds": cfg.link_seconds,
        "release_mode": cfg.release_mode,
    }


@dataclass
class _Record:
    export_id: uuid.UUID
    user_email: str
    bucket_name: str
    object_name: str
    caller: Optional[str] = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    object_generation: Optional[int] = None
    size_bytes: Optional[int] = None
    crc32c: Optional[str] = None
    md5_hash: Optional[str] = None
    content_type: Optional[str] = None
    extension: Optional[str] = None
    format: Optional[str] = None
    user_role: Optional[str] = None
    decision: str = PENDING
    reason: Optional[str] = None
    detail: Optional[str] = None
    content_check: Optional[str] = None
    check_mode: Optional[str] = None
    check_finding: Optional[str] = None
    check_detail: Optional[str] = None
    export_bucket: Optional[str] = None
    export_object: Optional[str] = None
    export_generation: Optional[int] = None
    link_expires_at: Optional[datetime] = None
    project_number: Optional[str] = None
    check_summary: Optional[str] = None
    hold_expires_at: Optional[datetime] = None

    COLUMNS = (
        "user_email",
        "caller",
        "bucket_name",
        "object_name",
        "object_generation",
        "size_bytes",
        "crc32c",
        "md5_hash",
        "content_type",
        "extension",
        "format",
        "user_role",
        "decision",
        "reason",
        "detail",
        "content_check",
        "check_mode",
        "check_finding",
        "check_detail",
        "export_bucket",
        "export_object",
        "export_generation",
        "link_expires_at",
        "project_number",
        "check_summary",
        "hold_expires_at",
    )

    def columns(self) -> dict:
        values = {name: getattr(self, name) for name in self.COLUMNS}
        values["user_key"] = identity_key(self.user_email)
        return values

    def log_payload(self) -> dict:
        payload = {"event": "model_export", "export_id": str(self.export_id)}
        payload["created_at"] = self.created_at.isoformat()
        for name in self.COLUMNS:
            value = getattr(self, name)
            payload[name] = value.isoformat() if isinstance(value, datetime) else value
        return payload


# --------------------------------------------------------------------------
# Records and the per-user limit
# --------------------------------------------------------------------------


REISSUED = ExportDecision.REISSUED.value
# The refusal budget counts findings about the request or the file.
COUNTED_REFUSALS = (
    "format_not_allowed",
    # A refused file type too: every file type is configured but exports are
    # not held for release (UncheckedTypeNotHeldError).
    UncheckedTypeNotHeldError.record_reason,
    "signature_mismatch",
    "content_refused",
    "too_large",
    "not_found",
    "not_authorized",
    "not_a_shared_bucket",
)
# Refusals only the content checks produce: counted while they are enforced
# and not otherwise, since no request can then be refused for one. The
# signature-mismatch refusals that remain (an empty file, a stored content
# encoding) are about the object, not its content, and stay counted.
CONTENT_REFUSALS = ("content_refused",)
# The failure budget counts checks that did not finish (ValidatorFailedError):
# stored with this reason, answered to the user as not_checkable.
VALIDATOR_FAILURE = ValidatorFailedError.record_reason


class RecordNotStoredError(Exception):
    pass


def user_filter(user_email: str):
    """The rows of the same user under the identity rule: by the stored
    identity key, or by the address (case aside) for rows stored without
    one."""
    return or_(
        models.ExportRecord.user_key == identity_key(user_email),
        and_(
            models.ExportRecord.user_key.is_(None),
            func.lower(models.ExportRecord.user_email)
            == str(user_email or "").strip().lower(),
        ),
    )


def _store_final(record: _Record, required: bool = False):
    """Insert or update the record's row, then log it. With ``required`` a
    failed write raises RecordNotStoredError and nothing is logged as done."""
    try:
        with app.database_session() as session:
            with session.begin():
                row = session.get(models.ExportRecord, record.export_id)
                if row is None:
                    row = models.ExportRecord(
                        id=record.export_id, created_at=record.created_at
                    )
                    session.add(row)
                if row.decision != record.decision:
                    row.state_changed_at = datetime.now(timezone.utc)
                for name, value in record.columns().items():
                    setattr(row, name, value)
    except Exception:
        logger.exception("Could not store export record %s", record.export_id)
        if required:
            raise RecordNotStoredError
    export_log.info(json.dumps(record.log_payload(), default=str))


def _window_start(record: _Record, cfg) -> datetime:
    return record.created_at - timedelta(seconds=cfg.user_limit_window_seconds)


def _stale_before(record: _Record, cfg) -> datetime:
    """A pending row older than this was left by a request that cannot still
    be running (slot wait + validation timeout + copy allowance): it does not
    block a repeat or count towards the limits."""
    return record.created_at - timedelta(
        seconds=cfg.validation_slot_wait_seconds
        + cfg.validator_timeout_seconds
        + cfg.copy_seconds
    )


def _counted(record: _Record, cfg):
    """Rows that count towards the volume limits: allowed and released, held
    rows inside their hold, and pending rows that are not stale."""
    return or_(
        models.ExportRecord.decision.in_(
            [ExportDecision.ALLOWED.value, ExportDecision.RELEASED.value]
        ),
        and_(
            models.ExportRecord.decision == ExportDecision.PENDING_RELEASE.value,
            models.ExportRecord.hold_expires_at > record.created_at,
        ),
        and_(
            models.ExportRecord.decision == PENDING,
            models.ExportRecord.created_at >= _stale_before(record, cfg),
        ),
    )


def _held(record: _Record, cfg):
    """Requests of the user waiting for review, or still being checked."""
    return or_(
        and_(
            models.ExportRecord.decision == ExportDecision.PENDING_RELEASE.value,
            models.ExportRecord.hold_expires_at > record.created_at,
        ),
        and_(
            models.ExportRecord.decision == PENDING,
            models.ExportRecord.created_at >= _stale_before(record, cfg),
        ),
    )


def _lock(session, key: str):
    if session.get_bind().dialect.name == "postgresql":
        session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": key}
        )


def counted_refusals(cfg) -> tuple:
    """The refusals the budget counts: everything the request can still be
    refused for."""
    if cfg.content_checks_enforced:
        return COUNTED_REFUSALS
    return tuple(r for r in COUNTED_REFUSALS if r not in CONTENT_REFUSALS)


def _check_refusal_budget(record: _Record, cfg):
    if cfg.user_refusal_limit <= 0:
        return
    with app.database_session() as session:
        refusals = (
            session.query(func.count(models.ExportRecord.id))
            .filter(
                user_filter(record.user_email),
                models.ExportRecord.decision == ExportDecision.REFUSED.value,
                models.ExportRecord.reason.in_(counted_refusals(cfg)),
                models.ExportRecord.created_at >= _window_start(record, cfg),
            )
            .scalar()
        )
    if refusals >= cfg.user_refusal_limit:
        raise QuotaExceededError(
            "Too many refused export requests; try again later.",
            detail=f"refusal budget: {refusals} refused in the window",
            retry_after_seconds=cfg.user_limit_window_seconds,
        )


def _check_failure_budget(record: _Record, cfg):
    """Refuse while the user has ``validator_failure_limit`` checks in the
    window that ran out of time or memory or ended without a result. Only
    where the content checks are enforced: elsewhere a check that does not
    finish refuses nothing, so there is nothing to count."""
    if cfg.validator_failure_limit <= 0 or not cfg.content_checks_enforced:
        return
    with app.database_session() as session:
        failures, oldest = (
            session.query(
                func.count(models.ExportRecord.id),
                func.min(models.ExportRecord.created_at),
            )
            .filter(
                user_filter(record.user_email),
                models.ExportRecord.decision == ExportDecision.REFUSED.value,
                models.ExportRecord.reason == VALIDATOR_FAILURE,
                models.ExportRecord.created_at >= _window_start(record, cfg),
            )
            .one()
        )
    if failures >= cfg.validator_failure_limit:
        retry_after = cfg.user_limit_window_seconds
        if oldest is not None:
            leaves_window = _aware(oldest) + timedelta(
                seconds=cfg.user_limit_window_seconds
            )
            retry_after = max(
                1, int((leaves_window - record.created_at).total_seconds())
            )
        raise ValidationFailuresExceededError(
            detail=f"failure budget: {failures} unfinished checks in the window",
            retry_after_seconds=retry_after,
        )


def _previous_export(record: _Record, cfg):
    """The latest allowed or reissued export of the same object version by the
    same user inside the window, and whether one is still in progress."""
    with app.database_session() as session:
        rows = (
            session.query(models.ExportRecord)
            .filter(
                user_filter(record.user_email),
                models.ExportRecord.bucket_name == record.bucket_name,
                models.ExportRecord.object_name == record.object_name,
                models.ExportRecord.object_generation == record.object_generation,
                models.ExportRecord.decision.in_(
                    [ExportDecision.ALLOWED.value, REISSUED, PENDING]
                ),
                models.ExportRecord.created_at >= _window_start(record, cfg),
            )
            .order_by(models.ExportRecord.created_at.desc())
            .all()
        )
        session.expunge_all()
    done = next(
        (
            r
            for r in rows
            if r.decision != PENDING and r.export_object and r.export_generation
        ),
        None,
    )
    stale = _stale_before(record, cfg)
    in_progress = any(
        r.decision == PENDING and _aware(r.created_at) >= stale for r in rows
    )
    return done, in_progress


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _reserve(record: _Record, cfg: export_config.ExportConfig):
    """Check the per-user limit and, if it allows the request, insert the
    record as pending so concurrent requests by the same user see it.
    Serialised per user with a transaction-level advisory lock. While exports
    are held, a request of the same user for the same object generation that
    is being checked, held, released or denied is returned instead (nothing
    is inserted)."""
    window_start = _window_start(record, cfg)
    with app.database_session() as session:
        with session.begin():
            # Locks in a fixed order (user, then bucket): no deadlocks.
            _lock(session, f"model_export:{identity_key(record.user_email)}")
            if cfg.holds_for_release:
                from research_environment_api.modules.sharing_management import (
                    export_release,
                )

                existing = export_release.matching_request(session, record, cfg)
                if existing is not None:
                    session.expunge(existing)
                    return existing
            if cfg.bucket_limit_bytes > 0:
                _lock(session, f"model_export_bucket:{record.bucket_name}")
                bucket_bytes = (
                    session.query(
                        func.coalesce(func.sum(models.ExportRecord.size_bytes), 0)
                    )
                    .filter(
                        models.ExportRecord.bucket_name == record.bucket_name,
                        _counted(record, cfg),
                        models.ExportRecord.created_at >= window_start,
                    )
                    .scalar()
                )
                if bucket_bytes + (record.size_bytes or 0) > cfg.bucket_limit_bytes:
                    raise QuotaExceededError(
                        "The export limit for this bucket has been reached; try again later.",
                        detail=f"bucket window use {bucket_bytes} bytes",
                        retry_after_seconds=cfg.user_limit_window_seconds,
                    )
            used_bytes, used_count, oldest = (
                session.query(
                    func.coalesce(func.sum(models.ExportRecord.size_bytes), 0),
                    func.count(models.ExportRecord.id),
                    func.min(models.ExportRecord.created_at),
                )
                .filter(
                    user_filter(record.user_email),
                    _counted(record, cfg),
                    models.ExportRecord.created_at >= window_start,
                )
                .one()
            )
            over_bytes = (
                cfg.user_volume_limit > 0
                and used_bytes + (record.size_bytes or 0) > cfg.user_volume_limit
            )
            over_count = (
                cfg.user_limit_count > 0 and used_count + 1 > cfg.user_limit_count
            )
            if over_bytes or over_count:
                retry_after = cfg.user_limit_window_seconds
                if oldest is not None:
                    if oldest.tzinfo is None:
                        oldest = oldest.replace(tzinfo=timezone.utc)
                    retry_after = max(
                        1,
                        int(
                            (
                                oldest
                                + timedelta(seconds=cfg.user_limit_window_seconds)
                                - record.created_at
                            ).total_seconds()
                        ),
                    )
                raise QuotaExceededError(
                    detail=(f"window use {used_bytes} bytes / {used_count} exports"),
                    retry_after_seconds=retry_after,
                )
            if cfg.holds_for_release and cfg.max_pending_per_user > 0:
                held = (
                    session.query(func.count(models.ExportRecord.id))
                    .filter(
                        user_filter(record.user_email),
                        _held(record, cfg),
                    )
                    .scalar()
                )
                if held >= cfg.max_pending_per_user:
                    raise TooManyPendingError(detail=f"{held} requests held")
            row = models.ExportRecord(
                id=record.export_id,
                created_at=record.created_at,
                state_changed_at=record.created_at,
            )
            for name, value in record.columns().items():
                setattr(row, name, value)
            session.add(row)
    return None


# --------------------------------------------------------------------------
# Export
# --------------------------------------------------------------------------


def _attachment_disposition(filename: str) -> str:
    ascii_name = re.sub(r"[^A-Za-z0-9._ -]", "_", filename) or "download"
    from urllib.parse import quote

    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"


def _read_range_for(blob, generation: int):
    def read_range(start: int, end: int) -> bytes:
        try:
            return blob.download_as_bytes(
                start=start,
                end=end,
                raw_download=True,
                if_generation_match=generation,
                checksum=None,
            )
        except google_exceptions.PreconditionFailed:
            raise NotFoundError(
                "The file changed while it was being checked; refresh and try again.",
                detail="generation changed during the check",
            )

    return read_range


def _sign(copy_blob, filename: str, generation: int, cfg) -> tuple:
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=cfg.link_expiry_seconds)
    signed_url = copy_blob.generate_signed_url(
        version="v4",
        method="GET",
        expiration=timedelta(seconds=cfg.link_expiry_seconds),
        response_disposition=_attachment_disposition(filename),
        response_type="application/octet-stream",
        generation=generation,
    )
    return signed_url, expires_at


def _project_number(bucket) -> Optional[str]:
    number = getattr(bucket, "project_number", None)
    return str(number) if isinstance(number, int) or str(number).isdigit() else None


def _payload(record: _Record, signed_url: str, cfg) -> dict:
    return {
        "state": record.decision,
        "export_id": str(record.export_id),
        "signed_url": signed_url,
        "expires_at": record.link_expires_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expires_in": cfg.link_expiry_seconds,
        "filename": record.object_name.rsplit("/", 1)[-1],
        "size": record.size_bytes,
        "format": record.format,
        "crc32c": record.crc32c,
        "md5_hash": record.md5_hash,
    }


def _commit_allowed(record: _Record):
    try:
        _store_final(record, required=True)
    except RecordNotStoredError:
        raise ExportUnavailableError(detail="record not stored; link withheld")


def _reissue(previous, record: _Record, cfg) -> Optional[dict]:
    """A fresh link for an existing copy, or None if the copy is gone."""
    export_bucket = app.config.google_cloud_storage_client.bucket(
        previous.export_bucket
    )
    copy = export_bucket.get_blob(
        previous.export_object, generation=previous.export_generation
    )
    if copy is None:
        return None
    filename = record.object_name.rsplit("/", 1)[-1]
    signed_url, expires_at = _sign(copy, filename, previous.export_generation, cfg)
    record.decision = REISSUED
    record.format = previous.format
    record.content_check = previous.content_check
    record.check_mode = previous.check_mode
    record.check_finding = previous.check_finding
    record.check_detail = previous.check_detail
    record.detail = f"repeat of {previous.id}"
    record.export_bucket = previous.export_bucket
    record.export_object = previous.export_object
    record.export_generation = previous.export_generation
    record.link_expires_at = expires_at
    _commit_allowed(record)
    return _payload(record, signed_url, cfg)


def copy_name(record: _Record) -> str:
    """The audit copy's object name: fixed by the record, so a repeated copy
    of the same request names the same object."""
    filename = record.object_name.rsplit("/", 1)[-1]
    day = record.created_at.strftime("%Y/%m/%d")
    return f"{EXPORT_PREFIX}/{day}/{record.export_id}/{filename}"


def copy_metadata(record: _Record) -> dict:
    """Object metadata of the audit copy: identifiers only (the record holds
    the requester and the source)."""
    return {
        "export_id": str(record.export_id),
        "source_generation": str(record.object_generation),
        "source_crc32c": record.crc32c or "",
        "format": record.format or "",
    }


def _copy_to_export_bucket(source_blob, record: _Record, cfg) -> object:
    """Copy the checked object version into the export bucket. ``cfg`` may be
    None when the record already names the export bucket (the held copy made
    by the background task); the record's bucket is preferred either way."""
    storage_client = app.config.google_cloud_storage_client
    bucket_name = record.export_bucket or (cfg.bucket if cfg is not None else "")
    if not bucket_name:
        raise ExportUnavailableError(detail="no export bucket")
    export_bucket = storage_client.bucket(bucket_name)
    destination = export_bucket.blob(copy_name(record))
    destination.content_type = "application/octet-stream"
    destination.metadata = copy_metadata(record)
    token = None
    while True:
        # Large or cross-region copies take several calls.
        token, _done, _total = destination.rewrite(
            source_blob,
            token=token,
            if_generation_match=0,
            if_source_generation_match=record.object_generation,
        )
        if token is None:
            break
    if record.crc32c and destination.crc32c and destination.crc32c != record.crc32c:
        raise ExportUnavailableError(detail="copy checksum differs from the source")
    return destination


def _run_content_check(record: _Record, blob, cfg, validator):
    """Run the checks of the file's content and keep their outcome on the
    record.

    Where they are enforced the refusal is raised, as before. Where they are
    advisory nothing is refused: a pass, a finding, a file the checks cannot
    read, a check that did not finish and a check that failed are all kept on
    the record for the reviewer and the request goes on. ``off`` runs no
    check. The bound on the check's time is the same in every mode.

    ``validator`` is None for a file type no checker covers, which is accepted
    only where every file type is configured and exports are held for staff
    release (accepts_every_type). There is nothing to run, so the record says
    so and the reviewer is told that the judgement is theirs alone; the
    request is held like any other."""
    record.check_mode = cfg.content_checks
    if validator is None:
        record.content_check = export_validators.ContentCheck.NOT_CHECKED
        record.check_finding = export_findings.NO_CHECKER_FOR_TYPE
        return
    if not cfg.content_checks_run:
        record.content_check = export_validators.ContentCheck.NOT_CHECKED
        record.check_finding = export_findings.NOT_CHECKED
        return
    try:
        result = export_runner.run_validator(
            record.extension,
            blob.size,
            _read_range_for(blob, blob.generation),
            export_config.validator_limits(cfg),
            cfg.validator_memory_bytes,
            cfg.validation_timeout_seconds,
            isolate=cfg.validator_isolation,
        )
    except SharingError as error:
        if cfg.content_checks_enforced or getattr(error, "code", None) == "not_found":
            # not_found is the object changing under the check, not a finding.
            raise
        finding, detail = export_findings.finding_for(error)
        record.content_check = export_validators.ContentCheck.FINDING
        record.check_finding = finding
        record.check_detail = (detail or "")[:500] or None
        return
    except Exception as error:
        # The check path itself failed: the request still ends held, with
        # "could not be checked" for the reviewer.
        if cfg.content_checks_enforced:
            raise
        logger.exception("Export check failed for %s", record.export_id)
        record.content_check = export_validators.ContentCheck.FINDING
        record.check_finding = export_findings.NOT_CHECKABLE
        record.check_detail = f"the check failed: {type(error).__name__}"
        return
    record.content_check = result.content_check
    record.check_finding = export_findings.PASSED
    if result.summary is not None:
        record.check_summary = json.dumps(result.summary)


def export_object(request: entities.ExportSharedBucketObject) -> dict:
    """Run the export. Returns the success payload or raises a SharingError
    (with ``export_id`` set in its ``extra``). The link is returned only after
    the record is committed."""
    record = _Record(
        export_id=uuid.uuid4(),
        user_email=request.user_email,
        bucket_name=request.bucket_name,
        object_name=request.full_path,
        caller=request.caller,
        extension=extension_of(request.full_path),
    )
    # With export off or its settings invalid nothing is checked and no
    # record is written.
    cfg = _load_config()
    if not cfg.enabled:
        raise ExportUnavailableError(detail=cfg.disabled_reason)
    try:
        _check_refusal_budget(record, cfg)
        _check_failure_budget(record, cfg)

        storage_client = app.config.google_cloud_storage_client
        try:
            bucket = storage_client.get_bucket(request.bucket_name)
        except google_exceptions.NotFound:
            raise NotFoundError("The bucket does not exist.")
        # A bucket this service cannot read is not one of its shared buckets,
        # and the answer must not say whether the name exists. A 403 that is
        # one of object storage's usage limits is not an answer about the
        # bucket, and must not be charged to the user's refusal budget.
        except google_exceptions.Forbidden as error:
            if access.storage_usage_limit(error):
                raise DependencyUnavailableError(detail="storage usage limit")
            raise NotFoundError("The bucket does not exist.")
        if not access.is_platform_shared_bucket(bucket):
            raise NotASharedBucketError(
                "Files can only be exported from shared buckets."
            )
        role = access.user_role(
            bucket, access.bucket_bindings(bucket), request.user_email
        )
        if role is None:
            raise InsufficientPermissionsError
        record.user_role = role.value

        if not request.full_path or request.full_path.endswith("/"):
            raise NotFoundError("Only files can be exported.", detail="directory")
        blob = bucket.get_blob(request.full_path)
        if blob is None:
            raise NotFoundError("The file does not exist.")
        record.object_generation = blob.generation
        record.size_bytes = blob.size
        record.crc32c = blob.crc32c
        record.md5_hash = blob.md5_hash
        record.content_type = blob.content_type
        if request.generation is not None and request.generation != blob.generation:
            raise NotFoundError(
                "The file has changed since it was listed; refresh and try again.",
                detail="generation differs from the listing",
            )

        checked_extensions = effective_extensions(cfg)
        validator = (
            export_validators.validator_for(record.extension)
            if record.extension in checked_extensions
            else None
        )
        if validator is None and not accepts_every_type(cfg):
            if cfg.every_type_allowed:
                # Configured to accept every type, but exports are not held:
                # a file nothing checked would be given a link with no staff
                # decision behind it.
                raise UncheckedTypeNotHeldError(
                    detail=(
                        f"{record.extension or '(no extension)'} has no checker "
                        f"and exports are not held for release"
                    )
                )
            allowed = ", ".join(checked_extensions)
            raise FormatNotAllowedError(
                f"Files of type {record.extension or '(none)'} cannot be "
                f"exported. Accepted: {allowed}."
            )
        # A file type no checker covers keeps no format: nothing identified it.
        record.format = validator.name if validator is not None else None
        if not blob.size:
            raise SignatureMismatchError("The file is empty.", detail="empty file")
        if blob.size > cfg.size_cap:
            raise TooLargeError(
                f"The file is larger than the export limit "
                f"({cfg.size_cap / 1024**3:.3g} GiB)."
            )
        if blob.content_encoding:
            raise SignatureMismatchError(
                "Files stored with a content encoding cannot be exported.",
                detail=f"content-encoding {blob.content_encoding}",
            )

        record.project_number = _project_number(bucket)
        previous, in_progress = _previous_export(record, cfg)
        if cfg.holds_for_release:
            from research_environment_api.modules.sharing_management import (
                export_release,
            )

            existing = export_release.existing_request(record, cfg)
            if existing is not None:
                return export_release.existing_payload(existing)
            previous = None
        if previous is not None:
            payload = _reissue(previous, record, cfg)
            if payload is not None:
                return payload
        elif in_progress:
            raise ExportUnavailableError(
                "This file is already being prepared for download; try again shortly.",
                detail="export of this file version in progress",
                retry_after_seconds=30,
            )

        # One of a few pod-wide slots is held while the file is checked; a
        # request that gets none in time is refused export_busy before any
        # quota is reserved.
        with export_slots.validation_slot(
            cfg.validation_slots,
            cfg.validation_slot_wait_seconds,
            cfg.validation_lock_dir,
        ):
            existing = _reserve(record, cfg)
            if existing is not None:
                from research_environment_api.modules.sharing_management import (
                    export_release,
                )

                return export_release.existing_payload(existing)
            _run_content_check(record, blob, cfg, validator)

        if cfg.holds_for_release:
            # The audit copy of a held export is made by a background task;
            # the request returns while the record is still being checked.
            from research_environment_api.modules.sharing_management import (
                export_release,
            )

            return export_release.start_copy(record, cfg)

        try:
            copy = _copy_to_export_bucket(blob, record, cfg)
            signed_url, expires_at = _sign(
                copy, record.object_name.rsplit("/", 1)[-1], copy.generation, cfg
            )
        except google_exceptions.PreconditionFailed:
            raise NotFoundError(
                "The file changed while it was being exported; refresh and try again.",
                detail="generation changed during the copy",
            )
        except google_exceptions.GoogleAPIError as error:
            logger.exception("Export copy or signing failed for %s", record.export_id)
            raise ExportUnavailableError(detail=f"copy failed: {type(error).__name__}")

        record.decision = ExportDecision.ALLOWED.value
        record.export_bucket = cfg.bucket
        record.export_object = copy.name
        record.export_generation = copy.generation
        record.link_expires_at = expires_at
        _commit_allowed(record)
        return _payload(record, signed_url, cfg)
    except SharingError as error:
        if getattr(error, "about_an_earlier_request", False):
            # Answered from an existing record: no new record.
            raise
        record.decision = ExportDecision.REFUSED.value
        record.reason = getattr(error, "record_reason", error.code)
        record.detail = (error.extra.pop("detail", None) or error.message)[:500]
        if error.code == "content_refused":
            record.content_check = export_validators.ContentCheck.REFUSED
        _store_final(record)
        error.extra["export_id"] = str(record.export_id)
        raise
    except Exception as error:
        record.decision = ExportDecision.REFUSED.value
        record.reason = ExportUnavailableError.code
        record.detail = f"unexpected error: {type(error).__name__}"
        _store_final(record)
        logger.exception("Export %s failed", record.export_id)
        raise ExportUnavailableError(export_id=str(record.export_id))
