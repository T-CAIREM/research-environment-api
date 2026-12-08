"""Run an export validator in a separate process.

The child process parses; the parent does every read (ranged reads of the
object version being exported) and answers the child's read requests over a
pipe. The child runs with an address-space limit (RLIMIT_AS, where the
platform supports it) and the parent stops it at a wall-clock timeout. A
timeout, a crash or a memory error refuses the file as not_checkable. Batches
of ranged reads (read_many) are fetched by the parent in parallel.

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
)

_ERRORS = {
    ContentRefusedError.code: ContentRefusedError,
    SignatureMismatchError.code: SignatureMismatchError,
    NotCheckableError.code: NotCheckableError,
}
# Parallel ranged reads served to the child for one read_many request.
READ_THREADS = 8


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
        conn.send(("result", result.format, result.content_check))
    except SharingError as error:
        conn.send(("refused", error.code, error.message, error.extra.get("detail")))
    except MemoryError:
        conn.send(
            ("refused", ContentRefusedError.code, None, "check ran out of memory")
        )
    except Exception as error:  # anything else is a refusal, never a pass
        conn.send(("refused", ContentRefusedError.code, None, type(error).__name__))
    finally:
        conn.close()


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
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise NotCheckableError(detail="check timed out")
            if not parent.poll(min(remaining, 0.5)):
                if not process.is_alive() and not parent.poll():
                    raise NotCheckableError(detail="check stopped")
                continue
            try:
                message = parent.recv()
            except (EOFError, OSError):
                raise NotCheckableError(detail="check stopped")
            if message[0] == "read":
                _, start, end = message
                if not (0 <= start <= end < size):
                    parent.send(("refused", "read outside the object"))
                    continue
                try:
                    data = read_range(start, end)
                except SharingError:
                    parent.send(("refused", "read failed"))
                    raise
                parent.send(("data", data))
            elif message[0] == "readmany":
                ranges = message[1]
                if not all(0 <= s <= e < size for s, e in ranges):
                    parent.send(("refused", "read outside the object"))
                    continue
                try:
                    with ThreadPoolExecutor(max_workers=READ_THREADS) as pool:
                        data = list(pool.map(lambda r: read_range(r[0], r[1]), ranges))
                except SharingError:
                    parent.send(("refused", "read failed"))
                    raise
                parent.send(("data", data))
            elif message[0] == "result":
                return export_validators.ValidationResult(message[1], message[2])
            elif message[0] == "refused":
                _, code, text, detail = message
                error_class = _ERRORS.get(code, ContentRefusedError)
                raise error_class(text, detail=detail) if text else error_class(
                    detail=detail
                )
            else:
                raise NotCheckableError(detail="check failed")
    finally:
        if process.is_alive():
            process.kill()
        process.join(5)
        parent.close()
