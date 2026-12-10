"""The listing and the single-workbench lookup both report a just-started
Jupyter workbench as starting until its notebook server answers.

These cover the wiring: that each caller asks, that what it is told reaches
the status it reports, and that a listing of long-running workbenches still
costs nothing extra.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from research_environment_api.modules.workbench_management import (
    entities,
    services,
)

PROJECT_ID = "test-project-id"


def _metadata_item(key, value):
    item = MagicMock()
    item.key = key
    item.value = value
    return item


def _instance(name="jupyter-wb-1", started_ago=timedelta(seconds=30)):
    instance = MagicMock()
    instance.name = name
    instance.id = "123"
    instance.status = "RUNNING"
    instance.zone = "projects/p/zones/us-central1-a"
    instance.machine_type = "projects/p/zones/us-central1-a/machineTypes/n1-standard-1"
    instance.guest_accelerators = []
    instance.disks = [MagicMock(disk_size_gb=100)]
    instance.labels = {}
    instance.last_start_timestamp = (
        datetime.now(timezone.utc) - started_ago
    ).isoformat()
    instance.metadata.items = [
        _metadata_item("dataset_identifier", "ds-1"),
        _metadata_item("bucket_name", "b-1"),
        _metadata_item("vm_image", "img-1"),
        _metadata_item("service_account_name", "sa-1"),
        _metadata_item("type", "jupyter"),
    ]
    return instance


@pytest.fixture
def notebooks_client(mock_config):
    client = MagicMock()
    mock_config.google_cloud_notebooks_client = client
    return client


@pytest.fixture
def instances(mocker):
    """What Compute Engine reports for the project."""
    found = [_instance()]
    mocker.patch.object(services, "_fetch_gce_instances_raw", return_value=found)
    return found


class TestListWorkbenches:
    def test_a_just_started_workbench_is_reported_as_starting(
        self, notebooks_client, instances
    ):
        workbenches = list(services.list_workbenches(PROJECT_ID, []))

        assert [w.status for w in workbenches] == [entities.WorkbenchStatus.STARTING]

    def test_a_long_running_workbench_is_reported_as_running_for_free(
        self, notebooks_client, instances, mocker
    ):
        instances[0] = _instance(started_ago=timedelta(days=2))
        mocker.patch.object(
            services, "_fetch_gce_instances_raw", return_value=instances
        )

        workbenches = list(services.list_workbenches(PROJECT_ID, []))

        assert [w.status for w in workbenches] == [entities.WorkbenchStatus.RUNNING]
        notebooks_client.get_instance.assert_not_called()

    def test_the_check_is_off_for_a_workbench_with_a_workflow_in_progress(
        self, notebooks_client, instances
    ):
        workflow = MagicMock()
        workflow.workbench_id = "jupyter-wb-1"
        workflow.workspace_id = PROJECT_ID
        workflow.build_type = services.enums.BuildType.WORKBENCH_START

        workbenches = list(services.list_workbenches(PROJECT_ID, [workflow]))

        assert [w.status for w in workbenches] == [entities.WorkbenchStatus.STARTING]
        notebooks_client.get_instance.assert_not_called()


class TestGetComputeEngineWorkbench:
    def test_a_just_started_workbench_is_reported_as_starting(
        self, notebooks_client, instances, mocker
    ):
        mocker.patch.object(
            services.monitoring_services, "list_active_workflows", return_value=[]
        )

        workbench = services.get_compute_engine_workbench(
            PROJECT_ID, "jupyter-wb-1", "user@example.org"
        )

        assert workbench.status == entities.WorkbenchStatus.STARTING

    def test_a_long_running_workbench_is_reported_as_running(
        self, notebooks_client, mocker
    ):
        mocker.patch.object(
            services,
            "_fetch_gce_instances_raw",
            return_value=[_instance(started_ago=timedelta(days=2))],
        )
        mocker.patch.object(
            services.monitoring_services, "list_active_workflows", return_value=[]
        )

        workbench = services.get_compute_engine_workbench(
            PROJECT_ID, "jupyter-wb-1", "user@example.org"
        )

        assert workbench.status == entities.WorkbenchStatus.RUNNING
        notebooks_client.get_instance.assert_not_called()
