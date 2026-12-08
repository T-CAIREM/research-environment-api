import json
from typing import Optional, List

from google.cloud.devtools import cloudbuild_v1

from research_environment_api.modules.workbench_management.utils import (
    format_gpu_accelerator_type,
    normalize_associated_event,
)
from research_environment_api.background import build_templates
from research_environment_api.modules.app import app
from research_environment_api.modules.workbench_management.entities import (
    MachineType,
    Region,
    WorkbenchType,
)


def _state_bucket_substitutions(*kinds: str) -> dict:
    """Substitutions consumed by the backend-rewrite (python3.py) steps: which
    GCS bucket each terraform root stores its per-instance state in."""
    buckets = {
        "workspace": ("_WORKSPACE_STATE_BUCKET", app.config.workspace_state_bucket),
        "vpc": ("_VPC_STATE_BUCKET", app.config.vpc_state_bucket),
        "jupyter": ("_JUPYTER_STATE_BUCKET", app.config.jupyter_state_bucket),
        "rstudio": ("_RSTUDIO_STATE_BUCKET", app.config.rstudio_state_bucket),
        "sharing": ("_SHARING_STATE_BUCKET", app.config.sharing_state_bucket),
    }
    return dict(buckets[k] for k in kinds)


def _base_build() -> cloudbuild_v1.Build:
    cloud_build = cloudbuild_v1.Build()
    cloud_build.service_account = app.config.cloud_build_service_account_name
    cloud_build.options = {"logging": "CLOUD_LOGGING_ONLY"}
    cloud_build.available_secrets = {
        "secret_manager": [
            {
                "version_name": app.config.github_ssh_key_ksm_id,
                "env": "GITHUB_SSH_KEY",
            }
        ]
    }

    return cloud_build


def _rstudio_base_build() -> cloudbuild_v1.Build:
    # RStudio builds additionally expose the TLS cert secret to the build so the
    # full certificate chain can be written to a tfvars file at build time. The
    # chain is too long (>4000 chars) for a Cloud Build substitution, and a
    # trimmed chain fails validation for clients without AIA fetching.
    cloud_build = _base_build()
    cloud_build.available_secrets = {
        "secret_manager": [
            {
                "version_name": app.config.github_ssh_key_ksm_id,
                "env": "GITHUB_SSH_KEY",
            },
            {
                "version_name": app.config.rstudio_certificate_secret_id,
                "env": "RSTUDIO_CERTIFICATE_SECRET",
            },
        ]
    }

    return cloud_build


RSTUDIO_IMAGE_FAMILY_STEPS = (
    "rstudio_workbench_creation_terraform_plan",
    "rstudio_workbench_update_terraform_apply",
)
RSTUDIO_IMAGE_FAMILY_ENV = "TF_VAR_vm_image_family=${_RSTUDIO_VM_IMAGE_FAMILY}"


def _rstudio_steps_and_family(steps: list, substitutions: dict) -> list:
    """With RSTUDIO_VM_IMAGE_FAMILY set, the RStudio terraform steps also get
    TF_VAR_vm_image_family; unset, the steps are returned unchanged."""
    family = app.config.rstudio_vm_image_family
    if not family:
        return steps
    substitutions["_RSTUDIO_VM_IMAGE_FAMILY"] = family
    return [
        (
            {**step, "env": [*step["env"], RSTUDIO_IMAGE_FAMILY_ENV]}
            if step.get("id") in RSTUDIO_IMAGE_FAMILY_STEPS
            else step
        )
        for step in steps
    ]


def create_jupyter_workbench_build(
    workspace_project_id: str,
    region: Region,
    zone: str,
    machine_type: MachineType,
    disk_size: int,
    instance_name: str,
    service_account_name: str,
    gpu_accelerator_type: Optional[str],
    dataset_identifier: str,
    user_email: str,
    bucket_name: str,
    vm_image: str,
    sharing_bucket_permission_dict: dict[str, str],
    user_permissions_list: list[str],
    collaborative: str,
    associated_event: str,
    object_prefix: str = "",
    writable: bool = False,
    vm_image_family: str = "",
) -> cloudbuild_v1.Build:
    cloud_build = _base_build()
    cloud_build.steps = build_templates.CREATE_JUPYTER_WORKBENCH_STEPS
    cloud_build.substitutions = {
        **_state_bucket_substitutions("jupyter"),
        "_PROJECT_ID": workspace_project_id,
        "_REGION": region.value,
        "_ZONE": zone,
        "_MACHINE_TYPE": machine_type.value,
        "_DISK_SIZE": str(disk_size),
        "_GPU_ACCELERATOR": format_gpu_accelerator_type(gpu_accelerator_type),
        "_DATASET": dataset_identifier,
        "_EMAIL_ID": user_email,
        "_BUCKET_NAME": bucket_name,
        "_VM_IMAGE": vm_image,
        "_JUPYTER_STARTUP_SCRIPT_BUCKET": app.config.jupyter_startup_script,
        "_INSTANCE_NAME": instance_name,
        "_SERVICE_ACCOUNT_NAME": service_account_name,
        "_WORKBENCH_TYPE": WorkbenchType.JUPYTER,
        "_SHARING_BUCKET_IDENTIFIERS": ",".join(sharing_bucket_permission_dict.keys()),
        "_SHARING_BUCKET_PERMISSIONS": ",".join(
            sharing_bucket_permission_dict.values()
        ),
        "_USER_PERMISSIONS_LIST": ",".join(user_permissions_list),
        "_TERRAFORM_REPO_NAME": app.config.terraform_repo_name,
        "_TERRAFORM_BRANCH_NAME": app.config.terraform_branch_name,
        "_COLLABORATIVE": collaborative,
        "_ORGANIZATION_ID": app.config.organization_id,
        "_ASSOCIATED_EVENT": normalize_associated_event(associated_event),
        "_OBJECT_PREFIX": object_prefix,
        "_WRITABLE": "true" if writable else "false",
        "_VM_IMAGE_FAMILY": vm_image_family,
    }

    return cloud_build


def update_jupyter_workbench_build(
    workspace_project_id: str,
    zone: str,
    machine_type: MachineType,
    dataset_identifier: str,
    bucket_name: str,
    instance_name: str,
    sharing_bucket_permission_dict: dict[str, str],
) -> cloudbuild_v1.Build:
    cloud_build = _base_build()
    cloud_build.steps = build_templates.UPDATE_JUPYTER_WORKBENCH_STEPS
    cloud_build.substitutions = {
        **_state_bucket_substitutions("jupyter"),
        "_MACHINE_TYPE": machine_type.value,
        "_PROJECT_ID": workspace_project_id,
        "_INSTANCE_NAME": instance_name,
        "_BUCKET_NAME": bucket_name,
        "_ZONE": zone,
        "_SHARING_BUCKET_IDENTIFIERS": ",".join(sharing_bucket_permission_dict.keys()),
        "_SHARING_BUCKET_PERMISSIONS": ",".join(
            sharing_bucket_permission_dict.values()
        ),
        "_JUPYTER_STARTUP_SCRIPT_BUCKET_NAME": f"gs://{app.config.jupyter_startup_script}/{workspace_project_id}-{instance_name}-{dataset_identifier}-startup-script.sh",
        "_TERRAFORM_REPO_NAME": app.config.terraform_repo_name,
        "_TERRAFORM_BRANCH_NAME": app.config.terraform_branch_name,
    }

    return cloud_build


def destroy_jupyter_workbench_build(
    workspace_project_id: str,
    region: Region,
    zone: str,
    machine_type: MachineType,
    disk_size: int,
    gpu_accelerator_type: Optional[str],
    dataset_identifier: str,
    user_email: str,
    bucket_name: str,
    vm_image: str,
    instance_name: str,
    service_account_name: str,
    sharing_bucket_identifiers: list[str],
    collaborative: str,
    object_prefix: str = "",
    writable: bool = False,
) -> cloudbuild_v1.Build:
    cloud_build = _base_build()
    cloud_build.steps = build_templates.DESTROY_JUPYTER_WORKBENCH_STEPS
    cloud_build.substitutions = {
        **_state_bucket_substitutions("jupyter"),
        "_MACHINE_TYPE": machine_type.value,
        "_PROJECT_ID": workspace_project_id,
        "_REGION": region.value,
        "_DATASET": dataset_identifier,
        "_EMAIL_ID": user_email,
        "_BUCKET_NAME": bucket_name,
        "_DISK_SIZE": str(disk_size),
        "_GPU_ACCELERATOR": format_gpu_accelerator_type(gpu_accelerator_type),
        "_VM_IMAGE": vm_image,
        "_INSTANCE_NAME": instance_name,
        "_ZONE": zone,
        "_JUPYTER_STARTUP_SCRIPT_BUCKET": app.config.jupyter_startup_script,
        "_SERVICE_ACCOUNT_NAME": service_account_name,
        "_WORKBENCH_TYPE": WorkbenchType.JUPYTER,
        "_SHARING_BUCKET_IDENTIFIERS": ",".join(sharing_bucket_identifiers),
        "_TERRAFORM_REPO_NAME": app.config.terraform_repo_name,
        "_TERRAFORM_BRANCH_NAME": app.config.terraform_branch_name,
        "_COLLABORATIVE": collaborative,
        "_ORGANIZATION_ID": app.config.organization_id,
        "_OBJECT_PREFIX": object_prefix,
        "_WRITABLE": "true" if writable else "false",
    }

    return cloud_build


def create_workspace_build(
    billing_account_id: str,
    workspace_project_id: str,
    user_email: str,
    user_permissions_list: list[str],
):
    cloud_build = _base_build()
    cloud_build.steps = build_templates.CREATE_WORKSPACE_STEPS
    cloud_build.substitutions = {
        **_state_bucket_substitutions("workspace", "vpc"),
        "_BILLING_ACCOUNT": billing_account_id,
        "_PROJECT_ID": workspace_project_id,
        "_EMAIL_ID": user_email,
        "_WORKSPACE_CONTROLLER_PROJECT_NAME": app.config.project_id,
        "_PERIMETER_NAME": app.config.vpc_secure_perimeter_name,
        "_USER_PERMISSIONS_LIST": ",".join(user_permissions_list),
        "_TERRAFORM_REPO_NAME": app.config.terraform_repo_name,
        "_TERRAFORM_BRANCH_NAME": app.config.terraform_branch_name,
        "_GOOGLE_WORKSPACES_FOLDER_ID": app.config.workbenches_parent_project_id,
    }

    return cloud_build


def create_shared_workspace_build(
    billing_account_id: str,
    workspace_project_id: str,
    user_email: str,
):
    cloud_build = _base_build()
    cloud_build.steps = build_templates.CREATE_SHARED_WORKSPACE_STEPS
    cloud_build.substitutions = {
        **_state_bucket_substitutions("sharing", "vpc"),
        "_BILLING_ACCOUNT": billing_account_id,
        "_PROJECT_ID": workspace_project_id,
        "_EMAIL_ID": user_email,
        "_SHARING_FOLDER_ID": app.config.sharing_folder_id,
        "_PERIMETER_NAME": app.config.vpc_secure_perimeter_name,
        "_TERRAFORM_REPO_NAME": app.config.terraform_repo_name,
        "_TERRAFORM_BRANCH_NAME": app.config.terraform_branch_name,
    }

    return cloud_build


def create_collaborative_workbench_build(
    workspace_project_id: str,
    region: Region,
    zone: str,
    machine_type: MachineType,
    disk_size: int,
    instance_name: str,
    service_account_name: str,
    gpu_accelerator_type: Optional[str],
    dataset_identifier: str,
    user_email: str,
    bucket_name: str,
    vm_image: str,
    sharing_bucket_permission_dict: dict[str, str],
    user_permissions_list: list[str],
    collaborative: str,
    associated_event: str,
) -> cloudbuild_v1.Build:
    cloud_build = _base_build()
    cloud_build.steps = build_templates.CREATE_COLLABORATIVE_WORKBENCH_STEPS
    cloud_build.substitutions = {
        **_state_bucket_substitutions("jupyter"),
        "_PROJECT_ID": workspace_project_id,
        "_REGION": region.value,
        "_ZONE": zone,
        "_MACHINE_TYPE": machine_type.value,
        "_DISK_SIZE": str(disk_size),
        "_GPU_ACCELERATOR": format_gpu_accelerator_type(gpu_accelerator_type),
        "_DATASET": dataset_identifier,
        "_EMAIL_ID": user_email,
        "_BUCKET_NAME": bucket_name,
        "_VM_IMAGE": vm_image,
        "_JUPYTER_STARTUP_SCRIPT_BUCKET": app.config.jupyter_startup_script,
        "_INSTANCE_NAME": instance_name,
        "_SERVICE_ACCOUNT_NAME": service_account_name,
        "_WORKBENCH_TYPE": WorkbenchType.COLLABORATIVE,
        "_SHARING_BUCKET_IDENTIFIERS": ",".join(sharing_bucket_permission_dict.keys()),
        "_SHARING_BUCKET_PERMISSIONS": ",".join(
            sharing_bucket_permission_dict.values()
        ),
        "_USER_PERMISSIONS_LIST": ",".join(user_permissions_list),
        "_TERRAFORM_REPO_NAME": app.config.terraform_repo_name,
        "_TERRAFORM_BRANCH_NAME": app.config.terraform_branch_name,
        "_COLLABORATIVE": collaborative,
        "_ORGANIZATION_ID": app.config.organization_id,
        "_ASSOCIATED_EVENT": normalize_associated_event(associated_event),
    }

    return cloud_build


def update_collaborative_workbench_build(
    workspace_project_id: str,
    zone: str,
    machine_type: MachineType,
    dataset_identifier: str,
    bucket_name: str,
    instance_name: str,
    sharing_bucket_permission_dict: dict[str, str],
) -> cloudbuild_v1.Build:
    cloud_build = _base_build()
    cloud_build.steps = build_templates.UPDATE_COLLABORATIVE_WORKBENCH_STEPS
    cloud_build.substitutions = {
        **_state_bucket_substitutions("jupyter"),
        "_MACHINE_TYPE": machine_type.value,
        "_PROJECT_ID": workspace_project_id,
        "_INSTANCE_NAME": instance_name,
        "_BUCKET_NAME": bucket_name,
        "_ZONE": zone,
        "_SHARING_BUCKET_IDENTIFIERS": ",".join(sharing_bucket_permission_dict.keys()),
        "_SHARING_BUCKET_PERMISSIONS": ",".join(
            sharing_bucket_permission_dict.values()
        ),
        "_JUPYTER_STARTUP_SCRIPT_BUCKET_NAME": f"gs://{app.config.jupyter_startup_script}/{workspace_project_id}-{instance_name}-{dataset_identifier}-startup-script.sh",
        "_TERRAFORM_REPO_NAME": app.config.terraform_repo_name,
        "_TERRAFORM_BRANCH_NAME": app.config.terraform_branch_name,
    }

    return cloud_build


def destroy_collaborative_workbench_build(
    workspace_project_id: str,
    region: Region,
    zone: str,
    machine_type: MachineType,
    disk_size: int,
    gpu_accelerator_type: Optional[str],
    dataset_identifier: str,
    user_email: str,
    bucket_name: str,
    vm_image: str,
    instance_name: str,
    service_account_name: str,
    sharing_bucket_identifiers: list[str],
    collaborative: str,
) -> cloudbuild_v1.Build:
    cloud_build = _base_build()
    cloud_build.steps = build_templates.DESTROY_COLLABORATIVE_WORKBENCH_STEPS
    cloud_build.substitutions = {
        **_state_bucket_substitutions("jupyter"),
        "_MACHINE_TYPE": machine_type.value,
        "_PROJECT_ID": workspace_project_id,
        "_REGION": region.value,
        "_DATASET": dataset_identifier,
        "_EMAIL_ID": user_email,
        "_BUCKET_NAME": bucket_name,
        "_DISK_SIZE": str(disk_size),
        "_GPU_ACCELERATOR": format_gpu_accelerator_type(gpu_accelerator_type),
        "_VM_IMAGE": vm_image,
        "_INSTANCE_NAME": instance_name,
        "_ZONE": zone,
        "_JUPYTER_STARTUP_SCRIPT_BUCKET": app.config.jupyter_startup_script,
        "_SERVICE_ACCOUNT_NAME": service_account_name,
        "_WORKBENCH_TYPE": WorkbenchType.JUPYTER,
        "_SHARING_BUCKET_IDENTIFIERS": ",".join(sharing_bucket_identifiers),
        "_TERRAFORM_REPO_NAME": app.config.terraform_repo_name,
        "_TERRAFORM_BRANCH_NAME": app.config.terraform_branch_name,
        "_COLLABORATIVE": collaborative,
        "_ORGANIZATION_ID": app.config.organization_id,
    }

    return cloud_build


def destroy_workspace_build(
    billing_account_id: str, workspace_project_id: str, user_email: str
):
    cloud_build = _base_build()
    cloud_build.steps = build_templates.DESTROY_WORKSPACE_STEPS
    cloud_build.substitutions = {
        **_state_bucket_substitutions("workspace", "vpc"),
        "_BILLING_ACCOUNT": billing_account_id,
        "_PROJECT_ID": workspace_project_id,
        "_EMAIL_ID": user_email,
        "_WORKSPACE_CONTROLLER_PROJECT_NAME": app.config.project_id,
        "_PERIMETER_NAME": app.config.vpc_secure_perimeter_name,
        "_TERRAFORM_REPO_NAME": app.config.terraform_repo_name,
        "_TERRAFORM_BRANCH_NAME": app.config.terraform_branch_name,
        "_GOOGLE_WORKSPACES_FOLDER_ID": app.config.workbenches_parent_project_id,
    }

    return cloud_build


def destroy_shared_workspace_build(
    billing_account_id: str,
    workspace_project_id: str,
    user_email: str,
):
    cloud_build = _base_build()
    cloud_build.steps = build_templates.DESTROY_SHARED_WORKSPACE_STEPS
    cloud_build.substitutions = {
        **_state_bucket_substitutions("sharing", "vpc"),
        "_BILLING_ACCOUNT": billing_account_id,
        "_PROJECT_ID": workspace_project_id,
        "_EMAIL_ID": user_email,
        "_SHARING_FOLDER_ID": app.config.sharing_folder_id,
        "_PERIMETER_NAME": app.config.vpc_secure_perimeter_name,
        "_TERRAFORM_REPO_NAME": app.config.terraform_repo_name,
        "_TERRAFORM_BRANCH_NAME": app.config.terraform_branch_name,
    }

    return cloud_build


def _normalize_gpu_accelerator_type(gpu_accelerator_type: Optional[str]) -> str:
    return gpu_accelerator_type or ""


def _fetch_rstudio_certificate(secret_resource_name: str) -> dict:
    response = app.config.google_secret_manager_client.access_secret_version(
        request={"name": secret_resource_name}
    )
    secret_json = response.payload.data.decode("UTF-8")
    return json.loads(secret_json)


def create_rstudio_workbench_build(
    workspace_project_id: str,
    workspace_numeric_id: str,
    region: Region,
    zone: str,
    machine_type: MachineType,
    disk_size: int,
    instance_name: str,
    service_account_name: str,
    gpu_accelerator_type: Optional[str],
    dataset_identifier: str,
    user_email: str,
    bucket_name: str,
    sharing_bucket_permission_dict: dict[str, str],
    user_permissions_list: list[str],
    associated_event: str,
    object_prefix: str = "",
    writable: bool = False,
) -> cloudbuild_v1.Build:
    rstudio_certificate_data = _fetch_rstudio_certificate(
        secret_resource_name=app.config.rstudio_certificate_secret_id
    )
    cloud_build = _rstudio_base_build()
    substitutions = {
        **_state_bucket_substitutions("rstudio"),
        "_PROJECT_ID": workspace_project_id,
        "_REGION": region.value,
        "_ZONE": zone,
        "_MACHINE_TYPE": machine_type.value,
        "_DISK_SIZE": str(disk_size),
        "_GPU_ACCELERATOR": _normalize_gpu_accelerator_type(gpu_accelerator_type),
        "_DATASET": dataset_identifier,
        "_EMAIL_ID": user_email,
        "_BUCKET_NAME": bucket_name,
        "_VM_IMAGE": app.config.rstudio_image_url,
        "_BRAND_NAME": f"projects/{workspace_numeric_id}/brands/{workspace_numeric_id}",
        "_RSTUDIO_STARTUP_SCRIPT_BUCKET": app.config.rstudio_startup_script,
        "_INSTANCE_NAME": instance_name,
        "_SERVICE_ACCOUNT_NAME": service_account_name,
        "_NETWORK_NAME": app.config.network_name,
        "_RSTUDIO_DNS_PROJECT": app.config.rstudio_dns_project,
        "_RSTUDIO_DNS_ZONE": app.config.rstudio_dns_zone,
        "_RSTUDIO_DOMAIN_NAME": app.config.rstudio_domain_name,
        "_RSTUDIO_SSL_PRIVATE_KEY": rstudio_certificate_data["tls_key"],
        "_RSTUDIO_SSL_EXPIRATION_DATE": rstudio_certificate_data["expiration_date"],
        "_WORKBENCH_TYPE": WorkbenchType.RSTUDIO,
        "_SHARING_BUCKET_IDENTIFIERS": ",".join(sharing_bucket_permission_dict.keys()),
        "_SHARING_BUCKET_PERMISSIONS": ",".join(
            sharing_bucket_permission_dict.values()
        ),
        "_USER_PERMISSIONS_LIST": ",".join(user_permissions_list),
        "_TERRAFORM_REPO_NAME": app.config.terraform_repo_name,
        "_TERRAFORM_BRANCH_NAME": app.config.terraform_branch_name,
        "_ASSOCIATED_EVENT": normalize_associated_event(associated_event),
        "_OBJECT_PREFIX": object_prefix,
        "_WRITABLE": "true" if writable else "false",
    }
    cloud_build.steps = _rstudio_steps_and_family(
        build_templates.CREATE_RSTUDIO_WORKBENCH_STEPS, substitutions
    )
    cloud_build.substitutions = substitutions

    return cloud_build


def update_rstudio_workbench_build(
    workspace_project_id: str,
    region: Region,
    zone: str,
    machine_type: MachineType,
    disk_size: int,
    instance_name: str,
    service_account_name: str,
    gpu_accelerator_type: Optional[str],
    dataset_identifier: str,
    user_email: str,
    bucket_name: str,
    vm_image: str,
    brand_name: str,
    sharing_bucket_permission_dict: dict[str, str],
    user_permissions_list: list[str],
    object_prefix: str = "",
    writable: bool = False,
) -> cloudbuild_v1.Build:
    rstudio_certificate_data = _fetch_rstudio_certificate(
        secret_resource_name=app.config.rstudio_certificate_secret_id
    )
    cloud_build = _rstudio_base_build()
    substitutions = {
        **_state_bucket_substitutions("rstudio"),
        "_PROJECT_ID": workspace_project_id,
        "_REGION": region.value,
        "_ZONE": zone,
        "_MACHINE_TYPE": machine_type.value,
        "_DISK_SIZE": str(disk_size),
        "_GPU_ACCELERATOR": _normalize_gpu_accelerator_type(gpu_accelerator_type),
        "_DATASET": dataset_identifier,
        "_EMAIL_ID": user_email,
        "_BUCKET_NAME": bucket_name,
        "_VM_IMAGE": vm_image,
        "_BRAND_NAME": brand_name,
        "_RSTUDIO_STARTUP_SCRIPT_BUCKET": app.config.rstudio_startup_script,
        "_INSTANCE_NAME": instance_name,
        "_SERVICE_ACCOUNT_NAME": service_account_name,
        "_NETWORK_NAME": app.config.network_name,
        "_RSTUDIO_DNS_PROJECT": app.config.rstudio_dns_project,
        "_RSTUDIO_DNS_ZONE": app.config.rstudio_dns_zone,
        "_RSTUDIO_DOMAIN_NAME": app.config.rstudio_domain_name,
        "_RSTUDIO_SSL_PRIVATE_KEY": rstudio_certificate_data["tls_key"],
        "_RSTUDIO_SSL_EXPIRATION_DATE": rstudio_certificate_data["expiration_date"],
        "_WORKBENCH_TYPE": WorkbenchType.RSTUDIO,
        "_SHARING_BUCKET_IDENTIFIERS": ",".join(sharing_bucket_permission_dict.keys()),
        "_SHARING_BUCKET_PERMISSIONS": ",".join(
            sharing_bucket_permission_dict.values()
        ),
        "_USER_PERMISSIONS_LIST": ",".join(user_permissions_list),
        "_TERRAFORM_REPO_NAME": app.config.terraform_repo_name,
        "_TERRAFORM_BRANCH_NAME": app.config.terraform_branch_name,
        "_OBJECT_PREFIX": object_prefix,
        "_WRITABLE": "true" if writable else "false",
    }
    cloud_build.steps = _rstudio_steps_and_family(
        build_templates.UPDATE_RSTUDIO_WORKBENCH_STEPS, substitutions
    )
    cloud_build.substitutions = substitutions

    return cloud_build


def destroy_rstudio_workbench_build(
    workspace_project_id: str,
    region: Region,
    zone: str,
    machine_type: MachineType,
    disk_size: int,
    instance_name: str,
    service_account_name: str,
    gpu_accelerator_type: Optional[str],
    dataset_identifier: str,
    user_email: str,
    bucket_name: str,
    vm_image: str,
    brand_name: str,
    sharing_bucket_identifiers: list[str],
    object_prefix: str = "",
    writable: bool = False,
) -> cloudbuild_v1.Build:
    rstudio_certificate_data = _fetch_rstudio_certificate(
        secret_resource_name=app.config.rstudio_certificate_secret_id
    )
    cloud_build = _rstudio_base_build()
    cloud_build.steps = build_templates.DESTROY_RSTUDIO_WORKBENCH_STEPS
    cloud_build.substitutions = {
        **_state_bucket_substitutions("rstudio"),
        "_PROJECT_ID": workspace_project_id,
        "_REGION": region.value,
        "_ZONE": zone,
        "_MACHINE_TYPE": machine_type.value,
        "_DISK_SIZE": str(disk_size),
        "_GPU_ACCELERATOR": _normalize_gpu_accelerator_type(gpu_accelerator_type),
        "_DATASET": dataset_identifier,
        "_EMAIL_ID": user_email,
        "_BUCKET_NAME": bucket_name,
        "_VM_IMAGE": vm_image,
        "_BRAND_NAME": brand_name,
        "_RSTUDIO_STARTUP_SCRIPT_BUCKET": app.config.rstudio_startup_script,
        "_INSTANCE_NAME": instance_name,
        "_SERVICE_ACCOUNT_NAME": service_account_name,
        "_NETWORK_NAME": app.config.network_name,
        "_RSTUDIO_DNS_PROJECT": app.config.rstudio_dns_project,
        "_RSTUDIO_DNS_ZONE": app.config.rstudio_dns_zone,
        "_RSTUDIO_DOMAIN_NAME": app.config.rstudio_domain_name,
        "_RSTUDIO_SSL_PRIVATE_KEY": rstudio_certificate_data["tls_key"],
        "_RSTUDIO_SSL_EXPIRATION_DATE": rstudio_certificate_data["expiration_date"],
        "_WORKBENCH_TYPE": WorkbenchType.RSTUDIO,
        "_SHARING_BUCKET_IDENTIFIERS": ",".join(sharing_bucket_identifiers),
        "_TERRAFORM_REPO_NAME": app.config.terraform_repo_name,
        "_TERRAFORM_BRANCH_NAME": app.config.terraform_branch_name,
        "_OBJECT_PREFIX": object_prefix,
        "_WRITABLE": "true" if writable else "false",
    }

    return cloud_build
