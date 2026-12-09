"""Light system checks: what MODEL_EXPORT_CONTENT_CHECKS does.

``enforce`` is the behaviour of the earlier releases (covered in
test_export_service.py and here as a comparison). ``advisory`` (the default)
runs the same checks in the same sandboxed child with the same time bound,
and refuses nothing: whatever they find, the file is copied and held for a
staff reviewer, with the outcome on the record and in the reviewer's view.
``off`` runs no content check.

The files here stand in for the real-world model files the checks refused in
the file survey: a GGUF or TF-IDF model over the text budget, an XGBoost or
CatBoost model whose payload reads as text, a Keras vocabulary that trips the
row check, a fitted lifelines model that carries a data table, a `.keras` or
skl2onnx file beyond the read budget, a large compressed joblib whose check
times out. Each is reproduced small, by the cause the checks name.
"""

import json
import pathlib
import struct
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from research_environment_api.modules.sharing_management import (
    export,
    export_findings,
    export_release,
    models,
)
from research_environment_api.modules.sharing_management import exceptions
from research_environment_api.tests.helpers.fake_storage import OWNER
from research_environment_api.tests.unit.services.test_export_service import (  # noqa: F401
    GENERATION,
    add,
    bucket,
    copies,
    env,
    request,
    safetensors_bytes,
)
from research_environment_api.tests.unit.services.test_export_release import (  # noqa: F401
    STAFF,
    engine,
    hold,
)

FIXTURES = pathlib.Path(__file__).resolve().parents[2] / "fixtures" / "export_files"
CSV = b"patient_id,dob,sex,diagnosis\n" + b"".join(
    f"{i},19{i % 100:02d}-01-01,F,E11.{i % 10}\n".encode() for i in range(400)
)


# --------------------------------------------------------------------------
# Small stand-ins, one per cause the checks name
# --------------------------------------------------------------------------


def safetensors(tensors, data, metadata=None):
    if metadata is not None:
        tensors = dict(tensors, __metadata__=metadata)
    header = json.dumps(tensors).encode()
    return struct.pack("<Q", len(header)) + header + data


def over_text_budget():
    """More text than the format carries: a tokenizer in a GGUF file, the
    vocabulary of a TF-IDF model, a LightGBM feature list."""
    weights = {"w": {"dtype": "F32", "shape": [4], "data_offsets": [0, 16]}}
    return safetensors(
        weights, b"\x01\x02\x03\x04" * 4, {"vocabulary": "token " * 40_000}
    )


def rows_in_the_text():
    """Text that holds rows of values: a vocabulary keeping tokens such as
    "1,000"."""
    weights = {"w": {"dtype": "F32", "shape": [4], "data_offsets": [0, 16]}}
    lines = CSV.decode().splitlines()[:200]
    return safetensors(weights, b"\x01\x02\x03\x04" * 4, {"notes": "\n".join(lines)})


def text_in_the_payload():
    """Numeric payload that reads as text: a boosted model's tree table or a
    parameter blob inside the weights."""
    tensors = {"t": {"dtype": "U8", "shape": [4096], "data_offsets": [0, 4096]}}
    return safetensors(tensors, CSV[:4096])


# (file, the finding the checks reach, the refusal enforcing them raises)
CASES = (
    ("renamed.safetensors", CSV, export_findings.TYPE_MISMATCH, "signature_mismatch"),
    (
        "vocab.safetensors",
        over_text_budget(),
        export_findings.TOO_MUCH_TEXT,
        "content_refused",
    ),
    (
        "vectorizer.safetensors",
        rows_in_the_text(),
        export_findings.ROWS_OF_TEXT,
        "content_refused",
    ),
    (
        "booster.safetensors",
        text_in_the_payload(),
        export_findings.TEXT_IN_WEIGHTS,
        "content_refused",
    ),
    (
        "fitted.joblib",
        (FIXTURES / "data" / "model_plus_df.joblib").read_bytes(),
        export_findings.KEEPS_TRAINING_DATA,
        "content_refused",
    ),
    (
        "table.joblib",
        (FIXTURES / "data" / "df_z.joblib").read_bytes(),
        export_findings.LOOKS_LIKE_DATA,
        "content_refused",
    ),
)


def rows(engine):
    with Session(engine) as session:
        return session.query(models.ExportRecord).all()


def only_row(engine):
    (row,) = rows(engine)
    return row


def ask(bucket, name, data, email=OWNER):
    add(bucket, name, data)
    return export.export_object(request(email, name))


@pytest.fixture
def advisory(hold, monkeypatch):
    monkeypatch.setenv("MODEL_EXPORT_CONTENT_CHECKS", "advisory")
    return hold


@pytest.fixture
def enforcing(hold, monkeypatch):
    monkeypatch.setenv("MODEL_EXPORT_CONTENT_CHECKS", "enforce")
    return hold


@pytest.fixture
def switched_off(hold, monkeypatch):
    monkeypatch.setenv("MODEL_EXPORT_CONTENT_CHECKS", "off")
    return hold


# --------------------------------------------------------------------------
# advisory: every outcome is held for staff
# --------------------------------------------------------------------------


class TestAdvisory:
    @pytest.mark.parametrize(
        "name, data, finding, _code", CASES, ids=[c[0] for c in CASES]
    )
    def test_a_file_the_checks_refuse_is_held(
        self, advisory, bucket, engine, name, data, finding, _code
    ):
        result = ask(bucket, name, data)

        assert result["state"] == "checking"
        row = only_row(engine)
        assert row.decision == "pending_release"
        assert row.check_mode == "advisory"
        assert row.content_check == "finding"
        assert row.check_finding == finding
        assert row.check_detail
        # The audit copy of the checked generation is in place.
        assert row.export_object and row.export_generation

    @pytest.mark.parametrize(
        "name, data, finding, code", CASES, ids=[c[0] for c in CASES]
    )
    def test_the_same_file_is_refused_where_the_checks_are_enforced(
        self, enforcing, bucket, engine, name, data, finding, code
    ):
        add(bucket, name, data)
        with pytest.raises(exceptions.SharingError) as error:
            export.export_object(request(OWNER, name))
        assert error.value.code == code
        assert only_row(engine).decision == "refused"

    def test_a_file_that_passes(self, advisory, bucket, engine):
        ask(bucket, "model.safetensors", safetensors_bytes())
        row = only_row(engine)
        assert row.decision == "pending_release"
        assert row.content_check == "passed"
        assert row.check_finding == export_findings.PASSED
        # What the checks covered is still kept for the reviewer.
        assert json.loads(row.check_summary)["text_budget"]

    def test_a_file_beyond_the_reading_limits(
        self, advisory, bucket, engine, monkeypatch
    ):
        """A `.keras` or ONNX file the checks cannot read within their
        budget: held, "could not be checked"."""
        monkeypatch.setenv("MODEL_EXPORT_READ_BUDGET_BYTES", "4096")
        ask(
            bucket,
            "big.joblib",
            (FIXTURES / "model" / "jl_rf_gzip.joblib").read_bytes(),
        )
        row = only_row(engine)
        assert row.decision == "pending_release"
        assert row.check_finding == export_findings.NOT_CHECKABLE

    @pytest.mark.parametrize(
        "detail", ["check timed out", "check stopped", "check ran out of memory"]
    )
    def test_a_check_that_does_not_finish(
        self, advisory, bucket, engine, mocker, detail
    ):
        """A large compressed joblib whose check runs out of time: held, and
        charged to no budget."""
        mocker.patch.object(
            export.export_runner,
            "run_validator",
            side_effect=exceptions.ValidatorFailedError(detail=detail),
        )
        ask(bucket, "slow.joblib", b"\x80\x04K\x01.")
        row = only_row(engine)
        assert row.decision == "pending_release"
        assert row.check_finding == export_findings.CHECK_DID_NOT_FINISH
        assert row.check_detail == detail

    def test_a_check_that_fails(self, advisory, bucket, engine, mocker):
        """The check path itself breaks: the request still ends held."""
        mocker.patch.object(
            export.export_runner,
            "run_validator",
            side_effect=RuntimeError("boom"),
        )
        ask(bucket, "model.safetensors", safetensors_bytes())
        row = only_row(engine)
        assert row.decision == "pending_release"
        assert row.check_finding == export_findings.NOT_CHECKABLE
        assert row.check_detail == "the check failed: RuntimeError"

    def test_the_file_changing_under_the_check_still_refuses(
        self, advisory, bucket, engine
    ):
        """Not a finding about the content: the version checked would not be
        the version copied."""
        blob = add(bucket, "model.safetensors", safetensors_bytes())
        original = blob.download_as_bytes

        def swap(*args, **kwargs):
            blob.generation += 1
            return original(*args, **kwargs)

        blob.download_as_bytes = swap
        with pytest.raises(exceptions.NotFoundError):
            export.export_object(request(OWNER, "model.safetensors"))
        assert only_row(engine).decision == "refused"

    @pytest.mark.parametrize("code", ["format_not_allowed", "too_large"])
    def test_what_still_refuses(self, advisory, bucket, engine, monkeypatch, code):
        if code == "too_large":
            monkeypatch.setenv("MODEL_EXPORT_MAX_BYTES_HELD", "10")
            name = "model.safetensors"
        else:
            name = "table.csv"
        add(bucket, name, safetensors_bytes() if name.endswith("rs") else CSV)
        with pytest.raises(exceptions.SharingError) as error:
            export.export_object(request(OWNER, name))
        assert error.value.code == code


class TestOff:
    def test_no_check_runs(self, switched_off, bucket, engine, mocker):
        run = mocker.patch.object(export.export_runner, "run_validator")
        ask(bucket, "table.joblib", (FIXTURES / "data" / "df_z.joblib").read_bytes())
        run.assert_not_called()
        row = only_row(engine)
        assert row.decision == "pending_release"
        assert row.check_mode == "off"
        assert row.content_check == "not_checked"
        assert row.check_finding == export_findings.NOT_CHECKED
        assert row.check_summary is None

    def test_the_record_says_so_to_the_reviewer(self, switched_off, bucket, engine):
        ask(bucket, "model.safetensors", safetensors_bytes())
        view = export_release.staff_get(STAFF, str(only_row(engine).id))
        assert view["check"]["finding"] == "not_checked"
        assert view["check"]["message"] == "No content check ran."


# --------------------------------------------------------------------------
# What the reviewer is given, and what the requester is not
# --------------------------------------------------------------------------


class TestReviewerView:
    def test_the_finding_reaches_the_reviewer(self, advisory, bucket, engine):
        ask(bucket, "vocab.safetensors", over_text_budget())
        view = export_release.staff_get(STAFF, str(only_row(engine).id))

        check = view["check"]
        assert check["mode"] == "advisory" and check["advisory"] is True
        assert check["finding"] == export_findings.TOO_MUCH_TEXT
        assert (
            check["message"] == export_findings.MESSAGES[export_findings.TOO_MUCH_TEXT]
        )
        assert check["detail"]

    def test_the_requester_is_not_told(self, advisory, bucket, engine):
        ask(bucket, "vocab.safetensors", over_text_budget())
        export_id = str(only_row(engine).id)
        view = export_release.get_request(export_id, OWNER)
        assert "check" not in view and "check_summary" not in view
        assert view["state"] == "pending_release"
        ((listed),) = export_release.list_requests(OWNER)
        assert "check" not in listed

    def test_the_review_queue_carries_the_finding(self, advisory, bucket, engine):
        ask(bucket, "vocab.safetensors", over_text_budget())
        listed = export_release.staff_list(STAFF, "pending_release")
        assert listed["exports"][0]["check"]["finding"] == (
            export_findings.TOO_MUCH_TEXT
        )

    @pytest.mark.parametrize(
        "name, data, runs",
        [
            ("model.pkl", (FIXTURES / "model" / "skl_lr_p4.pkl").read_bytes(), True),
            ("model.joblib", (FIXTURES / "model" / "jl_lr.joblib").read_bytes(), True),
            ("model.safetensors", safetensors_bytes(), False),
        ],
    )
    def test_code_that_would_run_on_load_stays_visible(
        self, advisory, bucket, engine, name, data, runs
    ):
        """A pickle-based file runs code it carries when it is opened. The
        reviewer may open it, so this is reported on its own: a file that
        passes every check carries it too."""
        ask(bucket, name, data)
        row = only_row(engine)
        assert row.check_finding == export_findings.PASSED
        check = export_release.staff_get(STAFF, str(row.id))["check"]
        assert check["runs_code_on_load"] is runs
        if runs:
            assert "run code it carries" in check["load_warning"]
        else:
            assert check["load_warning"] is None

    def test_a_finding_does_not_hide_the_load_warning(self, advisory, bucket, engine):
        ask(
            bucket,
            "fitted.joblib",
            (FIXTURES / "data" / "model_plus_df.joblib").read_bytes(),
        )
        check = export_release.staff_get(STAFF, str(only_row(engine).id))["check"]
        assert check["finding"] == export_findings.KEEPS_TRAINING_DATA
        assert check["runs_code_on_load"] is True

    def test_a_record_written_before_the_modes_existed(self, advisory, bucket, engine):
        """Rows with no check columns: the view falls back to what they do
        hold, and reads as enforced."""
        ask(bucket, "model.safetensors", safetensors_bytes())
        with Session(engine) as session:
            row = session.query(models.ExportRecord).one()
            row.check_mode = row.check_finding = row.check_detail = None
            session.commit()
            export_id = str(row.id)
        check = export_release.staff_get(STAFF, export_id)["check"]
        assert check["mode"] == "enforce" and check["advisory"] is False
        assert check["finding"] == export_findings.PASSED


# --------------------------------------------------------------------------
# The findings themselves
# --------------------------------------------------------------------------


def test_every_finding_has_one_sentence():
    codes = {
        value
        for name, value in vars(export_findings).items()
        if name.isupper() and isinstance(value, str) and name != "LOAD_WARNING"
    }
    assert codes == set(export_findings.MESSAGES)
    for sentence in export_findings.MESSAGES.values():
        assert sentence.endswith(".") and len(sentence.split(".")) == 2


def test_the_formats_that_run_code_on_load_are_the_pickle_based_ones():
    """A format name that is renamed must be renamed here too, or a reviewer
    stops being warned."""
    from research_environment_api.modules.sharing_management import export_validators

    names = {v.name for v in export_validators.VALIDATORS}
    assert set(export_findings.RUNS_CODE_ON_LOAD) <= names
    assert set(export_findings.RUNS_CODE_ON_LOAD) == {
        "pickle",
        "joblib",
        "pytorch",
        "rds",
    }


def test_every_refusal_reason_maps_to_a_finding():
    from research_environment_api.modules.sharing_management.exceptions import (
        REFUSAL_REASONS,
    )

    assert set(REFUSAL_REASONS) == set(export_findings._BY_REASON)
    assert set(export_findings._BY_REASON.values()) <= set(export_findings.MESSAGES)


@pytest.mark.parametrize(
    "error, finding",
    [
        (exceptions.SignatureMismatchError(), export_findings.TYPE_MISMATCH),
        (exceptions.ContentRefusedError(), export_findings.LOOKS_LIKE_DATA),
        (exceptions.NotCheckableError(), export_findings.NOT_CHECKABLE),
        (exceptions.ValidatorFailedError(), export_findings.CHECK_DID_NOT_FINISH),
        (exceptions.SharingError("other"), export_findings.NOT_CHECKABLE),
    ],
)
def test_a_refusal_without_a_reason_still_has_a_finding(error, finding):
    error.extra.pop("reason", None)
    assert export_findings.finding_for(error)[0] == finding


def _refused_row(reason, **columns):
    from research_environment_api.modules.sharing_management.export_validators import (
        ContentCheck,
    )

    return SimpleNamespace(
        check_finding=None,
        content_check=ContentCheck.REFUSED,
        reason=reason,
        check_mode="enforce",
        check_detail=None,
        format="pytorch",
        **columns,
    )


class TestRefusalsAreNotGuessed:
    """A refused record's ``reason`` holds the refusal's code, never one of
    REFUSAL_REASONS, so nothing on it says which finding it was."""

    def test_a_content_refusal_shows_a_neutral_finding(self):
        view = export_findings.check_view(_refused_row("content_refused"))
        assert view["finding"] == export_findings.REFUSED_NOT_RECORDED
        assert (
            view["message"]
            == export_findings.MESSAGES[export_findings.REFUSED_NOT_RECORDED]
        )
        # Not guessed as a finding about the file's content.
        assert view["finding"] != export_findings.LOOKS_LIKE_DATA

    def test_the_records_own_finding_still_wins(self):
        row = _refused_row("content_refused")
        row.check_finding = export_findings.ROWS_OF_TEXT
        assert export_findings.check_view(row)["finding"] == (
            export_findings.ROWS_OF_TEXT
        )

    def test_a_fine_grained_reason_is_still_mapped(self):
        """Kept for a record whose reason does hold a REFUSAL_REASONS value."""
        view = export_findings.check_view(_refused_row("rows_of_text"))
        assert view["finding"] == export_findings.ROWS_OF_TEXT

    def test_the_neutral_code_is_in_the_closed_list(self):
        assert export_findings.REFUSED_NOT_RECORDED in export_findings.MESSAGES
        assert export_findings.REFUSED_NOT_RECORDED not in set(
            export_findings._BY_REASON.values()
        )
