from datetime import datetime
from typing import Optional

from sqlalchemy import UUID, BigInteger, DateTime, Enum, String, func
from sqlalchemy.orm import Mapped, mapped_column

from research_environment_api.modules.model import ScopedModel
from research_environment_api.modules.sharing_management.enums import SharingState


class Base(ScopedModel):
    __abstract__ = True
    __table_prefix__ = "sharing_"


class SharingData(Base):
    __local_tablename__ = "connections"

    sharer_email: Mapped[str] = mapped_column(String(), nullable=False)
    accessor_email: Mapped[str] = mapped_column(String(), nullable=False)
    bucket_name: Mapped[str] = mapped_column(String(), nullable=False)
    project_id: Mapped[str] = mapped_column(String(), nullable=False)
    state: Mapped[SharingState] = mapped_column(Enum(SharingState), nullable=False)


class ExportRecord(Base):
    """One row per model-file export request. ``decision`` is ``pending`` while
    a request is being checked and copied, then ``refused``, ``allowed``
    (link issued at once) or ``pending_release`` (held for staff review), and
    a held request becomes ``released``, ``denied`` or ``expired``.
    ``reissued`` is a new link for a copy already made. Pending, allowed,
    pending_release and released rows count towards the volume limits;
    refused rows towards the refusal budget. ``user_key`` is the requester's
    identity key (identities.identity_key), the column every per-user lookup
    filters on; ``state_changed_at`` is when the record entered its current
    ``decision``. ``check_mode``, ``check_finding`` and ``check_detail`` are
    what the content checks did with the file (export_findings): with the
    checks advisory, a finding is kept for the reviewer and refuses
    nothing."""

    __local_tablename__ = "export_records"

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )
    user_email: Mapped[str] = mapped_column(String(), nullable=False, index=True)
    caller: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    bucket_name: Mapped[str] = mapped_column(String(), nullable=False)
    object_name: Mapped[str] = mapped_column(String(), nullable=False)
    object_generation: Mapped[Optional[int]] = mapped_column(
        BigInteger(), nullable=True
    )
    size_bytes: Mapped[Optional[int]] = mapped_column(BigInteger(), nullable=True)
    crc32c: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    md5_hash: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    content_type: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    extension: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    format: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    user_role: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    decision: Mapped[str] = mapped_column(String(), nullable=False, index=True)
    reason: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    detail: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    content_check: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    check_mode: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    check_finding: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    check_detail: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    export_bucket: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    export_object: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    export_generation: Mapped[Optional[int]] = mapped_column(
        BigInteger(), nullable=True
    )
    link_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    project_number: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    check_summary: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    hold_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    reviewed_by: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    deny_reason: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    review_note: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    deny_note: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    user_key: Mapped[Optional[str]] = mapped_column(String(), nullable=True, index=True)
    state_changed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class ExportActionRecord(Base):
    """One row per staff action on an export request (release, deny,
    inspection link), per link issued to the requester after release, and per
    expiry of an unreviewed request."""

    __local_tablename__ = "export_actions"

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    export_id: Mapped[str] = mapped_column(UUID(), nullable=False, index=True)
    action: Mapped[str] = mapped_column(String(), nullable=False)
    actor: Mapped[str] = mapped_column(String(), nullable=False)
    deny_reason: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    note: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
