"""Whose workspace is it.

A workspace project belongs to a user when it is an ACTIVE project directly
under the configured workspaces folder (WORKBENCHES_PARENT_PROJECT_ID) whose
``cloud_identity_username`` label is the user's cloud-identity username: the
same rule the workspace listing uses. A shared workspace (sharing project)
belongs to a user when it is an ACTIVE project directly under the configured
sharing folder, labelled ``type=data-sharing``, with the same owner label.

Every route that acts on a project for a user calls one of the ``require_*``
functions first. The project is read from Resource Manager on each call; a
lookup failure refuses the request (nothing is cached).

Refusals carry a stable code:
- 404 ``not_found``: the project does not exist, is not active, or is not a
  workspace of the expected kind;
- 403 ``not_authorized``: the project is a workspace of another user;
- 503 ``ownership_check_unavailable``: the lookup failed; retry later.
"""

from typing import Optional

from google.api_core import exceptions as google_exceptions

from research_environment_api.modules.app import app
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


def username_of(email: str) -> str:
    return email.split("@")[0]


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


def _require(project_id: str, user_email: str, folder_id, label=None):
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
    if not user_email or labels.get(OWNER_LABEL) != username_of(user_email):
        raise NotWorkspaceOwnerError
    return project


def require_workspace_owner(project_id: str, user_email: str):
    """Return the workspace project if ``user_email`` owns it, else raise."""
    return _require(project_id, user_email, app.config.workbenches_parent_project_id)


def require_any_workspace_owner(project_id: str, user_email: str):
    """Return the project if ``user_email`` owns it as a workspace or as a
    shared workspace (sharing project), else raise."""
    try:
        return require_workspace_owner(project_id, user_email)
    except WorkspaceNotFoundError:
        return require_shared_workspace_owner(project_id, user_email)


def require_shared_workspace_owner(project_id: str, user_email: str):
    """Return the sharing project if ``user_email`` owns it, else raise."""
    return _require(
        project_id,
        user_email,
        app.config.sharing_folder_id,
        label=SHARING_PROJECT_LABEL,
    )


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
