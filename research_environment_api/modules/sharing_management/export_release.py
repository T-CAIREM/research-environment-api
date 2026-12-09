"""Exports held for staff release.

With MODEL_EXPORT_RELEASE_MODE=hold_all (the default) an export that passes
every check is not given a link. A background task (copy_held_export, on the
MODEL_EXPORT_COPY_QUEUE queue) copies the exact object generation that was
checked into the export bucket (the audit copy) while the record is
``checking``; then the record waits as ``pending_release``. A staff member
listed in MODEL_EXPORT_STAFF releases or denies it; after release the
requester asks for a short-lived link to the audit copy, and their access to
the shared bucket and the source object's generation are checked again at
that moment. A request nobody reviews expires after
MODEL_EXPORT_RELEASE_HOLD_SECONDS; a released request can obtain links for
MODEL_EXPORT_RELEASED_LINK_WINDOW_SECONDS (the window bounds when a link is
issued; a link works for its own lifetime, MODEL_EXPORT_HELD_LINK_SECONDS,
even past the window's end).

The copy is idempotent: the copy's name is fixed by the record, and a copy
already in place for the record (its metadata names the record and the
checked generation) is taken as done. Every state change of a record is a
compare-and-set under a row lock. A ``checking`` record whose copy has not
finished within MODEL_EXPORT_HELD_COPY_ALLOWANCE_SECONDS is queued once more,
then refused ``copy_not_completed``; a record that never got a check result
(its request ended during the check) is refused ``check_did_not_finish``. A
copy that finishes after its record was refused is kept on the record and
recorded as ``copy_unattached``.

Every staff action, inspection link, link issued after release, expiry,
re-queue, copy failure, unattached copy and unfinished check is a row in
sharing_export_actions. Every state
change is one log line with event ``model_export_release`` (transition,
export id, project number). A link issued for a released request is one such
line too (transition ``link_issued``, with the requester's identity key as
the records hold it, the generation the link is for and when it expires); the
link itself is never logged.
"""

import base64
import functools
import json
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from os import environ
from typing import Optional

from google.api_core import exceptions as google_exceptions
from sqlalchemy import and_, func, or_
from sqlalchemy.exc import SQLAlchemyError

from research_environment_api.modules.app import app
from research_environment_api.modules.identities import identity_key, same_identity
from research_environment_api.modules.logger import logger
from research_environment_api.modules.sharing_management import (
    access,
    export,
    export_config,
    export_findings,
    models,
)
from research_environment_api.modules.sharing_management.enums import (
    DenyReason,
    ExportAction,
    ExportDecision,
)
from research_environment_api.modules.sharing_management.exceptions import (
    CopyDeletedError,
    DependencyUnavailableError,
    ExportDeniedError,
    ExportNotReleasedError,
    ExportUnavailableError,
    InsufficientPermissionsError,
    InvalidDenyReasonError,
    NotASharedBucketError,
    NotFoundError,
    NotInspectableError,
    NotPendingError,
    NotStaffError,
    ObjectChangedError,
    SelfReleaseError,
    StaffEmailRequiredError,
)

CHECKING = "checking"
PENDING = export.PENDING
PENDING_RELEASE = ExportDecision.PENDING_RELEASE.value
RELEASED = ExportDecision.RELEASED.value
DENIED = ExportDecision.DENIED.value
EXPIRED = ExportDecision.EXPIRED.value
REFUSED = ExportDecision.REFUSED.value
COPY_NOT_COMPLETED = "copy_not_completed"
CHECK_DID_NOT_FINISH = "check_did_not_finish"
EXPIRED_UNREVIEWED = "unreviewed"
EXPIRED_LINK_WINDOW = "link_window"
EVENT = "model_export_release"
SYSTEM = "system"
HISTORY_DAYS = 30
LIST_LIMIT = 200


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: Optional[datetime]) -> Optional[str]:
    if moment is None:
        return None
    return export._aware(moment).strftime("%Y-%m-%dT%H:%M:%SZ")


def _uuid(export_id) -> uuid.UUID:
    try:
        if isinstance(export_id, uuid.UUID):
            return export_id
        return uuid.UUID(str(export_id))
    except ValueError:
        raise NotFoundError("The export request does not exist.")


def emit(transition: str, export_id, project_number: Optional[str], **extra):
    export.export_log.info(
        json.dumps(
            {
                "event": EVENT,
                "transition": transition,
                "export_id": str(export_id),
                "project_number": project_number,
                **extra,
            }
        )
    )


def records_available(function):
    """The release records cannot be read (for example before the migration
    is applied): export_unavailable, not an unhandled error."""

    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except SQLAlchemyError as error:
            logger.warning("Export records unavailable: %s", type(error).__name__)
            raise ExportUnavailableError(detail="export records unavailable")

    return wrapper


# The background tasks read only the settings they need, through the same
# functions as the web tier (an invalid value raises ConfigurationError).
_hold_seconds = export_config.release_hold_seconds
_link_window_seconds = export_config.released_link_window_seconds
_copy_allowance_seconds = export_config.held_copy_allowance_seconds


# --------------------------------------------------------------------------
# Views of a record
# --------------------------------------------------------------------------


def _state(decision: str) -> str:
    return CHECKING if decision == PENDING else decision


def requester_view(row) -> dict:
    view = {
        "export_id": str(row.id),
        "state": _state(row.decision),
        "filename": row.object_name.rsplit("/", 1)[-1],
        "bucket_name": row.bucket_name,
        "object_name": row.object_name,
        "size": row.size_bytes,
        "format": row.format,
        "requested_at": _iso(row.created_at),
    }
    if row.decision == PENDING_RELEASE:
        view["hold_expires_at"] = _iso(row.hold_expires_at)
    if row.decision in (RELEASED, DENIED):
        view["reviewed_at"] = _iso(row.reviewed_at)
    if row.decision == RELEASED and row.reviewed_at is not None:
        view["link_window_ends_at"] = _iso(
            export._aware(row.reviewed_at) + timedelta(seconds=_link_window_seconds())
        )
    if row.decision == DENIED:
        view["deny_reason"] = row.deny_reason
        view["deny_note"] = row.deny_note
    if row.decision == EXPIRED:
        # Released records keep reviewed_at when their link window ends.
        view["expired_reason"] = (
            EXPIRED_LINK_WINDOW if row.reviewed_at is not None else EXPIRED_UNREVIEWED
        )
    if row.decision == REFUSED:
        view["error"] = row.reason
    return view


def _history(session, user_email: str) -> dict:
    since = _now() - timedelta(days=HISTORY_DAYS)
    counts = dict(
        session.query(models.ExportRecord.decision, func.count(models.ExportRecord.id))
        .filter(
            export.user_filter(user_email),
            models.ExportRecord.created_at >= since,
        )
        .group_by(models.ExportRecord.decision)
        .all()
    )
    return {
        name: counts.get(name, 0)
        for name in (
            ExportDecision.ALLOWED.value,
            RELEASED,
            PENDING_RELEASE,
            DENIED,
            EXPIRED,
            REFUSED,
        )
    }


def _actions(session, export_id) -> list:
    rows = (
        session.query(models.ExportActionRecord)
        .filter(models.ExportActionRecord.export_id == export_id)
        .order_by(models.ExportActionRecord.created_at)
        .all()
    )
    return [
        {
            "action": r.action,
            "actor": r.actor,
            "at": _iso(r.created_at),
            "deny_reason": r.deny_reason,
            "note": r.note,
        }
        for r in rows
    ]


def _entered(row) -> datetime:
    """When the record entered its current state."""
    return row.state_changed_at or row.created_at


def staff_view(session, row) -> dict:
    view = requester_view(row)
    view.update(
        {
            "hold_expires_at": _iso(row.hold_expires_at),
            "reviewed_at": _iso(row.reviewed_at),
            "deny_reason": row.deny_reason,
            "deny_note": row.deny_note,
            "user_email": row.user_email,
            "workspace_project_number": row.project_number,
            "object_generation": row.object_generation,
            "crc32c": row.crc32c,
            "md5_hash": row.md5_hash,
            "check": export_findings.check_view(row),
            "check_summary": json.loads(row.check_summary)
            if row.check_summary
            else None,
            "history": _history(session, row.user_email),
            "reviewed_by": row.reviewed_by,
            "review_note": row.review_note,
            "state_changed_at": _iso(_entered(row)),
            "actions": _actions(session, row.id),
        }
    )
    return view


# --------------------------------------------------------------------------
# Requests (called by export.export_object)
# --------------------------------------------------------------------------


def checking_payload(record) -> dict:
    return {
        "state": CHECKING,
        "code": "export_checking",
        "export_id": str(record.export_id),
        "filename": record.object_name.rsplit("/", 1)[-1],
        "size": record.size_bytes,
        "format": record.format,
    }


def matching_request(session, record, cfg):
    """The user's request for the same object generation that is being
    checked, held, released or denied (the latest), or None."""
    return (
        session.query(models.ExportRecord)
        .filter(
            export.user_filter(record.user_email),
            models.ExportRecord.bucket_name == record.bucket_name,
            models.ExportRecord.object_name == record.object_name,
            models.ExportRecord.object_generation == record.object_generation,
            models.ExportRecord.id != record.export_id,
            or_(
                models.ExportRecord.decision.in_([PENDING_RELEASE, RELEASED, DENIED]),
                and_(
                    models.ExportRecord.decision == PENDING,
                    models.ExportRecord.created_at >= export._stale_before(record, cfg),
                ),
            ),
        )
        .order_by(models.ExportRecord.created_at.desc())
        .first()
    )


def existing_request(record, cfg):
    """The matching request (see matching_request), read without a lock."""
    expire_holds(user_email=record.user_email)
    with app.database_session() as session:
        row = matching_request(session, record, cfg)
        if row is not None:
            session.expunge(row)
        return row


def existing_payload(row) -> dict:
    """The answer for a repeat request: the existing record, or the denial."""
    if row.decision == DENIED:
        raise ExportDeniedError(
            export_id=str(row.id),
            deny_reason=row.deny_reason,
            deny_note=row.deny_note,
            detail=f"denied as {row.id}",
        )
    payload = requester_view(row)
    payload["code"] = {
        PENDING: "export_checking",
        PENDING_RELEASE: "export_held",
        RELEASED: "export_released",
    }[row.decision]
    return payload


def start_copy(record, cfg) -> dict:
    """Store the checks' outcome on the pending record and queue the audit
    copy; the response carries no link."""
    record.export_bucket = cfg.bucket
    export._commit_allowed(record)
    _queue_copy(record.export_id, cfg.copy_queue, cfg.held_copy_allowance_seconds)
    return checking_payload(record)


def _queue_copy(export_id, queue: str, allowance: int):
    from research_environment_api.background import tasks

    try:
        tasks.copy_held_export.apply_async(
            args=[str(export_id)],
            queue=queue,
            soft_time_limit=max(60, allowance - 60),
            time_limit=max(120, allowance),
        )
    except Exception as error:
        logger.exception("Could not queue the copy of export %s", export_id)
        raise ExportUnavailableError(detail=f"copy not queued: {type(error).__name__}")


def _record_from_row(row):
    record = export._Record(
        export_id=row.id,
        user_email=row.user_email,
        bucket_name=row.bucket_name,
        object_name=row.object_name,
        created_at=export._aware(row.created_at),
    )
    for name in export._Record.COLUMNS:
        value = getattr(row, name)
        if isinstance(value, datetime):
            value = export._aware(value)
        setattr(record, name, value)
    return record


def _transition(export_id, expected: tuple, changes: dict, action=None) -> bool:
    """Apply ``changes`` to the record if its decision is one of ``expected``
    (under a row lock); add the action row with it. False if the record moved
    on."""
    with app.database_session() as session:
        with session.begin():
            row = session.get(models.ExportRecord, export_id, with_for_update=True)
            if row is None or row.decision not in expected:
                return False
            for name, value in changes.items():
                setattr(row, name, value)
            if action is not None:
                session.add(models.ExportActionRecord(export_id=export_id, **action))
    return True


def _copy_in_place(storage_client, record):
    """The audit copy already made for this record, or None."""
    copy = storage_client.bucket(record.export_bucket).get_blob(
        export.copy_name(record)
    )
    if copy is None:
        return None
    metadata = copy.metadata or {}
    if (
        metadata.get("export_id") == str(record.export_id)
        and metadata.get("source_generation") == str(record.object_generation)
        and (not record.crc32c or copy.crc32c == record.crc32c)
    ):
        return copy
    return None


def _copy_failed(record, reason: str, detail: str) -> str:
    """Refuse a checking record whose copy cannot be made."""
    done = _transition(
        record.export_id,
        (PENDING,),
        {
            "decision": REFUSED,
            "reason": reason,
            "detail": detail[:500],
            "state_changed_at": _now(),
        },
        {
            "action": ExportAction.COPY_FAILED.value,
            "actor": SYSTEM,
            "note": reason,
        },
    )
    if done:
        emit("copy_failed", record.export_id, record.project_number)
        return REFUSED
    return "moved"


@records_available
def complete_copy(export_id) -> str:
    """Make the audit copy of a checked request and hold it for review.
    Idempotent: a copy already in place for the record is taken as done.
    Returns the record's state afterwards."""
    with app.database_session() as session:
        row = session.get(models.ExportRecord, _uuid(export_id))
        if row is None:
            return "missing"
        session.expunge(row)
    if row.decision != PENDING:
        return _state(row.decision)
    record = _record_from_row(row)
    if not record.export_bucket:
        record.export_bucket = environ.get("MODEL_EXPORT_BUCKET", "").strip()
    if not record.export_bucket:
        return _copy_failed(record, "export_unavailable", "no export bucket")
    storage_client = app.config.google_cloud_storage_client
    copy = _copy_in_place(storage_client, record)
    if copy is None:
        # A plain reference to the source object; nothing is read from it.
        # Its size and checksum are not set on the reference: Blob.size is a
        # read-only property of the storage client, and the copy takes both
        # from the record (which holds the checked object's values). The
        # version copied is pinned by if_source_generation_match in
        # export._copy_to_export_bucket.
        source = storage_client.bucket(row.bucket_name).blob(row.object_name)
        try:
            copy = export._copy_to_export_bucket(source, record, None)
        except google_exceptions.PreconditionFailed:
            # A copy finished meanwhile, or the source changed.
            copy = _copy_in_place(storage_client, record)
            if copy is None:
                current = storage_client.bucket(row.bucket_name).get_blob(
                    row.object_name
                )
                if current is None:
                    return _copy_failed(record, "not_found", "source deleted")
                if current.generation != row.object_generation:
                    return _copy_failed(record, "not_found", "source changed")
                return _copy_failed(
                    record, "export_unavailable", "copy precondition failed"
                )
        except google_exceptions.NotFound:
            return _copy_failed(record, "not_found", "source deleted")
        except ExportUnavailableError as error:
            return _copy_failed(
                record, "export_unavailable", error.extra.get("detail") or ""
            )
        except google_exceptions.GoogleAPIError as error:
            logger.exception("Export copy failed for %s", record.export_id)
            return _copy_failed(
                record, "export_unavailable", f"copy failed: {type(error).__name__}"
            )
    held = _transition(
        record.export_id,
        (PENDING,),
        {
            "export_bucket": record.export_bucket,
            "export_object": copy.name,
            "export_generation": copy.generation,
            "decision": PENDING_RELEASE,
            "hold_expires_at": _now() + timedelta(seconds=_hold_seconds()),
            "state_changed_at": _now(),
        },
    )
    if not held:
        _keep_unattached_copy(record, copy)
        return "moved"
    emit("requested", record.export_id, record.project_number)
    return PENDING_RELEASE


def _keep_unattached_copy(record, copy):
    """The record moved on (for example refused copy_not_completed) while its
    copy was being made: the finished copy is named on the record when the
    record names none (so the copy deletion below finds it), and recorded as
    ``copy_unattached`` with the object name."""
    with app.database_session() as session:
        with session.begin():
            row = session.get(
                models.ExportRecord, record.export_id, with_for_update=True
            )
            if row is None or (
                row.export_object == copy.name
                and row.export_generation == copy.generation
            ):
                return
            if row.export_object is None:
                row.export_bucket = record.export_bucket
                row.export_object = copy.name
                row.export_generation = copy.generation
            session.add(
                models.ExportActionRecord(
                    export_id=row.id,
                    action=ExportAction.COPY_UNATTACHED.value,
                    actor=SYSTEM,
                    note=copy.name,
                )
            )
    emit(
        "copy_unattached",
        record.export_id,
        record.project_number,
        object_name=copy.name,
        object_generation=copy.generation,
    )


@records_available
def sweep_stale_copies() -> int:
    """Checking records whose copy has not finished within the copy
    allowance: queue the copy once more, then refuse copy_not_completed. A
    copy interrupted mid-way leaves no object; one that finishes after the
    refusal is kept on the record (``copy_unattached``)."""
    allowance = timedelta(seconds=_copy_allowance_seconds())
    now = _now()
    with app.database_session() as session:
        rows = (
            session.query(models.ExportRecord)
            .filter(
                models.ExportRecord.decision == PENDING,
                models.ExportRecord.content_check.isnot(None),
                models.ExportRecord.created_at <= now - allowance,
            )
            .limit(LIST_LIMIT)
            .all()
        )
        requeued = {
            r.export_id: export._aware(r.created_at)
            for r in session.query(models.ExportActionRecord).filter(
                models.ExportActionRecord.action == ExportAction.REQUEUE_COPY.value,
                models.ExportActionRecord.export_id.in_([row.id for row in rows]),
            )
        }
        session.expunge_all()
    handled = 0
    queue = environ.get("MODEL_EXPORT_COPY_QUEUE", "").strip() or (
        export_config.DEFAULT_COPY_QUEUE
    )
    for row in rows:
        record = _record_from_row(row)
        if row.id not in requeued:
            done = _transition(
                row.id,
                (PENDING,),
                {},
                {"action": ExportAction.REQUEUE_COPY.value, "actor": SYSTEM},
            )
            if done:
                try:
                    _queue_copy(row.id, queue, int(allowance.total_seconds()))
                except ExportUnavailableError:
                    continue
                emit("copy_requeued", row.id, row.project_number)
                handled += 1
        elif requeued[row.id] <= now - allowance:
            if (
                _copy_failed(record, COPY_NOT_COMPLETED, "copy not completed")
                == REFUSED
            ):
                handled += 1
    return handled


@records_available
def sweep_unfinished_checks() -> int:
    """Pending records without a check result older than
    export_config.unfinished_check_seconds(): their request ended during the
    check. Refused check_did_not_finish (not counted in either budget)."""
    before = _now() - timedelta(seconds=export_config.unfinished_check_seconds())
    with app.database_session() as session:
        rows = (
            session.query(models.ExportRecord.id, models.ExportRecord.project_number)
            .filter(
                models.ExportRecord.decision == PENDING,
                models.ExportRecord.content_check.is_(None),
                models.ExportRecord.created_at <= before,
            )
            .limit(LIST_LIMIT)
            .all()
        )
    closed = 0
    for record_id, project_number in rows:
        done = _transition(
            record_id,
            (PENDING,),
            {
                "decision": REFUSED,
                "reason": CHECK_DID_NOT_FINISH,
                "detail": "check not finished",
                "state_changed_at": _now(),
            },
            {
                "action": ExportAction.CHECK_NOT_FINISHED.value,
                "actor": SYSTEM,
                "note": CHECK_DID_NOT_FINISH,
            },
        )
        if done:
            emit("check_not_finished", record_id, project_number)
            closed += 1
    return closed


def expire_holds(export_id=None, user_email=None) -> int:
    """Expire held requests past their hold deadline (``hold_expired``) and
    released requests past their link window (``link_window_expired``):
    only the given record, or the given user's, or all. Nothing is written
    when nothing is due."""
    now = _now()
    window_start = now - timedelta(seconds=_link_window_seconds())
    due = or_(
        and_(
            models.ExportRecord.decision == PENDING_RELEASE,
            models.ExportRecord.hold_expires_at <= now,
        ),
        and_(
            models.ExportRecord.decision == RELEASED,
            models.ExportRecord.reviewed_at <= window_start,
        ),
    )
    scope = []
    if export_id is not None:
        scope.append(models.ExportRecord.id == _uuid(export_id))
    if user_email is not None:
        scope.append(export.user_filter(user_email))
    try:
        with app.database_session() as session:
            ids = [
                row[0]
                for row in session.query(models.ExportRecord.id).filter(due, *scope)
            ]
    except SQLAlchemyError:
        logger.exception("Could not read held exports")
        return 0
    expired = 0
    for record_id in ids:
        with app.database_session() as session:
            with session.begin():
                row = session.get(
                    models.ExportRecord,
                    record_id,
                    with_for_update={"skip_locked": True},
                )
                if row is None:
                    continue
                if (
                    row.decision == PENDING_RELEASE
                    and export._aware(row.hold_expires_at) <= now
                ):
                    action, transition = ExportAction.EXPIRE_HOLD, "hold_expired"
                elif (
                    row.decision == RELEASED
                    and export._aware(row.reviewed_at) <= window_start
                ):
                    action, transition = (
                        ExportAction.EXPIRE_LINK_WINDOW,
                        "link_window_expired",
                    )
                else:
                    continue
                row.decision = EXPIRED
                row.state_changed_at = now
                session.add(
                    models.ExportActionRecord(
                        export_id=row.id, action=action.value, actor=SYSTEM
                    )
                )
                project_number = row.project_number
        emit(transition, record_id, project_number)
        expired += 1
    return expired


@records_available
def delete_unreleased_copies() -> int:
    """With MODEL_EXPORT_UNRELEASED_COPY_DAYS set, delete the audit copies of
    denied and expired requests that many days after the decision, and the
    copies named on refused records (for example ``copy_unattached``) that
    many days after the refusal. This needs delete permission on the export
    bucket and no retention policy keeping the objects; a refused delete is
    recorded once per copy (``delete_copy_refused``) and not tried again. 0
    keeps them."""
    try:
        cfg = export._load_config()
    except ExportUnavailableError:
        return 0
    if cfg.unreleased_copy_days <= 0 or not cfg.bucket:
        return 0
    before = _now() - timedelta(days=cfg.unreleased_copy_days)
    with app.database_session() as session:
        done = (
            session.query(models.ExportActionRecord.export_id)
            .filter(
                models.ExportActionRecord.action.in_(
                    [
                        ExportAction.DELETE_COPY.value,
                        ExportAction.DELETE_COPY_REFUSED.value,
                    ]
                )
            )
            .subquery()
        )
        rows = (
            session.query(models.ExportRecord)
            .filter(
                or_(
                    and_(
                        models.ExportRecord.decision == DENIED,
                        models.ExportRecord.reviewed_at <= before,
                    ),
                    and_(
                        models.ExportRecord.decision == EXPIRED,
                        or_(
                            models.ExportRecord.hold_expires_at <= before,
                            models.ExportRecord.reviewed_at <= before,
                        ),
                    ),
                    and_(
                        models.ExportRecord.decision == REFUSED,
                        _entered_column() <= before,
                    ),
                ),
                models.ExportRecord.export_object.isnot(None),
                models.ExportRecord.id.notin_(done.select()),
            )
            .limit(LIST_LIMIT)
            .all()
        )
        session.expunge_all()
    deleted = 0
    storage_client = app.config.google_cloud_storage_client
    for row in rows:
        try:
            storage_client.bucket(row.export_bucket).blob(
                row.export_object, generation=row.export_generation
            ).delete()
        except google_exceptions.NotFound:
            pass
        except (google_exceptions.Forbidden, google_exceptions.PermissionDenied):
            logger.warning("Delete of the copy of export %s was refused", row.id)
            _record_action(row.id, ExportAction.DELETE_COPY_REFUSED.value, SYSTEM)
            continue
        except google_exceptions.GoogleAPIError:
            logger.exception("Could not delete the copy of export %s", row.id)
            continue
        _record_action(row.id, ExportAction.DELETE_COPY.value, SYSTEM)
        deleted += 1
    return deleted


# --------------------------------------------------------------------------
# Requester
# --------------------------------------------------------------------------


def _enabled_config():
    cfg = export._load_config()
    if not cfg.enabled:
        raise ExportUnavailableError(detail=cfg.disabled_reason)
    return cfg


@records_available
def list_requests(user_email: str) -> list:
    """The user's requests of the last 30 days, newest first (at most 200)."""
    _enabled_config()
    expire_holds(user_email=user_email)
    since = _now() - timedelta(days=HISTORY_DAYS)
    with app.database_session() as session:
        rows = (
            session.query(models.ExportRecord)
            .filter(
                export.user_filter(user_email),
                models.ExportRecord.created_at >= since,
            )
            .order_by(models.ExportRecord.created_at.desc())
            .limit(LIST_LIMIT)
            .all()
        )
        return [requester_view(r) for r in rows]


def _users_row(session, export_id, user_email: str):
    row = session.get(models.ExportRecord, _uuid(export_id))
    if row is None or not same_identity(row.user_email, user_email):
        raise NotFoundError("The export request does not exist.")
    return row


@records_available
def get_request(export_id: str, user_email: str) -> dict:
    """One of the user's requests. Reads the database only."""
    _enabled_config()
    expire_holds(export_id=_uuid(export_id))
    with app.database_session() as session:
        return requester_view(_users_row(session, export_id, user_email))


@records_available
def issue_link(export_id: str, user_email: str) -> dict:
    """A short-lived link to the audit copy of a released request, after
    checking again that the user may read the shared bucket and that the
    source object is still the checked generation."""
    cfg = _enabled_config()
    expire_holds(export_id=_uuid(export_id))
    with app.database_session() as session:
        row = _users_row(session, export_id, user_email)
        session.expunge(row)
    if row.decision != RELEASED:
        extra = {"state": _state(row.decision)}
        if row.decision == DENIED:
            extra["deny_reason"] = row.deny_reason
        raise ExportNotReleasedError(detail=f"state {row.decision}", **extra)
    storage_client = app.config.google_cloud_storage_client
    try:
        bucket = storage_client.get_bucket(row.bucket_name)
    except google_exceptions.NotFound:
        raise NotFoundError("The bucket does not exist.")
    # A bucket this service cannot read is not one of its shared buckets, and
    # the answer must not say whether the name exists. A 403 that is one of
    # object storage's usage limits is not an answer about the bucket.
    except google_exceptions.Forbidden as error:
        if access.storage_usage_limit(error):
            raise DependencyUnavailableError(detail="storage usage limit")
        raise NotFoundError("The bucket does not exist.")
    if not access.is_platform_shared_bucket(bucket):
        raise NotASharedBucketError("Files can only be exported from shared buckets.")
    if access.user_role(bucket, access.bucket_bindings(bucket), user_email) is None:
        raise InsufficientPermissionsError
    source = bucket.get_blob(row.object_name)
    if (
        source is None
        or source.generation != row.object_generation
        or (row.crc32c and source.crc32c != row.crc32c)
    ):
        raise ObjectChangedError(detail="source generation differs from the check")
    copy = storage_client.bucket(row.export_bucket).get_blob(
        row.export_object, generation=row.export_generation
    )
    if copy is None or (row.crc32c and copy.crc32c != row.crc32c):
        raise CopyDeletedError(detail="audit copy missing or changed")
    filename = row.object_name.rsplit("/", 1)[-1]
    link_cfg = replace(cfg, link_expiry_seconds=cfg.held_link_seconds)
    signed_url, expires_at = export._sign(
        copy, filename, row.export_generation, link_cfg
    )
    _record_action(
        row.id,
        ExportAction.LINK.value,
        user_email,
        link_expires_at=expires_at,
    )
    emit(
        "link_issued",
        row.id,
        row.project_number,
        user_key=identity_key(user_email),
        export_generation=row.export_generation,
        link_expires_at=_iso(expires_at),
    )
    return {
        "state": RELEASED,
        "export_id": str(row.id),
        "signed_url": signed_url,
        "expires_at": _iso(expires_at),
        "expires_in": cfg.held_link_seconds,
        "filename": filename,
        "size": row.size_bytes,
        "format": row.format,
        "crc32c": row.crc32c,
        "md5_hash": row.md5_hash,
    }


def _record_action(export_id, action: str, actor: str, link_expires_at=None, **fields):
    """Store an action row (and the record's link expiry) before the caller
    returns a link; a failed write withholds the link."""
    try:
        with app.database_session() as session:
            with session.begin():
                session.add(
                    models.ExportActionRecord(
                        export_id=export_id, action=action, actor=actor, **fields
                    )
                )
                if link_expires_at is not None:
                    row = session.get(models.ExportRecord, export_id)
                    row.link_expires_at = link_expires_at
    except Exception:
        logger.exception("Could not record export action %s", export_id)
        raise ExportUnavailableError(detail="action not stored; link withheld")


# --------------------------------------------------------------------------
# Staff
# --------------------------------------------------------------------------


def require_staff(staff_email: Optional[str], cfg) -> str:
    staff = (staff_email or "").strip().lower()
    if not staff:
        raise StaffEmailRequiredError
    if not any(same_identity(staff, member) for member in cfg.staff):
        raise NotStaffError(detail="not on MODEL_EXPORT_STAFF")
    return staff


def _entered_column():
    return func.coalesce(
        models.ExportRecord.state_changed_at, models.ExportRecord.created_at
    )


def _encode_cursor(row) -> str:
    raw = f"{export._aware(_entered(row)).isoformat()}|{row.id}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_cursor(cursor: str):
    try:
        moment, _, record_id = (
            base64.urlsafe_b64decode(cursor.encode()).decode().partition("|")
        )
        return datetime.fromisoformat(moment), uuid.UUID(record_id)
    except (ValueError, UnicodeDecodeError):
        raise NotFoundError("The cursor is not valid.", detail="bad cursor")


@records_available
def staff_list(
    staff_email: str,
    state: Optional[str],
    limit: int = 50,
    cursor: Optional[str] = None,
) -> dict:
    """Requests in one state, ``limit`` at a time (at most 200), ordered by
    when each entered the state (for ``pending_release``: when its copy was
    in place), oldest first; ``total`` counts every request in that state and
    ``next_cursor`` continues the list. A cursor that does not decode is 404
    ``not_found``."""
    cfg = _enabled_config()
    require_staff(staff_email, cfg)
    expire_holds()
    state = state or PENDING_RELEASE
    decision = PENDING if state == CHECKING else state
    limit = max(1, min(int(limit or 50), LIST_LIMIT))
    with app.database_session() as session:
        base = session.query(models.ExportRecord).filter(
            models.ExportRecord.decision == decision
        )
        total = base.count()
        query = base
        entered = _entered_column()
        if cursor:
            moment, record_id = _decode_cursor(cursor)
            query = query.filter(
                or_(
                    entered > moment,
                    and_(entered == moment, models.ExportRecord.id > record_id),
                )
            )
        rows = query.order_by(entered, models.ExportRecord.id).limit(limit + 1).all()
        more = len(rows) > limit
        rows = rows[:limit]
        return {
            "exports": [staff_view(session, r) for r in rows],
            "total": total,
            "next_cursor": _encode_cursor(rows[-1]) if more and rows else None,
        }


@records_available
def staff_get(staff_email: str, export_id: str) -> dict:
    cfg = _enabled_config()
    require_staff(staff_email, cfg)
    expire_holds(export_id=_uuid(export_id))
    with app.database_session() as session:
        row = session.get(models.ExportRecord, _uuid(export_id))
        if row is None:
            raise NotFoundError("The export request does not exist.")
        return staff_view(session, row)


def _review(staff_email: str, export_id: str, decision: str, **fields) -> dict:
    cfg = _enabled_config()
    staff = require_staff(staff_email, cfg)
    expire_holds(export_id=_uuid(export_id))
    now = _now()
    with app.database_session() as session:
        with session.begin():
            row = session.get(
                models.ExportRecord, _uuid(export_id), with_for_update=True
            )
            if row is None:
                raise NotFoundError("The export request does not exist.")
            if row.decision != PENDING_RELEASE:
                raise NotPendingError(
                    state=_state(row.decision),
                    decided_at=_iso(row.reviewed_at),
                    reviewed_by=row.reviewed_by,
                )
            if decision == RELEASED and same_identity(staff, row.user_email):
                raise SelfReleaseError
            row.decision = decision
            row.reviewed_at = now
            row.state_changed_at = now
            row.reviewed_by = staff
            row.review_note = fields.get("note")
            if decision == DENIED:
                row.deny_reason = fields["deny_reason"]
                row.deny_note = fields.get("requester_note")
            session.add(
                models.ExportActionRecord(
                    export_id=row.id,
                    action=(
                        ExportAction.RELEASE.value
                        if decision == RELEASED
                        else ExportAction.DENY.value
                    ),
                    actor=staff,
                    deny_reason=fields.get("deny_reason"),
                    note=fields.get("note"),
                )
            )
            project_number = row.project_number
            record_id = row.id
    emit(decision, record_id, project_number)
    with app.database_session() as session:
        return staff_view(session, session.get(models.ExportRecord, record_id))


@records_available
def release(staff_email: str, export_id: str, note: Optional[str] = None) -> dict:
    return _review(staff_email, export_id, RELEASED, note=note)


@records_available
def deny(
    staff_email: str,
    export_id: str,
    deny_reason: str,
    note: Optional[str] = None,
    requester_note: Optional[str] = None,
) -> dict:
    """Deny a held request. ``note`` stays with the staff; ``requester_note``
    is shown to the requester."""
    if deny_reason not in {r.value for r in DenyReason}:
        raise InvalidDenyReasonError(
            allowed=[r.value for r in DenyReason], detail=f"reason {deny_reason!r}"
        )
    return _review(
        staff_email,
        export_id,
        DENIED,
        deny_reason=deny_reason,
        note=note,
        requester_note=requester_note,
    )


@records_available
def inspect(staff_email: str, export_id: str) -> dict:
    """A short-lived link to the audit copy of a request waiting for review
    or released, for a staff member; recorded."""
    cfg = _enabled_config()
    staff = require_staff(staff_email, cfg)
    expire_holds(export_id=_uuid(export_id))
    with app.database_session() as session:
        row = session.get(models.ExportRecord, _uuid(export_id))
        if row is None:
            raise NotFoundError("The export request does not exist.")
        session.expunge(row)
    if row.decision not in (PENDING_RELEASE, RELEASED):
        raise NotInspectableError(state=_state(row.decision))
    copy = None
    if row.export_object and row.export_generation:
        copy = app.config.google_cloud_storage_client.bucket(
            row.export_bucket
        ).get_blob(row.export_object, generation=row.export_generation)
    if copy is None:
        raise CopyDeletedError(detail="audit copy missing")
    staff_cfg = replace(cfg, link_expiry_seconds=cfg.staff_link_seconds)
    signed_url, expires_at = export._sign(
        copy, row.object_name.rsplit("/", 1)[-1], row.export_generation, staff_cfg
    )
    _record_action(row.id, ExportAction.INSPECT.value, staff)
    return {
        "signed_url": signed_url,
        "expires_at": _iso(expires_at),
        "expires_in": cfg.staff_link_seconds,
    }
