"""In-memory stand-ins for shared buckets and their IAM policies."""

from dataclasses import dataclass, field
from typing import Optional

SHARING_FOLDER = "618400000000"
SHARING_PROJECT_NUMBER = "700000000001"
SHARING_PROJECT_ID = "sharing-project-1"

OWNER = "owner@example.org"
RW_SHAREE = "writer@example.org"
LEGACY_RW_SHAREE = "legacy-writer@example.org"
RO_SHAREE = "reader@example.org"
STRANGER = "stranger@example.org"

ADMIN = "roles/storage.admin"
OBJECT_ADMIN = "roles/storage.objectAdmin"
VIEWER = "roles/storage.objectViewer"


class FakePolicy:
    def __init__(self, bindings, etag="etag-1"):
        self.bindings = bindings
        self.etag = etag


@dataclass
class FakeBucket:
    name: str = "shared-bucket-us-central1-abcde"
    labels: dict = field(default_factory=lambda: {"cloud_identity_username": "owner"})
    project_number: Optional[str] = SHARING_PROJECT_NUMBER
    bindings: list = field(default_factory=list)
    set_policies: list = field(default_factory=list)
    deleted: bool = False

    def get_iam_policy(self, requested_policy_version=3):
        return FakePolicy(
            [{"role": b["role"], "members": set(b["members"])} for b in self.bindings]
        )

    def set_iam_policy(self, policy):
        self.bindings = [
            {"role": b["role"], "members": set(b["members"])} for b in policy.bindings
        ]
        self.set_policies.append(policy)
        return policy

    def delete(self, force=False):
        self.deleted = True

    def members_of(self, role):
        return {
            m
            for b in self.bindings
            if b["role"] == role
            for m in b["members"]
        }


def standard_bindings():
    return [
        {"role": ADMIN, "members": {f"user:{OWNER}", f"user:{LEGACY_RW_SHAREE}"}},
        {"role": OBJECT_ADMIN, "members": {f"user:{RW_SHAREE}"}},
        {"role": VIEWER, "members": {f"user:{RO_SHAREE}"}},
        {
            "role": "roles/storage.legacyBucketOwner",
            "members": {"projectOwner:sharing-project-1", "projectEditor:sharing-project-1"},
        },
    ]


def sharing_project(parent=f"folders/{SHARING_FOLDER}", labels=None, state="ACTIVE"):
    return {
        "project_id": SHARING_PROJECT_ID,
        "parent": parent,
        "labels": labels if labels is not None else {"type": "data-sharing"},
        "state": state,
    }
