#!/usr/bin/env python3
"""Operator sweep: compare shared-bucket IAM bindings with the sharing table.

Run by an operator with their own Google credentials (Application Default
Credentials). Dry-run by default: it only reads and prints the plan. With
--apply it writes each bucket's policy once, guarded by the policy etag, so a
concurrent change makes the write fail instead of being overwritten.

What it finds, per platform shared bucket under the sharing folder:

  revoked_share        a user holds a sharee role but their share is revoked
                       in the sharing table (revoke left the grant behind)
  no_share_record      a user holds a sharee role and the sharing table has no
                       row for them on this bucket (reported; removed only with
                       --include-unrecorded)
  legacy_admin_sharee  an active read-write sharee holds storage.admin (can
                       change the bucket's IAM); with --migrate-legacy-admins
                       the grant becomes storage.objectAdmin
  deleted_service_account
                       a binding for a service account that was deleted
  missing_service_account
                       a binding for a service account that no longer exists
  idle_service_account (with --check-instances) a workbench service account
                       that no VM in its project runs as; reported, removed
                       only with --prune-idle-service-accounts
  owner_binding_missing / owner_label_missing
                       ownership label and bindings disagree; reported only

The owner (storage.admin holder named by the bucket's owner label) is never
changed. Project-level legacy roles are never changed.

Output: one JSON object per line (stdout or --output), then a summary on
stderr.

Sharing table input, one of:
  --database-url URL   read the sharing table directly (read-only transaction)
  --shares-json FILE   JSON list of {"bucket_name", "accessor_email", "state"}

Examples:
  python scripts/sweep_shared_bucket_grants.py --sharing-folder 123 \\
      --shares-json shares.json --output plan.jsonl
  python scripts/sweep_shared_bucket_grants.py --sharing-folder 123 \\
      --shares-json shares.json --apply --output applied.jsonl
"""

import argparse
import collections
import json
import sys
from datetime import datetime, timezone

ADMIN = "roles/storage.admin"
OBJECT_ADMIN = "roles/storage.objectAdmin"
VIEWER = "roles/storage.objectViewer"
SHAREE_ROLES = (ADMIN, OBJECT_ADMIN, VIEWER)
SA_ROLES = (
    "roles/storage.admin",
    "roles/storage.objectAdmin",
    "roles/storage.objectViewer",
    "roles/storage.objectCreator",
    "roles/storage.legacyBucketReader",
    "roles/storage.legacyBucketWriter",
    "roles/storage.legacyObjectReader",
)
OWNER_LABEL = "cloud_identity_username"
SHARED = "shared"


def now():
    return datetime.now(timezone.utc).isoformat()


class Output:
    def __init__(self, path):
        self.stream = open(path, "w") if path else sys.stdout
        self.counts = collections.Counter()

    def emit(self, **record):
        record.setdefault("time", now())
        self.counts[(record.get("kind"), record.get("action"))] += 1
        self.stream.write(json.dumps(record, sort_keys=True) + "\n")
        self.stream.flush()


# --------------------------------------------------------------------------
# Inputs
# --------------------------------------------------------------------------


def load_shares(args):
    if args.shares_json:
        with open(args.shares_json) as f:
            rows = json.load(f)
    else:
        from sqlalchemy import create_engine, text

        engine = create_engine(args.database_url)
        with engine.connect() as connection:
            with connection.begin():
                connection.execute(text("SET TRANSACTION READ ONLY"))
                rows = [
                    dict(row._mapping)
                    for row in connection.execute(
                        text(
                            "SELECT bucket_name, accessor_email, lower(state::text) AS state"
                            " FROM sharing_connections"
                        )
                    )
                ]
    shares = {}
    for row in rows:
        key = (row["bucket_name"], row["accessor_email"].lower())
        state = str(row["state"]).lower()
        # Any active row wins over revoked rows for the same pair.
        if shares.get(key) != SHARED:
            shares[key] = state
    return shares


def sharing_projects(folder):
    from google.cloud import resourcemanager_v3

    client = resourcemanager_v3.ProjectsClient()
    folder = folder if folder.startswith("folders/") else f"folders/{folder}"
    for project in client.list_projects(parent=folder):
        if (
            project.labels.get("type") == "data-sharing"
            and project.state.name == "ACTIVE"
        ):
            yield project


# --------------------------------------------------------------------------
# Service accounts
# --------------------------------------------------------------------------


class ServiceAccounts:
    def __init__(self, check_instances):
        from google.cloud import iam_admin_v1

        self.iam = iam_admin_v1.IAMClient()
        self.check_instances = check_instances
        self._exists = {}
        self._instance_sas = {}

    def exists(self, email):
        if email not in self._exists:
            from google.api_core import exceptions

            try:
                self.iam.get_service_account(name=f"projects/-/serviceAccounts/{email}")
                self._exists[email] = True
            except exceptions.NotFound:
                self._exists[email] = False
            except exceptions.GoogleAPIError:
                self._exists[email] = None  # unknown: never acted on
        return self._exists[email]

    def runs_an_instance(self, email):
        """True if a VM in the account's project runs as it, None if unknown."""
        project = email.split("@", 1)[1].split(".", 1)[0]
        if project not in self._instance_sas:
            from google.api_core import exceptions
            from google.cloud import compute_v1

            try:
                sas = set()
                client = compute_v1.InstancesClient()
                for _zone, scoped in client.aggregated_list(project=project):
                    for instance in scoped.instances or []:
                        for account in instance.service_accounts or []:
                            sas.add(account.email)
                self._instance_sas[project] = sas
            except exceptions.GoogleAPIError:
                self._instance_sas[project] = None
        sas = self._instance_sas[project]
        return None if sas is None else email in sas


# --------------------------------------------------------------------------
# Planning
# --------------------------------------------------------------------------


def plan_bucket(bucket, bindings, shares, accounts, args):
    """Return (findings, changes). A change is (role, member, new_role|None)."""
    findings, changes = [], []
    owner_name = (bucket.labels or {}).get(OWNER_LABEL)
    if not owner_name:
        findings.append({"kind": "owner_label_missing"})
        return findings, changes

    def active_sharee(email):
        return shares.get((bucket.name, email.lower())) == SHARED

    admins = {
        m[5:]
        for b in bindings
        if b["role"] == ADMIN
        for m in b["members"]
        if m.startswith("user:")
    }
    owners = {
        email
        for email in admins
        if email.split("@")[0] == owner_name and not active_sharee(email)
    }
    if not owners:
        findings.append({"kind": "owner_binding_missing"})

    for binding in bindings:
        role = binding["role"]
        for member in sorted(binding["members"]):
            if member.startswith("user:") and role in SHAREE_ROLES:
                email = member[5:]
                if email in owners:
                    continue
                state = shares.get((bucket.name, email.lower()))
                if state == SHARED:
                    if role == ADMIN:
                        finding = {
                            "kind": "legacy_admin_sharee",
                            "member": member,
                            "role": role,
                        }
                        if args.migrate_legacy_admins:
                            changes.append((role, member, OBJECT_ADMIN))
                            finding["action"] = "migrate"
                        findings.append(finding)
                    continue
                kind = "revoked_share" if state else "no_share_record"
                finding = {"kind": kind, "member": member, "role": role}
                if kind == "revoked_share" or args.include_unrecorded:
                    changes.append((role, member, None))
                    finding["action"] = "remove"
                findings.append(finding)
            elif member.startswith("deleted:serviceAccount:") and role in SA_ROLES:
                changes.append((role, member, None))
                findings.append(
                    {
                        "kind": "deleted_service_account",
                        "member": member,
                        "role": role,
                        "action": "remove",
                    }
                )
            elif member.startswith("serviceAccount:") and role in SA_ROLES:
                email = member.split(":", 1)[1]
                if not email.endswith(".iam.gserviceaccount.com"):
                    continue
                exists = accounts.exists(email)
                if exists is False:
                    changes.append((role, member, None))
                    findings.append(
                        {
                            "kind": "missing_service_account",
                            "member": member,
                            "role": role,
                            "action": "remove",
                        }
                    )
                elif exists and args.check_instances:
                    runs = accounts.runs_an_instance(email)
                    if runs is False:
                        finding = {
                            "kind": "idle_service_account",
                            "member": member,
                            "role": role,
                        }
                        if args.prune_idle_service_accounts:
                            changes.append((role, member, None))
                            finding["action"] = "remove"
                        findings.append(finding)
    return findings, changes


def apply_changes(bucket, policy, changes):
    """Apply the plan to the policy it was made from and write it once. The
    policy carries the etag of that read, so a change made since then makes
    the write fail (412) instead of being overwritten. Returns the number of
    removed member grants."""
    changed = 0
    for role, member, new_role in changes:
        for binding in policy.bindings:
            if binding["role"] == role and member in binding["members"]:
                binding["members"].discard(member)
                changed += 1
        if new_role:
            target = next((b for b in policy.bindings if b["role"] == new_role), None)
            if target is None:
                policy.bindings.append({"role": new_role, "members": {member}})
            else:
                target["members"].add(member)
    policy.bindings = [b for b in policy.bindings if b["members"]]
    if changed:
        bucket.set_iam_policy(policy)  # carries the etag read above
    return changed


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--sharing-folder", required=True, help="folder id of the sharing projects"
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--database-url")
    source.add_argument("--shares-json")
    parser.add_argument(
        "--apply", action="store_true", help="write the changes (default: dry run)"
    )
    parser.add_argument("--include-unrecorded", action="store_true")
    parser.add_argument("--migrate-legacy-admins", action="store_true")
    parser.add_argument("--check-instances", action="store_true")
    parser.add_argument("--prune-idle-service-accounts", action="store_true")
    parser.add_argument("--bucket", action="append", help="limit to these buckets")
    parser.add_argument("--output")
    args = parser.parse_args(argv)
    if args.prune_idle_service_accounts and not args.check_instances:
        parser.error("--prune-idle-service-accounts needs --check-instances")

    from google.api_core import exceptions
    from google.cloud import storage

    out = Output(args.output)
    shares = load_shares(args)
    accounts = ServiceAccounts(args.check_instances)
    # Storage calls go to buckets inside a service perimeter. A quota project
    # outside the perimeter (often set on user credentials) makes them fail,
    # so storage requests are billed to the bucket's own project instead.
    import google.auth

    credentials, _ = google.auth.default()
    if hasattr(credentials, "with_quota_project"):
        credentials = credentials.with_quota_project(None)
    storage_client = storage.Client(credentials=credentials, project="_")
    mode = "apply" if args.apply else "dry_run"
    out.emit(kind="start", mode=mode, share_rows=len(shares))

    for project in sharing_projects(args.sharing_folder):
        for bucket in storage_client.list_buckets(project=project.project_id):
            if args.bucket and bucket.name not in args.bucket:
                continue
            policy = bucket.get_iam_policy(requested_policy_version=3)
            bindings = list(policy.bindings)
            findings, changes = plan_bucket(bucket, bindings, shares, accounts, args)
            for finding in findings:
                out.emit(
                    bucket=bucket.name, project=project.project_id, mode=mode, **finding
                )
            if args.apply and changes:
                try:
                    changed = apply_changes(bucket, policy, changes)
                    out.emit(
                        kind="bucket_written",
                        bucket=bucket.name,
                        changed=changed,
                        mode=mode,
                    )
                except exceptions.PreconditionFailed:
                    out.emit(
                        kind="bucket_skipped",
                        bucket=bucket.name,
                        reason="policy changed concurrently",
                        mode=mode,
                    )
                except exceptions.GoogleAPIError as error:
                    out.emit(
                        kind="bucket_failed",
                        bucket=bucket.name,
                        reason=type(error).__name__,
                        mode=mode,
                    )

    summary = {
        f"{kind}{'/' + action if action else ''}": n
        for (kind, action), n in sorted(out.counts.items(), key=str)
    }
    print(
        json.dumps({"mode": mode, "summary": summary}, sort_keys=True), file=sys.stderr
    )


if __name__ == "__main__":
    main()
