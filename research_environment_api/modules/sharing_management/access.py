"""Who may do what on a shared bucket.

One place defines:
- what a platform shared bucket is (``is_platform_shared_bucket``), and
- a user's role on one (``user_role``), derived from the bucket's IAM bindings.

Roles, from the bindings the sharing endpoints grant:
- owner: holds ``roles/storage.admin`` AND is the user named by the bucket's
  ``cloud_identity_username`` label AND is not an active sharee of the bucket
  in the sharing table. The binding is required; the label only says which of
  the admins is the owner. A label alone grants nothing. (Revoked rows do not
  count: on dev an owner had once shared the bucket with themselves and
  revoked it.)
- read_write: holds ``roles/storage.objectAdmin`` (current read-write shares) or
  ``roles/storage.admin`` without being the owner (read-write shares granted
  before objectAdmin was used).
- read: holds ``roles/storage.objectViewer``.

Where the label and the bindings disagree (the labelled user holds no admin
binding), nobody is the owner: sharing, revoking and deleting the bucket are
refused until an operator fixes the bucket; the other users keep what their own
binding gives them.
"""

import time
from enum import StrEnum
from typing import Iterable, Optional

from research_environment_api.modules.app import app
from research_environment_api.modules.logger import logger
from research_environment_api.modules.sharing_management import enums, models

OWNER_LABEL = "cloud_identity_username"
SHARING_PROJECT_LABEL = ("type", "data-sharing")

ADMIN_ROLE = enums.IamSharingRole.ADMIN.value
WRITER_ROLE = enums.IamSharingRole.WRITER.value
READER_ROLE = enums.IamSharingRole.USER.value
# Every role the sharing endpoints grant to a user (owner or sharee).
PLATFORM_USER_ROLES = frozenset({ADMIN_ROLE, WRITER_ROLE, READER_ROLE})

# Platform-shared check results are cached per project number: projects do not
# move between folders in normal operation.
_PROJECT_CACHE_TTL_SECONDS = 3600
_project_cache: dict[str, tuple[float, Optional[dict]]] = {}


class BucketRole(StrEnum):
    OWNER = "owner"
    READ_WRITE = "read_write"
    READ = "read"


WRITE_ROLES = frozenset({BucketRole.OWNER, BucketRole.READ_WRITE})


def user_member(email: str) -> str:
    return f"user:{email}"


def username_of(email: str) -> str:
    return email.split("@")[0]


def _binding_role(binding) -> str:
    return binding["role"]


def _binding_members(binding) -> Iterable[str]:
    return binding["members"]


def granted_roles(bindings: Iterable, email: str) -> set[str]:
    """The platform user roles ``email`` holds directly in ``bindings``."""
    member = user_member(email)
    return {
        _binding_role(binding)
        for binding in bindings
        if _binding_role(binding) in PLATFORM_USER_ROLES
        and member in _binding_members(binding)
    }


def _clear_project_cache():
    _project_cache.clear()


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
    except Exception as error:  # not found, no permission, transient
        logger.warning(
            "Could not read project %s for the shared-bucket check: %s",
            project_number,
            type(error).__name__,
        )
        # Do not cache failures: a transient error must not stick for an hour.
        return None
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


def is_active_sharee(bucket_name: str, email: str) -> bool:
    """True if the sharing table holds an active share of the bucket with
    ``email`` as the sharee (accessor)."""
    with app.database_session() as session:
        return (
            session.query(models.SharingData.id)
            .filter_by(
                bucket_name=bucket_name,
                accessor_email=email,
                state=enums.SharingState.SHARED,
            )
            .first()
            is not None
        )


def user_role(bucket, bindings: Iterable, email: str) -> Optional[BucketRole]:
    """The user's role on the bucket, or None when the user holds no platform
    role on it."""
    bindings = list(bindings)
    roles = granted_roles(bindings, email)
    if not roles:
        return None
    labels = bucket.labels or {}
    if (
        ADMIN_ROLE in roles
        and labels.get(OWNER_LABEL) == username_of(email)
        and not is_active_sharee(bucket.name, email)
    ):
        return BucketRole.OWNER
    if ADMIN_ROLE in roles or WRITER_ROLE in roles:
        return BucketRole.READ_WRITE
    return BucketRole.READ


def bucket_bindings(bucket) -> list:
    return list(bucket.get_iam_policy(requested_policy_version=3).bindings)
