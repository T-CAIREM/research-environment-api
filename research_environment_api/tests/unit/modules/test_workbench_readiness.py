"""The readiness check that keeps a just-started Jupyter workbench reported
as starting until its notebook server answers.

Every case here pins one of the two promises the check makes: it holds a
workbench back only while it has reason to, and it never holds one back
because something went wrong.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from research_environment_api.modules.workbench_management import readiness

PROJECT_ID = "test-project-id"
NOW = datetime(2026, 1, 2, 12, 0, 0, tzinfo=timezone.utc)

SETTLE = timedelta(seconds=readiness.DEFAULT_SETTLE_SECONDS)
WINDOW = timedelta(seconds=readiness.DEFAULT_WINDOW_SECONDS)


def _metadata_item(key, value):
    item = MagicMock()
    item.key = key
    item.value = value
    return item


def _instance(
    name="jupyter-wb-1",
    workbench_type="jupyter",
    status="RUNNING",
    started_ago=SETTLE + timedelta(seconds=30),
):
    instance = MagicMock()
    instance.name = name
    instance.status = status
    instance.zone = "projects/p/zones/us-central1-a"
    instance.metadata.items = [_metadata_item("type", workbench_type)]
    instance.last_start_timestamp = (
        "" if started_ago is None else (NOW - started_ago).isoformat()
    )
    return instance


def _health(readings: dict):
    """A Workbench service instance carrying the agent's published health."""
    workbench_instance = MagicMock()
    workbench_instance.health_info = readings
    return workbench_instance


def _readings(taken_ago=timedelta(seconds=10), jupyterlab="1", jupyterlab_api="1"):
    return {
        "last_updated": (NOW - taken_ago).isoformat(),
        "jupyterlab_status": jupyterlab,
        "jupyterlab_api_status": jupyterlab_api,
        "notebooks_api_status": "1",
        "system_health": "1",
        "docker_status": "1",
    }


@pytest.fixture
def notebooks_client(mock_config):
    """The Workbench service client the check reads health through."""
    client = MagicMock()
    mock_config.google_cloud_notebooks_client = client
    return client


def _starting(instances, workflows=frozenset()):
    return readiness.starting_workbench_names(PROJECT_ID, instances, workflows, now=NOW)


class TestInsideTheWindow:
    def test_a_settled_healthy_reading_reports_running(self, notebooks_client):
        notebooks_client.get_instance.return_value = _health(_readings())

        assert _starting([_instance()]) == set()

    def test_a_settled_reading_with_the_server_down_reports_starting(
        self, notebooks_client
    ):
        notebooks_client.get_instance.return_value = _health(
            _readings(jupyterlab="0", jupyterlab_api="0")
        )

        assert _starting([_instance()]) == {"jupyter-wb-1"}

    def test_the_server_not_yet_known_reports_starting(self, notebooks_client):
        """The agent publishes -1 for a reading it has not taken yet."""
        notebooks_client.get_instance.return_value = _health(
            _readings(jupyterlab="-1", jupyterlab_api="-1")
        )

        assert _starting([_instance()]) == {"jupyter-wb-1"}

    def test_the_api_up_but_the_server_down_reports_starting(self, notebooks_client):
        """Both readings have to be up: the proxy answers 502 while either
        half of the notebook server is down."""
        notebooks_client.get_instance.return_value = _health(
            _readings(jupyterlab="1", jupyterlab_api="0")
        )

        assert _starting([_instance()]) == {"jupyter-wb-1"}

    def test_an_error_reporting_health_reports_running(self, notebooks_client):
        """A workbench is never held back because a call failed."""
        notebooks_client.get_instance.side_effect = RuntimeError("unavailable")

        assert _starting([_instance()]) == set()

    def test_no_health_at_all_reports_running(self, notebooks_client):
        """An instance whose agent never published anything."""
        notebooks_client.get_instance.return_value = _health({})

        assert _starting([_instance()]) == set()

    def test_an_unreadable_reading_time_reports_running(self, notebooks_client):
        notebooks_client.get_instance.return_value = _health(
            {**_readings(), "last_updated": "whenever"}
        )

        assert _starting([_instance()]) == set()

    def test_health_that_is_not_a_mapping_reports_running(self, notebooks_client):
        """Nothing about the shape of the answer may reach the caller."""
        notebooks_client.get_instance.return_value = MagicMock()

        assert _starting([_instance()]) == set()

    def test_the_call_carries_the_resource_name_and_a_deadline(self, notebooks_client):
        notebooks_client.get_instance.return_value = _health(_readings())

        _starting([_instance()])

        notebooks_client.get_instance.assert_called_once_with(
            request={
                "name": (
                    f"projects/{PROJECT_ID}/locations/us-central1-a"
                    f"/instances/jupyter-wb-1"
                )
            },
            timeout=readiness.DEFAULT_TIMEOUT_SECONDS,
        )


class TestBeforeTheMachineHasSettled:
    def test_reports_starting_without_asking(self, notebooks_client):
        """The restarts are still to come, so there is nothing to ask about."""
        assert _starting([_instance(started_ago=timedelta(seconds=30))]) == {
            "jupyter-wb-1"
        }
        notebooks_client.get_instance.assert_not_called()

    def test_a_healthy_reading_from_before_the_stop_cannot_win(self, notebooks_client):
        """The reading published before the last stop survives the stop and
        reads healthy. It is the reason this threshold exists."""
        notebooks_client.get_instance.return_value = _health(
            _readings(taken_ago=timedelta(minutes=20))
        )

        assert _starting([_instance(started_ago=timedelta(seconds=30))]) == {
            "jupyter-wb-1"
        }

    def test_a_reading_taken_before_the_machine_settled_cannot_win(
        self, notebooks_client
    ):
        """Past the threshold the newest reading may still be an older one,
        taken while the server was briefly up between restarts."""
        notebooks_client.get_instance.return_value = _health(
            _readings(taken_ago=SETTLE)
        )

        assert _starting([_instance(started_ago=SETTLE + timedelta(seconds=5))]) == {
            "jupyter-wb-1"
        }


class TestOutsideTheWindow:
    def test_a_long_running_workbench_costs_no_call(self, notebooks_client):
        assert (
            _starting([_instance(started_ago=WINDOW + timedelta(seconds=1))]) == set()
        )
        notebooks_client.get_instance.assert_not_called()

    def test_a_broken_agent_stops_holding_a_workbench_back(self, notebooks_client):
        """Whatever the health says, past the window the workbench is the
        researcher's to open."""
        notebooks_client.get_instance.return_value = _health(
            _readings(jupyterlab="0", jupyterlab_api="0")
        )

        assert _starting([_instance(started_ago=timedelta(days=3))]) == set()
        notebooks_client.get_instance.assert_not_called()

    def test_a_machine_with_no_start_time_costs_no_call(self, notebooks_client):
        assert _starting([_instance(started_ago=None)]) == set()
        notebooks_client.get_instance.assert_not_called()


class TestWhatIsNotChecked:
    def test_an_rstudio_workbench_is_left_alone(self, notebooks_client):
        """Its instances are not registered with the Workbench service, and
        its own service was measured serving within seconds of a start."""
        assert _starting([_instance(workbench_type="rstudio")]) == set()
        notebooks_client.get_instance.assert_not_called()

    def test_a_collaborative_workbench_is_checked(self, notebooks_client):
        """It runs the same notebook server behind the same proxy."""
        notebooks_client.get_instance.return_value = _health(
            _readings(jupyterlab="0", jupyterlab_api="0")
        )

        assert _starting([_instance(workbench_type="collaborative")]) == {
            "jupyter-wb-1"
        }

    def test_a_machine_that_is_not_up_is_left_alone(self, notebooks_client):
        assert _starting([_instance(status="TERMINATED")]) == set()
        notebooks_client.get_instance.assert_not_called()

    def test_a_workbench_with_a_workflow_in_progress_is_left_alone(
        self, notebooks_client
    ):
        """The workflow already says what is being done to it."""
        assert _starting([_instance()], workflows={"jupyter-wb-1"}) == set()
        notebooks_client.get_instance.assert_not_called()


class TestTheOffSwitch:
    def test_off_restores_the_previous_behaviour(self, notebooks_client, monkeypatch):
        monkeypatch.setenv("WORKBENCH_READINESS_CHECK", "off")

        assert _starting([_instance(started_ago=timedelta(seconds=30))]) == set()
        notebooks_client.get_instance.assert_not_called()

    def test_anything_else_leaves_it_on(self, notebooks_client, monkeypatch):
        monkeypatch.setenv("WORKBENCH_READINESS_CHECK", "on")

        assert _starting([_instance(started_ago=timedelta(seconds=30))]) == {
            "jupyter-wb-1"
        }

    def test_unset_leaves_it_on(self, notebooks_client, monkeypatch):
        monkeypatch.delenv("WORKBENCH_READINESS_CHECK", raising=False)

        assert readiness.enabled() is True


class TestSettings:
    def test_defaults(self, monkeypatch):
        for name in (
            "WORKBENCH_READINESS_SETTLE_SECONDS",
            "WORKBENCH_READINESS_WINDOW_SECONDS",
            "WORKBENCH_READINESS_TIMEOUT_SECONDS",
        ):
            monkeypatch.delenv(name, raising=False)

        assert readiness.settle_seconds() == readiness.DEFAULT_SETTLE_SECONDS
        assert readiness.window_seconds() == readiness.DEFAULT_WINDOW_SECONDS
        assert readiness.timeout_seconds() == readiness.DEFAULT_TIMEOUT_SECONDS

    def test_a_set_window_is_used(self, notebooks_client, monkeypatch):
        monkeypatch.setenv("WORKBENCH_READINESS_WINDOW_SECONDS", "60")
        notebooks_client.get_instance.return_value = _health(
            _readings(jupyterlab="0", jupyterlab_api="0")
        )

        assert _starting([_instance(started_ago=timedelta(seconds=90))]) == set()

    def test_a_set_settle_is_used(self, notebooks_client, monkeypatch):
        monkeypatch.setenv("WORKBENCH_READINESS_SETTLE_SECONDS", "30")
        notebooks_client.get_instance.return_value = _health(_readings())

        assert _starting([_instance(started_ago=timedelta(seconds=45))]) == set()

    @pytest.mark.parametrize("value", ["", "   ", "soon", "-5"])
    def test_a_value_the_setting_does_not_accept_falls_back(self, monkeypatch, value):
        """A mistyped setting must not break a listing."""
        monkeypatch.setenv("WORKBENCH_READINESS_WINDOW_SECONDS", value)

        assert readiness.window_seconds() == readiness.DEFAULT_WINDOW_SECONDS


class TestSeveralWorkbenches:
    def test_only_the_ones_inside_the_window_are_asked_about(self, notebooks_client):
        notebooks_client.get_instance.return_value = _health(
            _readings(jupyterlab="0", jupyterlab_api="0")
        )
        instances = [
            _instance(name="jupyter-old", started_ago=timedelta(days=2)),
            _instance(name="jupyter-new"),
            _instance(name="rstudio-old", workbench_type="rstudio"),
        ]

        assert _starting(instances) == {"jupyter-new"}
        assert notebooks_client.get_instance.call_count == 1


class TestAnInstanceThatCannotBeRead:
    def test_an_instance_without_a_start_time_field_reports_running(
        self, notebooks_client
    ):
        instance = _instance()
        del instance.last_start_timestamp

        assert _starting([instance]) == set()
        notebooks_client.get_instance.assert_not_called()

    def test_one_unreadable_instance_does_not_hide_the_others(self, notebooks_client):
        unreadable = _instance(name="jupyter-wb-unreadable")
        del unreadable.last_start_timestamp
        just_started = _instance(
            name="jupyter-wb-just-started", started_ago=timedelta(seconds=20)
        )

        assert _starting([unreadable, just_started]) == {"jupyter-wb-just-started"}
