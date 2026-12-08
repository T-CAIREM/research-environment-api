import uuid

from flask import request
from sqlalchemy.exc import NoResultFound

from research_environment_api.modules.identities import same_identity
from research_environment_api.modules.monitoring_management import monitoring
from research_environment_api.modules.workspace_management import ownership
from research_environment_api.web.decorators import validate_token
from research_environment_api.web.workflow import schemas, workflow_bp

WORKFLOW_NOT_FOUND = {"error": "not_found", "message": "The workflow does not exist."}


@workflow_bp.get("/<workflow_id>")
@validate_token
def get_workflow(workflow_id: str):
    """Fetches the specified workflow.
    ---
    put:
      tags:
        - workflows
      description: Fetches the specified workflow.
      parameters:
      - in: path
        name: workflow_id
        schema:
          type: string
      responses:
        200:
          description: Returns the workflow.
          content:
            application/json:
              schema: Workflow
    """
    try:
        uuid.UUID(workflow_id)
        workflow = monitoring.get_workflow(workflow_id)
    except (ValueError, NoResultFound):
        return WORKFLOW_NOT_FOUND, 404
    # When given, only the user the workflow was started for may read it;
    # required when ACTING_USER_REQUIRED is on.
    user_email = ownership.require_acting_user(
        request.args.get("user_email"), "Workflow lookup"
    )
    if user_email and not same_identity(workflow.invoker_email, user_email):
        return WORKFLOW_NOT_FOUND, 404
    serialized_workflow = schemas.Workflow().dump(workflow)
    return serialized_workflow, 200


@workflow_bp.get("/list/<user_email>")
@validate_token
def list_workflows(user_email):
    workflows_list = monitoring.list_active_workflows(user_email)
    serialized_workflows = schemas.Workflow(many=True).dump(workflows_list)
    return serialized_workflows, 200
