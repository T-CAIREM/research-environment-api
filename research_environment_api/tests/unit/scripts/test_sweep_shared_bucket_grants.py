"""Plan and apply logic of the shared-bucket grant sweep (no cloud calls)."""

import importlib.util
import pathlib
from types import SimpleNamespace

import pytest

from research_environment_api.tests.helpers.fake_storage import (
    ADMIN,
    LEGACY_RW_SHAREE,
    OBJECT_ADMIN,
    OWNER,
    RO_SHAREE,
    RW_SHAREE,
    STRANGER,
    VIEWER,
    FakeBucket,
    FakePolicy,
    standard_bindings,
)

SCRIPT = (
    pathlib.Path(__file__).resolve().parents[4]
    / "scripts"
    / "sweep_shared_bucket_grants.py"
)


@pytest.fixture(scope="module")
def sweep():
    spec = importlib.util.spec_from_file_location("sweep", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Accounts:
    def __init__(self, exists=True, runs=True):
        self._exists, self._runs = exists, runs

    def exists(self, email):
        return self._exists

    def runs_an_instance(self, email):
        return self._runs


def args(**overrides):
    values = dict(
        include_unrecorded=False,
        migrate_legacy_admins=False,
        check_instances=False,
        prune_idle_service_accounts=False,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def shares_for(bucket, **states):
    return {(bucket.name, email): state for email, state in states.items()}


@pytest.fixture
def bucket():
    b = FakeBucket(bindings=standard_bindings())
    b.bindings.append(
        {"role": VIEWER, "members": {f"user:{STRANGER}"}},
    )
    b.bindings.append(
        {
            "role": "roles/storage.objectAdmin",
            "members": {
                "serviceAccount:wb-1@workspace-1.iam.gserviceaccount.com",
                "deleted:serviceAccount:wb-0@workspace-1.iam.gserviceaccount.com?uid=1",
            },
        }
    )
    return b


def kinds(findings):
    return {(f["kind"], f.get("member"), f.get("action")) for f in findings}


def test_dry_run_plan(sweep, bucket):
    shares = shares_for(
        bucket,
        **{RW_SHAREE: "shared", LEGACY_RW_SHAREE: "shared", RO_SHAREE: "revoked"},
    )
    findings, changes = sweep.plan_bucket(
        bucket, bucket.bindings, shares, Accounts(), args()
    )
    found = kinds(findings)
    assert ("revoked_share", f"user:{RO_SHAREE}", "remove") in found
    assert ("no_share_record", f"user:{STRANGER}", None) in found
    assert ("legacy_admin_sharee", f"user:{LEGACY_RW_SHAREE}", None) in found
    assert (
        "deleted_service_account",
        "deleted:serviceAccount:wb-0@workspace-1.iam.gserviceaccount.com?uid=1",
        "remove",
    ) in found
    # The owner and the active read-write sharee are never touched.
    touched = {member for _role, member, _new in changes}
    assert f"user:{OWNER}" not in touched
    assert f"user:{RW_SHAREE}" not in touched
    assert touched == {
        f"user:{RO_SHAREE}",
        "deleted:serviceAccount:wb-0@workspace-1.iam.gserviceaccount.com?uid=1",
    }


def test_options_widen_the_plan(sweep, bucket):
    shares = shares_for(bucket, **{RW_SHAREE: "shared", LEGACY_RW_SHAREE: "shared"})
    _, changes = sweep.plan_bucket(
        bucket,
        bucket.bindings,
        shares,
        Accounts(runs=False),
        args(
            include_unrecorded=True,
            migrate_legacy_admins=True,
            check_instances=True,
            prune_idle_service_accounts=True,
        ),
    )
    assert (ADMIN, f"user:{LEGACY_RW_SHAREE}", OBJECT_ADMIN) in changes
    assert (VIEWER, f"user:{STRANGER}", None) in changes
    assert (
        OBJECT_ADMIN,
        "serviceAccount:wb-1@workspace-1.iam.gserviceaccount.com",
        None,
    ) in changes


def test_missing_service_account_is_removed_unknown_is_not(sweep, bucket):
    _, changes = sweep.plan_bucket(
        bucket, bucket.bindings, {}, Accounts(exists=False), args()
    )
    assert any(m.startswith("serviceAccount:wb-1") for _r, m, _n in changes)
    _, changes = sweep.plan_bucket(
        bucket, bucket.bindings, {}, Accounts(exists=None), args()
    )
    assert not any(m.startswith("serviceAccount:wb-1") for _r, m, _n in changes)


def test_ownership_disagreement_is_reported_only(sweep, bucket):
    bucket.labels = {"cloud_identity_username": "nobody"}
    findings, changes = sweep.plan_bucket(
        bucket, bucket.bindings, {}, Accounts(), args()
    )
    assert ("owner_binding_missing", None, None) in kinds(findings)
    bucket.labels = {}
    findings, changes = sweep.plan_bucket(
        bucket, bucket.bindings, {}, Accounts(), args()
    )
    assert kinds(findings) == {("owner_label_missing", None, None)} and changes == []


def test_apply_writes_once_on_the_planned_policy(sweep, bucket):
    policy = bucket.get_iam_policy()
    changes = [
        (VIEWER, f"user:{RO_SHAREE}", None),
        (ADMIN, f"user:{LEGACY_RW_SHAREE}", OBJECT_ADMIN),
    ]
    assert sweep.apply_changes(bucket, policy, changes) == 2
    assert len(bucket.set_policies) == 1
    assert bucket.set_policies[0] is policy  # same object, same etag
    assert f"user:{RO_SHAREE}" not in bucket.members_of(VIEWER)
    assert f"user:{LEGACY_RW_SHAREE}" in bucket.members_of(OBJECT_ADMIN)
    assert f"user:{LEGACY_RW_SHAREE}" not in bucket.members_of(ADMIN)
    assert f"user:{OWNER}" in bucket.members_of(ADMIN)


def test_apply_without_changes_does_not_write(sweep, bucket):
    assert sweep.apply_changes(bucket, bucket.get_iam_policy(), []) == 0
    assert bucket.set_policies == []


def test_shares_json_active_row_wins(sweep, tmp_path):
    path = tmp_path / "shares.json"
    path.write_text(
        '[{"bucket_name": "b", "accessor_email": "A@x.org", "state": "SHARED"},'
        ' {"bucket_name": "b", "accessor_email": "a@x.org", "state": "REVOKED"}]'
    )
    shares = sweep.load_shares(SimpleNamespace(shares_json=str(path)))
    assert shares == {("b", "a@x.org"): "shared"}


def test_owner_with_a_revoked_self_share_stays_owner(sweep, bucket):
    """Seen on dev: an owner once shared the bucket with themselves and revoked
    it. The owner's storage.admin must not be planned for removal."""
    shares = shares_for(bucket, **{OWNER: "revoked", LEGACY_RW_SHAREE: "revoked"})
    findings, changes = sweep.plan_bucket(
        bucket, bucket.bindings, shares, Accounts(), args()
    )
    touched = {member for _role, member, _new in changes}
    assert f"user:{OWNER}" not in touched
    assert f"user:{LEGACY_RW_SHAREE}" in touched
    assert ("owner_binding_missing", None, None) not in kinds(findings)


def test_active_sharee_named_by_the_label_is_not_owner(sweep, bucket):
    bucket.labels = {"cloud_identity_username": "legacy-writer"}
    shares = shares_for(bucket, **{LEGACY_RW_SHAREE: "shared"})
    findings, changes = sweep.plan_bucket(
        bucket, bucket.bindings, shares, Accounts(), args()
    )
    assert ("owner_binding_missing", None, None) in kinds(findings)
    assert ("legacy_admin_sharee", f"user:{LEGACY_RW_SHAREE}", None) in kinds(findings)
