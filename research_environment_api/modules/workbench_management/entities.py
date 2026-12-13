from dataclasses import dataclass, field
from enum import StrEnum
from typing import Iterable, Optional, List
from os import environ

from google.cloud.compute_v1.types.compute import Instance as ComputeEngineInstance

from research_environment_api.background.enums import BuildType
from research_environment_api.modules.app import app
from research_environment_api.modules.monitoring_management import models
from research_environment_api.modules.workbench_management.utils import (
    generate_required_maps,
)

MACHINE_TYPE_TO_RESOURCE_MAP, MachineType = generate_required_maps(
    environ["PROJECT_ID"]
)


class Region(StrEnum):
    US_CENTRAL = "us-central1"
    NORTHAMERICA_NORTHEAST = "northamerica-northeast1"
    EUROPE_WEST = "europe-west3"
    AUSTRALIA_SOUTHEAST = "australia-southeast1"


class WorkbenchType(StrEnum):
    JUPYTER = "jupyter"
    RSTUDIO = "rstudio"
    COLLABORATIVE = "collaborative"


class WorkbenchStatus(StrEnum):
    RUNNING = "running"
    STOPPED = "stopped"
    STOPPING = "stopping"
    UPDATING = "updating"
    DESTROYING = "destroying"
    CREATING = "creating"
    STARTING = "starting"


GCE_STATUS_MAP = {
    "RUNNING": WorkbenchStatus.RUNNING,
    # There's a brief moment where, after the workflow is finished, a GCE instance has the STAGING status
    "STAGING": WorkbenchStatus.RUNNING,
    "TERMINATED": WorkbenchStatus.STOPPED,
}

WORKBENCH_ACTIVITY_TYPE_MAP = {
    BuildType.WORKBENCH_CREATION: WorkbenchStatus.CREATING,
    BuildType.WORKBENCH_DESTROY: WorkbenchStatus.DESTROYING,
    BuildType.WORKBENCH_STOP: WorkbenchStatus.STOPPING,
    BuildType.WORKBENCH_START: WorkbenchStatus.STARTING,
    BuildType.WORKBENCH_UPDATE: WorkbenchStatus.UPDATING,
}

# Stopping and starting are the two activities whose end state the machine
# itself reports: once it is down a stop is over, and once it is up a start is.
# For those, a machine already in the end state is taken as the answer, so an
# activity still recorded as in progress -- one whose work finished without its
# status being written back -- cannot hold a workbench on "Stopping" or
# "Starting" for good. Every other activity keeps deciding the status on its
# own, because the machine's state does not say whether it has finished.
#
# A machine that is still coming up (STAGING) has not finished its start: there
# the activity keeps saying "Starting", so a workbench is never offered as
# running in the moments before the readiness check can look at it.
ACTIVITY_END_STATE = {
    BuildType.WORKBENCH_STOP: ("TERMINATED",),
    BuildType.WORKBENCH_START: ("RUNNING",),
}


def activity_finished_by_machine(build_type: BuildType, instance_status: str) -> bool:
    """Whether the machine's state already shows this activity is done."""
    return instance_status in ACTIVITY_END_STATE.get(build_type, ())


def activities_still_deciding(
    workflows_in_progress: Iterable[models.WorkbenchActivity],
    instances: Iterable[ComputeEngineInstance],
) -> List[models.WorkbenchActivity]:
    """The activities that still decide their workbench's status.

    An activity whose machine has already reached its end state is left out,
    so a workbench it belongs to is read from its machine and from the
    readiness check like any other.
    """
    status_by_name = {instance.name: instance.status for instance in instances}
    return [
        workflow
        for workflow in workflows_in_progress
        if not activity_finished_by_machine(
            workflow.build_type, status_by_name.get(workflow.workbench_id, "")
        )
    ]


def activities_finished_by_machine(
    workflows_in_progress: Iterable[models.WorkbenchActivity],
    instances: Iterable[ComputeEngineInstance],
) -> List[models.WorkbenchActivity]:
    """The activities whose machine has already reached their end state: the
    ones ``activities_still_deciding`` leaves out."""
    status_by_name = {instance.name: instance.status for instance in instances}
    return [
        workflow
        for workflow in workflows_in_progress
        if activity_finished_by_machine(
            workflow.build_type, status_by_name.get(workflow.workbench_id, "")
        )
    ]


RSTUDIO_STATUS_MAP = {
    "SERVING": WorkbenchStatus.RUNNING,
    "STOPPED": WorkbenchStatus.STOPPED,
}


@dataclass
class Workbench:
    id: str
    resource_id: str
    status: WorkbenchStatus
    dataset_identifier: str
    cpu: float
    memory: float
    disk_size: int
    type: WorkbenchType
    machine_type: MachineType
    region: Region
    bucket_name: str
    vm_image: str
    service_account_name: str
    brand_name: Optional[str] = None
    url: Optional[str] = None
    zone: Optional[str] = None
    gpu_accelerator_type: Optional[str] = None
    workbench_owner_username: Optional[str] = None
    rstudio_ssl_certificate_expiration_date: Optional[str] = None
    associated_event: Optional[str] = None
    sharing_bucket_identifiers: List[str] = field(default_factory=list)
    object_prefix: str = ""
    writable: bool = False

    @classmethod
    def from_gce_instance(
        cls,
        instance: ComputeEngineInstance,
        workflows_in_progress: Iterable[models.WorkbenchActivity],
        notebook_starting: bool = False,
    ):
        """Build a workbench from its machine.

        ``notebook_starting`` is the caller's finding that this workbench's
        notebook server is not answering yet, from
        ``workbench_management.readiness``. It turns a machine that is up into
        the starting status, so the portal does not offer Open while opening
        would fail. It is only ever a finding about a machine that is up and
        has no workflow in progress, and both of those still decide the status
        here, so the default keeps the behaviour this method had before the
        readiness check existed.
        """
        metadata = {item.key: item.value for item in instance.metadata.items}

        maybe_proxy_url: Optional[str] = (
            f"https://{metadata.get('proxy-url')}"
            if metadata.get("proxy-url")
            else None
        )
        dataset_identifier = metadata["dataset_identifier"]
        bucket_name = metadata["bucket_name"]
        vm_image = metadata["vm_image"]
        service_account_name = metadata["service_account_name"]
        rstudio_ssl_certificate_expiration_date = metadata.get(
            "certificate_expiration_date"
        )
        machine_type_name = instance.machine_type.split("/")[-1]
        computing_resources = MACHINE_TYPE_TO_RESOURCE_MAP.get(machine_type_name)
        gpu_accelerator_type = (
            instance.guest_accelerators[0].accelerator_type.split("/")[-1]
            if instance.guest_accelerators
            else None
        )
        zone = instance.zone.split("/")[-1]
        region = zone.rsplit("-", 1)[0]
        name = instance.name
        brand_name = metadata.get("brand_name")
        workflow_in_progress = next(
            filter(
                lambda workflow: workflow.workbench_id == name
                and not activity_finished_by_machine(
                    workflow.build_type, instance.status
                ),
                workflows_in_progress,
            ),
            None,
        )
        status = (
            WORKBENCH_ACTIVITY_TYPE_MAP[workflow_in_progress.build_type]
            if workflow_in_progress
            else GCE_STATUS_MAP[instance.status]
        )
        if (
            notebook_starting
            and not workflow_in_progress
            and status == WorkbenchStatus.RUNNING
        ):
            status = WorkbenchStatus.STARTING
        workbench_type = WorkbenchType(metadata.get("type"))
        # Assume a single disk atteched to the instance.
        disk_size = instance.disks[0].disk_size_gb
        sharing_bucket_identifiers_metadata = metadata.get("sharing_bucket_identifiers")
        sharing_bucket_identifiers = (
            sharing_bucket_identifiers_metadata.split(",")
            if sharing_bucket_identifiers_metadata
            else []
        )
        workbench_owner_username = instance.labels.get("owner")
        associated_event = instance.labels.get("associated_event_slug")
        # Written by the workbench terraform root as instance metadata. Absent
        # on workbenches created before draft mounts existed, which are
        # published-dataset (whole-bucket, read-only) mounts.
        object_prefix = metadata.get("object_prefix", "")
        writable = metadata.get("writable", "false") == "true"
        return cls(
            id=name,
            resource_id=instance.id,
            dataset_identifier=dataset_identifier,
            bucket_name=bucket_name,
            vm_image=vm_image,
            region=Region(region),
            status=status,
            cpu=computing_resources.cpu,
            memory=computing_resources.memory,
            machine_type=MachineType(machine_type_name),
            url=maybe_proxy_url,
            zone=zone,
            type=workbench_type,
            disk_size=disk_size,
            brand_name=brand_name,
            gpu_accelerator_type=gpu_accelerator_type,
            service_account_name=service_account_name,
            sharing_bucket_identifiers=sharing_bucket_identifiers,
            workbench_owner_username=workbench_owner_username,
            rstudio_ssl_certificate_expiration_date=rstudio_ssl_certificate_expiration_date,
            associated_event=associated_event,
            object_prefix=object_prefix,
            writable=writable,
        )


@dataclass
class BaseWorkbenchEntity:
    workbench_type: str
    workspace_project_id: str
    user_email: str

    @property
    def collaborative(self) -> str:
        """Returns 'true' if workbench_type is collaborative, 'false' otherwise.
        Used as a string value for Cloud Build substitutions."""
        return (
            "true"
            if self.workbench_type == WorkbenchType.COLLABORATIVE.value
            else "false"
        )


@dataclass
class WorkbenchCreate(BaseWorkbenchEntity):
    workspace_numeric_id: str
    machine_type: str
    memory: float
    cpu: int
    disk_size: int
    region: Region
    dataset_identifier: str
    bucket_name: str
    region: Region
    user_groups: list[str]
    gpu_accelerator_type: Optional[str] = None
    sharing_bucket_identifiers: List[str] = field(default_factory=list)
    organization_id: str = field(init=False)
    vm_image: str = field(init=False)
    vm_image_family: str = field(init=False)
    rstudio_image_url: str = field(init=False)
    collaborators: Optional[List[str]] = None
    associated_event: Optional[str] = None
    object_prefix: str = ""
    writable: bool = False

    def __post_init__(self):
        self.rstudio_image_url = app.config.rstudio_image_url
        self.vm_image = "workbench-instances-v20240214"
        self.vm_image_family = app.config.workbench_vm_image_family
        self.organization_id = app.config.organization_id


@dataclass
class WorkbenchDestroy(BaseWorkbenchEntity):
    workbench_resource_id: str


@dataclass
class WorkbenchUpdate(BaseWorkbenchEntity):
    machine_type: MachineType
    workbench_resource_id: str
    organization_id: str = field(init=False)

    def __post_init__(self):
        self.organization_id = app.config.organization_id


@dataclass
class WorkbenchRenewSSLCertificate(BaseWorkbenchEntity):
    workbench_resource_id: str
    organization_id: str = field(init=False)

    def __post_init__(self):
        self.organization_id = app.config.organization_id


@dataclass
class WorkbenchToggleState:
    workbench_type: str
    workspace_project_id: str
    workbench_resource_id: str
    user_email: str


@dataclass
class WorkbenchCollaboratorModification:
    service_account_name: str
    workspace_project_id: str
    collaborators: list[str]


@dataclass
class WorkbenchGetCollaborators:
    workspace_project_id: str
    service_account_name: str


@dataclass
class WorkbenchGetNotifications:
    workspace_project_id: str
    service_account_name: str


@dataclass
class WorkbenchClearNotifications:
    workspace_project_id: str
    service_account_name: str
