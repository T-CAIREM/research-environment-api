"""Whose workspace is it.

A workspace project belongs to a user when it is an ACTIVE project directly
under the configured workspaces folder (WORKBENCHES_PARENT_PROJECT_ID) whose
``cloud_identity_username`` label is the user's cloud-identity username, AND
the API's own record of workspace creation (the workspace-creation workflow
row) names the user as the one who created it. A shared workspace (sharing
project) belongs to a user under the same rule, directly under the configured
sharing folder, labelled ``type=data-sharing``, with a shared-workspace
creation record. Workspace creation grants the owner no project-level role
that exists for every workspace, so the creation record is the second source.

Users are compared with ``identities.same_identity``: an address in the
organisation's domain by its username (the part before "@", stripped,
lower-cased), any other address as the whole address, a label as a
username. This applies to the acting user, the owner label, the creation
record and the collaborator record alike. The acting user must be given as an
address (``identities.acting_identity_key``): a request that names it as a
bare username owns nothing, since a label would match the address it was made
from.

WORKSPACE_OWNER_RECORD_MODE:
- ``log`` (default): the label decides; a creation record that is missing,
  names a different user, or cannot be read is logged as one JSON line with
  event ``workspace_owner_record_mismatch`` (fields: event, project_number,
  kind, outcome = missing | different | lookup_failed, mode, decision =
  allowed | refused). The line carries the project NUMBER, and no project id,
  username or email.
- ``enforce``: the record must name the user; otherwise the request is
  refused (a failed lookup refuses with ownership_check_unavailable).
  Stopping a workbench (``require_workspace_owner_to_stop``) is also accepted
  for the labelled owner of a workspace that has no creation record.
- Any other value is treated as ``enforce``.

Every route that acts on a project for a user calls one of the ``require_*``
functions first. The project is read from Resource Manager on each call; a
lookup failure refuses the request (nothing is cached).

ACTING_USER_REQUIRED (default off): on the routes where the acting user
(``user_email``) is an optional field, a request without it is refused with
``acting_user_required`` when the setting is on (``require_acting_user``).

Refusals carry a stable code:
- 400 ``acting_user_required``: the request does not name the acting user;
- 404 ``not_found``: the project does not exist, is not active, or is not a
  workspace of the expected kind;
- 403 ``not_authorized``: the project is a workspace of another user;
- 409 ``billing_changed``: the workspace's billing account changed while the
  request was being checked;
- 503 ``ownership_check_unavailable``: the lookup failed; retry later.
"""

import json
import time
from dataclasses import dataclass
from os import environ
from typing import Optional

from google.api_core import exceptions as google_exceptions

from research_environment_api.modules.app import app
from research_environment_api.modules.identities import (
    acting_identity_key,
    identity_key,
    same_identity,
)
from research_environment_api.modules.logger import logger

OWNER_LABEL = "cloud_identity_username"
SHARING_PROJECT_LABEL = ("type", "data-sharing")
ACTIVE = "ACTIVE"


class OwnershipError(Exception):
    code = "not_authorized"
    status = 403
    default_message = "You do not own this workspace."

    def __init__(self, message: Optional[str] = None):
        self.message = message or self.default_message
        super().__init__(self.message)

    def to_dict(self) -> dict:
        return {"error": self.code, "message": self.message}


class NotWorkspaceOwnerError(OwnershipError):
    pass


class WorkspaceNotFoundError(OwnershipError):
    code = "not_found"
    status = 404
    default_message = "The workspace does not exist."


class OwnershipCheckUnavailableError(OwnershipError):
    code = "ownership_check_unavailable"
    status = 503
    default_message = "The workspace could not be checked; try again later."


class WorkspaceListUnavailableError(OwnershipError):
    code = "workspace_list_unavailable"
    status = 503
    default_message = "Workspaces could not be listed; try again later."


class WorkspacesNotConfiguredError(OwnershipError):
    """A setting the listing needs holds no value. Answered like the other
    configuration faults of this API — 503, with its own code — because it is
    not the caller's request that is wrong and retrying works once an
    operator has set it."""

    code = "workspaces_not_configured"
    status = 503
    default_message = "Workspaces are not configured; this needs an operator."


class ActingUserRequiredError(OwnershipError):
    code = "acting_user_required"
    status = 400
    default_message = "The request must name the acting user (user_email)."


class BillingChangedError(OwnershipError):
    code = "billing_changed"
    status = 409
    default_message = (
        "The workspace's billing account has just changed; refresh and try again."
    )


def username_of(email: str) -> str:
    """The form owner labels hold: the username of an organisation address
    (see identities.identity_key)."""
    return identity_key(email)


# Requests without an acting user are logged once per route per process per
# this many seconds, with the number seen since the last line.
MISSING_ACTING_USER_LOG_SECONDS = 600
_missing_acting_user: dict = {}


def _log_missing_acting_user(route: str):
    now = time.monotonic()
    last, count = _missing_acting_user.get(route, (None, 0))
    count += 1
    if last is None or now - last >= MISSING_ACTING_USER_LOG_SECONDS:
        logger.warning("%s without user_email (%d since the last line)", route, count)
        _missing_acting_user[route] = (now, 0)
    else:
        _missing_acting_user[route] = (last, count)


def acting_user_required() -> bool:
    """ACTING_USER_REQUIRED: unset, empty, 0, false, no and off are off; any
    other value is on."""
    value = (environ.get("ACTING_USER_REQUIRED") or "").strip().lower()
    return value not in ("", "0", "false", "no", "off")


def require_acting_user(user_email: Optional[str], route: str) -> Optional[str]:
    """The acting user of a request on a route where the field is optional.
    With ACTING_USER_REQUIRED on, a request without one is refused."""
    if user_email:
        return user_email
    if acting_user_required():
        raise ActingUserRequiredError
    _log_missing_acting_user(route)
    return None


def _folder(folder_id) -> str:
    folder = str(folder_id or "").strip()
    return folder if folder.startswith("folders/") else f"folders/{folder}"


def _state(project) -> str:
    state = getattr(project, "state", None)
    return getattr(state, "name", str(state))


def _get_project(project_id: str):
    """The project, or None when it does not exist or cannot be seen."""
    if not project_id or "/" in project_id:
        return None
    try:
        return app.config.google_cloud_resource_client.get_project(
            name=f"projects/{project_id}"
        )
    except (google_exceptions.NotFound, google_exceptions.PermissionDenied):
        return None
    except Exception as error:
        logger.warning(
            "Workspace ownership lookup failed for %s: %s",
            project_id,
            type(error).__name__,
        )
        raise OwnershipCheckUnavailableError


RECORD_EVENT = "workspace_owner_record_mismatch"
MATCH, MISSING, DIFFERENT, LOOKUP_FAILED = (
    "match",
    "missing",
    "different",
    "lookup_failed",
)


def _creation_record_state(project_id: str, user_email: str, build_type) -> str:
    """Whether the API's creation record for the project names the user."""
    from research_environment_api.modules.monitoring_management.models import (
        WorkbenchActivity,
    )

    try:
        with app.database_session() as session:
            invokers = [
                row[0]
                for row in session.query(WorkbenchActivity.invoker_email).filter(
                    WorkbenchActivity.workspace_id == project_id,
                    WorkbenchActivity.build_type == build_type,
                )
            ]
    except Exception as error:
        logger.warning("Workspace record lookup failed: %s", type(error).__name__)
        return LOOKUP_FAILED
    if not invokers:
        return MISSING
    if any(same_identity(invoker, user_email) for invoker in invokers):
        return MATCH
    return DIFFERENT


def _record_mode() -> str:
    mode = (environ.get("WORKSPACE_OWNER_RECORD_MODE") or "log").strip().lower()
    return "log" if mode == "log" else "enforce"


def _project_number(project) -> Optional[str]:
    number = str(getattr(project, "name", "") or "").rsplit("/", 1)[-1]
    return number if number.isdigit() else None


def _require(
    project_id: str,
    user_email: str,
    folder_id,
    build_type,
    kind,
    label=None,
    accept_missing_record=False,
):
    project = _get_project(project_id)
    if (
        project is None
        or _state(project) != ACTIVE
        or project.parent != _folder(folder_id)
    ):
        raise WorkspaceNotFoundError
    labels = dict(project.labels)
    if label is not None and labels.get(label[0]) != label[1]:
        raise WorkspaceNotFoundError
    if not acting_identity_key(user_email) or not same_identity(
        labels.get(OWNER_LABEL), user_email
    ):
        raise NotWorkspaceOwnerError
    state = _creation_record_state(project_id, user_email, build_type)
    if state == MATCH:
        return project
    mode = _record_mode()
    allowed = mode == "log" or (accept_missing_record and state == MISSING)
    event = {"event": RECORD_EVENT}
    number = _project_number(project)
    if number:
        event["project_number"] = number
    event.update(
        kind=kind,
        outcome=state,
        mode=mode,
        decision="allowed" if allowed else "refused",
    )
    logger.warning(json.dumps(event))
    if allowed:
        return project
    if state == LOOKUP_FAILED:
        raise OwnershipCheckUnavailableError
    raise NotWorkspaceOwnerError


def require_workspace_owner(project_id: str, user_email: str):
    """Return the workspace project if ``user_email`` owns it, else raise."""
    from research_environment_api.background.enums import BuildType

    return _require(
        project_id,
        user_email,
        app.config.workbenches_parent_project_id,
        BuildType.WORKSPACE_CREATION,
        "workspace",
    )


def require_workspace_owner_to_stop(project_id: str, user_email: str):
    """For stopping a workbench. As ``require_workspace_owner``; with the
    creation record enforced, the labelled owner of a workspace that has no
    creation record is accepted too. A record that names a different user
    refuses, and a failed record lookup refuses with
    ownership_check_unavailable, as everywhere else."""
    from research_environment_api.background.enums import BuildType

    return _require(
        project_id,
        user_email,
        app.config.workbenches_parent_project_id,
        BuildType.WORKSPACE_CREATION,
        "workspace",
        accept_missing_record=True,
    )


def require_any_workspace_owner(project_id: str, user_email: str):
    """Return the project if ``user_email`` owns it as a workspace or as a
    shared workspace (sharing project), else raise."""
    try:
        return require_workspace_owner(project_id, user_email)
    except WorkspaceNotFoundError:
        return require_shared_workspace_owner(project_id, user_email)


def require_shared_workspace_owner(project_id: str, user_email: str):
    """Return the sharing project if ``user_email`` owns it, else raise."""
    from research_environment_api.background.enums import BuildType

    return _require(
        project_id,
        user_email,
        app.config.sharing_folder_id,
        BuildType.SHARED_WORKSPACE_CREATION,
        "shared_workspace",
        label=SHARING_PROJECT_LABEL,
    )


def _is_recorded_collaborator(project_id: str, user_email: str) -> bool:
    """True if the API's collaborator records list the user as a collaborator
    on a workbench in the project (the records the workspace listing uses for
    workspaces shown as shared with the user)."""
    from research_environment_api.modules.workbench_management.models import (
        CollaboratorStatus,
        WorkbenchCollaboratorData,
    )

    if not acting_identity_key(user_email):
        return False
    try:
        with app.database_session() as session:
            emails = [
                row[0]
                for row in session.query(WorkbenchCollaboratorData.collaborator_email)
                .filter(
                    WorkbenchCollaboratorData.workspace_project_id == project_id,
                    WorkbenchCollaboratorData.status == CollaboratorStatus.SUCCESS,
                )
                .all()
            ]
    except Exception as error:
        logger.warning("Collaborator record lookup failed: %s", type(error).__name__)
        raise OwnershipCheckUnavailableError
    return any(same_identity(email, user_email) for email in emails)


def _billing_account_name(project_id: str) -> str:
    """The billing account the project is connected to ("" for none)."""
    try:
        info = app.config.google_cloud_billing_client.get_project_billing_info(
            name=f"projects/{project_id}"
        )
    except Exception as error:
        logger.warning("Billing lookup failed: %s", type(error).__name__)
        raise OwnershipCheckUnavailableError
    return info.billing_account_name or ""


@dataclass(frozen=True)
class BillingChangeAllowed:
    """The outcome of ``require_billing_change_allowed``. For a member's
    connect, ``seen_billing_account`` is the billing account the workspace
    had when the request was checked ("" for none): the state the change was
    allowed for. None for the owner, who may change any state."""

    project: object
    seen_billing_account: Optional[str] = None


def require_billing_change_allowed(
    project_id: str, user_email: str
) -> BillingChangeAllowed:
    """The owner of either kind of workspace may change its billing account.
    A recorded collaborator in a research workspace may connect a billing
    account only while the workspace has none."""
    try:
        return BillingChangeAllowed(require_any_workspace_owner(project_id, user_email))
    except NotWorkspaceOwnerError:
        pass
    project = _get_project(project_id)
    if (
        project is None
        or _state(project) != ACTIVE
        or project.parent != _folder(app.config.workbenches_parent_project_id)
        or not _is_recorded_collaborator(project_id, user_email)
    ):
        raise NotWorkspaceOwnerError
    seen = _billing_account_name(project_id)
    if seen:
        raise NotWorkspaceOwnerError(
            "Only the workspace owner can change its billing account."
        )
    return BillingChangeAllowed(project, seen_billing_account=seen)


def require_billing_unchanged(project_id: str, allowed: BillingChangeAllowed):
    """Called immediately before the billing write. Reads the workspace's
    billing account again and refuses with billing_changed unless it is still
    the one the change was allowed for."""
    if allowed.seen_billing_account is None:
        return
    if _billing_account_name(project_id) != allowed.seen_billing_account:
        raise BillingChangedError


class NotBillingAccountUserError(OwnershipError):
    default_message = "You cannot use this billing account."


def require_billing_account_user(billing_account_id: str, user_email: str):
    """``user_email`` must hold a role on the billing account itself (owner or
    sharee), as listed by the billing routes."""
    from research_environment_api.modules.billing_management import (
        services as billing_services,
    )

    if not billing_account_id or "/" in billing_account_id:
        raise NotBillingAccountUserError
    try:
        role = billing_services._billing_account_role_for(
            user_email, f"billingAccounts/{billing_account_id}"
        )
    except (google_exceptions.NotFound, google_exceptions.PermissionDenied):
        raise NotBillingAccountUserError
    except Exception as error:
        logger.warning("Billing account lookup failed: %s", type(error).__name__)
        raise OwnershipCheckUnavailableError
    if role is None:
        raise NotBillingAccountUserError
