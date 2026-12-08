"""The export copy and link against real google.cloud.storage objects.

The other export tests stand in for the storage client with objects whose
attributes are plain and writable. A real ``Blob`` is not: ``size`` and
``generation`` are read-only properties and the writable fields travel in
``_properties``, so code that assigns to a read-only one, or calls a method
the library does not have, fails only against the real library.

These tests build real ``Client``, ``Bucket`` and ``Blob`` objects and replace
the client's three HTTP helpers (``_get_resource``, ``_post_resource``,
``_delete_resource``) with an in-memory stand-in for the JSON API. Every line
of the storage library runs — query parameters, preconditions, property
handling — and nothing leaves the process: no network, no credentials file.
"""

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlparse

import pytest
from google.api_core import exceptions as google_exceptions
from google.auth.credentials import AnonymousCredentials
from google.cloud import storage
from sqlalchemy.orm import Session

from research_environment_api.modules.sharing_management import (
    export,
    export_release,
    models,
)
from research_environment_api.modules.sharing_management.exceptions import (
    ExportUnavailableError,
)
from research_environment_api.modules.sharing_management.export_validators import (
    ContentCheck,
)

# The in-memory record table and the UUID-on-sqlite compilation rule.
from research_environment_api.tests.unit.services.test_export_release import (  # noqa: F401
    engine,
)

SOURCE_BUCKET = "shared-bucket-us-central1-abcde"
EXPORT_BUCKET = "export-audit-bucket"
OBJECT_NAME = "models/model.safetensors"
GENERATION = 1765200000000001
COPY_GENERATION = 1765200000000777
SIZE = 4096
CRC32C = "c3JjAA=="
MD5 = "bWQ1AAAAAAAAAAAAAAAAAA=="
USER = "owner@example.org"


# --------------------------------------------------------------------------
# The JSON API, in memory, behind a real storage Client
# --------------------------------------------------------------------------


class FakeApi:
    """Answers the three resource helpers of a real ``storage.Client``."""

    def __init__(self, credentials=None):
        self.client = storage.Client(
            project="test-project",
            credentials=credentials or AnonymousCredentials(),
        )
        self.buckets: dict = {}
        self.policies: dict = {}
        self.objects: dict = {}
        self.gets: list = []
        self.posts: list = []
        self.deletes: list = []
        # How many rewrite calls the copy takes (a large copy takes several).
        self.rewrite_steps = 1
        self.next_generation = COPY_GENERATION
        self.client._get_resource = self._get
        self.client._post_resource = self._post
        self.client._delete_resource = self._delete

    # -- contents ----------------------------------------------------------

    def add_bucket(self, name, bindings=(), **fields):
        self.buckets[name] = {"kind": "storage#bucket", "name": name, **fields}
        self.policies[name] = {
            "kind": "storage#policy",
            "resourceId": f"projects/_/buckets/{name}",
            "version": 3,
            "etag": "CAE=",
            "bindings": [dict(binding) for binding in bindings],
        }

    def add_object(
        self,
        bucket,
        name,
        size=SIZE,
        generation=GENERATION,
        crc32c=CRC32C,
        metadata=None,
    ):
        resource = {
            "kind": "storage#object",
            "id": f"{bucket}/{name}/{generation}",
            "bucket": bucket,
            "name": name,
            "generation": str(generation),
            "size": str(size),
            "crc32c": crc32c,
            "md5Hash": MD5,
            "contentType": "application/octet-stream",
        }
        if metadata is not None:
            resource["metadata"] = metadata
        self.objects[(bucket, name)] = resource
        return resource

    # -- the resource helpers ---------------------------------------------

    @staticmethod
    def _parts(path):
        pieces = [unquote(piece) for piece in path.strip("/").split("/")]
        if pieces[0] != "b":
            raise AssertionError(f"unexpected path {path}")
        if len(pieces) >= 4 and pieces[2] == "o":
            return pieces[1], "/".join(pieces[3:])
        return pieces[1], None

    def _get(self, path, query_params=None, **kwargs):
        self.gets.append((path, dict(query_params or {})))
        if path.endswith("/iam"):
            bucket_name, _ = self._parts(path[: -len("/iam")])
            return self.policies[bucket_name]
        bucket_name, object_name = self._parts(path)
        if object_name is None:
            resource = self.buckets.get(bucket_name)
            if resource is None:
                raise google_exceptions.NotFound(bucket_name)
            return resource
        resource = self.objects.get((bucket_name, object_name))
        if resource is None:
            raise google_exceptions.NotFound(object_name)
        wanted = (query_params or {}).get("generation")
        if wanted is not None and str(wanted) != resource["generation"]:
            raise google_exceptions.NotFound(object_name)
        return resource

    def _post(self, path, data, query_params=None, **kwargs):
        query_params = dict(query_params or {})
        self.posts.append((path, data, query_params))
        source_path, _, destination_path = path.partition("/rewriteTo")
        source_bucket, source_object = self._parts(source_path)
        destination_bucket, destination_object = self._parts(destination_path)
        source = self.objects.get((source_bucket, source_object))
        if source is None:
            raise google_exceptions.NotFound(source_object or source_bucket)
        wanted = query_params.get("ifSourceGenerationMatch")
        if wanted is not None and str(wanted) != source["generation"]:
            raise google_exceptions.PreconditionFailed("source generation")
        if (
            str(query_params.get("ifGenerationMatch")) == "0"
            and (
                destination_bucket,
                destination_object,
            )
            in self.objects
        ):
            raise google_exceptions.PreconditionFailed("destination exists")
        step = sum(1 for post in self.posts if post[0] == path)
        if step < self.rewrite_steps:
            return {
                "kind": "storage#rewriteResponse",
                "done": False,
                "rewriteToken": f"token-{step}",
                "totalBytesRewritten": "0",
                "objectSize": source["size"],
            }
        resource = self.add_object(
            destination_bucket,
            destination_object,
            size=int(source["size"]),
            generation=self.next_generation,
            crc32c=self.destination_crc32c(source),
            metadata=data.get("metadata"),
        )
        resource["contentType"] = data.get("contentType") or resource["contentType"]
        return {
            "kind": "storage#rewriteResponse",
            "done": True,
            "totalBytesRewritten": source["size"],
            "objectSize": source["size"],
            "resource": resource,
        }

    def destination_crc32c(self, source):
        """The copy's checksum: the source's, as Cloud Storage returns it."""
        return source["crc32c"]

    def _delete(self, path, query_params=None, **kwargs):
        self.deletes.append((path, dict(query_params or {})))
        bucket_name, object_name = self._parts(path)
        self.objects.pop((bucket_name, object_name), None)


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


@pytest.fixture
def api(mock_config, monkeypatch):
    api = FakeApi()
    api.add_bucket(SOURCE_BUCKET, projectNumber="123456789012")
    api.add_bucket(EXPORT_BUCKET, projectNumber="210987654321")
    api.add_object(SOURCE_BUCKET, OBJECT_NAME)
    mock_config.google_cloud_storage_client = api.client
    monkeypatch.setenv("MODEL_EXPORT_BUCKET", EXPORT_BUCKET)
    monkeypatch.setenv("MODEL_EXPORT_RELEASE_MODE", "hold_all")
    for name in (
        "MODEL_EXPORT_RELEASE_HOLD_SECONDS",
        "MODEL_EXPORT_HELD_COPY_ALLOWANCE_SECONDS",
        "MODEL_EXPORT_UNRELEASED_COPY_DAYS",
    ):
        monkeypatch.delenv(name, raising=False)
    return api


def add_record(engine, **fields):
    """A checked request waiting for its audit copy, as start_copy leaves it."""
    record_id = uuid.uuid4()
    created_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    values = {
        "id": record_id,
        "created_at": created_at,
        "state_changed_at": created_at,
        "user_email": USER,
        "user_key": "owner",
        "bucket_name": SOURCE_BUCKET,
        "object_name": OBJECT_NAME,
        "object_generation": GENERATION,
        "size_bytes": SIZE,
        "crc32c": CRC32C,
        "md5_hash": MD5,
        "content_type": "application/octet-stream",
        "extension": ".safetensors",
        "format": "safetensors",
        "user_role": "owner",
        "decision": export.PENDING,
        "content_check": ContentCheck.PASSED,
        "export_bucket": EXPORT_BUCKET,
        "project_number": "123456789012",
    }
    values.update(fields)
    with Session(engine) as session:
        with session.begin():
            session.add(models.ExportRecord(**values))
    return record_id


def read(engine, record_id):
    with Session(engine) as session:
        return session.get(models.ExportRecord, record_id)


def actions(engine, record_id):
    with Session(engine) as session:
        return [
            row.action
            for row in session.query(models.ExportActionRecord).filter(
                models.ExportActionRecord.export_id == record_id
            )
        ]


# --------------------------------------------------------------------------
# What the library actually allows
# --------------------------------------------------------------------------


class TestRealBlobContract:
    """The properties the copy path reads and writes, on a real Blob."""

    def test_size_and_generation_are_read_only(self, api):
        blob = api.client.bucket(SOURCE_BUCKET).blob(OBJECT_NAME)
        with pytest.raises(AttributeError):
            blob.size = SIZE
        with pytest.raises(AttributeError):
            blob.generation = GENERATION

    def test_the_fields_the_copy_sets_are_writable(self, api):
        blob = api.client.bucket(EXPORT_BUCKET).blob("exports/x/model.safetensors")
        blob.content_type = "application/octet-stream"
        blob.metadata = {"export_id": "x"}
        blob.crc32c = CRC32C
        assert blob.content_type == "application/octet-stream"
        assert blob.metadata == {"export_id": "x"}
        assert blob.crc32c == CRC32C

    def test_a_reference_carries_no_size_or_generation(self, api):
        """Why the copy reads both from the record: a blob reference made
        without a read has neither."""
        blob = api.client.bucket(SOURCE_BUCKET).blob(OBJECT_NAME)
        assert blob.size is None and blob.generation is None


class TestRealBucketReads:
    """What the request path reads off the bucket before the check."""

    def test_the_bucket_and_object_reads_work_on_real_objects(self, api):
        api.buckets[SOURCE_BUCKET]["labels"] = {"shared-bucket-owner": "someone"}
        bucket = api.client.get_bucket(SOURCE_BUCKET)

        assert bucket.name == SOURCE_BUCKET
        assert bucket.labels == {"shared-bucket-owner": "someone"}
        assert bucket.project_number == 123456789012
        assert export._project_number(bucket) == "123456789012"

        blob = bucket.get_blob(OBJECT_NAME)
        assert blob.generation == GENERATION
        assert blob.size == SIZE
        assert blob.crc32c == CRC32C
        assert blob.md5_hash == MD5
        assert blob.content_type == "application/octet-stream"
        assert blob.content_encoding is None

    def test_a_missing_bucket_and_a_missing_object(self, api):
        with pytest.raises(google_exceptions.NotFound):
            api.client.get_bucket("no-such-bucket")
        assert api.client.get_bucket(SOURCE_BUCKET).get_blob("no/such/object") is None

    def test_the_bindings_read_works_on_a_real_policy(self, api):
        from research_environment_api.modules.sharing_management import access

        api.add_bucket(
            "bindings-bucket",
            projectNumber="123456789012",
            bindings=[
                {"role": "roles/storage.objectViewer", "members": ["user:a@x.org"]},
                {"role": "roles/storage.objectAdmin", "members": ["user:b@x.org"]},
            ],
        )
        bucket = api.client.get_bucket("bindings-bucket")

        bindings = access.bucket_bindings(bucket)

        assert [binding["role"] for binding in bindings] == [
            "roles/storage.objectViewer",
            "roles/storage.objectAdmin",
        ]
        assert bindings[0]["members"] == {"user:a@x.org"}
        # The version-3 policy is asked for, as conditions must be visible.
        assert api.gets[-1][1]["optionsRequestedPolicyVersion"] == 3


class TestRealRangeRead:
    """The validator reads the checked generation through a real Blob."""

    @pytest.fixture
    def downloads(self, api, mocker):
        calls = []

        def do_download(self, transport, file_obj, download_url, headers, *args, **kw):
            calls.append((download_url, headers, args, kw))
            file_obj.write(b"x" * 11)

        mocker.patch.object(storage.Blob, "_do_download", do_download)
        return calls

    def test_the_range_read_pins_the_generation(self, api, downloads):
        blob = api.client.bucket(SOURCE_BUCKET).get_blob(OBJECT_NAME)

        data = export._read_range_for(blob, GENERATION)(0, 10)

        assert data == b"x" * 11
        (download_url, _headers, args, kwargs) = downloads[0]
        assert f"ifGenerationMatch={GENERATION}" in download_url
        assert "alt=media" in download_url
        # (start, end, raw_download) as the library passes them on; the byte
        # range becomes a Range header inside the download itself.
        assert args == (0, 10, True)
        assert kwargs["checksum"] is None

    def test_a_generation_that_changed_is_not_found(self, api, mocker):
        def do_download(self, *args, **kwargs):
            raise google_exceptions.PreconditionFailed("generation")

        mocker.patch.object(storage.Blob, "_do_download", do_download)
        blob = api.client.bucket(SOURCE_BUCKET).get_blob(OBJECT_NAME)

        from research_environment_api.modules.sharing_management.exceptions import (
            NotFoundError,
        )

        with pytest.raises(NotFoundError):
            export._read_range_for(blob, GENERATION)(0, 10)


# --------------------------------------------------------------------------
# The audit copy
# --------------------------------------------------------------------------


class TestCompleteCopy:
    def test_the_copy_is_made_and_the_request_held(self, api, engine):
        record_id = add_record(engine)

        assert export_release.complete_copy(record_id) == export_release.PENDING_RELEASE

        row = read(engine, record_id)
        assert row.decision == export_release.PENDING_RELEASE
        assert row.export_bucket == EXPORT_BUCKET
        assert row.export_generation == COPY_GENERATION
        assert row.export_object.startswith("exports/")
        assert row.export_object.endswith(f"/{record_id}/model.safetensors")
        assert row.hold_expires_at is not None
        copy = api.objects[(EXPORT_BUCKET, row.export_object)]
        assert copy["metadata"] == {
            "export_id": str(record_id),
            "source_generation": str(GENERATION),
            "source_crc32c": CRC32C,
            "format": "safetensors",
        }
        assert copy["contentType"] == "application/octet-stream"

    def test_the_copy_is_pinned_to_the_checked_version(self, api, engine):
        record_id = add_record(engine)
        export_release.complete_copy(record_id)
        (_path, _data, query_params) = api.posts[-1]
        assert query_params["ifSourceGenerationMatch"] == GENERATION
        assert query_params["ifGenerationMatch"] == 0

    def test_a_source_that_changed_is_refused(self, api, engine):
        record_id = add_record(engine)
        api.add_object(SOURCE_BUCKET, OBJECT_NAME, generation=GENERATION + 1)

        assert export_release.complete_copy(record_id) == export_release.REFUSED

        row = read(engine, record_id)
        assert row.reason == "not_found" and row.detail == "source changed"
        assert actions(engine, record_id) == ["copy_failed"]

    def test_a_source_that_is_gone_is_refused(self, api, engine):
        record_id = add_record(engine)
        api.objects.pop((SOURCE_BUCKET, OBJECT_NAME))

        assert export_release.complete_copy(record_id) == export_release.REFUSED

        assert read(engine, record_id).reason == "not_found"

    def test_a_copy_already_in_place_is_taken_as_done(self, api, engine):
        record_id = add_record(engine)
        export_release.complete_copy(record_id)
        posts = len(api.posts)
        # The task is delivered again (acks_late) with the record pending.
        with Session(engine) as session:
            with session.begin():
                session.get(models.ExportRecord, record_id).decision = export.PENDING

        assert export_release.complete_copy(record_id) == export_release.PENDING_RELEASE
        assert len(api.posts) == posts  # no second rewrite

    def test_a_large_copy_takes_several_calls(self, api, engine):
        api.rewrite_steps = 3
        record_id = add_record(engine)

        assert export_release.complete_copy(record_id) == export_release.PENDING_RELEASE

        assert len(api.posts) == 3
        assert [post[2].get("rewriteToken") for post in api.posts] == [
            None,
            "token-1",
            "token-2",
        ]

    def test_a_copy_whose_checksum_differs_is_refused(self, api, engine, monkeypatch):
        monkeypatch.setattr(
            FakeApi, "destination_crc32c", lambda self, source: "ZGlmZgA="
        )
        record_id = add_record(engine)

        assert export_release.complete_copy(record_id) == export_release.REFUSED

        row = read(engine, record_id)
        assert row.reason == "export_unavailable"
        assert row.detail == "copy checksum differs from the source"

    def test_a_record_without_an_export_bucket_is_refused(
        self, api, engine, monkeypatch
    ):
        monkeypatch.delenv("MODEL_EXPORT_BUCKET", raising=False)
        record_id = add_record(engine, export_bucket=None)

        assert export_release.complete_copy(record_id) == export_release.REFUSED

        assert read(engine, record_id).reason == "export_unavailable"


class TestCopyToExportBucket:
    def record(self):
        return export._Record(
            export_id=uuid.uuid4(),
            user_email=USER,
            bucket_name=SOURCE_BUCKET,
            object_name=OBJECT_NAME,
            object_generation=GENERATION,
            size_bytes=SIZE,
            crc32c=CRC32C,
            format="safetensors",
            export_bucket=EXPORT_BUCKET,
        )

    def test_the_record_names_the_bucket_so_no_settings_are_needed(self, api):
        """The background task passes cfg=None; the record's bucket is used."""
        record = self.record()
        source = api.client.bucket(SOURCE_BUCKET).blob(OBJECT_NAME)

        copy = export._copy_to_export_bucket(source, record, None)

        assert copy.name == export.copy_name(record)
        assert copy.generation == COPY_GENERATION
        assert copy.crc32c == CRC32C
        assert (EXPORT_BUCKET, copy.name) in api.objects

    def test_settings_name_the_bucket_when_the_record_does_not(self, api):
        record = self.record()
        record.export_bucket = None
        source = api.client.bucket(SOURCE_BUCKET).blob(OBJECT_NAME)

        copy = export._copy_to_export_bucket(
            source, record, SimpleNamespace(bucket=EXPORT_BUCKET)
        )

        assert (EXPORT_BUCKET, copy.name) in api.objects

    def test_no_bucket_anywhere_is_export_unavailable(self, api):
        record = self.record()
        record.export_bucket = None
        source = api.client.bucket(SOURCE_BUCKET).blob(OBJECT_NAME)

        with pytest.raises(ExportUnavailableError):
            export._copy_to_export_bucket(source, record, None)


class TestCopyInPlace:
    def test_the_copy_is_recognised_by_its_metadata(self, api, engine):
        record_id = add_record(engine)
        export_release.complete_copy(record_id)
        row = read(engine, record_id)
        record = export_release._record_from_row(row)

        found = export_release._copy_in_place(api.client, record)

        assert found is not None and found.name == row.export_object
        assert found.generation == COPY_GENERATION

    def test_a_copy_of_another_request_is_not_taken(self, api, engine):
        record_id = add_record(engine)
        export_release.complete_copy(record_id)
        row = read(engine, record_id)
        record = export_release._record_from_row(row)
        api.objects[(EXPORT_BUCKET, row.export_object)]["metadata"][
            "source_generation"
        ] = str(GENERATION + 1)

        assert export_release._copy_in_place(api.client, record) is None


# --------------------------------------------------------------------------
# Links, and what the sweeps touch
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def signing_credentials():
    """A service-account credential with a private key, as the API is given
    one from its mounted key file: signing is local, no IAM call."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from google.oauth2 import service_account

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    return service_account.Credentials.from_service_account_info(
        {
            "type": "service_account",
            "project_id": "test-project",
            "private_key_id": "key-id",
            "private_key": pem,
            "client_email": "api@test-project.iam.gserviceaccount.com",
            "token_uri": "https://oauth2.googleapis.com/token",
        }
    )


class TestSignedLink:
    def test_a_real_copy_is_signed_with_the_key_the_api_holds(
        self, mock_config, signing_credentials
    ):
        api = FakeApi(credentials=signing_credentials)
        api.add_bucket(EXPORT_BUCKET)
        name = "exports/2026/12/08/abc/model.safetensors"
        api.add_object(EXPORT_BUCKET, name, generation=COPY_GENERATION)
        mock_config.google_cloud_storage_client = api.client
        copy = api.client.bucket(EXPORT_BUCKET).get_blob(
            name, generation=COPY_GENERATION
        )

        url, expires_at = export._sign(
            copy,
            "model.safetensors",
            COPY_GENERATION,
            SimpleNamespace(link_expiry_seconds=900),
        )

        query = parse_qs(urlparse(url).query)
        assert query["X-Goog-Algorithm"] == ["GOOG4-RSA-SHA256"]
        assert query["X-Goog-Signature"][0]
        assert query["X-Goog-Expires"] == ["900"]
        assert query["generation"] == [str(COPY_GENERATION)]
        assert "model.safetensors" in query["response-content-disposition"][0]
        assert expires_at > datetime.now(timezone.utc)
        # Nothing was read or written to sign.
        assert api.posts == [] and api.deletes == []


class TestSweeps:
    def test_no_sweep_deletes_an_object_by_default(self, api, engine, mocker):
        """The export bucket keeps its objects: the API has no delete
        permission and a retention policy holds them. With
        MODEL_EXPORT_UNRELEASED_COPY_DAYS unset nothing is deleted."""
        mocker.patch.object(export_release, "_queue_copy")
        record_id = add_record(engine)
        export_release.complete_copy(record_id)
        with Session(engine) as session:
            with session.begin():
                row = session.get(models.ExportRecord, record_id)
                row.decision = export_release.DENIED
                row.reviewed_at = datetime.now(timezone.utc) - timedelta(days=400)

        export_release.expire_holds()
        export_release.sweep_unfinished_checks()
        export_release.sweep_stale_copies()
        assert export_release.delete_unreleased_copies() == 0

        assert api.deletes == []
        assert (EXPORT_BUCKET, read(engine, record_id).export_object) in api.objects

    def test_a_stale_copy_is_queued_once_more(self, api, engine, mocker):
        queued = mocker.patch.object(export_release, "_queue_copy")
        record_id = add_record(
            engine,
            created_at=datetime.now(timezone.utc) - timedelta(days=1),
        )

        assert export_release.sweep_stale_copies() == 1

        assert queued.call_args.args[0] == record_id
        assert actions(engine, record_id) == ["requeue_copy"]
        assert read(engine, record_id).decision == export.PENDING
