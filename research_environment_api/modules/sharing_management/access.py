"""Who may do what on a shared bucket.

One place defines:
- what a platform shared bucket is (``is_platform_shared_bucket``), and
- a user's role on one (``user_role``), from the bucket's IAM bindings and,
  for write access by anyone but the owner, the active share in the sharing
  table.

Roles:
- owner: holds ``roles/storage.admin``, is the user named by the bucket's
  ``cloud_identity_username`` label, and is not the sharee of an active share
  of the bucket made by someone else. The binding is required; the label only
  says which admin is the owner. A label alone grants nothing.
- read_write: holds ``roles/storage.objectAdmin`` or ``roles/storage.admin``
  and is the sharee of an active share of the bucket, and does not also hold
  ``roles/storage.objectViewer`` (a share last set to read mode).
- read: holds ``roles/storage.objectViewer``, or holds a write role while the
  active share says read.
A write role without an active share gives no access.

Share rows whose sharer is also the sharee are ignored everywhere.

Users are compared with ``identities.same_identity`` (the owner label, IAM
binding members and share rows alike). The user a request names must be an
address: a bare username holds no role (``identities.acting_identity_key``).

A failure to read the bucket's project (other than "not found" or "no
permission", which mean "not a shared bucket") or the share table refuses
with ``ownership_check_unavailable`` (503).

Where the label and the bindings disagree (the labelled user holds no admin
binding), nobody is the owner: sharing, revoking and deleting the bucket are
refused until an operator fixes the bucket; the other users keep what their
own share gives them.
"""

import time
from enum import StrEnum
from typing import Iterable, Optional

from google.api_core import exceptions as google_exceptions

from research_environment_api.modules.app import app
from research_environment_api.modules.identities import (
    acting_identity_key,
    iam_member_identity,
    identity_key,
    same_identity,
)
from research_environment_api.modules.logger import logger
from research_environment_api.modules.sharing_management import enums, models
from research_environment_api.modules.sharing_management.exceptions import (
    OwnershipCheckUnavailableError,
)

OWNER_LABEL = "cloud_identity_username"
SHARING_PROJECT_LABEL = ("type", "data-sharing")

ADMIN_ROLE = enums.IamSharingRole.ADMIN.value
WRITER_ROLE = enums.IamSharingRole.WRITER.value
READER_ROLE = enums.IamSharingRole.USER.value
# Every role the sharing endpoints grant to a user (owner or sharee).
PLATFORM_USER_ROLES = frozenset({ADMIN_ROLE, WRITER_ROLE, READER_ROLE})

# Project lookups that found a project are kept for a few minutes per pod, so a
# listing of many buckets in one project reads it once. A project moved,
# relabelled or deleted by someone else is seen within this time; the API's
# own deletions are forgotten at once (forget_project). Lookups that found
# nothing or failed are never kept.
_PROJECT_CACHE_TTL_SECONDS = 300
_project_cache: dict[str, tuple[float, Optional[dict]]] = {}


class BucketRole(StrEnum):
    OWNER = "owner"
    READ_WRITE = "read_write"
    READ = "read"


WRITE_ROLES = frozenset({BucketRole.OWNER, BucketRole.READ_WRITE})


# Object storage answers 403 for its own usage limits as well as for access:
# a rate limit, a disabled account, a storage quota. Those say nothing about
# the bucket, so a lookup must not report them as "the bucket does not
# exist"; they are failures of a service the request needs. The reasons live
# in the "usageLimits" domain of the error, which is also matched so that a
# usage limit this list does not name is still not read as an answer.
USAGE_LIMIT_REASONS = frozenset(
    {
        "rateLimitExceeded",
        "userRateLimitExceeded",
        "storageQuotaExceeded",
        "accountDisabled",
    }
)
USAGE_LIMIT_DOMAIN = "usageLimits"


def storage_usage_limit(error) -> bool:
    """True when a 403 from object storage is one of its usage limits rather
    than an answer about access.

    Read from the error's ``errors`` entries, which is where the storage
    client keeps the JSON API's structured error array ("reason" and
    "domain" per entry); the message text is never parsed. An error carrying
    no entry is not a usage limit: the gRPC ``PermissionDenied`` carries
    none, and a 403 that explains nothing is the access refusal these
    lookups already answer as not found.
    """
    for entry in getattr(error, "errors", None) or ():
        if not isinstance(entry, dict):
            continue
        if entry.get("reason") in USAGE_LIMIT_REASONS:
            return True
        if entry.get("domain") == USAGE_LIMIT_DOMAIN:
            return True
    return False


def user_member(email: str) -> str:
    return f"user:{email}"


def username_of(email: str) -> str:
    """The form owner labels hold: the username of an organisation address."""
    return identity_key(email)


def _binding_role(binding) -> str:
    return binding["role"]


def _binding_members(binding) -> Iterable[str]:
    return binding["members"]


def granted_roles(bindings: Iterable, email: str) -> set[str]:
    """The platform user roles ``email`` holds directly in ``bindings``. The
    user is the one the request names, so it must be an address: a bare
    username holds nothing (identities.acting_identity_key)."""
    if not acting_identity_key(email):
        return set()
    return {
        _binding_role(binding)
        for binding in bindings
        if _binding_role(binding) in PLATFORM_USER_ROLES
        and any(
            same_identity(iam_member_identity(member), email)
            for member in _binding_members(binding)
        )
    }


def _clear_project_cache():
    _project_cache.clear()
    _forgotten.clear()


# Projects this pod has asked to delete are not cached again for this long.
_FORGOTTEN_SECONDS = 3600
_forgotten: dict[str, float] = {}


def forget_project(project_id: str):
    """Drop a project from the lookup cache, and keep it out of the cache for
    a while: the API is deleting it."""
    _forgotten[project_id] = time.monotonic()
    for number, (_, info) in list(_project_cache.items()):
        if info and info.get("project_id") == project_id:
            _project_cache.pop(number, None)


def _cacheable(info: dict) -> bool:
    forgotten = _forgotten.get(info.get("project_id"))
    return forgotten is None or time.monotonic() - forgotten >= _FORGOTTEN_SECONDS


def _sharing_folder() -> str:
    folder = str(app.config.sharing_folder_id or "").strip()
    return folder if folder.startswith("folders/") else f"folders/{folder}"


def _lookup_project(project_number: str) -> Optional[dict]:
    now = time.monotonic()
    cached = _project_cache.get(project_number)
    if cached and now - cached[0] < _PROJECT_CACHE_TTL_SECONDS:
        return cached[1]
    try:
        project = app.config.google_cloud_resource_client.get_project(
            name=f"projects/{project_number}"
        )
        info = {
            "project_id": project.project_id,
            "parent": project.parent,
            "labels": dict(project.labels),
            "state": getattr(project.state, "name", str(project.state)),
        }
    except (google_exceptions.NotFound, google_exceptions.PermissionDenied):
        return None
    except Exception as error:
        logger.warning(
            "Could not read project %s for the shared-bucket check: %s",
            project_number,
            type(error).__name__,
        )
        raise OwnershipCheckUnavailableError(detail="project lookup failed")
    if _cacheable(info):
        _project_cache[project_number] = (now, info)
    return info


def bucket_project(bucket) -> Optional[dict]:
    project_number = getattr(bucket, "project_number", None)
    if not project_number:
        return None
    return _lookup_project(str(project_number))


def is_platform_shared_bucket(bucket) -> bool:
    """A platform shared bucket carries the owner label and lives in an active
    data-sharing project under the configured sharing folder. Dataset buckets,
    workbench and platform buckets fail at least one of these."""
    labels = bucket.labels or {}
    if not labels.get(OWNER_LABEL):
        return False
    project = bucket_project(bucket)
    if not project:
        return False
    key, value = SHARING_PROJECT_LABEL
    return (
        project["parent"] == _sharing_folder()
        and project["labels"].get(key) == value
        and project["state"] in ("ACTIVE", "1")
    )


def bucket_project_id(bucket) -> Optional[str]:
    project = bucket_project(bucket)
    return project["project_id"] if project else None


def has_active_share(bucket_name: str, email: str) -> bool:
    """True if the sharing table holds an active share of the bucket with
    ``email`` as the sharee, made by someone other than ``email``."""
    try:
        with app.database_session() as session:
            rows = (
                session.query(
                    models.SharingData.sharer_email, models.SharingData.accessor_email
                )
                .filter_by(bucket_name=bucket_name, state=enums.SharingState.SHARED)
                .all()
            )
    except Exception as error:
        logger.warning("Share table lookup failed: %s", type(error).__name__)
        raise OwnershipCheckUnavailableError(detail="share lookup failed")
    return any(
        same_identity(accessor, email) and not same_identity(sharer, email)
        for sharer, accessor in rows
    )


def user_role(bucket, bindings: Iterable, email: str) -> Optional[BucketRole]:
    """The user's role on the bucket, or None when the user has no access."""
    bindings = list(bindings)
    roles = granted_roles(bindings, email)
    if not roles:
        return None
    labels = bucket.labels or {}
    write_role = ADMIN_ROLE in roles or WRITER_ROLE in roles
    shared = has_active_share(bucket.name, email) if write_role else None
    if (
        ADMIN_ROLE in roles
        and same_identity(labels.get(OWNER_LABEL), email)
        and not shared
    ):
        return BucketRole.OWNER
    if write_role and shared:
        return BucketRole.READ if READER_ROLE in roles else BucketRole.READ_WRITE
    if READER_ROLE in roles:
        return BucketRole.READ
    return None


def bucket_bindings(bucket) -> list:
    return list(bucket.get_iam_policy(requested_policy_version=3).bindings)
