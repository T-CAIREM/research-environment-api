"""Run an export validator in a separate process.

The child process parses; the parent does every read (ranged reads of the
object version being exported) and answers the child's read requests over a
pipe. Batches of ranged reads (read_many) are fetched by the parent in
parallel. The parent serves at most ``Limits.read_budget_bytes`` bytes and
``Limits.max_reads`` ranges per validation; a request beyond either refuses
the file as not_checkable.

The child runs with an address-space limit (RLIMIT_AS, where the platform
supports it) and the parent stops it at a wall-clock timeout. A check that
runs out of time or memory, or whose process ends without a result, raises
ValidatorFailedError: not_checkable for the user, recorded as
``validator_failed`` and counted towards the per-user failure budget.

Where the platform has no address-space limit, the in-process bounds of the
validators (Limits) still apply.
"""

import dataclasses
import multiprocessing
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from research_environment_api.modules.sharing_management import export_validators
from research_environment_api.modules.sharing_management.exceptions import (
    ContentRefusedError,
    NotCheckableError,
    SharingError,
    SignatureMismatchError,
    REFUSAL_REASONS,
    ValidatorFailedError,
)

_ERRORS = {
    ContentRefusedError.code: ContentRefusedError,
    SignatureMismatchError.code: SignatureMismatchError,
    NotCheckableError.code: NotCheckableError,
}
# Parallel ranged reads served to the child for one read_many request.
READ_THREADS = 8

TIMED_OUT = "check timed out"
STOPPED = "check stopped"
OUT_OF_MEMORY = "check ran out of memory"
BAD_MESSAGE = "check sent an unknown message"


def _limit_memory(memory_bytes: int) -> bool:
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))
        return True
    except (ImportError, ValueError, OSError):
        return False


def _child(conn, extension: str, size: int, limits: dict, memory_bytes: int):
    _limit_memory(memory_bytes)

    def read_range(start: int, end: int) -> bytes:
        conn.send(("read", start, end))
        kind, payload = conn.recv()
        if kind != "data":
            raise NotCheckableError(detail=payload)
        return payload

    def read_many(ranges: list) -> list:
        conn.send(("readmany", ranges))
        kind, payload = conn.recv()
        if kind != "data":
            raise NotCheckableError(detail=payload)
        return payload

    try:
        validator = export_validators.validator_for(extension)
        reader = export_validators.ObjectReader(size, read_range, read_many=read_many)
        result = validator.validate(reader, export_validators.Limits(**limits))
        conn.send(("result", result.format, result.content_check, result.summary))
    except SharingError as error:
        conn.send(
            (
                "refused",
                error.code,
                error.message,
                error.extra.get("detail"),
                error.extra.get("reason"),
            )
        )
    except MemoryError:
        conn.send(("failed", OUT_OF_MEMORY))
    except Exception as error:  # anything else is a refusal, never a pass
        conn.send(
            ("refused", ContentRefusedError.code, None, type(error).__name__, None)
        )
    finally:
        conn.close()


class _Served:
    """What the parent has handed to the child in one validation."""

    def __init__(self, size: int, budget_bytes: int, max_reads: int):
        self.size = size
        self.budget_bytes = budget_bytes
        self.max_reads = max_reads
        self.bytes = 0
        self.reads = 0

    def ranges(self, message: tuple):
        """The (start, end_inclusive) ranges a read request asks for, charged
        to the totals; None when one lies outside the object. A request that
        takes the totals past the read budget or the read count is refused."""
        try:
            if message[0] == "read":
                _, start, end = message
                ranges = [(start, end)]
            else:
                (_, ranges) = message
                ranges = [(start, end) for start, end in ranges]
            if not all(type(n) is int for r in ranges for n in r):
                raise TypeError
        except (TypeError, ValueError):
            raise ValidatorFailedError(detail=BAD_MESSAGE)
        if not all(0 <= start <= end < self.size for start, end in ranges):
            return None
        self.bytes += sum(end - start + 1 for start, end in ranges)
        self.reads += len(ranges)
        if self.bytes > self.budget_bytes:
            raise NotCheckableError(detail="read budget exceeded")
        if self.reads > self.max_reads:
            raise NotCheckableError(detail="too many reads")
        return ranges


def _limits_dict(limits: export_validators.Limits) -> dict:
    return {f.name: getattr(limits, f.name) for f in dataclasses.fields(limits)}


def run_validator(
    extension: str,
    size: int,
    read_range: Callable[[int, int], bytes],
    limits: export_validators.Limits,
    memory_bytes: int,
    timeout_seconds: float,
    isolate: bool = True,
) -> export_validators.ValidationResult:
    """Validate the object and return the result, or raise the refusal."""
    validator = export_validators.validator_for(extension)
    if not isolate:
        reader = export_validators.ObjectReader(size, read_range)
        return validator.validate(reader, limits)

    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(
        target=_child,
        args=(child, extension, size, _limits_dict(limits), memory_bytes),
        daemon=True,
    )
    process.start()
    child.close()
    deadline = time.monotonic() + timeout_seconds
    served = _Served(size, limits.read_budget_bytes, limits.max_reads)
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValidatorFailedError(detail=TIMED_OUT)
            if not parent.poll(min(remaining, 0.5)):
                if not process.is_alive() and not parent.poll():
                    raise ValidatorFailedError(detail=STOPPED)
                continue
            try:
                message = parent.recv()
            except (EOFError, OSError):
                raise ValidatorFailedError(detail=STOPPED)
            kind = message[0] if isinstance(message, tuple) and message else None
            if kind in ("read", "readmany"):
                ranges = served.ranges(message)
                if ranges is None:
                    parent.send(("refused", "read outside the object"))
                    continue
                try:
                    if len(ranges) == 1:
                        data = [read_range(*ranges[0])]
                    else:
                        with ThreadPoolExecutor(max_workers=READ_THREADS) as pool:
                            data = list(
                                pool.map(lambda r: read_range(r[0], r[1]), ranges)
                            )
                except SharingError:
                    parent.send(("refused", "read failed"))
                    raise
                parent.send(("data", data[0] if kind == "read" else data))
            elif kind == "result" and len(message) == 4:
                summary = message[3] if isinstance(message[3], dict) else None
                return export_validators.ValidationResult(
                    message[1], message[2], summary=summary
                )
            elif kind == "refused" and len(message) == 5:
                _, code, text, detail, reason = message
                error_class = _ERRORS.get(code, ContentRefusedError)
                if reason not in REFUSAL_REASONS:
                    reason = None
                raise error_class(text or None, detail=detail, reason=reason)
            elif kind == "failed" and message[1:] == (OUT_OF_MEMORY,):
                raise ValidatorFailedError(detail=OUT_OF_MEMORY)
            else:
                raise ValidatorFailedError(detail=BAD_MESSAGE)
    finally:
        if process.is_alive():
            process.kill()
        process.join(5)
        parent.close()
