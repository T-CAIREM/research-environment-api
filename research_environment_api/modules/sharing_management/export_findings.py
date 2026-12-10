"""What the content checks found, for the reviewer.

With MODEL_EXPORT_CONTENT_CHECKS=advisory (the default) the checks of a
file's content refuse nothing: every outcome — a pass, a finding the checks
would have refused for, a file they cannot read, a check that did not finish
— is kept on the record and shown to the staff member who reviews the
request. The requester is not told: they are told their request is held.

Each outcome is one stable code with one sentence. The codes are a closed
list; a reviewer view also carries whether the file's format runs code
carried in the file when it is opened, which is a property of the format and
not of the checks, and is therefore reported on its own so that no other
finding can hide it from a reviewer who may open the file.

NO_CHECKER_FOR_TYPE is the outcome for a file type no checker covers, which
is accepted where every file type is configured (export_config.ANY_TYPE).
Such a request is held for staff release like any other; nothing automatic
has looked at the file.
"""

from typing import Optional

from research_environment_api.modules.sharing_management.enums import ContentChecks
from research_environment_api.modules.sharing_management.exceptions import (
    ContentRefusedError,
    SharingError,
    SignatureMismatchError,
    ValidatorFailedError,
)
from research_environment_api.modules.sharing_management.export_validators import (
    ContentCheck,
)

# Outcomes of the content checks.
PASSED = "passed"
TYPE_MISMATCH = "type_mismatch"
LOOKS_LIKE_DATA = "looks_like_data"
KEEPS_TRAINING_DATA = "keeps_training_data"
TOO_MUCH_TEXT = "too_much_text"
ROWS_OF_TEXT = "rows_of_text"
TEXT_IN_WEIGHTS = "text_in_weights"
NOT_CHECKABLE = "not_checkable"
CHECK_DID_NOT_FINISH = "check_did_not_finish"
NOT_CHECKED = "not_checked"
NO_CHECKER_FOR_TYPE = "no_checker_for_type"
REFUSED_NOT_RECORDED = "refused_not_recorded"

MESSAGES = {
    PASSED: "The checks found nothing unusual.",
    TYPE_MISMATCH: "The file's content does not match its type.",
    LOOKS_LIKE_DATA: "The file looks like data rather than a trained model.",
    KEEPS_TRAINING_DATA: "The file carries a data table beside the model.",
    TOO_MUCH_TEXT: (
        "The file carries more text than a model file of this type usually does."
    ),
    ROWS_OF_TEXT: "The file's text holds rows of values.",
    TEXT_IN_WEIGHTS: "The file's numeric data holds text.",
    NOT_CHECKABLE: "The file could not be checked.",
    CHECK_DID_NOT_FINISH: "The check did not finish.",
    NOT_CHECKED: "No content check ran.",
    NO_CHECKER_FOR_TYPE: (
        "There is no automatic check for this file type, so nothing has looked "
        "at the file and judging what it holds is the reviewer's alone."
    ),
    REFUSED_NOT_RECORDED: (
        "The file was refused by the automatic check; which finding it was is "
        "not recorded."
    ),
}

# The reason a refusal carries (REFUSAL_REASONS) -> the finding code.
_BY_REASON = {
    "keeps_training_data": KEEPS_TRAINING_DATA,
    "data_not_model": LOOKS_LIKE_DATA,
    "too_much_text": TOO_MUCH_TEXT,
    "rows_of_text": ROWS_OF_TEXT,
    "text_in_weights": TEXT_IN_WEIGHTS,
    "not_a_model_layout": TYPE_MISMATCH,
    "unsupported_layout": NOT_CHECKABLE,
    "check_did_not_finish": CHECK_DID_NOT_FINISH,
}

# Formats whose ordinary load path runs code the file carries, and what the
# file is. The formats not listed here are read as data by their libraries,
# but a few can still be made to run code when their reader is asked to
# (a Keras model with a Lambda layer loaded with safe mode off, for example):
# the field says the load path runs code, not that nothing else can.
RUNS_CODE_ON_LOAD = {
    "pickle": "a Python pickle",
    "joblib": "a joblib file, which is a Python pickle",
    "pytorch": "a PyTorch archive, which holds a Python pickle",
    "rds": "R serialisation, which can restore functions and environments",
}
LOAD_WARNING = (
    "Opening this file can run code it carries: it is {what}. Open it only "
    "where running that code does no harm."
)


def finding_for(error: SharingError) -> tuple:
    """The finding code and detail for a refusal the checks raised."""
    reason = error.extra.get("reason")
    code = _BY_REASON.get(reason)
    if code is None:
        if isinstance(error, ValidatorFailedError):
            code = CHECK_DID_NOT_FINISH
        elif isinstance(error, SignatureMismatchError):
            code = TYPE_MISMATCH
        elif isinstance(error, ContentRefusedError):
            code = LOOKS_LIKE_DATA
        else:
            code = NOT_CHECKABLE
    detail = error.extra.get("detail") or error.message
    return code, (detail or None)


def runs_code_on_load(file_format: Optional[str]) -> bool:
    return file_format in RUNS_CODE_ON_LOAD


def load_warning(file_format: Optional[str]) -> Optional[str]:
    what = RUNS_CODE_ON_LOAD.get(file_format or "")
    return LOAD_WARNING.format(what=what) if what else None


def _finding_of(row) -> Optional[str]:
    """The record's finding code. Records written before the content-check
    modes existed carry none: their ``content_check`` says what happened.

    A refusal is not guessed. ``reason`` holds the refusal's *code*
    (``content_refused``) rather than one of REFUSAL_REASONS, so for such a
    record nothing says which finding it was: the reviewer is told that much
    and no more. The record's own ``check_detail`` is shown beside it.
    """
    if row.check_finding:
        return row.check_finding
    if row.content_check == ContentCheck.PASSED:
        return PASSED
    if row.content_check == ContentCheck.REFUSED:
        return _BY_REASON.get(row.reason) or REFUSED_NOT_RECORDED
    if row.content_check == ContentCheck.NOT_CHECKED:
        return NOT_CHECKED
    return None


def check_view(row) -> dict:
    """What the checks did with the file, for a reviewer. ``finding`` is None
    while a request is still being checked. ``runs_code_on_load`` is about the
    format, so it is set whatever the checks found or did not find; a file
    type no checker covers has no recognised format, so the field is false and
    says nothing about the file either way."""
    finding = _finding_of(row)
    mode = row.check_mode or ContentChecks.ENFORCE.value
    return {
        "mode": mode,
        "advisory": mode != ContentChecks.ENFORCE.value,
        "finding": finding,
        "message": MESSAGES.get(finding) if finding else None,
        "detail": row.check_detail,
        "runs_code_on_load": runs_code_on_load(row.format),
        "load_warning": load_warning(row.format),
    }
