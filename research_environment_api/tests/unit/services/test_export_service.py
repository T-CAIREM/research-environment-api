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
        refused(request(), "export_unavailable")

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
        refused(request(), "export_unavailable")
        assert records.stored[-1].detail == "caller allow-list is not enforced"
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
        monkeypatch.setenv("MODEL_EXPORT_MAX_BYTES", "1000")
        monkeypatch.setenv("MODEL_EXPORT_LINK_EXPIRY_SECONDS", "60")
        assert export.export_settings() == {
            "enabled": True,
            "allowed_extensions": [".onnx", ".pt"],
            "max_bytes": 1000,
            "link_expiry_seconds": 60,
        }

    def test_default_settings(self, monkeypatch):
        for name in list(__import__("os").environ):
            if name.startswith("MODEL_EXPORT_"):
                monkeypatch.delenv(name)
        settings = export.export_settings()
        assert settings["enabled"] is False
        assert settings["max_bytes"] == 5 * 1024**3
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
        with pytest.raises(exceptions.ContentRefusedError) as info:
            export_runner.run_validator(
                ".safetensors",
                len(data),
                lambda s, e: data[s : e + 1],
                export_validators.Limits(),
                1024**3,
                0.001,
            )
        assert info.value.extra["detail"] == "check timed out"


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
        assert "export_busy" in export.UNCOUNTED_REFUSALS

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
