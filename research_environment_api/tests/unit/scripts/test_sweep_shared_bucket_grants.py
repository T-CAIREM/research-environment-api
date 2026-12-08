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
        apply=False,
        include_unrecorded=False,
        migrate_legacy_admins=False,
        check_instances=False,
        prune_idle_service_accounts=False,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def shares_for(bucket, sharer=OWNER, **states):
    """Rows shared by ``sharer`` (the owner by default)."""
    return {
        (bucket.name, email.lower()): [(state, sharer.lower())]
        for email, state in states.items()
    }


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


def test_shares_json_rows_are_indexed(sweep, tmp_path):
    path = tmp_path / "shares.json"
    path.write_text(
        '[{"bucket_name": "b", "accessor_email": "A@x.org", "sharer_email": "o@x.org",'
        ' "state": "SHARED"},'
        ' {"bucket_name": "b", "accessor_email": "a@x.org", "state": "REVOKED"}]'
    )
    table = sweep.ShareTable(SimpleNamespace(shares_json=str(path)))
    assert table.for_bucket("b") == {
        ("b", "a@x.org"): [("shared", "o@x.org"), ("revoked", None)]
    }
    assert table.for_bucket("other") == {}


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
    assert changes == []


# --------------------------------------------------------------------------
# Ownership is never changed by the sweep
# --------------------------------------------------------------------------


def test_owner_with_an_active_self_share_is_not_migrated(sweep):
    bucket = FakeBucket(bindings=[{"role": ADMIN, "members": {f"user:{OWNER}"}}])
    shares = shares_for(bucket, sharer=OWNER, **{OWNER: "shared"})
    findings, changes = sweep.plan_bucket(
        bucket, bucket.bindings, shares, Accounts(), args(migrate_legacy_admins=True)
    )
    assert changes == []
    assert ("self_share_row", f"user:{OWNER}", None) in kinds(findings)
    assert ("owner_binding_missing", None, None) not in kinds(findings)


def test_label_mismatch_changes_nothing(sweep):
    bucket = FakeBucket(
        labels={"cloud_identity_username": "renamed"},
        bindings=[
            {"role": ADMIN, "members": {f"user:{OWNER}"}},
            {"role": VIEWER, "members": {f"user:{RO_SHAREE}"}},
        ],
    )
    shares = shares_for(bucket, **{RO_SHAREE: "revoked"})
    findings, changes = sweep.plan_bucket(
        bucket, bucket.bindings, shares, Accounts(), args(include_unrecorded=True)
    )
    assert changes == []
    found = {f["kind"]: f for f in findings}
    assert "owner_binding_missing" in found
    assert found["revoked_share"]["blocked"] == "ownership_disagreement"
    assert "action" not in found["revoked_share"]


def test_member_matching_the_label_is_never_changed(sweep, bucket):
    # The labelled user also holds a viewer role with no share record.
    bucket.bindings.append({"role": VIEWER, "members": {f"user:{OWNER}"}})
    _, changes = sweep.plan_bucket(
        bucket, bucket.bindings, {}, Accounts(), args(include_unrecorded=True)
    )
    assert f"user:{OWNER}" not in {member for _r, member, _n in changes}


class _Table:
    """Records the order of policy and share reads."""

    def __init__(self, calls, rows):
        self.calls, self.rows = calls, rows

    def for_bucket(self, name):
        self.calls.append("shares")
        return self.rows


def test_share_rows_are_read_after_the_policy(sweep):
    sharee = "returning@example.org"
    bucket = FakeBucket(
        bindings=[
            {"role": ADMIN, "members": {f"user:{OWNER}"}},
            {"role": VIEWER, "members": {f"user:{sharee}"}},
        ]
    )
    calls = []
    original = bucket.get_iam_policy

    def get_iam_policy(**kwargs):
        calls.append("policy")
        return original(**kwargs)

    bucket.get_iam_policy = get_iam_policy
    # At read time the share is active again, so nothing is removed.
    table = _Table(calls, shares_for(bucket, **{sharee: "shared"}))
    out = SimpleNamespace(emitted=[])
    out.emit = lambda **record: out.emitted.append(record)
    sweep.process_bucket(bucket, "p", table, Accounts(), args(apply=True), out)
    assert calls == ["policy", "shares"]
    assert f"user:{sharee}" in bucket.members_of(VIEWER)
    assert bucket.set_policies == []


def test_apply_requires_the_database(sweep):
    with pytest.raises(SystemExit):
        sweep.main(["--sharing-folder", "1", "--shares-json", "x.json", "--apply"])
