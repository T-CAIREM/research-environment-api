"""A stop or a start still recorded as in progress once its machine shows it
done is recorded as finished by the listing, so it can never decide its
workbench's status again.

Against a real SQL database (SQLite in memory), so the queries that find
active workflows and the write that finishes them are the ones that run.
"""

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from sqlalchemy import UUID, create_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from research_environment_api.background.enums import BuildType, WorkflowStatus
from research_environment_api.modules.app import app as core_app
from research_environment_api.modules.monitoring_management import monitoring
from research_environment_api.modules.monitoring_management.models import (
    WorkbenchActivity,
)
from research_environment_api.modules.workbench_management import (
    entities,
    services,
)

USER = "user@example.org"
PROJECT_ID = "test-project-id"
WORKBENCH = "jupyter-wb-1"


@compiles(UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    return "CHAR(32)"


@pytest.fixture
def engine(mocker):
    engine = create_engine("sqlite://")
    WorkbenchActivity.__table__.create(engine)
    mocker.patch.object(
        core_app, "database_session", side_effect=lambda: Session(engine)
    )
    return engine


def _metadata_item(key, value):
    item = MagicMock()
    item.key = key
    item.value = value
    return item


@pytest.fixture
def machine(mocker):
    """The workbench's machine, up for days so the readiness check stays out
    of the way. Tests set its status."""
    instance = MagicMock()
    instance.name = WORKBENCH
    instance.id = "123"
    instance.status = "RUNNING"
    instance.zone = "projects/p/zones/us-central1-a"
    instance.machine_type = "projects/p/zones/us-central1-a/machineTypes/n1-standard-1"
    instance.guest_accelerators = []
    instance.disks = [MagicMock(disk_size_gb=100)]
    instance.labels = {}
    instance.last_start_timestamp = (
        datetime.now(timezone.utc) - timedelta(days=2)
    ).isoformat()
    instance.metadata.items = [
        _metadata_item("dataset_identifier", "ds-1"),
        _metadata_item("bucket_name", "b-1"),
        _metadata_item("vm_image", "img-1"),
        _metadata_item("service_account_name", "sa-1"),
        _metadata_item("type", "jupyter"),
    ]
    mocker.patch.object(services, "_fetch_gce_instances_raw", return_value=[instance])
    return instance


def record(engine, build_type, status=WorkflowStatus.IN_PROGRESS, **fields):
    fields.setdefault("id", uuid.uuid4())
    fields.setdefault("workspace_id", PROJECT_ID)
    fields.setdefault("workbench_id", WORKBENCH)
    with Session(engine) as session, session.begin():
        session.add(
            WorkbenchActivity(
                invoker_email=USER,
                build_type=build_type,
                build_status=status,
                **fields,
            )
        )
    return fields["id"]


def status_of(engine, activity_id):
    with Session(engine) as session:
        return session.get(WorkbenchActivity, activity_id).build_status


def listed_status():
    """The workbench's status as the workspace listing reports it."""
    (workbench,) = services.list_workbenches(
        PROJECT_ID, monitoring.list_active_workflows(USER), USER
    )
    return workbench.status


class TestAStopLeftBehind:
    def test_is_recorded_as_finished_and_the_workbench_reads_stopped(
        self, engine, machine
    ):
        stop = record(engine, BuildType.WORKBENCH_STOP)
        machine.status = "TERMINATED"

        assert listed_status() == entities.WorkbenchStatus.STOPPED
        assert status_of(engine, stop) == WorkflowStatus.SUCCESS

    def test_no_longer_reports_a_started_machine_as_stopping(self, engine, machine):
        """The machine was seen down once, then started: it is running."""
        record(engine, BuildType.WORKBENCH_STOP)
        machine.status = "TERMINATED"
        listed_status()

        machine.status = "RUNNING"

        assert listed_status() == entities.WorkbenchStatus.RUNNING

    def test_is_recorded_as_finished_by_the_single_workbench_lookup_too(
        self, engine, machine
    ):
        stop = record(engine, BuildType.WORKBENCH_STOP)
        machine.status = "TERMINATED"

        workbench = services.get_compute_engine_workbench(PROJECT_ID, WORKBENCH, USER)

        assert workbench.status == entities.WorkbenchStatus.STOPPED
        assert status_of(engine, stop) == WorkflowStatus.SUCCESS


class TestAStartLeftBehind:
    def test_is_recorded_as_finished_and_the_workbench_reads_running(
        self, engine, machine
    ):
        start = record(engine, BuildType.WORKBENCH_START)

        assert listed_status() == entities.WorkbenchStatus.RUNNING
        assert status_of(engine, start) == WorkflowStatus.SUCCESS

    def test_no_longer_reports_a_stopped_machine_as_starting(self, engine, machine):
        """The machine was seen up once, then stopped: it is stopped."""
        record(engine, BuildType.WORKBENCH_START)
        listed_status()

        machine.status = "TERMINATED"

        assert listed_status() == entities.WorkbenchStatus.STOPPED


class TestNothingElseIsWritten:
    @pytest.mark.parametrize(
        "build_type, expected",
        [
            (BuildType.WORKBENCH_CREATION, entities.WorkbenchStatus.CREATING),
            (BuildType.WORKBENCH_UPDATE, entities.WorkbenchStatus.UPDATING),
            (BuildType.WORKBENCH_DESTROY, entities.WorkbenchStatus.DESTROYING),
        ],
    )
    @pytest.mark.parametrize("machine_status", ["RUNNING", "TERMINATED"])
    def test_other_activities_are_never_recorded_as_finished(
        self, engine, machine, mocker, build_type, expected, machine_status
    ):
        """Nothing about the machine says whether these have finished."""
        activity = record(engine, build_type)
        machine.status = machine_status
        write = mocker.spy(monitoring, "mark_workflows_succeeded")

        assert listed_status() == expected
        assert status_of(engine, activity) == WorkflowStatus.IN_PROGRESS
        write.assert_not_called()

    @pytest.mark.parametrize(
        "build_type, machine_status, expected",
        [
            (BuildType.WORKBENCH_STOP, "RUNNING", entities.WorkbenchStatus.STOPPING),
            (
                BuildType.WORKBENCH_START,
                "TERMINATED",
                entities.WorkbenchStatus.STARTING,
            ),
            (BuildType.WORKBENCH_START, "STAGING", entities.WorkbenchStatus.STARTING),
        ],
    )
    def test_a_stop_or_start_still_under_way_is_left_alone(
        self, engine, machine, mocker, build_type, machine_status, expected
    ):
        activity = record(engine, build_type)
        machine.status = machine_status
        write = mocker.spy(monitoring, "mark_workflows_succeeded")

        assert listed_status() == expected
        assert status_of(engine, activity) == WorkflowStatus.IN_PROGRESS
        write.assert_not_called()

    def test_nothing_is_written_for_a_workbench_with_no_activity(
        self, engine, machine, mocker
    ):
        write = mocker.spy(monitoring, "mark_workflows_succeeded")

        assert listed_status() == entities.WorkbenchStatus.RUNNING
        write.assert_not_called()

    def test_an_activity_in_another_workspace_is_left_alone(self, engine, machine):
        """Only this workspace's machines say anything about its activities."""
        elsewhere = record(
            engine, BuildType.WORKBENCH_START, workspace_id="another-project"
        )

        assert listed_status() == entities.WorkbenchStatus.RUNNING
        assert status_of(engine, elsewhere) == WorkflowStatus.IN_PROGRESS


class TestAFailedWrite:
    def test_leaves_the_listing_working(self, engine, machine, mocker):
        stop = record(engine, BuildType.WORKBENCH_STOP)
        machine.status = "TERMINATED"
        mocker.patch.object(
            monitoring, "mark_workflows_succeeded", side_effect=RuntimeError
        )
        warning = mocker.patch.object(services.logger, "warning")

        assert listed_status() == entities.WorkbenchStatus.STOPPED
        assert status_of(engine, stop) == WorkflowStatus.IN_PROGRESS
        warning.assert_called_once()

    def test_leaves_the_single_workbench_lookup_working(self, engine, machine, mocker):
        record(engine, BuildType.WORKBENCH_START)
        mocker.patch.object(
            monitoring, "mark_workflows_succeeded", side_effect=RuntimeError
        )

        workbench = services.get_compute_engine_workbench(PROJECT_ID, WORKBENCH, USER)

        assert workbench.status == entities.WorkbenchStatus.RUNNING


class TestMarkWorkflowsSucceeded:
    def test_never_overwrites_a_status_already_written(self, engine):
        """A task chain that wrote its own result, a failure included, keeps
        it."""
        failed = record(engine, BuildType.WORKBENCH_STOP, WorkflowStatus.FAILURE)

        assert monitoring.mark_workflows_succeeded([failed]) == 0
        assert status_of(engine, failed) == WorkflowStatus.FAILURE

    def test_marking_twice_changes_it_once(self, engine):
        """Several listings may find the same activity at once."""
        stop = record(engine, BuildType.WORKBENCH_STOP)

        assert monitoring.mark_workflows_succeeded([stop]) == 1
        assert monitoring.mark_workflows_succeeded([stop]) == 0
        assert status_of(engine, stop) == WorkflowStatus.SUCCESS


class TestSeveralActivitiesInProgress:
    def test_the_same_one_decides_whatever_order_they_were_recorded_in(
        self, engine, machine
    ):
        """Nothing records when an activity began, so which one decides is
        fixed by id: the same on every listing and every worker."""
        machine.status = "RUNNING"
        record(engine, BuildType.WORKBENCH_DESTROY, id=uuid.UUID(int=2))
        record(engine, BuildType.WORKBENCH_UPDATE, id=uuid.UUID(int=1))

        assert listed_status() == entities.WorkbenchStatus.UPDATING

    def test_the_order_is_by_id_not_by_when_recorded(self, engine, machine):
        machine.status = "RUNNING"
        record(engine, BuildType.WORKBENCH_UPDATE, id=uuid.UUID(int=2))
        record(engine, BuildType.WORKBENCH_DESTROY, id=uuid.UUID(int=1))

        assert listed_status() == entities.WorkbenchStatus.DESTROYING

    def test_every_listing_of_active_workflows_is_ordered_by_id(self, engine):
        ids = [uuid.UUID(int=n) for n in (3, 1, 2)]
        for activity_id in ids:
            record(engine, BuildType.WORKBENCH_UPDATE, id=activity_id)

        assert [w.id for w in monitoring.list_active_workflows(USER)] == sorted(ids)
        assert [w.id for w in monitoring.list_all_active_workflows()] == sorted(ids)
