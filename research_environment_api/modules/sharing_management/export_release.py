"""Exports held for staff release.

With MODEL_EXPORT_RELEASE_MODE=hold_all (the default) an export that passes
every check is not given a link. A background task copies the exact object
generation that was checked into the export bucket (the audit copy) while the
record is ``checking``; then the record waits as ``pending_release``. A staff member listed in MODEL_EXPORT_STAFF
releases or denies it; after release the requester asks for a short-lived
link to the audit copy, and their access to the shared bucket and the source
object's generation are checked again at that moment. A request nobody
reviews becomes ``expired`` after MODEL_EXPORT_RELEASE_HOLD_SECONDS.

Every staff action, every inspection link and every link issued after release
is a row in sharing_export_actions. Every state change is one log line with
event ``model_export_release`` (transition, export id, project number).
"""

import json
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Optional

from google.api_core import exceptions as google_exceptions
from sqlalchemy import and_, func, or_

from research_environment_api.modules.app import app
from research_environment_api.modules.logger import logger
from research_environment_api.modules.sharing_management import (
    access,
    export,
    export_config,
    models,
)
from research_environment_api.modules.sharing_management.enums import (
    DenyReason,
    ExportAction,
    ExportDecision,
)
from research_environment_api.modules.sharing_management.exceptions import (
    ExportDeniedError,
    ExportNotReleasedError,
    ExportUnavailableError,
    InsufficientPermissionsError,
    InvalidDenyReasonError,
    NotASharedBucketError,
    NotFoundError,
    NotPendingError,
    NotStaffError,
    ObjectChangedError,
    SelfReleaseError,
    SharingError,
    StaffEmailRequiredError,
)

CHECKING = "checking"
PENDING_RELEASE = ExportDecision.PENDING_RELEASE.value
RELEASED = ExportDecision.RELEASED.value
DENIED = ExportDecision.DENIED.value
EXPIRED = ExportDecision.EXPIRED.value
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


def emit(transition: str, export_id, project_number: Optional[str]):
    export.export_log.info(
        json.dumps(
            {
                "event": EVENT,
                "transition": transition,
                "export_id": str(export_id),
                "project_number": project_number,
            }
        )
    )


def _uuid(export_id) -> uuid.UUID:
    try:
        return (
            export_id if isinstance(export_id, uuid.UUID) else uuid.UUID(str(export_id))
        )
    except ValueError:
        raise NotFoundError("The export request does not exist.")


def _same_person(a: str, b: str) -> bool:
    a, b = (a or "").strip().lower(), (b or "").strip().lower()
    return bool(a) and (a == b or a.split("@")[0] == b.split("@")[0])


# --------------------------------------------------------------------------
# Views of a record
# --------------------------------------------------------------------------


def _state(decision: str) -> str:
    return CHECKING if decision == export.PENDING else decision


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
    if row.decision == ExportDecision.REFUSED.value:
        view["error"] = row.reason
    return view


def _history(session, user_email: str) -> dict:
    since = _now() - timedelta(days=HISTORY_DAYS)
    counts = dict(
        session.query(models.ExportRecord.decision, func.count(models.ExportRecord.id))
        .filter(
            models.ExportRecord.user_email == user_email,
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
            ExportDecision.REFUSED.value,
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


def staff_view(session, row) -> dict:
    view = requester_view(row)
    view.update(
        {
            "hold_expires_at": _iso(row.hold_expires_at),
            "reviewed_at": _iso(row.reviewed_at),
            "deny_reason": row.deny_reason,
            "user_email": row.user_email,
            "workspace_project_number": row.project_number,
            "object_generation": row.object_generation,
            "crc32c": row.crc32c,
            "md5_hash": row.md5_hash,
            "check_summary": json.loads(row.check_summary)
            if row.check_summary
            else None,
            "history": _history(session, row.user_email),
            "reviewed_by": row.reviewed_by,
            "review_note": row.review_note,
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


def existing_request(record, cfg) -> Optional[dict]:
    """The user's held, released or denied request for the same object
    generation: its payload (held or released), or a refusal (denied). None
    when there is none."""
    expire_holds()
    with app.database_session() as session:
        row = (
            session.query(models.ExportRecord)
            .filter(
                models.ExportRecord.user_email == record.user_email,
                models.ExportRecord.bucket_name == record.bucket_name,
                models.ExportRecord.object_name == record.object_name,
                models.ExportRecord.object_generation == record.object_generation,
                models.ExportRecord.id != record.export_id,
                or_(
                    models.ExportRecord.decision.in_(
                        [PENDING_RELEASE, RELEASED, DENIED]
                    ),
                    and_(
                        models.ExportRecord.decision == export.PENDING,
                        models.ExportRecord.created_at
                        >= export._stale_before(record, cfg),
                    ),
                ),
            )
            .order_by(models.ExportRecord.created_at.desc())
            .first()
        )
        if row is None:
            return None
        session.expunge(row)
    if row.decision == DENIED:
        raise ExportDeniedError(
            deny_reason=row.deny_reason, detail=f"denied as {row.id}"
        )
    if row.decision == RELEASED:
        payload = requester_view(row)
        payload["code"] = "export_released"
        return payload
    payload = requester_view(row)
    payload["code"] = (
        "export_checking" if row.decision == export.PENDING else ("export_held")
    )
    return payload


def start_copy(record, cfg) -> dict:
    """Store the checks' outcome on the pending record and queue the audit
    copy; the response carries no link."""
    from research_environment_api.background import tasks

    export._commit_allowed(record)
    try:
        tasks.copy_held_export.delay(str(record.export_id))
    except Exception as error:
        logger.exception("Could not queue the copy of export %s", record.export_id)
        raise ExportUnavailableError(detail=f"copy not queued: {type(error).__name__}")
    return checking_payload(record)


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


def complete_copy(export_id) -> str:
    """Copy the checked object generation into the export bucket and hold the
    request for review. The record becomes pending_release, or refused when
    the source changed or the copy failed. Returns the record's state."""
    with app.database_session() as session:
        row = session.get(models.ExportRecord, _uuid(export_id))
        if row is None:
            return "missing"
        session.expunge(row)
    if row.decision != export.PENDING:
        return _state(row.decision)
    record = _record_from_row(row)
    try:
        cfg = export._load_config()
        if not cfg.enabled:
            raise ExportUnavailableError(detail=cfg.disabled_reason)
        source = app.config.google_cloud_storage_client.bucket(row.bucket_name).blob(
            row.object_name
        )
        source.size = row.size_bytes
        source.crc32c = row.crc32c
        try:
            copy = export._copy_to_export_bucket(source, record, cfg)
        except google_exceptions.PreconditionFailed:
            raise NotFoundError(
                "The file changed while it was being exported; request it again.",
                detail="generation changed during the copy",
            )
        except google_exceptions.GoogleAPIError as error:
            logger.exception("Export copy failed for %s", record.export_id)
            raise ExportUnavailableError(detail=f"copy failed: {type(error).__name__}")
    except SharingError as error:
        record.decision = ExportDecision.REFUSED.value
        record.reason = error.code
        record.detail = (error.extra.get("detail") or error.message)[:500]
        export._store_final(record)
        return record.decision
    record.export_bucket = cfg.bucket
    record.export_object = copy.name
    record.export_generation = copy.generation
    record.decision = PENDING_RELEASE
    record.hold_expires_at = _now() + timedelta(seconds=cfg.release_hold_seconds)
    export._store_final(record)
    emit("requested", record.export_id, record.project_number)
    return record.decision


def _link_window_seconds() -> int:
    try:
        return export._load_config().released_link_window_seconds
    except ExportUnavailableError:
        return export_config.DEFAULT_RELEASED_LINK_WINDOW_SECONDS


def expire_holds() -> int:
    """Mark as expired every pending_release record past its hold deadline,
    and every released record whose link window
    (MODEL_EXPORT_RELEASED_LINK_WINDOW_SECONDS from release) has ended."""
    now = _now()
    window_start = now - timedelta(seconds=_link_window_seconds())
    expired = []
    try:
        with app.database_session() as session:
            with session.begin():
                rows = (
                    session.query(models.ExportRecord)
                    .filter(
                        or_(
                            and_(
                                models.ExportRecord.decision == PENDING_RELEASE,
                                models.ExportRecord.hold_expires_at <= now,
                            ),
                            and_(
                                models.ExportRecord.decision == RELEASED,
                                models.ExportRecord.reviewed_at <= window_start,
                            ),
                        )
                    )
                    .with_for_update(skip_locked=True)
                    .all()
                )
                for row in rows:
                    row.decision = EXPIRED
                    session.add(
                        models.ExportActionRecord(
                            export_id=row.id,
                            action=ExportAction.EXPIRE.value,
                            actor=SYSTEM,
                        )
                    )
                    expired.append((row.id, row.project_number))
    except Exception:
        logger.exception("Could not expire held exports")
        return 0
    for export_id, project_number in expired:
        emit("expired", export_id, project_number)
    return len(expired)


def delete_unreleased_copies() -> int:
    """With MODEL_EXPORT_UNRELEASED_COPY_DAYS set, delete the audit copies of
    denied and expired requests that many days after the decision; each
    deletion is recorded. 0 keeps them (the export bucket's own lifecycle
    applies)."""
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
            .filter(models.ExportActionRecord.action == ExportAction.DELETE_COPY.value)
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
                        models.ExportRecord.hold_expires_at <= before,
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


def list_requests(user_email: str) -> list:
    _enabled_config()
    expire_holds()
    since = _now() - timedelta(days=HISTORY_DAYS)
    with app.database_session() as session:
        rows = (
            session.query(models.ExportRecord)
            .filter(
                func.lower(models.ExportRecord.user_email) == user_email.lower(),
                models.ExportRecord.created_at >= since,
            )
            .order_by(models.ExportRecord.created_at.desc())
            .limit(LIST_LIMIT)
            .all()
        )
        return [requester_view(r) for r in rows]


def _users_row(session, export_id: str, user_email: str):
    row = session.get(models.ExportRecord, _uuid(export_id))
    if row is None or (row.user_email or "").lower() != (user_email or "").lower():
        raise NotFoundError("The export request does not exist.")
    return row


def get_request(export_id: str, user_email: str) -> dict:
    _enabled_config()
    expire_holds()
    with app.database_session() as session:
        return requester_view(_users_row(session, export_id, user_email))


def issue_link(export_id: str, user_email: str) -> dict:
    """A short-lived link to the audit copy of a released request, after
    checking again that the user may read the shared bucket and that the
    source object is still the checked generation."""
    cfg = _enabled_config()
    expire_holds()
    with app.database_session() as session:
        row = _users_row(session, export_id, user_email)
        session.expunge(row)
    if row.decision != RELEASED:
        extra = {"state": row.decision}
        if row.decision == DENIED:
            extra["deny_reason"] = row.deny_reason
        raise ExportNotReleasedError(detail=f"state {row.decision}", **extra)
    storage_client = app.config.google_cloud_storage_client
    try:
        bucket = storage_client.get_bucket(row.bucket_name)
    except google_exceptions.NotFound:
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
        raise ExportUnavailableError(detail="audit copy missing or changed")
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
    if staff not in cfg.staff:
        raise NotStaffError(detail="not on MODEL_EXPORT_STAFF")
    return staff


def staff_list(staff_email: str, state: Optional[str], limit: int = 50) -> list:
    cfg = _enabled_config()
    require_staff(staff_email, cfg)
    expire_holds()
    state = state or PENDING_RELEASE
    limit = max(1, min(int(limit or 50), LIST_LIMIT))
    with app.database_session() as session:
        rows = (
            session.query(models.ExportRecord)
            .filter(models.ExportRecord.decision == state)
            .order_by(models.ExportRecord.created_at)
            .limit(limit)
            .all()
        )
        return [staff_view(session, r) for r in rows]


def staff_get(staff_email: str, export_id: str) -> dict:
    cfg = _enabled_config()
    require_staff(staff_email, cfg)
    expire_holds()
    with app.database_session() as session:
        row = session.get(models.ExportRecord, _uuid(export_id))
        if row is None:
            raise NotFoundError("The export request does not exist.")
        return staff_view(session, row)


def _review(staff_email: str, export_id: str, decision: str, **fields) -> dict:
    cfg = _enabled_config()
    staff = require_staff(staff_email, cfg)
    expire_holds()
    now = _now()
    with app.database_session() as session:
        with session.begin():
            row = session.get(
                models.ExportRecord, _uuid(export_id), with_for_update=True
            )
            if row is None:
                raise NotFoundError("The export request does not exist.")
            if row.decision != PENDING_RELEASE:
                raise NotPendingError(state=row.decision)
            if decision == RELEASED and _same_person(staff, row.user_email):
                raise SelfReleaseError
            row.decision = decision
            row.reviewed_at = now
            row.reviewed_by = staff
            row.review_note = fields.get("note")
            if decision == DENIED:
                row.deny_reason = fields["deny_reason"]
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


def release(staff_email: str, export_id: str, note: Optional[str] = None) -> dict:
    return _review(staff_email, export_id, RELEASED, note=note)


def deny(
    staff_email: str, export_id: str, deny_reason: str, note: Optional[str] = None
) -> dict:
    if deny_reason not in {r.value for r in DenyReason}:
        raise InvalidDenyReasonError(
            allowed=[r.value for r in DenyReason], detail=f"reason {deny_reason!r}"
        )
    return _review(staff_email, export_id, DENIED, deny_reason=deny_reason, note=note)


def inspect(staff_email: str, export_id: str) -> dict:
    """A short-lived link to the audit copy for a staff member; recorded."""
    cfg = _enabled_config()
    staff = require_staff(staff_email, cfg)
    with app.database_session() as session:
        row = session.get(models.ExportRecord, _uuid(export_id))
        if row is None:
            raise NotFoundError("The export request does not exist.")
        session.expunge(row)
    if not row.export_object or not row.export_generation:
        raise NotFoundError("This request has no copy.", detail="no audit copy")
    copy = app.config.google_cloud_storage_client.bucket(row.export_bucket).get_blob(
        row.export_object, generation=row.export_generation
    )
    if copy is None:
        raise ExportUnavailableError(detail="audit copy missing")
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
