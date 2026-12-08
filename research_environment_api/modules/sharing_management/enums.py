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
    ALLOWED = "allowed"
    REFUSED = "refused"
    PENDING_RELEASE = "pending_release"
    RELEASED = "released"
    DENIED = "denied"
    EXPIRED = "expired"


class ReleaseMode(StrEnum):
    HOLD_ALL = "hold_all"
    AUTO = "auto"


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
    EXPIRE = "expire"
    DELETE_COPY = "delete_copy"
