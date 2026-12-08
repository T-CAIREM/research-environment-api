from google.api_core import exceptions as google_exceptions
from google.auth import exceptions as auth_exceptions
from sqlalchemy import exc as sqlalchemy_exceptions

from research_environment_api.modules.logger import logger
from research_environment_api.modules.sharing_management.exceptions import (
    DependencyUnavailableError,
    SharingError,
)
from research_environment_api.web.sharing_management import sharing_management_bp

# Failures of a service a sharing request depends on: answered 503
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


@sharing_management_bp.errorhandler(SharingError)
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


for _error_class in DEPENDENCY_ERRORS:
    sharing_management_bp.register_error_handler(_error_class, handle_dependency_error)
