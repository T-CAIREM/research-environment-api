"""Whether a Jupyter workbench's notebook server is serving yet, just after
the machine it runs on has started.

A Jupyter workbench's own boot scripts restart the notebook service several
times while the machine settles, and the notebook proxy answers 502 for as
long as the service is down. A machine in RUNNING therefore does not mean a
researcher can open the workbench, and reporting such a workbench as running
offers an Open link that fails. Measured on a workbench instance, after the
machine came back up the service was down for its first two minutes, came up
and went down four more times, and only stayed up six minutes in; a second
observation settled in three and a half. Of the first six minutes the service
was down for about four.

So for a window after a machine's last start, Jupyter workbenches are
reported as starting until the health their own agent publishes says the
notebook server is up. Two readings of that health are untrustworthy, and
both were seen in that measurement:

* the reading the agent published before the last stop survives the stop. A
  stopped workbench reads healthy, and so does one whose machine has just
  come back up, for as long as it takes the agent to publish again — about a
  minute.
* a reading taken while the machine is still settling can catch the service
  during one of the brief spells when it is up between restarts. Health went
  healthy two and a quarter minutes in, and the service went down again half
  a minute later.

One rule covers both: a reading is believed only once it was taken
``WORKBENCH_READINESS_SETTLE_SECONDS`` after the machine's last start. That
discards the reading from before the stop, and it steps over the restarts, so
what is believed is the service as it is once the machine has settled. Before
then the workbench is reported as starting without asking anything, which is
both the honest answer and the cheap one. Afterwards the agent's reading
tracks the service within the half minute or so between its readings.

That leaves one case this cannot catch: a machine still restarting the
service past the settling time, read during one of those brief spells when it
is up. The answer is then the behaviour this check replaces, for as long as
the spell lasts. Raising the settling time shrinks that case and makes every
researcher wait longer; the two settings are there so an environment can be
moved along that trade without a deploy.

Everything here is best effort, and every uncertain answer is "serving":
outside the window, for workbench types whose instances carry no such agent,
and on any error, missing field or unreadable timestamp, a workbench is
reported exactly as it was before this module existed. A workbench whose
agent is broken, absent or silent is therefore held back for the window and
no longer — it is never locked away. Cost follows the same shape: a workbench
that did not start within the window is never asked about, so an ordinary
listing makes no extra calls at all.

Settings, each read where it is used so a change is a config roll rather than
a deploy:

``WORKBENCH_READINESS_CHECK``
    ``off`` turns the whole check off and restores the previous behaviour.
    Anything else, unset included, leaves it on.
``WORKBENCH_READINESS_SETTLE_SECONDS``
    How long after a machine's last start a health reading must have been
    taken before it is believed, and so also how long a workbench reports as
    starting whatever its health says. Default 360: just short of the longer
    of the two observed settling times, so the first reading believed there
    is the one taken once the service had stayed up.
``WORKBENCH_READINESS_WINDOW_SECONDS``
    How long after a machine's last start the check applies at all. Default
    900. Past it a workbench is reported as running whatever its health says.
    Set below the settling time it makes the check a fixed delay, since no
    reading is ever believed.
``WORKBENCH_READINESS_TIMEOUT_SECONDS``
    Deadline for the one call per workbench inside the window. Default 5.
"""

from datetime import datetime, timedelta, timezone
from os import environ
from typing import Container, Iterable, Optional, Set

from google.cloud.compute_v1.types.compute import Instance as ComputeEngineInstance

from research_environment_api.modules.app import app
from research_environment_api.modules.logger import logger

# Workbench types whose instances run the agent this check reads, and whose
# notebook server the proxy fronts. RStudio workbenches are left alone: they
# are not registered with the Workbench service, and their own service was
# measured serving within seconds of a machine start.
CHECKED_WORKBENCH_TYPES = frozenset({"jupyter", "collaborative"})

# Machine status the check applies to. In any other status a workbench
# already reports something other than running.
RUNNING_MACHINE_STATUS = "RUNNING"

# Readings that together mean "the notebook server answers". The agent
# publishes "1" for up, "0" for down and "-1" for not known yet.
NOTEBOOK_SERVING_READINGS = ("jupyterlab_status", "jupyterlab_api_status")
READING_UP = "1"

# Key carrying when the agent took the reading, as an ISO-8601 instant.
LAST_UPDATED_READING = "last_updated"

OFF = "off"
DEFAULT_SETTLE_SECONDS = 360
DEFAULT_WINDOW_SECONDS = 900
DEFAULT_TIMEOUT_SECONDS = 5


def enabled() -> bool:
    """Whether the check runs at all. On unless explicitly turned off."""
    return environ.get("WORKBENCH_READINESS_CHECK", "").strip().lower() != OFF


def _seconds(name: str, default: int) -> int:
    """The variable as a whole number of seconds, 0 or more. Unset, blank or
    malformed is the default: a mistyped setting must not break a listing."""
    raw = environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning(f"{name} must be a whole number, got {raw!r}; using {default}")
        return default
    if value < 0:
        logger.warning(f"{name} must be 0 or more, got {raw!r}; using {default}")
        return default
    return value


def settle_seconds() -> int:
    return _seconds("WORKBENCH_READINESS_SETTLE_SECONDS", DEFAULT_SETTLE_SECONDS)


def window_seconds() -> int:
    return _seconds("WORKBENCH_READINESS_WINDOW_SECONDS", DEFAULT_WINDOW_SECONDS)


def timeout_seconds() -> int:
    return _seconds("WORKBENCH_READINESS_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)


def _instant(raw: str) -> Optional[datetime]:
    """An ISO-8601 instant as both APIs send it, or None when it cannot be
    read. A value without an offset is taken as UTC."""
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _workbench_type(instance: ComputeEngineInstance) -> str:
    for item in instance.metadata.items:
        if item.key == "type":
            return item.value
    return ""


def _is_candidate(
    instance: ComputeEngineInstance,
    workbench_ids_with_workflows: Container[str],
) -> bool:
    """Whether this workbench is one the check has anything to say about. A
    workflow in progress already reports what it is doing, so it is left to
    say so."""
    return (
        _workbench_type(instance) in CHECKED_WORKBENCH_TYPES
        and instance.status == RUNNING_MACHINE_STATUS
        and instance.name not in workbench_ids_with_workflows
    )


def _readings(project_id: str, instance: ComputeEngineInstance) -> dict:
    """What the workbench's agent last published, through the Workbench
    service. An empty mapping when it cannot be read, which reads as
    serving."""
    zone = instance.zone.split("/")[-1]
    resource_name = f"projects/{project_id}/locations/{zone}/instances/{instance.name}"
    try:
        workbench_instance = app.config.google_cloud_notebooks_client.get_instance(
            request={"name": resource_name}, timeout=timeout_seconds()
        )
        # Reading the mapping is inside the attempt too: nothing about this
        # call, its answer or the shape of its answer may reach the caller.
        return {
            str(key): str(value)
            for key, value in dict(workbench_instance.health_info or {}).items()
        }
    except Exception as error:  # noqa: BLE001 - never hold a workbench back
        logger.warning(
            f"Could not read the health of workbench {instance.name}: {error}. "
            f"Reporting it as running."
        )
        return {}


def _notebook_serving(
    project_id: str,
    instance: ComputeEngineInstance,
    last_start: datetime,
    settle: timedelta,
) -> bool:
    """Whether the workbench's notebook server answers. True whenever that
    cannot be established, so no failure here keeps a researcher out."""
    readings = _readings(project_id, instance)
    if not readings:
        return True

    taken_at = _instant(readings.get(LAST_UPDATED_READING, ""))
    if taken_at is None:
        return True
    if taken_at < last_start + settle:
        # Taken before the machine had settled, so it says nothing about the
        # service as it will be: it may predate the last stop, or catch the
        # service up between two of its restarts.
        return False

    return all(
        readings.get(reading) == READING_UP for reading in NOTEBOOK_SERVING_READINGS
    )


def starting_workbench_names(
    project_id: str,
    instances: Iterable[ComputeEngineInstance],
    workbench_ids_with_workflows: Container[str] = frozenset(),
    now: Optional[datetime] = None,
) -> Set[str]:
    """The names of the given workbenches that are up but whose notebook
    server is not serving yet, and which should therefore be reported as
    starting rather than running.

    Empty whenever nothing can be established, and empty without a single
    call when the check is off or no workbench started recently.
    """
    if not enabled():
        return set()

    now = now or datetime.now(timezone.utc)
    settle = timedelta(seconds=settle_seconds())
    window = timedelta(seconds=window_seconds())

    starting = set()
    for instance in instances:
        try:
            if _is_starting(
                project_id, instance, workbench_ids_with_workflows, now, settle, window
            ):
                starting.add(instance.name)
        except Exception as error:  # noqa: BLE001 - never break a listing
            # An instance this check cannot read is reported as it always
            # was. Nothing about one workbench may fail the whole listing.
            logger.warning(
                f"Could not tell whether a workbench is still starting: {error}. "
                f"Reporting it as running."
            )
    return starting


def _is_starting(
    project_id: str,
    instance: ComputeEngineInstance,
    workbench_ids_with_workflows: Container[str],
    now: datetime,
    settle: timedelta,
    window: timedelta,
) -> bool:
    """Whether this one workbench is up but not serving yet."""
    if not _is_candidate(instance, workbench_ids_with_workflows):
        return False
    last_start = _instant(instance.last_start_timestamp)
    if last_start is None:
        # Nothing to measure the machine's age against.
        return False
    age = now - last_start
    if age > window:
        # Long up. Whatever its health says, it is not this check's to hold
        # back.
        return False
    if age < settle:
        # No reading could be believed yet, so there is nothing to ask.
        return True
    return not _notebook_serving(project_id, instance, last_start, settle)
