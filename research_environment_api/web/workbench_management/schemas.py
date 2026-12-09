from marshmallow import Schema, fields

from research_environment_api.modules.workbench_management.entities import (
    MachineType,
    WorkbenchType,
    Region,
)

from research_environment_api.modules.workbench_management.entities import (
    WorkbenchStatus,
)


class WorkbenchBase(Schema):
    workbench_type = fields.Enum(WorkbenchType, by_value=True, required=True)
    workspace_project_id = fields.Str(required=True)
    user_email = fields.Str(required=True)


class WorkbenchCreateRequest(WorkbenchBase):
    dataset_identifier = fields.Str(required=True)
    bucket_name = fields.Str(required=True)
    machine_type = fields.Enum(MachineType, by_value=True, required=True)
    memory = fields.Float(required=True)
    cpu = fields.Int(required=True)
    disk_size = fields.Int(required=True)
    user_groups = fields.List(fields.Str(), required=True)
    gpu_accelerator_type = fields.Str(allow_none=True)
    sharing_bucket_identifiers = fields.List(fields.Str())
    collaborators = fields.List(fields.Str(), allow_none=True)
    associated_event = fields.Str(required=False)
    region = fields.Enum(Region, by_value=True, required=True)
    object_prefix = fields.Str(required=False, load_default="")
    writable = fields.Bool(required=False, load_default=False)


class WorkbenchToggleStateRequest(WorkbenchBase):
    workbench_resource_id = fields.Str(required=True)


class WorkbenchUpdateRequest(WorkbenchBase):
    workbench_resource_id = fields.Str(required=True)
    machine_type = fields.Enum(MachineType, by_value=True, required=True)


class WorkbenchDestroyRequest(WorkbenchBase):
    workbench_resource_id = fields.Str(required=True)


class Workbench(Schema):
    gcp_identifier = fields.Str(required=True, attribute="id")
    status = fields.Enum(WorkbenchStatus, by_value=True, required=True)
    dataset_identifier = fields.Str(required=True)
    cpu = fields.Int(required=True)
    memory = fields.Float(required=True)
    disk_size = fields.Int(required=True)
    machine_type = fields.Enum(MachineType, by_value=True, required=True)
    url = fields.URL(required=True)
    workbench_type = fields.Enum(
        WorkbenchType, by_value=True, required=True, attribute="type"
    )
    zone = fields.Str()
    region = fields.Enum(Region, by_value=True, required=True)
    sharing_bucket_identifiers = fields.List(fields.Str())
    collaborators = fields.List(fields.Str(), allow_none=True)
    service_account_name = fields.Str(required=True)
    workbench_owner_username = fields.Str(required=False)
    rstudio_ssl_certificate_expiration_date = fields.Str(
        required=False, allow_none=True
    )
    object_prefix = fields.Str(required=False)
    writable = fields.Bool(required=False)


class WorkbenchWorkflowIdentifier(Schema):
    workflow_id = fields.Str(required=True)


class WorkbenchCollaboratorModificationRequest(Schema):
    service_account_name = fields.Str(required=True)
    workspace_project_id = fields.Str(required=True)
    collaborators = fields.List(fields.Email(), required=True)
    # Optional acting user; when given, the user must own the workspace.
    user_email = fields.Email(load_default=None)


class WorkbenchGetCollaboratorsRequest(Schema):
    service_account_name = fields.Str(required=True)
    workspace_project_id = fields.Str(required=True)
    # Optional acting user; when given, the user must own the workspace.
    user_email = fields.Email(load_default=None)


class WorkbenchCollaboratorList(Schema):
    collaborators = fields.List(fields.Email(), required=True)


class WorkbenchNotificationRequest(Schema):
    service_account_name = fields.Str(required=True)
    workspace_project_id = fields.Str(required=True)
    # Optional acting user; when given, the user must own the workspace.
    user_email = fields.Email(load_default=None)


class NotificationMarkAsViewedRequest(Schema):
    notification_id = fields.UUID(required=True)
    # Optional acting user; when given, the user must own the workspace.
    user_email = fields.Email(load_default=None)


class WorkbenchNotification(Schema):
    id = fields.UUID(required=True)
    email = fields.Email(required=True)
    timestamp = fields.Str(required=True)


class WorkbenchNotificationList(Schema):
    notifications = fields.List(fields.Nested(WorkbenchNotification), required=True)


class WorkbenchRenewSSLCertificateRequest(Schema):
    workspace_project_id = fields.Str(required=True)
    user_email = fields.Str(required=True)
    workbench_resource_id = fields.Str(required=True)
