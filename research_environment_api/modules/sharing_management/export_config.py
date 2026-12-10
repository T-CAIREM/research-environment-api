"""Configuration of model-file export, read from the environment on each use so
values can change with a config roll and tests can set them per case.

Every variable is optional; with none set the feature is off. Export runs
only when MODEL_EXPORT_BUCKET is set AND the caller allow-list is enforced
(API_CALLER_ALLOWLIST_MODE=enforce with API_ALLOWED_CALLERS non-empty).

Numeric values are whole numbers. Sizes, durations and counts must be 1 or
more. The limits that document 0 as "no limit" or "no wait" (ZERO_ALLOWED)
accept 0. Anything else, and any malformed list entry, raises
ConfigurationError when the configuration is loaded; export.py answers
export_unavailable while it does. One pair of settings is refused the same
way although each value is valid on its own: content checks that do not
refuse (MODEL_EXPORT_CONTENT_CHECKS=advisory or off) with exports not held
for review (MODEL_EXPORT_RELEASE_MODE=auto) would leave nothing judging what
a file holds.

MODEL_EXPORT_ALLOWED_EXTENSIONS accepts the single entry ANY_TYPE (``*``)
beside or instead of extensions: every file type is then acceptable,
including a file whose name has no extension. One variable turns that on and
off again, so it is one rollback switch. It takes effect only with exports
held for staff release, since a file no checker covers must not be given a
link that no person decided on; ``load`` warns when it is set without the
hold.
"""

import re
import tempfile
from dataclasses import dataclass
from os import environ

from research_environment_api.modules.logger import logger
from research_environment_api.modules.sharing_management.enums import (
    ContentChecks,
    ReleaseMode,
)

DEFAULT_ALLOWED_EXTENSIONS = (
    ".pt,.pth,.safetensors,.onnx,.gguf,.h5,.keras,.tflite,.pkl,.joblib,.rds"
)
DEFAULT_MAX_BYTES = 5 * 1024**3
DEFAULT_LINK_EXPIRY_SECONDS = 900
DEFAULT_USER_LIMIT_BYTES = 20 * 1024**3
DEFAULT_USER_LIMIT_COUNT = 50
DEFAULT_USER_LIMIT_WINDOW_SECONDS = 86400
DEFAULT_CONTENT_SCAN_BYTES = 8 * 1024**2
DEFAULT_USER_REFUSAL_LIMIT = 20
DEFAULT_BUCKET_LIMIT_BYTES = 0
DEFAULT_HEADER_MAX_BYTES = 4 * 1024**2
DEFAULT_READ_BUDGET_BYTES = 256 * 1024**2
DEFAULT_VALIDATOR_MEMORY_BYTES = 768 * 1024**2
DEFAULT_VALIDATION_SLOTS = 1
DEFAULT_COPY_ALLOWANCE_SECONDS = 1800
DEFAULT_MAX_READS = 20_000
DEFAULT_VALIDATION_SLOT_WAIT_SECONDS = 5
DEFAULT_VALIDATOR_TIMEOUT_SECONDS = 60
DEFAULT_VALIDATOR_FAILURE_LIMIT = 2
DEFAULT_TEXT_BUDGET_BYTES = 80 * 1024
DEFAULT_ROW_LINES = 16
DEFAULT_R_TABLE_ROWS = 100
DEFAULT_MEMBER_INFLATE_MAX_BYTES = 256 * 1024**2
DEFAULT_RELEASE_HOLD_SECONDS = 14 * 86400
DEFAULT_MAX_BYTES_HELD = 100 * 1024**3
DEFAULT_USER_LIMIT_BYTES_HELD = 200 * 1024**3
DEFAULT_HELD_LINK_SECONDS = 4 * 3600
DEFAULT_HELD_COPY_ALLOWANCE_SECONDS = 4 * 3600
DEFAULT_UNRELEASED_COPY_DAYS = 0
DEFAULT_RELEASED_LINK_WINDOW_SECONDS = 14 * 86400
DEFAULT_MAX_PENDING_PER_USER = 5
DEFAULT_STAFF_LINK_SECONDS = 4 * 3600
DEFAULT_REQUEST_BUDGET_SECONDS = 45
DEFAULT_COPY_QUEUE = "celery"
DEFAULT_CONTENT_CHECKS = ContentChecks.ADVISORY.value


# Settings for which 0 has a meaning: no limit (the per-user and per-bucket
# limits, the validation slots) or no wait (the slot wait).
ZERO_ALLOWED = (
    "MODEL_EXPORT_USER_LIMIT_BYTES",
    "MODEL_EXPORT_USER_LIMIT_COUNT",
    "MODEL_EXPORT_USER_REFUSAL_LIMIT",
    "MODEL_EXPORT_VALIDATOR_FAILURE_LIMIT",
    "MODEL_EXPORT_BUCKET_LIMIT_BYTES",
    "MODEL_EXPORT_VALIDATION_SLOTS",
    "MODEL_EXPORT_VALIDATION_SLOT_WAIT_SECONDS",
    "MODEL_EXPORT_MAX_PENDING_PER_USER",
    "MODEL_EXPORT_USER_LIMIT_BYTES_HELD",
    "MODEL_EXPORT_UNRELEASED_COPY_DAYS",
)


class ConfigurationError(ValueError):
    """A MODEL_EXPORT_* variable holds a value the setting does not accept."""


def _number(name: str, raw: str, minimum: int) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise ConfigurationError(f"{name} must be a whole number, got {raw!r}")
    if value < minimum:
        raise ConfigurationError(f"{name} must be {minimum} or more, got {raw!r}")
    return value


def _int(name: str, default: int) -> int:
    """The variable as a whole number: 1 or more, or 0 or more for the
    settings in ZERO_ALLOWED. Unset or blank is the default."""
    raw = environ.get(name, "").strip()
    if not raw:
        return default
    return _number(name, raw, 0 if name in ZERO_ALLOWED else 1)


# MODEL_EXPORT_ALLOWED_EXTENSIONS entry that stands for every file type,
# including a file whose name has no extension. It is not an extension: it
# never matches a file name, it only widens what the list accepts.
ANY_TYPE = "*"


def normalise_extension(extension: str) -> str:
    extension = extension.strip().lower()
    if extension == ANY_TYPE:
        return extension
    if extension and not extension.startswith("."):
        extension = "." + extension
    return extension


@dataclass(frozen=True)
class ExportConfig:
    bucket: str
    configured_extensions: tuple[str, ...]
    max_bytes: int
    link_expiry_seconds: int
    user_limit_bytes: int
    user_limit_count: int
    user_limit_window_seconds: int
    content_scan_bytes: int
    caller_check_enforced: bool = False
    user_refusal_limit: int = DEFAULT_USER_REFUSAL_LIMIT
    validator_failure_limit: int = DEFAULT_VALIDATOR_FAILURE_LIMIT
    bucket_limit_bytes: int = DEFAULT_BUCKET_LIMIT_BYTES
    header_max_bytes: int = DEFAULT_HEADER_MAX_BYTES
    read_budget_bytes: int = DEFAULT_READ_BUDGET_BYTES
    validator_memory_bytes: int = DEFAULT_VALIDATOR_MEMORY_BYTES
    validator_timeout_seconds: int = DEFAULT_VALIDATOR_TIMEOUT_SECONDS
    validator_isolation: bool = True
    validation_slots: int = DEFAULT_VALIDATION_SLOTS
    validation_slot_wait_seconds: int = DEFAULT_VALIDATION_SLOT_WAIT_SECONDS
    validation_lock_dir: str = ""
    copy_allowance_seconds: int = DEFAULT_COPY_ALLOWANCE_SECONDS
    max_reads: int = DEFAULT_MAX_READS
    extra_safetensors_dtypes: tuple = ()
    extra_ggml_types: tuple = ()
    model_modules: tuple = ()
    text_budget_bytes: int = DEFAULT_TEXT_BUDGET_BYTES
    text_budgets: tuple = ()
    row_lines: int = DEFAULT_ROW_LINES
    r_table_rows: int = DEFAULT_R_TABLE_ROWS
    member_inflate_max_bytes: int = DEFAULT_MEMBER_INFLATE_MAX_BYTES
    release_mode: str = "hold_all"
    content_checks: str = DEFAULT_CONTENT_CHECKS
    max_pending_per_user: int = DEFAULT_MAX_PENDING_PER_USER
    staff: tuple = ()
    staff_link_seconds: int = DEFAULT_STAFF_LINK_SECONDS
    max_bytes_held: int = DEFAULT_MAX_BYTES_HELD
    user_limit_bytes_held: int = DEFAULT_USER_LIMIT_BYTES_HELD
    held_link_seconds: int = DEFAULT_HELD_LINK_SECONDS
    held_copy_allowance_seconds: int = DEFAULT_HELD_COPY_ALLOWANCE_SECONDS
    unreleased_copy_days: int = DEFAULT_UNRELEASED_COPY_DAYS
    request_budget_seconds: int = DEFAULT_REQUEST_BUDGET_SECONDS
    copy_queue: str = DEFAULT_COPY_QUEUE

    @property
    def validation_timeout_seconds(self) -> int:
        """The validator timeout, bounded so that the slot wait and the check
        fit in MODEL_EXPORT_REQUEST_BUDGET_SECONDS with 5 s for the rest of
        the request."""
        room = self.request_budget_seconds - self.validation_slot_wait_seconds - 5
        return max(1, min(self.validator_timeout_seconds, room))

    @property
    def holds_for_release(self) -> bool:
        """Whether an export that passes the checks waits for staff release."""
        return self.release_mode != "auto"

    @property
    def every_type_allowed(self) -> bool:
        """MODEL_EXPORT_ALLOWED_EXTENSIONS holds ANY_TYPE: every file type is
        configured as acceptable, including a file with no extension. On its
        own this only widens the list; a file type no checker covers is
        accepted only where exports are held for staff release (see
        ``export.accepts_every_type``)."""
        return ANY_TYPE in self.configured_extensions

    @property
    def content_checks_enforced(self) -> bool:
        """Whether a finding about the file's content refuses the request."""
        return self.content_checks == ContentChecks.ENFORCE.value

    @property
    def content_checks_run(self) -> bool:
        """Whether the content checks run at all."""
        return self.content_checks != ContentChecks.OFF.value

    @property
    def size_cap(self) -> int:
        """Largest file accepted: MODEL_EXPORT_MAX_BYTES_HELD when exports are
        held for release, MODEL_EXPORT_MAX_BYTES otherwise."""
        return self.max_bytes_held if self.holds_for_release else self.max_bytes

    @property
    def user_volume_limit(self) -> int:
        """Bytes per user per window: MODEL_EXPORT_USER_LIMIT_BYTES_HELD when
        exports are held for release, MODEL_EXPORT_USER_LIMIT_BYTES
        otherwise."""
        if self.holds_for_release:
            return self.user_limit_bytes_held
        return self.user_limit_bytes

    @property
    def copy_seconds(self) -> int:
        """How long a request may stay in its check and copy before its
        pending record is treated as abandoned."""
        if self.holds_for_release:
            return self.held_copy_allowance_seconds
        return self.copy_allowance_seconds

    @property
    def link_seconds(self) -> int:
        """Lifetime of a download link."""
        return (
            self.held_link_seconds
            if self.holds_for_release
            else (self.link_expiry_seconds)
        )

    @property
    def enabled(self) -> bool:
        """Export runs only with an export bucket AND the caller allow-list in
        enforce mode with at least one caller listed."""
        return bool(self.bucket) and self.caller_check_enforced

    @property
    def disabled_reason(self) -> str:
        if not self.bucket:
            return "no export bucket configured"
        if not self.caller_check_enforced:
            return "caller allow-list is not enforced"
        return ""


def caller_check_enforced() -> bool:
    """Same variables as the token check (web/decorators.py)."""
    mode = (environ.get("API_CALLER_ALLOWLIST_MODE") or "").strip().lower()
    callers = [
        c for c in (environ.get("API_ALLOWED_CALLERS") or "").split(",") if c.strip()
    ]
    return mode == "enforce" and bool(callers)


UNFINISHED_CHECK_MARGIN_SECONDS = 300


def release_hold_seconds() -> int:
    """How long a held request waits for review before it expires."""
    return _int("MODEL_EXPORT_RELEASE_HOLD_SECONDS", DEFAULT_RELEASE_HOLD_SECONDS)


def released_link_window_seconds() -> int:
    """How long after release the requester can obtain links. It bounds when a
    link is issued, not how long it works: a link issued at the end of the
    window works for its own lifetime (MODEL_EXPORT_HELD_LINK_SECONDS)."""
    return _int(
        "MODEL_EXPORT_RELEASED_LINK_WINDOW_SECONDS",
        DEFAULT_RELEASED_LINK_WINDOW_SECONDS,
    )


def held_copy_allowance_seconds() -> int:
    """How long the audit copy of a held request may take."""
    return _int(
        "MODEL_EXPORT_HELD_COPY_ALLOWANCE_SECONDS", DEFAULT_HELD_COPY_ALLOWANCE_SECONDS
    )


def unfinished_check_seconds() -> int:
    """How long after its request a record still without a check result is
    taken as abandoned: the slot wait, the request budget and 5 minutes, and
    in ``auto`` mode the in-request copy allowance as well."""
    seconds = (
        _int(
            "MODEL_EXPORT_VALIDATION_SLOT_WAIT_SECONDS",
            DEFAULT_VALIDATION_SLOT_WAIT_SECONDS,
        )
        + _int("MODEL_EXPORT_REQUEST_BUDGET_SECONDS", DEFAULT_REQUEST_BUDGET_SECONDS)
        + UNFINISHED_CHECK_MARGIN_SECONDS
    )
    if release_mode() == ReleaseMode.AUTO.value:
        seconds += _int(
            "MODEL_EXPORT_COPY_ALLOWANCE_SECONDS", DEFAULT_COPY_ALLOWANCE_SECONDS
        )
    return seconds


# Read where they are used, by the web tier and the Celery worker alike, each
# through its one function; load() reads them too, so an invalid value turns
# export off.
READ_WHERE_USED = {
    "MODEL_EXPORT_RELEASE_HOLD_SECONDS": release_hold_seconds,
    "MODEL_EXPORT_RELEASED_LINK_WINDOW_SECONDS": released_link_window_seconds,
}

_warned = set()


def _warn_once(message: str):
    if message not in _warned:
        _warned.add(message)
        logger.warning(message)


def load() -> ExportConfig:
    cfg = _load()
    for read in READ_WHERE_USED.values():
        read()
    if not cfg.content_checks_enforced and not cfg.holds_for_release:
        # Nothing would judge what a file holds: not the system, since its
        # findings decide nothing, and not a person, since no export waits
        # for one. The two settings are each valid; together they are not.
        raise ConfigurationError(
            f"MODEL_EXPORT_CONTENT_CHECKS={cfg.content_checks} needs "
            f"MODEL_EXPORT_RELEASE_MODE={ReleaseMode.HOLD_ALL.value}: with the "
            f"content checks not enforced and exports not held for release, "
            f"nothing judges what a file holds"
        )
    if cfg.enabled and cfg.holds_for_release and not cfg.staff:
        _warn_once(
            "Model export holds every export for release and MODEL_EXPORT_STAFF "
            "is empty: nobody can release them."
        )
    if cfg.every_type_allowed and not cfg.holds_for_release:
        _warn_once(
            f"MODEL_EXPORT_ALLOWED_EXTENSIONS holds {ANY_TYPE!r} but "
            f"MODEL_EXPORT_RELEASE_MODE={ReleaseMode.AUTO.value}: it has no "
            f"effect, because a file type no checker covers is refused rather "
            f"than given a link that no person decided on. Set "
            f"MODEL_EXPORT_RELEASE_MODE={ReleaseMode.HOLD_ALL.value} to accept "
            f"every file type."
        )
    return cfg


def _load() -> ExportConfig:
    raw_extensions = environ.get("MODEL_EXPORT_ALLOWED_EXTENSIONS")
    if raw_extensions is None or not raw_extensions.strip():
        raw_extensions = DEFAULT_ALLOWED_EXTENSIONS
    extensions = tuple(
        dict.fromkeys(
            normalise_extension(e) for e in raw_extensions.split(",") if e.strip()
        )
    )
    return ExportConfig(
        bucket=environ.get("MODEL_EXPORT_BUCKET", "").strip(),
        configured_extensions=extensions,
        max_bytes=_int("MODEL_EXPORT_MAX_BYTES", DEFAULT_MAX_BYTES),
        link_expiry_seconds=_int(
            "MODEL_EXPORT_LINK_EXPIRY_SECONDS", DEFAULT_LINK_EXPIRY_SECONDS
        ),
        user_limit_bytes=_int(
            "MODEL_EXPORT_USER_LIMIT_BYTES", DEFAULT_USER_LIMIT_BYTES
        ),
        user_limit_count=_int(
            "MODEL_EXPORT_USER_LIMIT_COUNT", DEFAULT_USER_LIMIT_COUNT
        ),
        user_limit_window_seconds=_int(
            "MODEL_EXPORT_USER_LIMIT_WINDOW_SECONDS", DEFAULT_USER_LIMIT_WINDOW_SECONDS
        ),
        content_scan_bytes=_int(
            "MODEL_EXPORT_CONTENT_SCAN_BYTES", DEFAULT_CONTENT_SCAN_BYTES
        ),
        caller_check_enforced=caller_check_enforced(),
        user_refusal_limit=_int(
            "MODEL_EXPORT_USER_REFUSAL_LIMIT", DEFAULT_USER_REFUSAL_LIMIT
        ),
        validator_failure_limit=_int(
            "MODEL_EXPORT_VALIDATOR_FAILURE_LIMIT", DEFAULT_VALIDATOR_FAILURE_LIMIT
        ),
        bucket_limit_bytes=_int(
            "MODEL_EXPORT_BUCKET_LIMIT_BYTES", DEFAULT_BUCKET_LIMIT_BYTES
        ),
        header_max_bytes=_int(
            "MODEL_EXPORT_SAFETENSORS_HEADER_MAX_BYTES", DEFAULT_HEADER_MAX_BYTES
        ),
        read_budget_bytes=_int(
            "MODEL_EXPORT_READ_BUDGET_BYTES", DEFAULT_READ_BUDGET_BYTES
        ),
        validator_memory_bytes=_int(
            "MODEL_EXPORT_VALIDATOR_MEMORY_BYTES", DEFAULT_VALIDATOR_MEMORY_BYTES
        ),
        validator_timeout_seconds=_int(
            "MODEL_EXPORT_VALIDATOR_TIMEOUT_SECONDS", DEFAULT_VALIDATOR_TIMEOUT_SECONDS
        ),
        validator_isolation=(
            environ.get("MODEL_EXPORT_VALIDATOR_ISOLATION", "process").strip().lower()
            != "inline"
        ),
        model_modules=_modules(),
        validation_slots=_int(
            "MODEL_EXPORT_VALIDATION_SLOTS", DEFAULT_VALIDATION_SLOTS
        ),
        validation_slot_wait_seconds=_int(
            "MODEL_EXPORT_VALIDATION_SLOT_WAIT_SECONDS",
            DEFAULT_VALIDATION_SLOT_WAIT_SECONDS,
        ),
        copy_allowance_seconds=_int(
            "MODEL_EXPORT_COPY_ALLOWANCE_SECONDS", DEFAULT_COPY_ALLOWANCE_SECONDS
        ),
        max_reads=_int("MODEL_EXPORT_MAX_READS", DEFAULT_MAX_READS),
        extra_safetensors_dtypes=_entries(
            "MODEL_EXPORT_SAFETENSORS_EXTRA_DTYPES", "NAME:bits", _DTYPE_NAME
        ),
        extra_ggml_types=_entries(
            "MODEL_EXPORT_GGUF_EXTRA_TYPES", "id:block_elements:block_bytes", _TYPE_ID
        ),
        validation_lock_dir=(
            environ.get("MODEL_EXPORT_VALIDATION_LOCK_DIR", "").strip()
            or tempfile.gettempdir()
        ),
        text_budget_bytes=_int(
            "MODEL_EXPORT_TEXT_BUDGET_BYTES", DEFAULT_TEXT_BUDGET_BYTES
        ),
        text_budgets=_text_budgets(),
        row_lines=_int("MODEL_EXPORT_ROW_LINES", DEFAULT_ROW_LINES),
        r_table_rows=_int("MODEL_EXPORT_R_TABLE_ROWS", DEFAULT_R_TABLE_ROWS),
        member_inflate_max_bytes=_int(
            "MODEL_EXPORT_MEMBER_INFLATE_MAX_BYTES", DEFAULT_MEMBER_INFLATE_MAX_BYTES
        ),
        release_mode=release_mode(),
        content_checks=content_checks(),
        max_pending_per_user=_int(
            "MODEL_EXPORT_MAX_PENDING_PER_USER", DEFAULT_MAX_PENDING_PER_USER
        ),
        staff=_staff(),
        request_budget_seconds=_int(
            "MODEL_EXPORT_REQUEST_BUDGET_SECONDS", DEFAULT_REQUEST_BUDGET_SECONDS
        ),
        copy_queue=(
            environ.get("MODEL_EXPORT_COPY_QUEUE", "").strip() or DEFAULT_COPY_QUEUE
        ),
        staff_link_seconds=_int(
            "MODEL_EXPORT_STAFF_LINK_SECONDS", DEFAULT_STAFF_LINK_SECONDS
        ),
        max_bytes_held=_int("MODEL_EXPORT_MAX_BYTES_HELD", DEFAULT_MAX_BYTES_HELD),
        user_limit_bytes_held=_int(
            "MODEL_EXPORT_USER_LIMIT_BYTES_HELD", DEFAULT_USER_LIMIT_BYTES_HELD
        ),
        held_link_seconds=_int(
            "MODEL_EXPORT_HELD_LINK_SECONDS", DEFAULT_HELD_LINK_SECONDS
        ),
        held_copy_allowance_seconds=held_copy_allowance_seconds(),
        unreleased_copy_days=_int(
            "MODEL_EXPORT_UNRELEASED_COPY_DAYS", DEFAULT_UNRELEASED_COPY_DAYS
        ),
    )


RELEASE_MODES = tuple(mode.value for mode in ReleaseMode)
CONTENT_CHECK_MODES = tuple(mode.value for mode in ContentChecks)
_STAFF_ADDRESS = re.compile(r"[^@\s,]+@[^@\s,]+\.[^@\s,]+\Z")


def content_checks() -> str:
    """MODEL_EXPORT_CONTENT_CHECKS: what a finding about a file's content
    does. ``advisory`` (unset or empty means this) runs the checks and keeps
    their outcome on the record for the reviewer, refusing nothing;
    ``enforce`` refuses the request on a finding; ``off`` runs no content
    check. Any other value is a ConfigurationError (export off), as is
    ``advisory`` or ``off`` with MODEL_EXPORT_RELEASE_MODE=auto (see
    ``load``): nothing would then judge what a file holds."""
    raw = (environ.get("MODEL_EXPORT_CONTENT_CHECKS") or "").strip().lower()
    if not raw:
        return DEFAULT_CONTENT_CHECKS
    if raw not in CONTENT_CHECK_MODES:
        raise ConfigurationError(
            f"MODEL_EXPORT_CONTENT_CHECKS must be one of "
            f"{', '.join(CONTENT_CHECK_MODES)}, got {raw!r}"
        )
    return raw


def release_mode() -> str:
    """MODEL_EXPORT_RELEASE_MODE: ``hold_all`` (unset or empty means this)
    holds every export that passes the checks for staff release; ``auto``
    issues the link at once, and is accepted only with the content checks
    enforced (MODEL_EXPORT_CONTENT_CHECKS, see ``load``). Any other value is
    a ConfigurationError (export off)."""
    raw = (environ.get("MODEL_EXPORT_RELEASE_MODE") or "").strip().lower()
    if not raw:
        return ReleaseMode.HOLD_ALL.value
    if raw not in RELEASE_MODES:
        raise ConfigurationError(
            f"MODEL_EXPORT_RELEASE_MODE must be one of {', '.join(RELEASE_MODES)}, "
            f"got {raw!r}"
        )
    return raw


def _staff() -> tuple:
    """MODEL_EXPORT_STAFF: comma-separated addresses of the reviewers."""
    staff = set()
    for entry in (environ.get("MODEL_EXPORT_STAFF") or "").split(","):
        address = entry.strip().lower()
        if not address:
            continue
        if not _STAFF_ADDRESS.match(address):
            raise ConfigurationError(
                f"MODEL_EXPORT_STAFF entries must be addresses, got {entry.strip()!r}"
            )
        staff.add(address)
    return tuple(sorted(staff))


_DTYPE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*\Z")
_TYPE_ID = re.compile(r"[0-9]+\Z")


def _entries(name: str, shape: str, key: "re.Pattern") -> tuple:
    """ "A:1,B:2" -> (("A", 1), ("B", 2)). Each entry has the colon-separated
    parts of ``shape``: a key matching ``key``, kept as text and given once,
    then whole numbers of 1 or more."""
    width = len(shape.split(":"))
    out = {}
    for item in (environ.get(name) or "").split(","):
        if not item.strip():
            continue
        parts = [p.strip() for p in item.split(":")]
        if len(parts) != width or not key.match(parts[0]) or parts[0] in out:
            raise ConfigurationError(f"{name} entries must be {shape}, got {item!r}")
        out[parts[0]] = tuple(
            _number(f"{name} entry {item!r}", p, 1) for p in parts[1:]
        )
    return tuple((k, *numbers) for k, numbers in out.items())


def _text_budgets() -> tuple:
    """Per-format text budgets: the built-in table with any entries of
    MODEL_EXPORT_TEXT_BUDGETS ("format=bytes,...") in place of its values."""
    from research_environment_api.modules.sharing_management.export_validators import (
        DEFAULT_TEXT_BUDGETS,
    )

    budgets = dict(DEFAULT_TEXT_BUDGETS)
    for item in (environ.get("MODEL_EXPORT_TEXT_BUDGETS") or "").split(","):
        if not item.strip():
            continue
        name, sep, value = (p.strip() for p in item.partition("="))
        if not sep or name not in budgets:
            raise ConfigurationError(
                f"MODEL_EXPORT_TEXT_BUDGETS entries must be format=bytes, got {item!r}"
            )
        budgets[name] = _number(f"MODEL_EXPORT_TEXT_BUDGETS entry {item!r}", value, 1)
    return tuple(budgets.items())


def _modules() -> tuple:
    from research_environment_api.modules.sharing_management.export_validators import (
        DEFAULT_MODEL_MODULES,
    )

    raw = environ.get("MODEL_EXPORT_PICKLE_MODEL_MODULES", "")
    modules = tuple(m.strip() for m in raw.split(",") if m.strip())
    return modules or DEFAULT_MODEL_MODULES


def validator_limits(cfg: "ExportConfig"):
    from research_environment_api.modules.sharing_management.export_validators import (
        Limits,
    )

    return Limits(
        scan_bytes=cfg.content_scan_bytes,
        header_max_bytes=cfg.header_max_bytes,
        read_budget_bytes=cfg.read_budget_bytes,
        max_reads=cfg.max_reads,
        model_modules=cfg.model_modules,
        extra_safetensors_dtypes=cfg.extra_safetensors_dtypes,
        extra_ggml_types=cfg.extra_ggml_types,
        text_budget_bytes=cfg.text_budget_bytes,
        text_budgets=cfg.text_budgets or Limits().text_budgets,
        row_lines=cfg.row_lines,
        r_table_rows=cfg.r_table_rows,
        member_inflate_max_bytes=cfg.member_inflate_max_bytes,
    )
