"""A per-pod cap on concurrent export validations.

Each validation runs in a child process with its own memory limit, and the
API's gunicorn workers are separate processes in one pod, so the cap is kept
with file locks (flock) shared by every process in the pod: slot ``i`` is the
lock file ``reapi-export-validation-<i>.lock`` in the lock directory. A lock
is released when its holder finishes or dies.

A request that gets no slot within the wait is refused with ``export_busy``
(retryable).
"""

import contextlib
import fcntl
import os
import time

from research_environment_api.modules.logger import logger
from research_environment_api.modules.sharing_management.exceptions import (
    ExportBusyError,
    ExportUnavailableError,
)

POLL_SECONDS = 0.1
RETRY_AFTER_SECONDS = 10


def _try_slot(lock_dir: str, index: int):
    path = os.path.join(lock_dir, f"reapi-export-validation-{index}.lock")
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


@contextlib.contextmanager
def validation_slot(slots: int, wait_seconds: float, lock_dir: str):
    """Hold one of ``slots`` pod-wide slots for the duration of the block.
    ``slots`` <= 0 means no cap."""
    if slots <= 0:
        yield None
        return
    deadline = time.monotonic() + max(0.0, wait_seconds)
    fd = None
    index = None
    try:
        os.makedirs(lock_dir, exist_ok=True)
        while fd is None:
            for i in range(slots):
                fd = _try_slot(lock_dir, i)
                if fd is not None:
                    index = i
                    break
            if fd is None:
                if time.monotonic() >= deadline:
                    raise ExportBusyError(
                        detail=f"no validation slot within {wait_seconds}s",
                        retry_after_seconds=RETRY_AFTER_SECONDS,
                    )
                time.sleep(POLL_SECONDS)
    except OSError as error:
        logger.error("Export validation slots unavailable: %s", type(error).__name__)
        raise ExportUnavailableError(detail="validation slots unavailable")
    try:
        yield index
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
