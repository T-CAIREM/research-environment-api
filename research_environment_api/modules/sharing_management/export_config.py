"""Configuration of model-file export, read from the environment on each use so
values can change with a config roll and tests can set them per case.

Every variable is optional; with none set the feature is off
(MODEL_EXPORT_BUCKET is empty) and the other values take the defaults below.
"""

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

    @property
    def enabled(self) -> bool:
        return bool(self.bucket)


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
    )
