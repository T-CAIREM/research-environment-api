#!/usr/bin/env python3
"""Operator sweep: compare shared-bucket IAM bindings with the sharing table.

Run by an operator with their own Google credentials (Application Default
Credentials). Dry-run by default: it only reads and prints the plan. With
--apply it writes each bucket's policy once, guarded by the policy etag, so a
concurrent change makes the write fail instead of being overwritten. --apply
reads the sharing table from the database and re-reads each bucket's rows
after reading that bucket's policy.

What it reports, per platform shared bucket under the sharing folder:

  revoked_share        a user holds a sharee role and their share of the bucket
                       is revoked; the role is removed
  no_share_record      a user holds a sharee role and has no share of the
                       bucket; removed only with --include-unrecorded
  legacy_admin_sharee  an active read-write sharee holds storage.admin; with
                       --migrate-legacy-admins it becomes storage.objectAdmin
  deleted_service_account / missing_service_account
                       a binding for a service account that no longer exists;
                       removed
  idle_service_account (with --check-instances) a service account that no VM
                       in its project runs as; removed only with
                       --prune-idle-service-accounts
  self_share_row       a share row whose sharer is also the sharee; reported
  owner_label_missing / owner_binding_missing
                       the owner cannot be determined (no label, or not exactly
                       one labelled storage.admin holder without an active
                       share); nothing on that bucket is changed

Users whose username matches the owner label are never changed, and neither
are project-level roles. Share rows whose sharer is the sharee are ignored.

Output: one JSON object per line (stdout or --output), then a summary on
stderr.

Sharing table input, one of:
  --database-url URL   read the sharing table (read-only transactions)
  --shares-json FILE   JSON list of {"bucket_name", "accessor_email",
                       "sharer_email", "state"}; dry run only

Examples:
  python scripts/sweep_shared_bucket_grants.py --sharing-folder 123 \\
      --shares-json shares.json --output plan.jsonl
  python scripts/sweep_shared_bucket_grants.py --sharing-folder 123 \\
      --database-url URL --apply --output applied.jsonl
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


def _index_rows(rows):
    """(bucket, sharee) -> [(state, sharer)], emails lower-cased."""
    shares = collections.defaultdict(list)
    for row in rows:
        sharee = row["accessor_email"].lower()
        sharer = (row.get("sharer_email") or "").lower() or None
        shares[(row["bucket_name"], sharee)].append((str(row["state"]).lower(), sharer))
    return dict(shares)


SHARE_QUERY = (
    "SELECT bucket_name, accessor_email, sharer_email, lower(state::text) AS state"
    " FROM sharing_connections"
)


class ShareTable:
    """The sharing table: a JSON snapshot, or the database, read in read-only
    transactions. With a database, each bucket's rows are read again after
    its policy is read, so the plan for that bucket is never older than the
    policy it changes."""

    def __init__(self, args):
        self.engine = None
        if args.shares_json:
            with open(args.shares_json) as f:
                self.snapshot = _index_rows(json.load(f))
        else:
            from sqlalchemy import create_engine

            self.engine = create_engine(args.database_url)
            self.snapshot = _index_rows(self._query(SHARE_QUERY, {}))

    def _query(self, sql, params):
        from sqlalchemy import text

        with self.engine.connect() as connection:
            with connection.begin():
                connection.execute(text("SET TRANSACTION READ ONLY"))
                return [dict(r._mapping) for r in connection.execute(text(sql), params)]

    def for_bucket(self, bucket_name):
        if self.engine is None:
            return {k: v for k, v in self.snapshot.items() if k[0] == bucket_name}
        return _index_rows(
            self._query(SHARE_QUERY + " WHERE bucket_name = :b", {"b": bucket_name})
        )


def load_shares(args):
    return ShareTable(args).snapshot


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


def _share_state(shares, bucket_name, email):
    """'shared' when someone other than the user shared the bucket with them
    and the share is active, 'revoked' when such shares exist but none is
    active, None when there is none. Self-shares are ignored."""
    email = email.lower()
    rows = [
        state
        for state, sharer in shares.get((bucket_name, email), [])
        if sharer != email
    ]
    if SHARED in rows:
        return SHARED
    return "revoked" if rows else None


def plan_bucket(bucket, bindings, shares, accounts, args):
    """Return (findings, changes). A change is (role, member, new_role|None).

    No change is planned on a bucket whose owner cannot be determined (label
    missing, or not exactly one labelled storage.admin holder without an
    active share), and never for a user whose username matches the owner
    label."""
    findings, changes = [], []
    owner_name = (bucket.labels or {}).get(OWNER_LABEL)
    if not owner_name:
        findings.append({"kind": "owner_label_missing"})
        return findings, changes

    for (bucket_name, sharee), rows in sorted(shares.items()):
        if bucket_name == bucket.name and any(sharer == sharee for _, sharer in rows):
            findings.append({"kind": "self_share_row", "member": f"user:{sharee}"})

    def state(email):
        return _share_state(shares, bucket.name, email)

    def is_labelled(email):
        return email.split("@")[0].lower() == owner_name.lower()

    admins = {
        m[5:]
        for b in bindings
        if b["role"] == ADMIN
        for m in b["members"]
        if m.startswith("user:")
    }
    owners = {
        email for email in admins if is_labelled(email) and state(email) != SHARED
    }
    if len(owners) != 1:
        findings.append({"kind": "owner_binding_missing", "candidates": len(owners)})

    for binding in bindings:
        role = binding["role"]
        for member in sorted(binding["members"]):
            if member.startswith("user:") and role in SHAREE_ROLES:
                email = member[5:]
                if is_labelled(email):
                    continue
                share = state(email)
                if share == SHARED:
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
                kind = "revoked_share" if share else "no_share_record"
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
    if len(owners) != 1:
        for finding in findings:
            if finding.pop("action", None):
                finding["blocked"] = "ownership_disagreement"
        changes = []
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


def process_bucket(bucket, project_id, table, accounts, args, out):
    from google.api_core import exceptions

    mode = "apply" if args.apply else "dry_run"
    policy = bucket.get_iam_policy(requested_policy_version=3)
    bindings = list(policy.bindings)
    # Share rows are read after the policy: a share granted before the policy
    # read is seen; one granted after it changes the policy and its etag, so
    # the guarded write below fails.
    shares = table.for_bucket(bucket.name)
    findings, changes = plan_bucket(bucket, bindings, shares, accounts, args)
    for finding in findings:
        out.emit(bucket=bucket.name, project=project_id, mode=mode, **finding)
    if not (args.apply and changes):
        return
    try:
        changed = apply_changes(bucket, policy, changes)
        out.emit(kind="bucket_written", bucket=bucket.name, changed=changed, mode=mode)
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

    if args.apply and not args.database_url:
        parser.error("--apply needs --database-url (share rows are re-read per bucket)")

    out = Output(args.output)
    table = ShareTable(args)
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
    out.emit(kind="start", mode=mode, share_pairs=len(table.snapshot))

    for project in sharing_projects(args.sharing_folder):
        for bucket in storage_client.list_buckets(project=project.project_id):
            if args.bucket and bucket.name not in args.bucket:
                continue
            process_bucket(bucket, project.project_id, table, accounts, args, out)

    summary = {
        f"{kind}{'/' + action if action else ''}": n
        for (kind, action), n in sorted(out.counts.items(), key=str)
    }
    print(
        json.dumps({"mode": mode, "summary": summary}, sort_keys=True), file=sys.stderr
    )


if __name__ == "__main__":
    main()
