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
