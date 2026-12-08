"""Pod-wide cap on concurrent export validations, shared across processes."""

import subprocess
import sys
import textwrap
import time

import pytest

from research_environment_api.modules.sharing_management import export_slots
from research_environment_api.modules.sharing_management.exceptions import (
    ExportBusyError,
)


def test_one_slot_is_exclusive_within_a_process(tmp_path):
    with export_slots.validation_slot(1, 5, str(tmp_path)) as slot:
        assert slot == 0
        started = time.monotonic()
        with pytest.raises(ExportBusyError) as info:
            with export_slots.validation_slot(1, 0.3, str(tmp_path)):
                pass
        assert time.monotonic() - started >= 0.3
        assert (
            info.value.extra["retry_after_seconds"] == export_slots.RETRY_AFTER_SECONDS
        )
    with export_slots.validation_slot(1, 0, str(tmp_path)) as slot:
        assert slot == 0  # released


def test_two_slots_allow_two_holders(tmp_path):
    with export_slots.validation_slot(2, 1, str(tmp_path)) as first:
        with export_slots.validation_slot(2, 1, str(tmp_path)) as second:
            assert {first, second} == {0, 1}
            with pytest.raises(ExportBusyError):
                with export_slots.validation_slot(2, 0.1, str(tmp_path)):
                    pass


def test_slot_is_shared_with_other_processes(tmp_path):
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            textwrap.dedent(
                f"""
                import fcntl, os, sys, time
                fd = os.open({str(tmp_path / 'reapi-export-validation-0.lock')!r},
                             os.O_RDWR | os.O_CREAT, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX)
                print("held", flush=True)
                time.sleep(3)
                """
            ),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(ExportBusyError):
            with export_slots.validation_slot(1, 0.3, str(tmp_path)):
                pass
    finally:
        holder.kill()
        holder.wait()
    # The lock goes with its process.
    with export_slots.validation_slot(1, 2, str(tmp_path)) as slot:
        assert slot == 0


def test_no_cap(tmp_path):
    with export_slots.validation_slot(0, 0, str(tmp_path / "unused")) as slot:
        assert slot is None
