import random
import string
from typing import Iterable, Optional, Union

from google.api_core import exceptions as google_exceptions
from google.cloud import billing_v1
from google.cloud.resourcemanager_v3.types.projects import Project as GoogleProject

from research_environment_api.background import enums, schedulers
from research_environment_api.modules.app import app
from research_environment_api.modules.identities import (
    acting_identity_key,
    same_identity,
)
from research_environment_api.modules.logger import logger
from research_environment_api.modules.workbench_management.services import (
    list_workbenches,
)
from research_environment_api.modules.workbench_management.models import (
    WorkbenchCollaboratorData,
    CollaboratorStatus,
)
from research_environment_api.modules.sharing_management.models import (
    SharingData,
    SharingState,
)
from research_environment_api.modules.sharing_management.services import (
    list_accessible_buckets_in_project,
)
from research_environment_api.modules.workspace_management import entities
from research_environment_api.modules.workspace_management.ownership import (
    ACTIVE,
    OWNER_LABEL,
    SHARING_PROJECT_LABEL,
    WorkspaceListUnavailableError,
    WorkspacesNotConfiguredError,
)
from research_environment_api.modules.monitoring_management import (
    models,
    monitoring as monitoring_services,
)
from research_environment_api.modules.common.error_handlers import (
    safe_google_service_call,
)


def _compute_accessibility(
    billing_info: entities.BillingInfo, service_errors: list
) -> tuple[bool, Optional[str]]:
    """Derive accessibility based on billing and critical service errors.
    Rules (minimal to avoid over-engineering):
      - Inaccessible if billing_account_id missing OR billing disabled.
      - Inaccessible if any service_error of type billing_disabled or permission_denied.
    Returns (is_accessible, reason_or_none).
    """
    reasons: list[str] = []
    if not billing_info.billing_account_id:
        reasons.append("No billing account connected")
    elif not billing_info.billing_enabled:
        reasons.append("Billing account inactive or closed")

    for err in service_errors:
        et = getattr(err, "error_type", "")
        if et in ("billing_disabled", "permission_denied"):
            # Prefer user-friendly message if available
            reasons.append(err.message or et.replace("_", " "))

    if reasons:
        # Deduplicate while preserving order
        seen = set()
        deduped = []
        for r in reasons:
            if r not in seen:
                deduped.append(r)
                seen.add(r)
        return False, "; ".join(deduped)
    return True, None


def create_workspace(workspace_creation: entities.WorkspaceCreation):
    return schedulers.create_workspace(workspace_creation)


def delete_workspace(workspace_deletion: entities.WorkspaceDeletion):
    return schedulers.destroy_workspace(workspace_deletion)


def create_shared_workspace(
    shared_workspace_creation: entities.SharedWorkspaceCreation,
):
    return schedulers.create_shared_workspace(shared_workspace_creation)


def delete_shared_workspace(
    shared_workspace_deletion: entities.SharedWorkspaceDeletion,
):
    from research_environment_api.modules.sharing_management import access

    access.forget_project(shared_workspace_deletion.workspace_project_id)
    return schedulers.destroy_shared_workspace(shared_workspace_deletion)


def list_active_workspaces(
    workspace_list_query: entities.WorkspaceListQuery,
) -> Iterable[Union[entities.Workspace, entities.EntityScaffolding]]:
    gcp_projects = _list_active_google_projects(workspace_list_query.username)
    collaborative_projects = _get_collaborative_workspaces(workspace_list_query.email)

    all_projects = list(gcp_projects)
    owned_project_ids = {project.project_id for project in gcp_projects}

    for collab_project in collaborative_projects:
        if collab_project.project_id not in owned_project_ids:
            all_projects.append(collab_project)

    workflows_in_progress = monitoring_services.list_active_workflows(
        workspace_list_query.email
    )
    provisioned_workspaces = [
        workspace
        for project in all_projects
        if (
            workspace := _build_workspace_entity(
                project, workflows_in_progress, workspace_list_query.email
            )
        )
        is not None
    ]
    provisioned_workspace_ids = [
        workspace.gcp_project_id for workspace in provisioned_workspaces
    ]
    workspace_scaffoldings = [
        entities.EntityScaffolding(
            id=workflow.id,
            gcp_project_id=workflow.workspace_id,
            status=entities.WorkspaceStatus.CREATING,
        )
        for workflow in workflows_in_progress
        if workflow.build_type == enums.BuildType.WORKSPACE_CREATION
        and workflow.workspace_id not in provisioned_workspace_ids
    ]
    return provisioned_workspaces + workspace_scaffoldings


def list_active_shared_workspaces(
    shared_workspace_list_query: entities.SharedWorkspaceListQuery,
) -> Iterable[Union[entities.SharedWorkspace, entities.EntityScaffolding]]:
    gcp_projects = _list_active_shared_google_projects(
        shared_workspace_list_query.email
    )
    workflows_in_progress = monitoring_services.list_active_workflows(
        shared_workspace_list_query.email
    )
    gcp_projects_ids = [gcp_project.project_id for gcp_project in gcp_projects]

    with app.database_session() as session:
        with session.begin():
            shared_buckets = (
                session.query(SharingData)
                .filter_by(
                    accessor_email=shared_workspace_list_query.email,
                    state=SharingState.SHARED,
                )
                .distinct(SharingData.project_id)
                .all()
            )
            session.expunge_all()

    shared_projects = [
        project
        for bucket in shared_buckets
        if bucket.project_id not in gcp_projects_ids
        and (project := get_active_shared_google_project(bucket.project_id)) is not None
    ]

    accessible_workspaces = list(gcp_projects) + shared_projects

    provisioned_workspaces = [
        _build_shared_workspace_entity(
            gcp_project=project,
            workflows_in_progress=workflows_in_progress,
            caller_email=shared_workspace_list_query.email,
            caller_username=shared_workspace_list_query.username,
        )
        for project in accessible_workspaces
    ]
    provisioned_workspace_ids = [
        workspace.gcp_project_id for workspace in provisioned_workspaces
    ]
    workspace_scaffoldings = [
        entities.EntityScaffolding(
            id=workflow.id,
            gcp_project_id=workflow.workspace_id,
            status=entities.WorkspaceStatus.CREATING,
        )
        for workflow in workflows_in_progress
        if workflow.build_type == enums.BuildType.SHARED_WORKSPACE_CREATION
        and workflow.workspace_id not in provisioned_workspace_ids
    ]
    return provisioned_workspaces + workspace_scaffoldings


# Search is eventually consistent (see _list_projects_in_folder): the research
# workspaces below are still searched for, so one created a moment ago can be
# missing from the listing for a few minutes.
def _filter_google_projects(filtering_query: str) -> Iterable[GoogleProject]:
    return app.config.google_cloud_resource_client.search_projects(
        query=filtering_query
    ).projects


def _list_active_google_projects(
    username: str,
) -> Iterable[GoogleProject]:
    filtering_query = f"labels.cloud_identity_username:{username} lifecycleState:ACTIVE parent.id:{app.config.workbenches_parent_project_id}"
    return _filter_google_projects(filtering_query)


def _list_all_active_google_projects() -> Iterable[GoogleProject]:
    filtering_query = (
        f"lifecycleState:ACTIVE parent.id:{app.config.workbenches_parent_project_id}"
    )
    return _filter_google_projects(filtering_query)


def _is_active(project: GoogleProject) -> bool:
    state = getattr(project, "state", None)
    return getattr(state, "name", str(state)) == ACTIVE


def _sharing_folder() -> str:
    """The configured sharing folder's resource name ("folders/<id>").

    The same comparison the shared-bucket check uses, so a project is read
    as a sharing project by both or by neither.
    """
    folder = str(app.config.sharing_folder_id or "").strip().removeprefix("folders/")
    if not folder:
        logger.error("The sharing folder setting holds no value")
        raise WorkspacesNotConfiguredError
    return f"folders/{folder}"


def _get_google_project(project_id: str) -> Optional[GoogleProject]:
    """One project, read by name: strongly consistent, unlike search.

    An id that is not a plain project id would build another resource's
    name, which Resource Manager refuses: nothing is read for it, so one
    malformed id in the share table is skipped rather than ending the whole
    listing (as in ownership._get_project).
    """
    if not project_id or "/" in project_id:
        logger.warning("Skipping a project id that is not a project id")
        return None
    try:
        return app.config.google_cloud_resource_client.get_project(
            name=f"projects/{project_id}"
        )
    except (google_exceptions.NotFound, google_exceptions.PermissionDenied):
        return None


def _list_projects_in_folder(folder: str) -> Iterable[GoogleProject]:
    """The active projects directly under a folder, in one listing call.

    Resource Manager's project *search* is eventually consistent: a project
    created a moment ago is not returned for minutes, so a workspace was
    missing from its owner's listing right after it had been created. A list
    by parent folder is read from the hierarchy and has no such lag; the
    labels are filtered here instead of in the query. Only the folder's
    direct children are listed, which is where the platform creates them.

    The whole folder is read on every call. That is one call per request
    today; a cache or a server-side filter is the answer if the folder grows
    to a size where it is not.

    A failed or refused listing says nothing about the caller, so it is not
    the request's fault and not a 500.
    """
    try:
        projects = list(
            app.config.google_cloud_resource_client.list_projects(parent=folder)
        )
    except Exception as error:
        logger.warning("The folder listing failed: %s", type(error).__name__)
        raise WorkspaceListUnavailableError
    return [project for project in projects if _is_active(project)]


def _is_sharing_project(project: GoogleProject) -> bool:
    key, value = SHARING_PROJECT_LABEL
    return project.labels.get(key) == value


def _list_active_shared_google_projects(
    user_email: str,
) -> Iterable[GoogleProject]:
    """The caller's own sharing projects in the configured folder.

    The owner is matched by the rule the ownership checks use: the caller is
    named by an address, so a bare username names nobody, and an address in
    another domain with the same part before "@" is a different user and
    matches no owner label (identities.acting_identity_key).
    """
    if not acting_identity_key(user_email):
        return []
    return [
        project
        for project in _list_projects_in_folder(_sharing_folder())
        if _is_sharing_project(project)
        and same_identity(project.labels.get(OWNER_LABEL), user_email)
    ]


def get_active_google_project(
    project_id: str,
    username: str,
) -> GoogleProject:
    filtering_query = f"id:{project_id} labels.cloud_identity_username:{username} lifecycleState:ACTIVE"
    return _filter_google_projects(filtering_query)[0]


def get_active_shared_google_project(
    project_id: str,
) -> Optional[GoogleProject]:
    """The active sharing project of that id, or None when it is not one
    (gone, being deleted, never a sharing project, or not in the configured
    sharing folder).

    The folder is required here as well as in the listing: this reads a
    project named by a share row, so a project labelled data-sharing
    somewhere else that the identity can see is not one of this
    deployment's sharing projects.
    """
    project = _get_google_project(project_id)
    if (
        project is None
        or not _is_active(project)
        or not _is_sharing_project(project)
        or project.parent != _sharing_folder()
    ):
        return None
    return project


def _build_workspace_entity(
    gcp_project: GoogleProject,
    workflows_in_progress: Iterable[models.WorkbenchActivity],
    user_email: str = None,
) -> Optional[entities.Workspace]:
    gcp_project_id = gcp_project.project_id
    billing_info_entity = _build_billing_entity(gcp_project.name)
    region = gcp_project.labels["region"]
    is_owner = same_identity(gcp_project.labels["cloud_identity_username"], user_email)

    service_errors = []

    # Safely fetch billing info with error handling
    billing_info_entity, billing_error = safe_google_service_call(
        func=lambda: _build_billing_entity(gcp_project.name),
        resource_id=gcp_project_id,
        service_name="Billing Management",
        operation="get_project_billing_info",
        default_return=entities.BillingInfo(
            billing_account_id=None,
            billing_enabled=False,
        ),
    )

    if billing_error:
        service_errors.append(billing_error)

    # Safely fetch workbenches with error handling
    workbenches, workbench_error = safe_google_service_call(
        func=lambda: list_workbenches(
            gcp_project_id=gcp_project_id,
            workflows_in_progress=workflows_in_progress,
            user_email=user_email,
            is_owner=is_owner,
        ),
        resource_id=gcp_project_id,
        service_name="Workbench Management",
        operation="list_workbenches",
        default_return=[],
    )

    if workbench_error:
        service_errors.append(workbench_error)

    # Return None only if user is not owner, has no workbenches, and no service errors
    # This ensures workspaces with errors are still returned to the user
    if not is_owner and not workbenches and not service_errors:
        return None

    workspace_workflow_in_progress = _match_workspace_workflow(
        gcp_project_id, workflows_in_progress
    )
    status = (
        entities.WORKSPACE_ACTIVITY_TYPE_MAP[workspace_workflow_in_progress.build_type]
        if workspace_workflow_in_progress
        else entities.WorkspaceStatus.CREATED
    )

    is_accessible, denial_reason = _compute_accessibility(
        billing_info_entity, service_errors
    )
    return entities.Workspace(
        gcp_project_id=gcp_project_id,
        billing_info=billing_info_entity,
        workbenches=workbenches,
        status=status,
        is_owner=is_owner,
        service_errors=service_errors,
        is_accessible=is_accessible,
        access_denial_reason=denial_reason,
    )


def _build_shared_workspace_entity(
    gcp_project: GoogleProject,
    workflows_in_progress: Iterable[models.WorkbenchActivity],
    caller_email: str,
    caller_username: str,
) -> entities.SharedWorkspace:
    gcp_project_id = gcp_project.project_id

    service_errors = []

    # Safely fetch billing info with error handling
    billing_info_entity, billing_error = safe_google_service_call(
        func=lambda: _build_billing_entity(gcp_project.name),
        resource_id=gcp_project_id,
        service_name="Billing Management",
        operation="get_project_billing_info",
        default_return=entities.BillingInfo(
            billing_account_id=None,
            billing_enabled=False,
        ),
    )

    if billing_error:
        service_errors.append(billing_error)

    # Safely fetch buckets with error handling
    buckets, bucket_error = safe_google_service_call(
        func=lambda: list_accessible_buckets_in_project(
            gcp_project_id=gcp_project_id,
            username=caller_username,
            caller_email=caller_email,
        ),
        resource_id=gcp_project_id,
        service_name="Storage Management",
        operation="list_accessible_buckets",
        default_return=[],
    )

    if bucket_error:
        service_errors.append(bucket_error)

    workspace_workflow_in_progress = _match_workspace_workflow(
        gcp_project_id, workflows_in_progress
    )
    status = (
        entities.WORKSPACE_ACTIVITY_TYPE_MAP[workspace_workflow_in_progress.build_type]
        if workspace_workflow_in_progress
        else entities.WorkspaceStatus.CREATED
    )
    is_owner = same_identity(
        gcp_project.labels["cloud_identity_username"], caller_username
    )
    is_accessible, denial_reason = _compute_accessibility(
        billing_info_entity, service_errors
    )
    return entities.SharedWorkspace(
        gcp_project_id=gcp_project_id,
        billing_info=billing_info_entity,
        buckets=buckets,
        status=status,
        is_owner=is_owner,
        service_errors=service_errors,
        is_accessible=is_accessible,
        access_denial_reason=denial_reason,
    )


def _build_billing_entity(project_name: str):
    billing_info = app.config.google_cloud_billing_client.get_project_billing_info(
        name=project_name
    )
    raw_billing_account_name = billing_info.billing_account_name
    # Format: billingAccounts/<billing_account_id>
    if raw_billing_account_name:
        _, raw_billing_account_name = billing_info.billing_account_name.split("/")

    billing_info_entity = entities.BillingInfo(
        billing_account_id=raw_billing_account_name,
        billing_enabled=billing_info.billing_enabled,
    )
    return billing_info_entity


def _match_workspace_workflow(
    gcp_project_id: str, workflows_in_progress: Iterable[models.WorkbenchActivity]
) -> Optional[models.WorkbenchActivity]:
    return next(
        filter(
            lambda workflow: workflow.workspace_id == gcp_project_id
            and workflow.build_type
            in [
                enums.BuildType.WORKSPACE_CREATION,
                enums.BuildType.WORKSPACE_DELETION,
                enums.BuildType.SHARED_WORKSPACE_CREATION,
                enums.BuildType.SHARED_WORKSPACE_DELETION,
            ],
            workflows_in_progress,
        ),
        None,
    )


def _get_collaborative_workspaces(email: str) -> list:
    collaborative_workspace_ids = set()

    with app.database_session() as session:
        with session.begin():
            collaborator_entries = (
                session.query(WorkbenchCollaboratorData)
                .filter_by(
                    collaborator_email=email,
                    status=CollaboratorStatus.SUCCESS,
                )
                .all()
            )
            for entry in collaborator_entries:
                collaborative_workspace_ids.add(entry.workspace_project_id)

    collaborative_projects = []
    for workspace_id in collaborative_workspace_ids:
        try:
            project = _get_google_project(workspace_id)
        except Exception:
            continue
        if project is not None and _is_active(project):
            collaborative_projects.append(project)

    return collaborative_projects


def generate_resource_name_from_dataset_identifier(dataset_identifier: str) -> str:
    return f"{dataset_identifier[:15]}-{''.join(random.choices(string.ascii_lowercase, k=5))}"


def update_workspace_billing_account(workspace_id: str, billing_account_id: str):
    billing_info = billing_v1.ProjectBillingInfo(
        billing_account_name=f"billingAccounts/{billing_account_id}",
        billing_enabled=True,
    )
    project_name = f"projects/{workspace_id}"
    app.config.google_cloud_billing_client.update_project_billing_info(
        name=project_name, project_billing_info=billing_info
    )


def get_project(gcp_project_id: str, email: str):
    gcp_project = app.config.google_cloud_resource_client.get_project(
        request={"name": f"projects/{gcp_project_id}"}
    )
    workflows_in_progress = monitoring_services.list_active_workflows(email)
    gcp_project_id = gcp_project.project_id
    region = gcp_project.labels["region"]
    owner = gcp_project.labels["cloud_identity_username"]

    workspace_workflow_in_progress = _match_workspace_workflow(
        gcp_project_id, workflows_in_progress
    )
    status = (
        entities.WORKSPACE_ACTIVITY_TYPE_MAP[workspace_workflow_in_progress.build_type]
        if workspace_workflow_in_progress
        else entities.WorkspaceStatus.CREATED
    )
    return entities.SimplifiedWorkspace(
        gcp_project_id=gcp_project_id,
        status=status,
        owner=owner,
        **({"region": region} if region else {}),
    )
