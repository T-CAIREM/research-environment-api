from enum import StrEnum


class IamSharingRole(StrEnum):
    # The bucket owner. Read-write shares granted before WRITER existed also
    # hold this role.
    ADMIN = "roles/storage.admin"
    # Read-write sharees: read, write and delete objects; no change to the
    # bucket's IAM policy, labels or settings.
    WRITER = "roles/storage.objectAdmin"
    # Read-only sharees.
    USER = "roles/storage.objectViewer"


class SharedBucketRole(StrEnum):
    OWNER = "owner"
    SHARED_USER = "shared_user"


class SharingState(StrEnum):
    SHARED = "shared"
    REVOKED = "revoked"


class BucketPermissions(StrEnum):
    READ_WRITE = "read_write"
    READ = "read"


class ExportDecision(StrEnum):
    """Decisions of an export record (contract: pending, allowed, refused,
    reissued)."""

    PENDING = "pending"
    ALLOWED = "allowed"
    REFUSED = "refused"
    REISSUED = "reissued"
    PENDING_RELEASE = "pending_release"
    RELEASED = "released"
    DENIED = "denied"
    EXPIRED = "expired"


class ReleaseMode(StrEnum):
    HOLD_ALL = "hold_all"
    AUTO = "auto"


class ContentChecks(StrEnum):
    """What the checks of a file's content do: refuse the request
    (``enforce``), run and only tell the reviewer (``advisory``), or not run
    (``off``)."""

    ENFORCE = "enforce"
    ADVISORY = "advisory"
    OFF = "off"


class DenyReason(StrEnum):
    CONTAINS_DATA = "contains_data"
    NOT_A_MODEL = "not_a_model"
    EXCESSIVE_TEXT = "excessive_text"
    POLICY = "policy"
    OTHER = "other"


class ExportAction(StrEnum):
    RELEASE = "release"
    DENY = "deny"
    INSPECT = "inspect"
    LINK = "link"
    EXPIRE_HOLD = "expire_hold"
    EXPIRE_LINK_WINDOW = "expire_link_window"
    REQUEUE_COPY = "requeue_copy"
    COPY_FAILED = "copy_failed"
    DELETE_COPY = "delete_copy"
    DELETE_COPY_REFUSED = "delete_copy_refused"
    COPY_UNATTACHED = "copy_unattached"
    CHECK_NOT_FINISHED = "check_not_finished"
