from enum import StrEnum
from os import environ
import redis

import google.auth
import google.cloud.billing
import google.cloud.compute
import google.cloud.devtools.cloudbuild
import google.cloud.resourcemanager
import google.cloud.secretmanager
import google.cloud.storage
import google.cloud.notebooks_v2
import google.cloud.resourcemanager_v3
import google.cloud.iam_admin_v1
from google.oauth2 import service_account

from research_environment_api.library.google.billing import BillingClient
from research_environment_api.library.google.resource_manager import (
    ResourceManagerV1Client,
)
from research_environment_api.library.google.workspace import WorkspaceClient


class AppEnv(StrEnum):
    DEVELOPMENT = "development"
    PRODUCTION = "production"


class Config:
    def __init__(self, app_env: AppEnv):
        self.app_env = app_env

        self._init_business_logic_config()
        self._init_database_config()
        self._init_google_clients()
        self._init_celery_config()

    def is_development(self):
        return self.app_env == AppEnv.DEVELOPMENT

    def is_production(self):
        return self.app_env == AppEnv.PRODUCTION

    def _init_business_logic_config(self):
        self.project_id = environ["PROJECT_ID"]
        self.organization_domain = environ.get(
            "ORGANIZATION_DOMAIN", "healthdatanexus.ai"
        )
        self.organization_id = environ.get("ORGANIZATION_ID")
        self.customer_id = environ.get("CUSTOMER_ID")
        self.billing_account_creator_group_id = environ[
            "BILLING_ACCOUNT_CREATOR_GROUP_ID"
        ]
        self.vpc_secure_perimeter_name = environ["VPC_SECURE_PERIMETER_NAME"]
        self.terraform_branch_name = environ["TERRAFORM_BRANCH_NAME"]
        self.terraform_repo_name = environ["TERRAFORM_REPO_NAME"]
        # Which GCS bucket each workbench terraform root stores its
        # per-instance state in. Defaults are the buckets in the legacy
        # research-environment-api-{dev,prod} projects; migrated environments
        # override these to their own hdn-{env}-*-tf-states buckets.
        self.workspace_state_bucket = environ.get(
            "WORKSPACE_STATE_BUCKET", "workspace_states_prod"
        )
        self.vpc_state_bucket = environ.get("VPC_STATE_BUCKET", "vpc_states_prod")
        self.jupyter_state_bucket = environ.get(
            "JUPYTER_STATE_BUCKET", "jupyter_states_prod"
        )
        self.rstudio_state_bucket = environ.get(
            "RSTUDIO_STATE_BUCKET", "rstudiocreation_terraform_states"
        )
        self.sharing_state_bucket = environ.get(
            "SHARING_STATE_BUCKET", "shared_workspace_terraform_states"
        )
        self.jupyter_startup_script = environ["JUPYTER_STARTUP_SCRIPT"]
        self.rstudio_startup_script = environ["RSTUDIO_STARTUP_SCRIPT"]
        self.cloud_build_service_account_name = environ[
            "CLOUD_BUILD_SERVICE_ACCOUNT_NAME"
        ]
        self.rstudio_image_url = environ["RSTUDIO_IMAGE_URL"]
        # Optional image family for RStudio workbenches, as a full
        # projects/<project>/global/images/family/<family> path. Empty keeps
        # the pinned RSTUDIO_IMAGE_URL and adds nothing to the builds.
        self.rstudio_vm_image_family = environ.get(
            "RSTUDIO_VM_IMAGE_FAMILY", ""
        ).strip()
        # Jupyter workbenches boot from the newest image in this family rather
        # than the pinned image name. Set to "" to fall back to the pinned
        # var.vm_image in the workbench terraform root.
        self.workbench_vm_image_family = environ.get(
            "WORKBENCH_VM_IMAGE_FAMILY", "workbench-instances"
        )
        self.data_project_name = environ["DATA_PROJECT_NAME"]
        self.network_name = environ["NETWORK_NAME"]
        self.rstudio_dns_project = environ["RSTUDIO_DNS_PROJECT"]
        self.rstudio_dns_zone = environ["RSTUDIO_DNS_ZONE"]
        self.rstudio_domain_name = environ["RSTUDIO_DOMAIN_NAME"]
        self.rstudio_certificate_secret_id = environ["RSTUDIO_CERTIFICATE_SECRET_ID"]
        self.sharing_folder_id = environ["SHARING_FOLDER_ID"]
        self.workbenches_parent_project_id = environ["WORKBENCHES_PARENT_PROJECT_ID"]
        self.gcp_signed_url_expiration_time = environ["GCP_SIGNED_URL_EXPIRATION_TIME"]
        self.gcp_cors_allowed_origins = environ["GCP_CORS_ALLOWED_ORIGINS"]
        self.github_ssh_key_ksm_id = environ["GITHUB_SSH_KEY_KSM_ID"]
        self.monitoring_csv_exports_root_bucket = environ[
            "MONITORING_CSV_EXPORTS_ROOT_BUCKET"
        ]
        self.admin_panel_username = environ["ADMIN_PANEL_USERNAME"]
        self.admin_panel_password = environ["ADMIN_PANEL_PASSWORD"]
        self.admin_panel_cache_ttl = environ["ADMIN_PANEL_CACHE_TTL"]

    def _init_database_config(self):
        if self.is_development():
            self.database_url = environ["DATABASE_URL"]
        else:
            self.database_name = environ["DATABASE_NAME"]
            self.cloud_sql_instance_connection_name = environ[
                "CLOUD_SQL_INSTANCE_CONNECTION_NAME"
            ]

    def _init_celery_config(self):
        self.celery_broker_url = environ["CELERY_BROKER_URL"]
        self.celery_result_backend = environ["CELERY_RESULT_BACKEND"]

    def _init_google_clients(self):
        self.service_account_credentials = (
            service_account.Credentials.from_service_account_file(
                environ["SERVICE_ACCOUNT_CREDENTIALS_PATH"]
            )
        )
        self.google_billing_client = BillingClient(
            credentials=self.service_account_credentials,
        )
        self.google_cloud_billing_client = google.cloud.billing.CloudBillingClient(
            credentials=self.service_account_credentials,
        )
        self.google_workspace_client = WorkspaceClient(
            credentials=self.service_account_credentials
        )
        self.admin_directory_client = (
            self.google_workspace_client.admin_directory_client
        )
        self.cloud_identity_client = self.google_workspace_client.cloud_identity_client
        self.google_cloud_resource_client = google.cloud.resourcemanager.ProjectsClient(
            credentials=self.service_account_credentials
        )
        # Lists a folder's projects from Resource Manager's hierarchy index,
        # which the v3 client has no surface for (see the module's docstring).
        # Never a reason for the process not to start: without it the listing
        # falls back to the folder's own listing.
        try:
            self.google_cloud_resource_v1_client = ResourceManagerV1Client(
                credentials=self.service_account_credentials
            )
        except Exception:
            self.google_cloud_resource_v1_client = None
        self.google_cloud_build_client = (
            google.cloud.devtools.cloudbuild.CloudBuildClient(
                credentials=self.service_account_credentials
            )
        )
        self.google_compute_engine_accelerator_types_client = (
            google.cloud.compute.AcceleratorTypesClient(
                credentials=self.service_account_credentials
            )
        )
        self.google_compute_engine_instances_client = (
            google.cloud.compute.InstancesClient(
                credentials=self.service_account_credentials
            )
        )
        self.google_compute_engine_regions_client = google.cloud.compute.RegionsClient(
            credentials=self.service_account_credentials
        )
        self.google_zone_operations_client = google.cloud.compute.ZoneOperationsClient(
            credentials=self.service_account_credentials
        )
        self.google_operations_client = (
            self.google_cloud_build_client._transport.operations_client
        )
        self.google_cloud_storage_client = google.cloud.storage.Client(
            credentials=self.service_account_credentials
        )
        self.google_cloud_notebooks_client = (
            google.cloud.notebooks_v2.NotebookServiceClient(
                credentials=self.service_account_credentials
            )
        )
        self.google_cloud_notebooks_operation_client = (
            self.google_cloud_notebooks_client._transport.operations_client
        )

        self.organization_client = google.cloud.resourcemanager_v3.OrganizationsClient(
            credentials=self.service_account_credentials
        )
        self.google_iam_client = google.cloud.iam_admin_v1.IAMClient(
            credentials=self.service_account_credentials
        )
        self.google_secret_manager_client = (
            google.cloud.secretmanager.SecretManagerServiceClient(
                credentials=self.service_account_credentials
            )
        )
        self.redis_client = redis.StrictRedis.from_url(environ["CELERY_BROKER_URL"])


def create_config() -> Config:
    if environ["APP_ENV"] == "production":
        app_env = AppEnv.PRODUCTION
    else:
        app_env = AppEnv.DEVELOPMENT

    return Config(app_env=app_env)
