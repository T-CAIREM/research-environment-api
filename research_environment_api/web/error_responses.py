"""One answer shape for the sharing package's refusals, wherever they arise.

A ``SharingError`` is not raised only by the sharing routes: the workbench
routes call the sharing service too (the mount lookup reads each requested
shared bucket, and its access check reads Resource Manager and the share
table). A blueprint that can see one registers these handlers, so the
refusal keeps its own status and body instead of reaching the app-wide
handler as an unhandled 500.
"""

from google.api_core import exceptions as google_exceptions
from google.auth import exceptions as auth_exceptions
from sqlalchemy import exc as sqlalchemy_exceptions

from research_environment_api.modules.logger import logger
from research_environment_api.modules.sharing_management.exceptions import (
    DependencyUnavailableError,
    SharingError,
)

# Failures of a service a request depends on: answered 503
# dependency_unavailable rather than an unhandled 500.
DEPENDENCY_ERRORS = (
    google_exceptions.ServerError,
    google_exceptions.TooManyRequests,
    google_exceptions.DeadlineExceeded,
    google_exceptions.RetryError,
    auth_exceptions.TransportError,
    sqlalchemy_exceptions.SQLAlchemyError,
    ConnectionError,
    TimeoutError,
)


def handle_sharing_error(error: SharingError):
    body = error.to_dict()
    # "detail" is diagnostic text for the record and logs, not for the caller.
    body.pop("detail", None)
    headers = {}
    if "retry_after_seconds" in body:
        headers["Retry-After"] = str(body["retry_after_seconds"])
    return body, error.status, headers


def handle_dependency_error(error: Exception):
    logger.warning("Sharing request dependency failed: %s", type(error).__name__)
    return handle_sharing_error(DependencyUnavailableError())


def register(blueprint):
    """Answer the sharing package's refusals on this blueprint."""
    blueprint.register_error_handler(SharingError, handle_sharing_error)
    for error_class in DEPENDENCY_ERRORS:
        blueprint.register_error_handler(error_class, handle_dependency_error)
