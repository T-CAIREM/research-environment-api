"""Refusals of the sharing endpoints, each with a stable code the portal can
show and the HTTP status it maps to."""

from typing import Optional


class SharingError(Exception):
    code = "sharing_error"
    status = 400
    default_message = "The request was refused."

    def __init__(self, message: Optional[str] = None, **extra):
        self.message = message or self.default_message
        self.extra = extra
        super().__init__(self.message)

    def to_dict(self) -> dict:
        return {"error": self.code, "message": self.message, **self.extra}


class InsufficientPermissionsError(SharingError):
    code = "not_authorized"
    status = 403
    default_message = "You do not have access to this bucket."


class NotASharedBucketError(SharingError):
    code = "not_a_shared_bucket"
    status = 403
    default_message = "This is not a shared bucket."


class NotFoundError(SharingError):
    code = "not_found"
    status = 404
    default_message = "The bucket or file does not exist."


class CannotShareWithOwnerError(SharingError):
    code = "cannot_share_with_owner"
    status = 409
    default_message = "The bucket owner cannot be added or removed as a sharee."


class FormatNotAllowedError(SharingError):
    code = "format_not_allowed"
    status = 422
    default_message = "This file type cannot be exported."


class SignatureMismatchError(SharingError):
    code = "signature_mismatch"
    status = 422
    default_message = "The file's content does not match its type."


class ContentRefusedError(SharingError):
    code = "content_refused"
    status = 422
    default_message = (
        "This file looks like data rather than a model and cannot be exported."
    )


class TooLargeError(SharingError):
    code = "too_large"
    status = 413
    default_message = "The file is larger than the export limit."


class QuotaExceededError(SharingError):
    code = "quota_exceeded"
    status = 429
    default_message = "You have reached the export limit; try again later."


class ExportUnavailableError(SharingError):
    code = "export_unavailable"
    status = 503
    default_message = "Export is not available right now."


class ExportBusyError(SharingError):
    code = "export_busy"
    status = 503
    default_message = "Exports are busy right now; try again in a moment."


class NotCheckableError(SharingError):
    """The file could not be checked within the validator's limits (time,
    reads, size of the structure, unsupported variant). Not a finding about
    the file's content."""

    code = "not_checkable"
    status = 422
    default_message = "This file could not be checked for export."


class ValidatorFailedError(NotCheckableError):
    """The check itself did not finish: it ran out of time or memory, or its
    process ended without a result. The user sees ``not_checkable``; the
    record stores ``record_reason`` so these can be counted per user."""

    record_reason = "validator_failed"


class ValidationFailuresExceededError(SharingError):
    code = "validation_failures_exceeded"
    status = 429
    default_message = "Too many of your files could not be checked; try again later."
