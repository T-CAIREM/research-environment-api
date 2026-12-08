"""Configuration of model-file export, read from the environment on each use so
values can change with a config roll and tests can set them per case.

Every variable is optional; with none set the feature is off. Export runs
only when MODEL_EXPORT_BUCKET is set AND the caller allow-list is enforced
(API_CALLER_ALLOWLIST_MODE=enforce with API_ALLOWED_CALLERS non-empty).
"""

import tempfile
from dataclasses import dataclass
from os import environ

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
DEFAULT_TEXT_BUDGET_BYTES = 80 * 1024
DEFAULT_ROW_LINES = 16
DEFAULT_R_TABLE_ROWS = 100
DEFAULT_MEMBER_INFLATE_MAX_BYTES = 256 * 1024**2


def _int(name: str, default: int) -> int:
    raw = environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}")


def normalise_extension(extension: str) -> str:
    extension = extension.strip().lower()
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


def load() -> ExportConfig:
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
        extra_safetensors_dtypes=_pairs("MODEL_EXPORT_SAFETENSORS_EXTRA_DTYPES", 2),
        extra_ggml_types=_pairs("MODEL_EXPORT_GGUF_EXTRA_TYPES", 3),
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
    )


def _pairs(name: str, width: int) -> tuple:
    """ "A:1,B:2" -> (("A", 1), ("B", 2)); entries of ``width`` colon-separated
    parts, the first kept as text, the rest as integers."""
    out = []
    for item in (environ.get(name) or "").split(","):
        parts = [p.strip() for p in item.split(":")]
        if len(parts) != width or not all(parts):
            continue
        try:
            out.append((parts[0], *[int(p) for p in parts[1:]]))
        except ValueError:
            raise ValueError(f"{name} entries must be NAME:number, got {item!r}")
    return tuple(out)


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
            raise ValueError(
                f"MODEL_EXPORT_TEXT_BUDGETS entries must be format=bytes, got {item!r}"
            )
        try:
            budget = int(value)
        except ValueError:
            budget = 0
        if budget <= 0:
            raise ValueError(
                f"MODEL_EXPORT_TEXT_BUDGETS values must be positive, got {item!r}"
            )
        budgets[name] = budget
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
