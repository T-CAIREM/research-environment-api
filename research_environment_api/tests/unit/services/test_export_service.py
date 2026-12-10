"""Model-file export: authorisation, refusals, copy, link and records."""

import json
import pickle
import struct
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from google.api_core import exceptions as google_exceptions

from research_environment_api.modules.sharing_management import (
    access,
    entities,
    export,
)
from research_environment_api.modules.sharing_management import exceptions
from research_environment_api.tests.helpers.fake_storage import (
    LEGACY_RW_SHAREE,
    OWNER,
    RO_SHAREE,
    RW_SHAREE,
    SHARING_FOLDER,
    STRANGER,
    FakeBucket,
    sharing_project,
    standard_bindings,
)

EXPORT_BUCKET = "export-audit-bucket"
GENERATION = 1765200000000001


def safetensors_bytes():
    header = json.dumps(
        {"w": {"dtype": "F32", "shape": [2], "data_offsets": [0, 8]}}
    ).encode()
    return struct.pack("<Q", len(header)) + header + b"\x00" * 8


class FakeBlob:
    def __init__(self, name, data, generation=GENERATION, content_encoding=None):
        self.name = name
        self.data = data
        self.size = len(data)
        self.generation = generation
        self.crc32c = "crc=="
        self.md5_hash = "md5=="
        self.content_type = "application/octet-stream"
        self.content_encoding = content_encoding
        self.reads = []

    def download_as_bytes(
        self, start, end, raw_download, if_generation_match, checksum
    ):
        assert raw_download is True and checksum is None
        if if_generation_match != self.generation:
            raise google_exceptions.PreconditionFailed("changed")
        self.reads.append((start, end))
        return self.data[start : end + 1]


class FakeCopy:
    def __init__(self, name):
        self.name = name
        self.metadata = None
        self.content_type = None
        self.crc32c = None
        self.generation = None
        self.rewrite_calls = []
        self.rewrite_tokens = ["token-1", None]
        self.signed = None

    def rewrite(self, source, token=None, **kwargs):
        self.rewrite_calls.append((source, token, kwargs))
        next_token = self.rewrite_tokens.pop(0)
        if next_token is None:
            self.crc32c = source.crc32c
            self.generation = 42
        return next_token, 0, source.size

    def generate_signed_url(self, **kwargs):
        self.signed = kwargs
        return "https://storage.googleapis.com/signed"


@pytest.fixture
def bucket():
    bucket = FakeBucket(bindings=standard_bindings())
    bucket.blobs = {}
    bucket.get_blob = lambda name: bucket.blobs.get(name)
    return bucket


@pytest.fixture
def copies():
    return {}


@pytest.fixture
def env(mocker, mock_config, bucket, copies, monkeypatch):
    client = MagicMock()

    def get_bucket(name):
        if name == bucket.name:
            return bucket
        raise google_exceptions.NotFound(name)

    def export_bucket(name):
        assert name == EXPORT_BUCKET
        holder = MagicMock()
        holder.blob.side_effect = lambda object_name: copies.setdefault(
            object_name, FakeCopy(object_name)
        )
        return holder

    client.get_bucket.side_effect = get_bucket
    client.bucket.side_effect = export_bucket
    mock_config.google_cloud_storage_client = client
    mock_config.sharing_folder_id = SHARING_FOLDER
    mocker.patch.object(access, "_lookup_project", return_value=sharing_project())
    mocker.patch.object(
        access,
        "has_active_share",
        side_effect=lambda b, email: email in {RW_SHAREE, LEGACY_RW_SHAREE, RO_SHAREE},
    )
    monkeypatch.setenv("MODEL_EXPORT_BUCKET", EXPORT_BUCKET)
    monkeypatch.setenv("API_CALLER_ALLOWLIST_MODE", "enforce")
    monkeypatch.setenv("API_ALLOWED_CALLERS", "portal@example.org")
    monkeypatch.setenv("MODEL_EXPORT_VALIDATOR_ISOLATION", "inline")
    # These tests cover the checks and the link issued at once; the hold for
    # staff release is covered in test_export_release.py.
    monkeypatch.setenv("MODEL_EXPORT_RELEASE_MODE", "auto")
    # Refusals on content are those of the enforced checks; the advisory and
    # off modes are covered in test_export_content_checks.py.
    monkeypatch.setenv("MODEL_EXPORT_CONTENT_CHECKS", "enforce")
    for name in (
        "MODEL_EXPORT_ALLOWED_EXTENSIONS",
        "MODEL_EXPORT_MAX_BYTES",
        "MODEL_EXPORT_LINK_EXPIRY_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    return client


@pytest.fixture
def records(mocker):
    """Database side of the export, in memory: stored records, reservations,
    the refusal budget check and the lookup of earlier exports."""
    stored = []
    reserved = []
    state = MagicMock(stored=stored, reserved=reserved, previous=(None, False))
    state.fail_required = False

    def store(record, required=False):
        if required and state.fail_required:
            raise export.RecordNotStoredError
        stored.append(record)

    mocker.patch.object(export, "_store_final", side_effect=store)
    mocker.patch.object(
        export, "_reserve", side_effect=lambda r, cfg: reserved.append(r)
    )
    mocker.patch.object(export, "_check_refusal_budget")
    mocker.patch.object(export, "_check_failure_budget")
    mocker.patch.object(
        export, "_previous_export", side_effect=lambda r, cfg: state.previous
    )
    return state


def request(
    email=OWNER, path="models/model.safetensors", bucket_name=None, generation=None
):
    return entities.ExportSharedBucketObject(
        bucket_name=bucket_name or "shared-bucket-us-central1-abcde",
        full_path=path,
        user_email=email,
        generation=generation,
        caller="portal@example.org",
    )


def add(bucket, name, data, **kwargs):
    blob = FakeBlob(name, data, **kwargs)
    bucket.blobs[name] = blob
    return blob


class TestAllowed:
    @pytest.mark.parametrize("email", [OWNER, RW_SHAREE, LEGACY_RW_SHAREE, RO_SHAREE])
    def test_every_member_can_export(self, env, bucket, records, copies, email):
        add(bucket, "models/model.safetensors", safetensors_bytes())
        result = export.export_object(request(email))

        assert result["signed_url"] == "https://storage.googleapis.com/signed"
        assert result["filename"] == "model.safetensors"
        assert result["format"] == "safetensors"
        assert result["expires_in"] == 900
        record = records.stored[-1]
        assert record.decision == "allowed" and record.reason is None
        assert (
            record.user_role == access.user_role(bucket, bucket.bindings, email).value
        )
        assert record.export_object == next(iter(copies))
        assert result["export_id"] == str(record.export_id)

    def test_copy_is_pinned_and_link_is_for_the_copy(
        self, env, bucket, records, copies
    ):
        add(bucket, "models/model.safetensors", safetensors_bytes())
        result = export.export_object(request(generation=GENERATION))

        ((name, copy),) = copies.items()
        assert name.startswith("exports/") and name.endswith(
            f"/{result['export_id']}/model.safetensors"
        )
        # Two rewrite calls (token loop), each pinned to the checked generation
        # and refusing to overwrite an existing copy.
        assert [c[1] for c in copy.rewrite_calls] == [None, "token-1"]
        for _source, _token, kwargs in copy.rewrite_calls:
            assert kwargs == {
                "if_generation_match": 0,
                "if_source_generation_match": GENERATION,
            }
        assert copy.metadata["source_generation"] == str(GENERATION)
        assert copy.signed["method"] == "GET"
        assert copy.signed["version"] == "v4"
        assert copy.signed["generation"] == 42
        assert copy.signed["response_disposition"].startswith(
            'attachment; filename="model.safetensors"'
        )
        assert records.reserved[0].export_id == records.stored[-1].export_id

    def test_reads_are_ranged(self, env, bucket, records):
        blob = add(bucket, "models/model.safetensors", safetensors_bytes())
        export.export_object(request())
        assert blob.reads and all(end - start < 64 * 1024 for start, end in blob.reads)


def refused(request_, code):
    with pytest.raises(exceptions.SharingError) as error:
        export.export_object(request_)
    assert error.value.code == code
    assert "export_id" in error.value.extra
    return error.value


def refused_unrecorded(request_, records):
    """Refused before any check runs: no record is written."""
    with pytest.raises(exceptions.ExportUnavailableError) as error:
        export.export_object(request_)
    assert "export_id" not in error.value.extra
    assert records.stored == [] and records.reserved == []
    return error.value


class TestRefused:
    def test_stranger(self, env, bucket, records):
        add(bucket, "models/model.safetensors", safetensors_bytes())
        refused(request(STRANGER), "not_authorized")
        assert records.stored[-1].decision == "refused"
        assert records.stored[-1].reason == "not_authorized"
        assert records.reserved == []

    def test_other_bucket(self, env, bucket, records, mocker):
        access._lookup_project.return_value = sharing_project(parent="folders/1")
        add(bucket, "models/model.safetensors", safetensors_bytes())
        refused(request(), "not_a_shared_bucket")

    def test_missing_bucket(self, env, records):
        refused(request(bucket_name="missing"), "not_found")

    def test_missing_object(self, env, records):
        refused(request(path="nope.pt"), "not_found")

    def test_directory(self, env, records):
        refused(request(path="models/"), "not_found")

    def test_changed_since_listing(self, env, bucket, records):
        add(bucket, "models/model.safetensors", safetensors_bytes())
        refused(request(generation=GENERATION - 1), "not_found")

    def test_changed_during_check(self, env, bucket, records):
        blob = add(bucket, "models/model.safetensors", safetensors_bytes())
        original = blob.download_as_bytes

        def swap(*args, **kwargs):
            blob.generation += 1
            return original(*args, **kwargs)

        blob.download_as_bytes = swap
        refused(request(), "not_found")

    def test_format_not_allowed(self, env, bucket, records):
        add(bucket, "data/table.csv", b"a,b\n1,2\n")
        error = refused(request(path="data/table.csv"), "format_not_allowed")
        assert ".safetensors" in error.message

    def test_format_removed_by_configuration(self, env, bucket, records, monkeypatch):
        monkeypatch.setenv("MODEL_EXPORT_ALLOWED_EXTENSIONS", "pt, .ONNX, .xyz")
        add(bucket, "models/model.safetensors", safetensors_bytes())
        refused(request(), "format_not_allowed")

    def test_renamed_csv(self, env, bucket, records):
        add(bucket, "models/model.safetensors", b"id,age\n" * 100)
        refused(request(), "signature_mismatch")
        assert records.stored[-1].format == "safetensors"
        assert records.stored[-1].detail

    def test_data_frame_pickle(self, env, bucket, records):
        add(bucket, "rows.pkl", pickle.dumps([{"id": 1}] * 50, protocol=4))
        refused(request(path="rows.pkl"), "content_refused")
        assert records.stored[-1].content_check == "refused"

    def test_too_large(self, env, bucket, records, monkeypatch):
        monkeypatch.setenv("MODEL_EXPORT_MAX_BYTES", "10")
        add(bucket, "models/model.safetensors", safetensors_bytes())
        refused(request(), "too_large")

    def test_empty(self, env, bucket, records):
        add(bucket, "models/model.safetensors", b"")
        refused(request(), "signature_mismatch")

    def test_content_encoding(self, env, bucket, records):
        add(
            bucket,
            "models/model.safetensors",
            safetensors_bytes(),
            content_encoding="gzip",
        )
        refused(request(), "signature_mismatch")

    def test_export_off(self, env, bucket, records, monkeypatch):
        monkeypatch.setenv("MODEL_EXPORT_BUCKET", "")
        refused_unrecorded(request(), records)

    @pytest.mark.parametrize(
        "mode, callers",
        [("off", "portal@example.org"), ("log", "portal@example.org"), ("enforce", "")],
    )
    def test_export_needs_the_enforced_caller_allow_list(
        self, env, bucket, records, monkeypatch, mode, callers
    ):
        add(bucket, "models/model.safetensors", safetensors_bytes())
        monkeypatch.setenv("API_CALLER_ALLOWLIST_MODE", mode)
        monkeypatch.setenv("API_ALLOWED_CALLERS", callers)
        error = refused_unrecorded(request(), records)
        assert error.extra["detail"] == "caller allow-list is not enforced"
        assert export.export_settings()["enabled"] is False
        assert export.quick_exportability("m.safetensors", 10) == (
            False,
            "export_unavailable",
        )

    def test_quota(self, env, bucket, records, mocker):
        add(bucket, "models/model.safetensors", safetensors_bytes())
        export._reserve.side_effect = exceptions.QuotaExceededError(
            retry_after_seconds=60
        )
        error = refused(request(), "quota_exceeded")
        assert error.extra["retry_after_seconds"] == 60
        assert records.stored[-1].reason == "quota_exceeded"

    def test_copy_failure(self, env, bucket, records, copies, mocker):
        add(bucket, "models/model.safetensors", safetensors_bytes())
        mocker.patch.object(
            export,
            "_copy_to_export_bucket",
            side_effect=google_exceptions.Forbidden("no access"),
        )
        refused(request(), "export_unavailable")
        assert records.stored[-1].decision == "refused"

    def test_checksum_mismatch_after_copy(self, env, bucket, records, copies, mocker):
        add(bucket, "models/model.safetensors", safetensors_bytes())
        original = FakeCopy.rewrite

        def bad_rewrite(self, source, token=None, **kwargs):
            result = original(self, source, token, **kwargs)
            self.crc32c = "different=="
            return result

        mocker.patch.object(FakeCopy, "rewrite", bad_rewrite)
        refused(request(), "export_unavailable")

    def test_unexpected_error_is_recorded(self, env, bucket, records, mocker):
        add(bucket, "models/model.safetensors", safetensors_bytes())
        mocker.patch.object(
            export.export_validators.SafetensorsValidator,
            "validate",
            side_effect=RuntimeError("boom"),
        )
        refused(request(), "export_unavailable")
        assert records.stored[-1].detail == "unexpected error: RuntimeError"


class TestRecordsAndSettings:
    def test_store_final_writes_row_and_json_line(self, mock_db_session, mocker):
        mock_db_session.get.return_value = None
        lines = []
        mocker.patch.object(export.export_log, "info", side_effect=lines.append)
        record = export._Record(
            export_id=export.uuid.uuid4(),
            user_email=OWNER,
            bucket_name="b",
            object_name="m.pt",
            decision="refused",
            reason="too_large",
        )
        export._store_final(record)
        mock_db_session.add.assert_called_once()
        payload = json.loads(lines[0])
        assert payload["event"] == "model_export"
        assert payload["decision"] == "refused" and payload["reason"] == "too_large"
        assert set(export._Record.COLUMNS) <= set(payload)

    def test_store_final_still_logs_when_the_database_fails(self, mocker, mock_config):
        mocker.patch.object(
            export.app, "database_session", side_effect=RuntimeError("db down")
        )
        lines = []
        mocker.patch.object(export.export_log, "info", side_effect=lines.append)
        record = export._Record(
            export_id=export.uuid.uuid4(),
            user_email=OWNER,
            bucket_name="b",
            object_name="m",
        )
        export._store_final(record)
        assert json.loads(lines[0])["export_id"] == str(record.export_id)

    def test_settings(self, monkeypatch):
        monkeypatch.setenv("MODEL_EXPORT_BUCKET", "x")
        monkeypatch.setenv("API_CALLER_ALLOWLIST_MODE", "enforce")
        monkeypatch.setenv("API_ALLOWED_CALLERS", "portal@example.org")
        monkeypatch.setenv("MODEL_EXPORT_ALLOWED_EXTENSIONS", ".onnx,PT,.unknown")
        monkeypatch.setenv("MODEL_EXPORT_RELEASE_MODE", "auto")
        monkeypatch.setenv("MODEL_EXPORT_CONTENT_CHECKS", "enforce")
        monkeypatch.setenv("MODEL_EXPORT_MAX_BYTES", "1000")
        monkeypatch.setenv("MODEL_EXPORT_LINK_EXPIRY_SECONDS", "60")
        assert export.export_settings() == {
            "enabled": True,
            "allowed_extensions": [".onnx", ".pt"],
            "checked_extensions": [".onnx", ".pt"],
            "every_type_accepted": False,
            "max_bytes": 1000,
            "link_expiry_seconds": 60,
            "release_mode": "auto",
        }

    def test_held_settings(self, monkeypatch):
        monkeypatch.setenv("MODEL_EXPORT_BUCKET", "x")
        monkeypatch.setenv("API_CALLER_ALLOWLIST_MODE", "enforce")
        monkeypatch.setenv("API_ALLOWED_CALLERS", "portal@example.org")
        monkeypatch.setenv("MODEL_EXPORT_RELEASE_MODE", "hold_all")
        monkeypatch.setenv("MODEL_EXPORT_MAX_BYTES", "1000")
        monkeypatch.delenv("MODEL_EXPORT_MAX_BYTES_HELD", raising=False)
        monkeypatch.delenv("MODEL_EXPORT_HELD_LINK_SECONDS", raising=False)
        settings = export.export_settings()
        assert settings["max_bytes"] == 100 * 1024**3
        assert settings["link_expiry_seconds"] == 4 * 3600
        assert settings["release_mode"] == "hold_all"

    def test_default_settings(self, monkeypatch):
        for name in list(__import__("os").environ):
            if name.startswith("MODEL_EXPORT_"):
                monkeypatch.delenv(name)
        settings = export.export_settings()
        assert settings["enabled"] is False
        assert settings["release_mode"] == "hold_all"
        assert settings["max_bytes"] == 100 * 1024**3
        assert len(settings["allowed_extensions"]) == 11

    def test_disposition_is_safe_for_odd_names(self):
        value = export._attachment_disposition('mo"del\r\n é.pt')
        assert "\r" not in value and "\n" not in value
        assert value.startswith('attachment; filename="mo_del__ _.pt"')
        assert "filename*=UTF-8''" in value


class TestRecordBeforeLink:
    def test_link_is_withheld_when_the_record_cannot_be_stored(
        self, env, bucket, records, copies
    ):
        add(bucket, "models/model.safetensors", safetensors_bytes())
        records.fail_required = True
        error = refused(request(), "export_unavailable")
        assert "signed_url" not in error.extra
        assert records.stored[-1].decision == "refused"
        assert records.stored[-1].detail == "record not stored; link withheld"


class TestRepeatRequests:
    def previous(self):
        return MagicMock(
            id="11111111-1111-1111-1111-111111111111",
            decision="allowed",
            export_bucket=EXPORT_BUCKET,
            export_object="exports/2026/12/08/x/model.safetensors",
            export_generation=42,
            format="safetensors",
            content_check="passed",
        )

    def test_repeat_returns_a_fresh_link_for_the_same_copy(
        self, env, bucket, records, copies, mocker
    ):
        add(bucket, "models/model.safetensors", safetensors_bytes())
        records.previous = (self.previous(), False)
        copy = FakeCopy("exports/2026/12/08/x/model.safetensors")
        holder = MagicMock()
        holder.get_blob.return_value = copy
        env.bucket.side_effect = lambda name: holder

        result = export.export_object(request(generation=GENERATION))

        assert result["signed_url"] == "https://storage.googleapis.com/signed"
        assert copy.signed["generation"] == 42
        holder.get_blob.assert_called_once_with(
            "exports/2026/12/08/x/model.safetensors", generation=42
        )
        assert records.reserved == []  # no quota consumed again
        assert copies == {}  # nothing copied again
        record = records.stored[-1]
        assert record.decision == "reissued"
        assert record.detail == "repeat of 11111111-1111-1111-1111-111111111111"

    def test_repeat_with_the_copy_gone_exports_again(
        self, env, bucket, records, copies
    ):
        add(bucket, "models/model.safetensors", safetensors_bytes())
        records.previous = (self.previous(), False)
        export_holder = env.bucket.side_effect

        def bucket_for(name):
            holder = export_holder(name)
            holder.get_blob.return_value = None
            return holder

        env.bucket.side_effect = bucket_for
        export.export_object(request())
        assert records.stored[-1].decision == "allowed"
        assert len(records.reserved) == 1

    def test_export_in_progress(self, env, bucket, records):
        add(bucket, "models/model.safetensors", safetensors_bytes())
        records.previous = (None, True)
        error = refused(request(), "export_unavailable")
        assert error.extra["retry_after_seconds"] == 30
        assert records.reserved == []


class TestLimits:
    def test_refusal_budget(self, env, bucket, records):
        add(bucket, "models/model.safetensors", safetensors_bytes())
        export._check_refusal_budget.side_effect = exceptions.QuotaExceededError(
            detail="refusal budget", retry_after_seconds=60
        )
        refused(request(), "quota_exceeded")
        assert records.reserved == []

    def test_failure_budget(self, env, bucket, records, mocker):
        """With the failure budget used up the request is refused before the
        file is read or a slot is taken."""
        blob = add(bucket, "models/model.safetensors", safetensors_bytes())
        run = mocker.patch.object(export.export_runner, "run_validator")
        export._check_failure_budget.side_effect = (
            exceptions.ValidationFailuresExceededError(retry_after_seconds=120)
        )
        error = refused(request(), "validation_failures_exceeded")
        assert error.status == 429
        assert error.extra["retry_after_seconds"] == 120
        run.assert_not_called()
        assert blob.reads == [] and records.reserved == []
        assert records.stored[-1].reason == "validation_failures_exceeded"
        assert "validation_failures_exceeded" not in export.COUNTED_REFUSALS

    @pytest.mark.parametrize(
        "detail", ["check timed out", "check stopped", "check ran out of memory"]
    )
    def test_unfinished_check_is_recorded_as_a_validator_failure(
        self, env, bucket, records, mocker, detail
    ):
        add(bucket, "models/model.safetensors", safetensors_bytes())
        mocker.patch.object(
            export.export_runner,
            "run_validator",
            side_effect=exceptions.ValidatorFailedError(detail=detail),
        )
        error = refused(request(), "not_checkable")
        assert error.status == 422
        record = records.stored[-1]
        assert record.decision == "refused"
        assert record.reason == export.VALIDATOR_FAILURE == "validator_failed"
        assert record.detail == detail

    def test_validator_limit_is_recorded_as_not_checkable(
        self, env, bucket, records, mocker
    ):
        add(bucket, "models/model.safetensors", safetensors_bytes())
        mocker.patch.object(
            export.export_runner,
            "run_validator",
            side_effect=exceptions.NotCheckableError(detail="unsupported variant"),
        )
        refused(request(), "not_checkable")
        assert records.stored[-1].reason == "not_checkable"


class TestConfiguration:
    """A variable with a value its setting does not accept turns export off."""

    def test_export_is_refused_without_a_record(
        self, env, bucket, records, monkeypatch
    ):
        add(bucket, "models/model.safetensors", safetensors_bytes())
        monkeypatch.setenv("MODEL_EXPORT_MAX_BYTES", "-1")
        error = refused_unrecorded(request(), records)
        assert error.extra["detail"].startswith(
            "configuration: MODEL_EXPORT_MAX_BYTES must be 1 or more"
        )

    @pytest.mark.parametrize("checks", ["advisory", "off"])
    def test_checks_that_do_not_refuse_need_the_hold(
        self, env, bucket, records, monkeypatch, checks
    ):
        """The env fixture holds nothing for release; without the enforced
        checks nobody would judge the file, so export is off."""
        add(bucket, "models/model.safetensors", safetensors_bytes())
        monkeypatch.setenv("MODEL_EXPORT_CONTENT_CHECKS", checks)
        error = refused_unrecorded(request(), records)
        assert "MODEL_EXPORT_CONTENT_CHECKS" in error.extra["detail"]
        assert export.export_settings()["enabled"] is False

    def test_listing_and_settings_report_export_off(self, env, monkeypatch):
        monkeypatch.setenv("MODEL_EXPORT_VALIDATOR_TIMEOUT_SECONDS", "0")
        assert export.quick_exportability("m.safetensors", 10) == (
            False,
            "export_unavailable",
        )
        settings = export.export_settings()
        assert settings["enabled"] is False
        assert settings["allowed_extensions"] == []
        assert settings["checked_extensions"] == []
        assert settings["every_type_accepted"] is False


class TestEveryFileTypeWithoutTheHold:
    """MODEL_EXPORT_ALLOWED_EXTENSIONS=* with links issued at once (the env
    fixture's ``auto``). Fail closed: a file type no checker covers would
    reach a link with nobody having judged it, so it is refused."""

    @pytest.fixture(autouse=True)
    def every_type(self, env, monkeypatch):
        # After env, which clears the variable.
        monkeypatch.setenv("MODEL_EXPORT_ALLOWED_EXTENSIONS", "*")

    def test_a_type_without_a_checker_is_refused(self, env, bucket, records):
        add(bucket, "notes/notes.txt", b"plain text\n" * 20)
        error = refused(request(path="notes/notes.txt"), "format_not_allowed")
        assert "not being reviewed" in error.message
        record = records.stored[-1]
        assert record.reason == "unchecked_type_no_hold"
        assert record.format is None
        assert ".txt" in record.detail

    def test_a_file_with_no_extension_is_refused(self, env, bucket, records):
        add(bucket, "notes/README", b"plain text\n" * 20)
        refused(request(path="notes/README"), "format_not_allowed")
        assert records.stored[-1].reason == "unchecked_type_no_hold"

    def test_the_refusal_counts_against_the_budget(self):
        """It is a refused file type, so the budget treats it as one."""
        assert "unchecked_type_no_hold" in export.COUNTED_REFUSALS
        enforced = MagicMock(content_checks_enforced=True)
        assert "unchecked_type_no_hold" in export.counted_refusals(enforced)

    def test_a_checked_type_is_unchanged(self, env, bucket, records, copies):
        add(bucket, "models/model.safetensors", safetensors_bytes())
        result = export.export_object(request())
        assert result["format"] == "safetensors"
        assert records.stored[-1].decision == "allowed"
        assert records.stored[-1].content_check == "passed"

    def test_the_listing_offers_only_the_checked_types(self, env):
        assert export.quick_exportability("m.safetensors", 10) == (True, None)
        assert export.quick_exportability("notes.txt", 10) == (
            False,
            "format_not_allowed",
        )

    def test_the_settings_do_not_say_every_type_is_accepted(self, env):
        settings = export.export_settings()
        assert settings["every_type_accepted"] is False
        assert ".safetensors" in settings["checked_extensions"]
        assert settings["allowed_extensions"] == settings["checked_extensions"]
        assert "*" not in settings["allowed_extensions"]


class FakeConnection:
    """The parent's end of the pipe: ``messages`` are what the child sends."""

    def __init__(self, messages=()):
        self.messages = list(messages)
        self.sent = []

    def poll(self, timeout=None):
        return bool(self.messages)

    def recv(self):
        message = self.messages.pop(0)
        if message is EOFError:
            raise EOFError
        return message

    def send(self, message):
        self.sent.append(message)

    def close(self):
        pass


class FakeProcess:
    def __init__(self, alive):
        self.alive = alive
        self.killed = False

    def start(self):
        pass

    def is_alive(self):
        return self.alive and not self.killed

    def kill(self):
        self.killed = True

    def join(self, timeout=None):
        pass


@pytest.fixture
def child(mocker):
    """Run the parent side of run_validator against scripted child messages:
    ``child(messages, alive=True, **limits)`` -> (call, parent connection,
    process, reads made by the parent)."""
    from research_environment_api.modules.sharing_management import (
        export_runner,
        export_validators,
    )

    def scripted(messages, alive=True, size=100, **limits):
        connection = FakeConnection(messages)
        process = FakeProcess(alive)
        context = MagicMock()
        context.Pipe.return_value = (connection, FakeConnection())
        context.Process.return_value = process
        mocker.patch.object(
            export_runner.multiprocessing, "get_context", return_value=context
        )
        reads = []

        def read_range(start, end):
            reads.append((start, end))
            return b"x" * (end - start + 1)

        def call():
            return export_runner.run_validator(
                ".safetensors",
                size,
                read_range,
                export_validators.Limits(**limits),
                1024**3,
                60,
            )

        return call, connection, process, reads

    return scripted


class TestRunnerFailures:
    """A check that does not finish raises ValidatorFailedError; a refusal the
    validator raises itself keeps its own class."""

    def test_process_that_ends_without_a_result(self, child):
        call, _connection, _process, _reads = child([], alive=False)
        with pytest.raises(exceptions.ValidatorFailedError) as info:
            call()
        assert info.value.extra["detail"] == "check stopped"
        assert info.value.code == "not_checkable"

    def test_closed_pipe(self, child):
        call, _connection, process, _reads = child([EOFError])
        with pytest.raises(exceptions.ValidatorFailedError) as info:
            call()
        assert info.value.extra["detail"] == "check stopped"
        assert process.killed

    def test_out_of_memory(self, child):
        call, *_ = child([("failed", "check ran out of memory")])
        with pytest.raises(exceptions.ValidatorFailedError) as info:
            call()
        assert info.value.extra["detail"] == "check ran out of memory"

    @pytest.mark.parametrize(
        "message",
        [
            ("unknown",),
            "text",
            ("failed", "anything else"),
            ("read", "0", 5),
            ("readmany", [(0,)]),
            ("readmany", 7),
            ("result", "safetensors"),
        ],
    )
    def test_unknown_message(self, child, message):
        call, _connection, _process, reads = child([message])
        with pytest.raises(exceptions.ValidatorFailedError) as info:
            call()
        assert info.value.extra["detail"] == "check sent an unknown message"
        assert reads == []

    def test_child_reports_memory_error_as_a_failure(self, mocker):
        from research_environment_api.modules.sharing_management import (
            export_runner,
            export_validators,
        )

        mocker.patch.object(export_runner, "_limit_memory")
        validator = MagicMock()
        validator.validate.side_effect = MemoryError
        mocker.patch.object(export_validators, "validator_for", return_value=validator)
        connection = FakeConnection()
        export_runner._child(
            connection,
            ".safetensors",
            10,
            export_runner._limits_dict(export_validators.Limits()),
            1024,
        )
        assert connection.sent == [("failed", "check ran out of memory")]

    def test_refusal_raised_by_the_validator_keeps_its_class(self, child):
        call, *_ = child(
            [("refused", "not_checkable", None, "unsupported variant", None)]
        )
        with pytest.raises(exceptions.NotCheckableError) as info:
            call()
        assert not isinstance(info.value, exceptions.ValidatorFailedError)
        assert info.value.extra["detail"] == "unsupported variant"
        assert info.value.extra["reason"] == "unsupported_layout"

    def test_refusal_keeps_its_reason(self, child):
        call, *_ = child(
            [("refused", "content_refused", None, "d", "keeps_training_data")]
        )
        with pytest.raises(exceptions.ContentRefusedError) as info:
            call()
        assert info.value.extra["reason"] == "keeps_training_data"

    def test_unknown_reason_is_not_passed_on(self, child):
        call, *_ = child([("refused", "content_refused", None, "d", "made_up")])
        with pytest.raises(exceptions.ContentRefusedError) as info:
            call()
        assert info.value.extra["reason"] == "not_a_model_layout"

    def test_result(self, child):
        call, connection, _process, reads = child(
            [
                ("read", 0, 9),
                ("readmany", [(10, 19), (20, 29)]),
                ("result", "f", "passed", {"text_bytes": 1}),
            ]
        )
        result = call()
        assert result.format == "f"
        assert result.summary == {"text_bytes": 1}
        assert reads == [(0, 9), (10, 19), (20, 29)]
        assert connection.sent == [("data", b"x" * 10), ("data", [b"x" * 10] * 2)]


class TestParentReadCaps:
    """The parent serves at most the read budget and the read count."""

    def test_bytes(self, child):
        call, connection, process, reads = child(
            [("read", 0, 9), ("readmany", [(10, 14), (15, 20)]), ("read", 0, 0)],
            read_budget_bytes=20,
        )
        with pytest.raises(exceptions.NotCheckableError) as info:
            call()
        assert info.value.extra["detail"] == "read budget exceeded"
        assert not isinstance(info.value, exceptions.ValidatorFailedError)
        # The request that passes the budget is refused before any of it is read.
        assert reads == [(0, 9)]
        assert connection.sent == [("data", b"x" * 10)]
        assert process.killed

    def test_exactly_the_budget_is_served(self, child):
        call, *_ = child(
            [
                ("read", 0, 9),
                ("readmany", [(10, 14), (15, 19)]),
                ("result", "f", "p", None),
            ],
            read_budget_bytes=20,
        )
        assert call().format == "f"

    def test_read_count(self, child):
        call, _connection, _process, reads = child(
            [("read", 0, 0), ("readmany", [(1, 1), (2, 2)])], max_reads=2
        )
        with pytest.raises(exceptions.NotCheckableError) as info:
            call()
        assert info.value.extra["detail"] == "too many reads"
        assert reads == [(0, 0)]

    def test_range_outside_the_object_is_not_read(self, child):
        call, connection, _process, reads = child(
            [
                ("read", 90, 100),
                ("readmany", [(0, 1), (-1, 2)]),
                ("result", "f", "p", None),
            ]
        )
        call()
        assert reads == []
        assert connection.sent == [("refused", "read outside the object")] * 2


class TestIsolatedRun:
    """The validator in a child process: results and refusals come back over
    the pipe, reads are served by the parent, and a timeout refuses."""

    def test_pass_and_refusal(self):
        from research_environment_api.modules.sharing_management import (
            export_runner,
            export_validators,
        )

        data = safetensors_bytes()
        result = export_runner.run_validator(
            ".safetensors",
            len(data),
            lambda s, e: data[s : e + 1],
            export_validators.Limits(),
            1024**3,
            60,
        )
        assert result.format == "safetensors"
        csv = b"a,b\n" * 1000
        with pytest.raises(exceptions.SignatureMismatchError):
            export_runner.run_validator(
                ".safetensors",
                len(csv),
                lambda s, e: csv[s : e + 1],
                export_validators.Limits(),
                1024**3,
                60,
            )

    def test_timeout_refuses(self):
        from research_environment_api.modules.sharing_management import (
            export_runner,
            export_validators,
        )

        data = safetensors_bytes()
        with pytest.raises(exceptions.ValidatorFailedError) as info:
            export_runner.run_validator(
                ".safetensors",
                len(data),
                lambda s, e: data[s : e + 1],
                export_validators.Limits(),
                1024**3,
                0.001,
            )
        assert info.value.extra["detail"] == "check timed out"
        assert info.value.code == "not_checkable"


class TestBusy:
    def test_no_slot_is_a_retryable_refusal_that_reserves_nothing(
        self, env, bucket, records, mocker
    ):
        add(bucket, "models/model.safetensors", safetensors_bytes())
        mocker.patch.object(
            export.export_slots,
            "validation_slot",
            side_effect=exceptions.ExportBusyError(retry_after_seconds=10),
        )
        error = refused(request(), "export_busy")
        assert error.extra["retry_after_seconds"] == 10
        assert records.reserved == []
        assert records.stored[-1].reason == "export_busy"
        assert "export_busy" not in export.COUNTED_REFUSALS

    def test_slot_is_held_during_reservation_and_check(
        self, env, bucket, records, tmp_path, monkeypatch
    ):
        add(bucket, "models/model.safetensors", safetensors_bytes())
        monkeypatch.setenv("MODEL_EXPORT_VALIDATION_LOCK_DIR", str(tmp_path))
        monkeypatch.setenv("MODEL_EXPORT_VALIDATION_SLOT_WAIT_SECONDS", "0")
        from research_environment_api.modules.sharing_management import export_slots

        with export_slots.validation_slot(1, 0, str(tmp_path)):
            refused(request(), "export_busy")
        assert records.reserved == []
        export.export_object(request())
        assert records.stored[-1].decision == "allowed"
