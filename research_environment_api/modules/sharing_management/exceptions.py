"""Refusals of the sharing endpoints, each with a stable code the portal can
show and the HTTP status it maps to.

Refusals of a file by the export checks also carry ``reason``, one of
REFUSAL_REASONS, so the portal can tell the user what to change."""

from typing import Optional


# Why a file was refused, for the user: what to change in an honest export.
REFUSAL_REASONS = (
    "keeps_training_data",  # the model carries its training data
    "data_not_model",  # the file is a data table, array or container
    "too_much_text",  # more text than a model file of the format carries
    "rows_of_text",  # the file's text holds rows of values
    "text_in_weights",  # tensor or array data holds text
    "not_a_model_layout",  # the file does not have its format's structure
    "unsupported_layout",  # a variant of the format the checks do not read
    "check_did_not_finish",  # the check ran out of time or memory
)


class SharingError(Exception):
    code = "sharing_error"
    status = 400
    default_message = "The request was refused."
    default_reason: Optional[str] = None

    def __init__(self, message: Optional[str] = None, **extra):
        self.message = message or self.default_message
        if self.default_reason and not extra.get("reason"):
            extra["reason"] = self.default_reason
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


class UncheckedTypeNotHeldError(FormatNotAllowedError):
    """Every file type is configured but exports are not held for staff
    release, so a file no checker covers would be given a link with nobody
    having judged it. It is refused instead. The code is the one every refused
    file type carries, so callers need no change; the record carries its own
    reason, which tells this refusal apart from a type that is simply not on
    the list."""

    record_reason = "unchecked_type_no_hold"
    default_message = (
        "This file type cannot be exported: no automatic check covers it and "
        "export requests are not being reviewed."
    )


class SignatureMismatchError(SharingError):
    code = "signature_mismatch"
    status = 422
    default_message = "The file's content does not match its type."
    default_reason = "not_a_model_layout"


class ContentRefusedError(SharingError):
    code = "content_refused"
    status = 422
    default_message = (
        "This file looks like data rather than a model and cannot be exported."
    )
    default_reason = "not_a_model_layout"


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
    default_reason = "unsupported_layout"


class ValidatorFailedError(NotCheckableError):
    """The check itself did not finish: it ran out of time or memory, or its
    process ended without a result. The user sees ``not_checkable``; the
    record stores ``record_reason`` so these can be counted per user."""

    record_reason = "validator_failed"
    default_reason = "check_did_not_finish"


class ValidationFailuresExceededError(SharingError):
    code = "validation_failures_exceeded"
    status = 429
    default_message = "Too many of your files could not be checked; try again later."


class OwnershipCheckUnavailableError(SharingError):
    """A dependency of an access check (Resource Manager, the share table)
    could not be read."""

    code = "ownership_check_unavailable"
    status = 503
    default_message = "Access could not be checked; try again later."


class DependencyUnavailableError(SharingError):
    """A service the request needs (storage, the database, a Google API)
    failed or did not answer."""

    code = "dependency_unavailable"
    status = 503
    default_message = "A service this request needs is unavailable; try again later."


# Release hold (requests held for staff review)


class TooManyPendingError(SharingError):
    code = "too_many_pending"
    status = 429
    default_message = (
        "You already have the most export requests waiting for review; "
        "wait for a decision on one of them."
    )


class ExportDeniedError(SharingError):
    """A request for a file version a reviewer already denied; ``export_id``
    is the denied request's."""

    code = "export_denied"
    status = 409
    about_an_earlier_request = True
    default_message = (
        "This version of the file was refused by a reviewer; change the file "
        "and request again."
    )


class ExportNotReleasedError(SharingError):
    code = "export_not_released"
    status = 409
    default_message = "This export has not been released."


class ObjectChangedError(SharingError):
    code = "object_changed"
    status = 409
    default_message = (
        "The file has changed since it was checked; request the export again."
    )


class NotPendingError(SharingError):
    code = "not_pending"
    status = 409
    default_message = "This export request is not waiting for review."


class NotInspectableError(SharingError):
    code = "not_inspectable"
    status = 409
    default_message = "Only requests waiting for review or released can be inspected."


class CopyDeletedError(SharingError):
    code = "copy_deleted"
    status = 410
    default_message = "The checked copy of this file no longer exists."


class SelfReleaseError(SharingError):
    code = "self_release"
    status = 403
    default_message = "A reviewer cannot release their own export request."


class NotStaffError(SharingError):
    code = "not_staff"
    status = 403
    default_message = "Only export reviewers can do this."


class StaffEmailRequiredError(SharingError):
    code = "staff_email_required"
    status = 400
    default_message = "The request must name the reviewer (staff_email)."


class InvalidDenyReasonError(SharingError):
    code = "invalid_deny_reason"
    status = 400
    default_message = "The reason must be one of the listed reasons."
