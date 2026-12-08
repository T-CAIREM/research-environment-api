from flask import request
from collections import defaultdict

from research_environment_api.modules.workspace_management import (
    entities,
    ownership,
    services,
)
from research_environment_api.web.decorators import validate_token
from research_environment_api.modules.monitoring_management import (
    entities as monitoring_entities,
)
from research_environment_api.modules.monitoring_management import (
    services as monitoring_services,
)
from research_environment_api.web.workspace_management import (
    schemas,
    workspace_management_bp,
)
from research_environment_api.background import constants


@workspace_management_bp.post("/create")
@validate_token
def create_workspace():
    """Creates the specified workspace.
    ---
    post:
      tags:
        - workspace_management
      description: Creates the specified workspace.
      requestBody:
        content:
          application/json:
            schema: WorkspaceCreationRequest
      responses:
        200:
          description: Returns the ID of the workflow.
          content:
            application/json:
              schema: WorkspaceWorkflowIdentifier
    """
    body = request.get_json()
    workspace_creation_request = schemas.WorkspaceCreationRequest().load(body)
    ownership.require_billing_account_user(
        workspace_creation_request["billing_account_id"],
        workspace_creation_request["user_email"],
    )
    workspace_creation_entity = entities.WorkspaceCreation(**workspace_creation_request)

    workbench_activity_id = services.create_workspace(workspace_creation_entity)
    workflow_identifier = schemas.WorkspaceWorkflowIdentifier().dump(
        dict(workflow_id=workbench_activity_id)
    )

    return workflow_identifier, 201


@workspace_management_bp.delete("/delete")
@validate_token
def delete_workspace():
    """Deletes the specified workspace.
    ---
    post:
      tags:
        - workspace_management
      description: Deletes the specified workspace.
      requestBody:
        content:
          application/json:
            schema: WorkspaceDeletionRequest
      responses:
        200:
          description: Returns the ID of the workflow.
          content:
            application/json:
              schema: WorkspaceWorkflowIdentifier
    """
    body = request.get_json()
    workspace_deletion_request = schemas.WorkspaceDeletionRequest().load(body)
    ownership.require_workspace_owner(
        workspace_deletion_request["workspace_project_id"],
        workspace_deletion_request["user_email"],
    )
    workspace_deletion_entity = entities.WorkspaceDeletion(**workspace_deletion_request)

    workbench_activity_id = services.delete_workspace(workspace_deletion_entity)
    workflow_identifier = schemas.WorkspaceWorkflowIdentifier().dump(
        dict(workflow_id=workbench_activity_id)
    )

    return workflow_identifier, 201


@workspace_management_bp.get("/<email>")
@validate_token
def list_active_workspaces(email: str):
    """Lists active workspaces for a specified user.
    ---
    get:
      tags:
        - workspace_management
      description: Lists the active workspaces for a specified user.
      parameters:
      - in: path
        name: email
        schema:
          type: string
      responses:
        200:
          description: Returns a list of workspaces.
          content:
            application/json:
              schema:
                type: array
                items: Workspace
    """
    list_active_workspaces_request = schemas.ListActiveWorkspacesRequest().load(
        {"email": email}
    )
    workspace_list_query_entity = entities.WorkspaceListQuery(
        **list_active_workspaces_request
    )

    workspaces = services.list_active_workspaces(workspace_list_query_entity)
    serialized_workspaces = schemas.EntityScaffoldingWorkspaceSchema(many=True).dump(
        workspaces
    )

    return serialized_workspaces, 200


@workspace_management_bp.post("/shared/create")
@validate_token
def create_shared_workspace():
    """Creates a shared workspace where buckets will reside
    ---
    post:
      tags:
        - sharing_management
      description: Creates a workspace according to the specification.
      requestBody:
        content:
          application/json:
            schema: SharedWorkspaceCreationSchema
      responses:
        200:
          description: Returns the ID of the workflow.
          content:
            application/json:
              schema: WorkspaceWorkflowIdentifier
    """
    body = request.get_json()
    shared_workspace_creation_request = schemas.SharedWorkspaceCreationRequest().load(
        body
    )
    ownership.require_billing_account_user(
        shared_workspace_creation_request["billing_account_id"],
        shared_workspace_creation_request["user_email"],
    )
    shared_workspace_creation_entity = entities.SharedWorkspaceCreation(
        **shared_workspace_creation_request
    )

    workbench_activity_id = services.create_shared_workspace(
        shared_workspace_creation_entity
    )
    workflow_identifier = schemas.WorkspaceWorkflowIdentifier().dump(
        dict(workflow_id=workbench_activity_id)
    )

    return workflow_identifier, 200


@workspace_management_bp.delete("/shared/delete")
@validate_token
def delete_shared_workspace():
    """Deletes the specified shared workspace.
    ---
    delete:
      tags:
        - sharing_management
      description: Deletes the specified shared workspace.
      requestBody:
        content:
          application/json:
            schema: SharedWorkspaceDeletionRequest
      responses:
        200:
          description: Returns the ID of the workflow.
          content:
            application/json:
              schema: WorkspaceWorkflowIdentifier
    """
    body = request.get_json()
    workspace_deletion_request = schemas.SharedWorkspaceDeletionRequest().load(body)
    ownership.require_shared_workspace_owner(
        workspace_deletion_request["workspace_project_id"],
        workspace_deletion_request["user_email"],
    )
    workspace_deletion_entity = entities.SharedWorkspaceDeletion(
        **workspace_deletion_request
    )

    workbench_activity_id = services.delete_shared_workspace(workspace_deletion_entity)
    workflow_identifier = schemas.WorkspaceWorkflowIdentifier().dump(
        dict(workflow_id=workbench_activity_id)
    )

    return workflow_identifier, 200


@workspace_management_bp.get("/shared/<email>")
@validate_token
def list_active_shared_workspaces(email: str):
    """Lists active shared workspaces for a specified user.
    ---
    get:
      tags:
        - workspace_management
      description: Lists the active shared workspaces for a specified user.
      parameters:
      - in: path
        name: email
        schema:
          type: string
      responses:
        200:
          description: Returns a list of shared workspaces.
          content:
            application/json:
              schema:
                type: array
                items: SharedWorkspace
    """
    list_active_shared_workspaces_request = (
        schemas.ListActiveSharedWorkspacesRequest().load({"email": email})
    )
    shared_workspace_list_query_entity = entities.SharedWorkspaceListQuery(
        **list_active_shared_workspaces_request
    )

    shared_workspaces = services.list_active_shared_workspaces(
        shared_workspace_list_query_entity
    )
    serialized_shared_workspaces = schemas.EntityScaffoldingWorkspaceSchema(
        many=True
    ).dump(shared_workspaces)

    return serialized_shared_workspaces, 200


@workspace_management_bp.get("/quotas/<workspace_project_id>")
@validate_token
def list_workspace_quotas(workspace_project_id: str):
    """Lists limits and current usage for entities.QUOTAS_TO_LIST quotas.
    ---
    post:
      tags:
        - workspace_management
      description: Lists limits and current usage for entities.QUOTAS_TO_LIST quotas.
      requestBody:
        content:
          application/json:
            schema: ListWorkspaceQuotasRequest
      responses:
        200:
          description: Returns a list of dicts containing quota name, limit and current usage.
          content:
            application/json:
              schema:
                type: array
                items: dict
    """
    user_email = ownership.require_acting_user(
        request.args.get("user_email"), "Quota lookup"
    )
    if user_email:
        ownership.require_workspace_owner(workspace_project_id, user_email)
    regions = list(constants.AVAILABLE_ZONES.keys())
    workspace_list_quotas_query_entity = monitoring_entities.BaseQuotaMetricsEntity(
        workspace_project_id=workspace_project_id
    )
    all_quotas = []
    for region in regions:
        quotas = monitoring_services.check_google_quotas(
            workspace_list_quotas_query_entity,
            monitoring_entities.GeneralQuotaMetrics,
            region=region,
        )
        all_quotas.extend(quotas)
    grouped_quotas = defaultdict(list)
    for quota in all_quotas:
        grouped_quotas[quota.region].append(
            {
                "metric_name": quota.metric_name,
                "limit": quota.limit,
                "usage": quota.usage,
            }
        )
    return grouped_quotas, 200


@workspace_management_bp.post("/update_billing")
@validate_token
def update_workspace_billing_account():
    """Revokes a user's access to a billing account.
    ---
    post:
      tags:
        - workspace_management
      description: Update workspace billing account.
      requestBody:
        content:
          application/json:
            schema: UpdateBillingAccountRequest
      responses:
        200:
          description: Returns an empty object.
          content:
            application/json:
              schema:
    """
    body = request.get_json()
    update_workspace_billing_account_request = (
        schemas.UpdateWorkspaceBillingAccountRequest().load(body)
    )

    workspace_project_id = update_workspace_billing_account_request[
        "workspace_project_id"
    ]
    billing_account_id = update_workspace_billing_account_request["billing_account_id"]
    user_email = ownership.require_acting_user(
        update_workspace_billing_account_request.get("user_email"), "Billing change"
    )
    if user_email:
        allowed = ownership.require_billing_change_allowed(
            workspace_project_id, user_email
        )
        ownership.require_billing_account_user(billing_account_id, user_email)
        # Last step before the write: the billing state the change was
        # allowed for must still be the workspace's state.
        ownership.require_billing_unchanged(workspace_project_id, allowed)

    services.update_workspace_billing_account(workspace_project_id, billing_account_id)

    return {}, 200


@workspace_management_bp.get("/<email>/<project_id>")
@validate_token
def get_project(email: str, project_id: str):
    """Get active workspace for a specified user.
    ---
    get:
      tags:
        - workspace_management
      description: Gets the active workspaces for a specified user.
      parameters:
      - in: path
        name: project_id
        schema:
          type: string
      responses:
        200:
          description: Returns a single workspace.
          content:
            application/json:
              schema:
                type: Workspace
    """
    list_active_workspaces_request = schemas.GetActiveWorkspace().load(
        {"workspace_project_id": project_id, "email": email}
    )
    workspace_get_query_entity = entities.WorkspaceGetQuery(
        **list_active_workspaces_request
    )

    workspaces = services.get_project(
        workspace_get_query_entity.workspace_project_id,
        workspace_get_query_entity.email,
    )
    serialized_workspace = schemas.SimplifiedWorkspace().dump(workspaces)

    return serialized_workspace, 200
