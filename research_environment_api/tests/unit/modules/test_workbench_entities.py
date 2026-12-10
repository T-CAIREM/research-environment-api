from unittest.mock import MagicMock

from research_environment_api.background.enums import BuildType
from research_environment_api.modules.workbench_management import entities


def _metadata_item(key, value):
    item = MagicMock()
    item.key = key
    item.value = value
    return item


def _gce_instance(metadata: dict):
    instance = MagicMock()
    instance.name = "jupyter-wb-1"
    instance.id = "123"
    instance.status = "RUNNING"
    instance.zone = "projects/p/zones/us-central1-a"
    instance.machine_type = "projects/p/zones/us-central1-a/machineTypes/n1-standard-1"
    instance.guest_accelerators = []
    instance.disks = [MagicMock(disk_size_gb=100)]
    instance.labels = {}
    instance.metadata.items = [_metadata_item(k, v) for k, v in metadata.items()]
    return instance


BASE_METADATA = {
    "dataset_identifier": "ds-1",
    "bucket_name": "b-1",
    "vm_image": "img-1",
    "service_account_name": "sa-1",
    "type": "jupyter",
}


class TestWorkbenchCreate:
    def _create(self, **overrides):
        kwargs = dict(
            workbench_type="jupyter",
            workspace_project_id="proj-1",
            user_email="user@test.com",
            workspace_numeric_id="123",
            machine_type="n1-standard-1",
            memory=3.75,
            cpu=1,
            disk_size=100,
            region="us-central1",
            dataset_identifier="ds-1",
            bucket_name="b-1",
            user_groups=[],
        )
        kwargs.update(overrides)
        return entities.WorkbenchCreate(**kwargs)

    def test_defaults_reproduce_published_behaviour(self):
        request = self._create()

        assert request.writable is False
        assert request.object_prefix == ""
        # The pinned image name is untouched by the family override.
        assert request.vm_image == "workbench-instances-v20240214"

    def test_vm_image_family_comes_from_config(self):
        """Set once in config so a rollback is an env var change, not a deploy."""
        request = self._create()

        assert request.vm_image_family == "workbench-instances"

    def test_writable_draft_mount(self):
        request = self._create(object_prefix="active-projects/my-draft", writable=True)

        assert request.writable is True
        assert request.object_prefix == "active-projects/my-draft"


class TestWorkbenchFromGceInstance:
    def test_missing_mount_metadata_defaults_to_published(self):
        """Workbenches created before draft mounts existed carry no such keys."""
        workbench = entities.Workbench.from_gce_instance(
            _gce_instance(BASE_METADATA), []
        )

        assert workbench.object_prefix == ""
        assert workbench.writable is False

    def test_draft_mount_metadata_is_read_back(self):
        """Destroy rebuilds its terraform inputs from instance metadata."""
        workbench = entities.Workbench.from_gce_instance(
            _gce_instance(
                {
                    **BASE_METADATA,
                    "object_prefix": "active-projects/my-draft",
                    "writable": "true",
                }
            ),
            [],
        )

        assert workbench.object_prefix == "active-projects/my-draft"
        assert workbench.writable is True

    def test_writable_metadata_is_only_true_for_the_literal_string(self):
        workbench = entities.Workbench.from_gce_instance(
            _gce_instance(
                {
                    **BASE_METADATA,
                    "object_prefix": "active-projects/my-draft",
                    "writable": "false",
                }
            ),
            [],
        )

        assert workbench.writable is False


class TestWorkbenchNotebookStarting:
    """A machine that is up but whose notebook server is not answering yet is
    reported as starting, so the portal offers no Open link while opening
    would fail."""

    def test_a_machine_that_is_up_defaults_to_running(self):
        workbench = entities.Workbench.from_gce_instance(
            _gce_instance(BASE_METADATA), []
        )

        assert workbench.status == entities.WorkbenchStatus.RUNNING

    def test_a_notebook_server_not_answering_reports_starting(self):
        workbench = entities.Workbench.from_gce_instance(
            _gce_instance(BASE_METADATA), [], notebook_starting=True
        )

        assert workbench.status == entities.WorkbenchStatus.STARTING

    def test_a_workflow_in_progress_still_decides(self):
        """What is being done to a workbench outranks how its server reads."""
        workflow = MagicMock()
        workflow.workbench_id = "jupyter-wb-1"
        workflow.build_type = BuildType.WORKBENCH_STOP

        workbench = entities.Workbench.from_gce_instance(
            _gce_instance(BASE_METADATA), [workflow], notebook_starting=True
        )

        assert workbench.status == entities.WorkbenchStatus.STOPPING

    def test_a_machine_that_is_down_still_reports_stopped(self):
        instance = _gce_instance(BASE_METADATA)
        instance.status = "TERMINATED"

        workbench = entities.Workbench.from_gce_instance(
            instance, [], notebook_starting=True
        )

        assert workbench.status == entities.WorkbenchStatus.STOPPED


def _activity(build_type, workbench_id="jupyter-wb-1"):
    activity = MagicMock()
    activity.workbench_id = workbench_id
    activity.build_type = build_type
    return activity


class TestActivityFinishedByMachine:
    """A stop or a start whose machine has already reached the end state is
    over, whatever its recorded status says. Otherwise an activity whose work
    finished without its status being written back holds the workbench on
    "Stopping" or "Starting" for good."""

    def test_a_stop_whose_machine_is_down_reports_stopped(self):
        instance = _gce_instance(BASE_METADATA)
        instance.status = "TERMINATED"

        workbench = entities.Workbench.from_gce_instance(
            instance, [_activity(BuildType.WORKBENCH_STOP)]
        )

        assert workbench.status == entities.WorkbenchStatus.STOPPED

    def test_a_start_whose_machine_is_up_reports_running(self):
        workbench = entities.Workbench.from_gce_instance(
            _gce_instance(BASE_METADATA), [_activity(BuildType.WORKBENCH_START)]
        )

        assert workbench.status == entities.WorkbenchStatus.RUNNING

    def test_a_stop_still_under_way_reports_stopping(self):
        workbench = entities.Workbench.from_gce_instance(
            _gce_instance(BASE_METADATA), [_activity(BuildType.WORKBENCH_STOP)]
        )

        assert workbench.status == entities.WorkbenchStatus.STOPPING

    def test_a_start_still_under_way_reports_starting(self):
        instance = _gce_instance(BASE_METADATA)
        instance.status = "TERMINATED"

        workbench = entities.Workbench.from_gce_instance(
            instance, [_activity(BuildType.WORKBENCH_START)]
        )

        assert workbench.status == entities.WorkbenchStatus.STARTING

    def test_a_start_whose_machine_is_still_coming_up_reports_starting(self):
        """A machine that is still coming up has not finished its start, so the
        workbench is not offered as running before it can answer."""
        instance = _gce_instance(BASE_METADATA)
        instance.status = "STAGING"

        workbench = entities.Workbench.from_gce_instance(
            instance, [_activity(BuildType.WORKBENCH_START)]
        )

        assert workbench.status == entities.WorkbenchStatus.STARTING
        assert not entities.activity_finished_by_machine(
            BuildType.WORKBENCH_START, "STAGING"
        )

    def test_every_other_activity_still_decides_on_its_own(self):
        """Nothing about the machine says whether these have finished."""
        for build_type, expected in (
            (BuildType.WORKBENCH_CREATION, entities.WorkbenchStatus.CREATING),
            (BuildType.WORKBENCH_DESTROY, entities.WorkbenchStatus.DESTROYING),
            (BuildType.WORKBENCH_UPDATE, entities.WorkbenchStatus.UPDATING),
        ):
            for machine_status in ("RUNNING", "TERMINATED"):
                instance = _gce_instance(BASE_METADATA)
                instance.status = machine_status

                workbench = entities.Workbench.from_gce_instance(
                    instance, [_activity(build_type)]
                )

                assert workbench.status == expected

    def test_an_activity_for_another_workbench_is_still_ignored(self):
        workbench = entities.Workbench.from_gce_instance(
            _gce_instance(BASE_METADATA),
            [_activity(BuildType.WORKBENCH_STOP, workbench_id="jupyter-wb-2")],
        )

        assert workbench.status == entities.WorkbenchStatus.RUNNING

    def test_a_second_activity_still_decides_when_the_first_is_done(self):
        """A stop that the machine shows as done does not mask a later
        activity on the same workbench."""
        instance = _gce_instance(BASE_METADATA)
        instance.status = "TERMINATED"

        workbench = entities.Workbench.from_gce_instance(
            instance,
            [
                _activity(BuildType.WORKBENCH_STOP),
                _activity(BuildType.WORKBENCH_START),
            ],
        )

        assert workbench.status == entities.WorkbenchStatus.STARTING
