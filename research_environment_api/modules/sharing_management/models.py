from datetime import datetime
from typing import Optional

from sqlalchemy import BigInteger, DateTime, Enum, String, func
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
    a request is being checked and copied, then ``allowed`` or ``refused``;
    ``reissued`` is a new link for a copy already made. Pending and allowed
    rows count towards the volume limits; refused rows towards the refusal
    budget."""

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
    decision: Mapped[str] = mapped_column(String(), nullable=False)
    reason: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    detail: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    content_check: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    export_bucket: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    export_object: Mapped[Optional[str]] = mapped_column(String(), nullable=True)
    export_generation: Mapped[Optional[int]] = mapped_column(
        BigInteger(), nullable=True
    )
    link_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
