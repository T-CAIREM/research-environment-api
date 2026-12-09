"""Shared-bucket authorisation: who may list, write, share, revoke and delete.

Includes the cross-user cases (one user acting on another user's bucket)."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from google.api_core import exceptions as google_exceptions

from research_environment_api.modules.sharing_management import (
    access,
    entities,
    enums,
    models,
    services,
)
from research_environment_api.modules.sharing_management import exceptions
from research_environment_api.tests.helpers.fake_storage import (
    ADMIN,
    LEGACY_RW_SHAREE,
    OBJECT_ADMIN,
    OWNER,
    RO_SHAREE,
    RW_SHAREE,
    SHARING_FOLDER,
    SHARING_PROJECT_ID,
    STRANGER,
    VIEWER,
    FakeBucket,
    sharing_project,
    standard_bindings,
)


@pytest.fixture
def bucket():
    return FakeBucket(bindings=standard_bindings())


@pytest.fixture
def storage(mocker, mock_config, bucket):
    client = MagicMock()
    client.get_bucket.side_effect = lambda name: bucket
    client.bucket.side_effect = lambda name: bucket
    mock_config.google_cloud_storage_client = client
    mock_config.sharing_folder_id = SHARING_FOLDER
    return client


@pytest.fixture
def project(mocker):
    info = sharing_project()
    lookup = mocker.patch.object(access, "_lookup_project", return_value=info)
    return lookup


@pytest.fixture
def recorded_sharees(mocker):
    """Emails with an active share of the bucket in the sharing table (made by
    the owner). Tests remove emails to model revoked shares."""
    sharees = {RW_SHAREE, LEGACY_RW_SHAREE, RO_SHAREE}
    mocker.patch.object(
        access, "has_active_share", side_effect=lambda bucket, email: email in sharees
    )
    return sharees


@pytest.fixture(autouse=True)
def no_export_config(monkeypatch):
    monkeypatch.delenv("MODEL_EXPORT_BUCKET", raising=False)


@pytest.fixture
def env(storage, project, recorded_sharees):
    return storage


# --------------------------------------------------------------------------
# Role model (A10)
# --------------------------------------------------------------------------


class TestRoles:
    def test_role_mapping_grants_object_admin_for_read_write(self):
        assert (
            services.GCP_ROLE_ACCESS_MAPPING[entities.BucketPermissions.READ_WRITE]
            == enums.IamSharingRole.WRITER
        )
        assert (
            services.GCP_ROLE_ACCESS_MAPPING[entities.BucketPermissions.READ]
            == enums.IamSharingRole.USER
        )

    @pytest.mark.parametrize(
        "email, role",
        [
            (OWNER, access.BucketRole.OWNER),
            (RW_SHAREE, access.BucketRole.READ_WRITE),
            (LEGACY_RW_SHAREE, access.BucketRole.READ_WRITE),
            (RO_SHAREE, access.BucketRole.READ),
            (STRANGER, None),
        ],
    )
    def test_role_from_bindings(self, env, bucket, email, role):
        assert access.user_role(bucket, bucket.bindings, email) == role

    def test_label_alone_grants_nothing(self, env, bucket):
        bucket.bindings = [{"role": VIEWER, "members": {f"user:{RO_SHAREE}"}}]
        assert access.user_role(bucket, bucket.bindings, OWNER) is None

    def test_admin_binding_without_label_match_or_share_gives_nothing(
        self, env, bucket
    ):
        bucket.labels = {"cloud_identity_username": "someone-else"}
        assert access.user_role(bucket, bucket.bindings, OWNER) is None
        # Active sharees keep what their share gives them.
        assert (
            access.user_role(bucket, bucket.bindings, RW_SHAREE)
            == access.BucketRole.READ_WRITE
        )

    def test_active_sharee_named_by_the_label_is_not_owner(self, env, bucket):
        bucket.labels = {"cloud_identity_username": "legacy-writer"}
        assert (
            access.user_role(bucket, bucket.bindings, LEGACY_RW_SHAREE)
            == access.BucketRole.READ_WRITE
        )

    def test_project_roles_do_not_count(self, env, bucket):
        bucket.bindings = [
            {"role": "roles/storage.legacyBucketOwner", "members": {f"user:{STRANGER}"}}
        ]
        assert access.user_role(bucket, bucket.bindings, STRANGER) is None


class TestPlatformSharedBucket:
    def test_shared_bucket(self, env, bucket):
        assert access.is_platform_shared_bucket(bucket)

    def test_folder_given_with_prefix(self, env, bucket, mock_config):
        mock_config.sharing_folder_id = f"folders/{SHARING_FOLDER}"
        assert access.is_platform_shared_bucket(bucket)

    def test_bucket_without_owner_label(self, env, bucket):
        bucket.labels = {}
        assert not access.is_platform_shared_bucket(bucket)

    def test_project_in_another_folder(self, env, bucket, project):
        project.return_value = sharing_project(parent="folders/123")
        assert not access.is_platform_shared_bucket(bucket)

    def test_project_without_sharing_label(self, env, bucket, project):
        project.return_value = sharing_project(labels={})
        assert not access.is_platform_shared_bucket(bucket)

    def test_project_lookup_failure(self, env, bucket, project):
        project.return_value = None
        assert not access.is_platform_shared_bucket(bucket)

    def test_lookup_is_cached_and_failures_are_not(self, mock_config, bucket, mocker):
        access._clear_project_cache()
        client = MagicMock()
        mock_config.google_cloud_resource_client = client
        mock_config.sharing_folder_id = SHARING_FOLDER
        found = SimpleNamespace(
            project_id=SHARING_PROJECT_ID,
            parent=f"folders/{SHARING_FOLDER}",
            labels={"type": "data-sharing"},
            state=SimpleNamespace(name="ACTIVE"),
        )
        client.get_project.side_effect = [
            google_exceptions.ServiceUnavailable("x"),
            google_exceptions.NotFound("x"),
            google_exceptions.PermissionDenied("x"),
            found,
            found,
            found,
        ]
        # A failed lookup refuses as unavailable; it is not "not shared".
        with pytest.raises(exceptions.OwnershipCheckUnavailableError):
            access.is_platform_shared_bucket(bucket)
        # Not found and no permission mean "not a shared bucket"; not cached.
        assert not access.is_platform_shared_bucket(bucket)
        assert not access.is_platform_shared_bucket(bucket)
        assert access.is_platform_shared_bucket(bucket)
        assert access.is_platform_shared_bucket(bucket)
        assert client.get_project.call_count == 4
        # Kept for a few minutes only.
        moment = access.time.monotonic()
        mocker.patch.object(
            access.time,
            "monotonic",
            return_value=moment + access._PROJECT_CACHE_TTL_SECONDS + 1,
        )
        assert access.is_platform_shared_bucket(bucket)
        assert client.get_project.call_count == 5
        assert access._PROJECT_CACHE_TTL_SECONDS <= 300
        access._clear_project_cache()

    def test_projects_the_api_deletes_are_forgotten(self, mock_config, bucket):
        access._clear_project_cache()
        client = MagicMock()
        mock_config.google_cloud_resource_client = client
        mock_config.sharing_folder_id = SHARING_FOLDER
        client.get_project.return_value = SimpleNamespace(
            project_id=SHARING_PROJECT_ID,
            parent=f"folders/{SHARING_FOLDER}",
            labels={"type": "data-sharing"},
            state=SimpleNamespace(name="ACTIVE"),
        )
        assert access.is_platform_shared_bucket(bucket)
        access.forget_project(SHARING_PROJECT_ID)
        assert access.is_platform_shared_bucket(bucket)
        assert access.is_platform_shared_bucket(bucket)
        assert client.get_project.call_count == 3
        access._clear_project_cache()


# --------------------------------------------------------------------------
# Listing and writes: read-only sharees list, only writers write
# --------------------------------------------------------------------------


def _blob(name, size):
    blob = MagicMock()
    blob.name = name
    blob.size = size
    blob.generation = 1700000000000000
    blob.updated = datetime(2026, 12, 8)
    return blob


class _Listing(list):
    prefixes = {"runs/"}


class TestListing:
    @pytest.mark.parametrize("email", [OWNER, RW_SHAREE, LEGACY_RW_SHAREE, RO_SHAREE])
    def test_every_member_can_list(self, env, email):
        env.list_blobs.return_value = _Listing([_blob("model.pt", 10)])
        result = services.get_shared_bucket_content(
            entities.GetSharedBucketContent(
                bucket_name="b", subdir="", user_email=email
            )
        )
        files = [o for o in result if o.type == "file"]
        assert files[0].full_path == "model.pt"
        assert files[0].size_bytes == 10
        assert files[0].generation == 1700000000000000

    def test_stranger_cannot_list(self, env):
        with pytest.raises(exceptions.InsufficientPermissionsError):
            services.get_shared_bucket_content(
                entities.GetSharedBucketContent(
                    bucket_name="b", subdir="", user_email=STRANGER
                )
            )

    def test_listing_marks_exportable_files(self, env, monkeypatch):
        monkeypatch.setenv("MODEL_EXPORT_BUCKET", "export-bucket")
        monkeypatch.setenv("API_CALLER_ALLOWLIST_MODE", "enforce")
        monkeypatch.setenv("API_ALLOWED_CALLERS", "portal@example.org")
        monkeypatch.setenv("MODEL_EXPORT_RELEASE_MODE", "auto")
        monkeypatch.setenv("MODEL_EXPORT_CONTENT_CHECKS", "enforce")
        monkeypatch.setenv("MODEL_EXPORT_MAX_BYTES", "100")
        env.list_blobs.return_value = _Listing(
            [
                _blob("model.safetensors", 10),
                _blob("data.csv", 10),
                _blob("big.onnx", 101),
                _blob("runs/", 0),
            ]
        )
        result = services.get_shared_bucket_content(
            entities.GetSharedBucketContent(
                bucket_name="b", subdir="", user_email=RO_SHAREE
            )
        )
        flags = {o.name: (o.exportable, o.export_refusal) for o in result}
        assert flags["model.safetensors"] == (True, None)
        assert flags["data.csv"] == (False, "format_not_allowed")
        assert flags["big.onnx"] == (False, "too_large")
        assert flags["runs"] == (False, None)

    def test_listing_when_export_is_off(self, env):
        env.list_blobs.return_value = _Listing([_blob("model.pt", 10)])
        result = services.get_shared_bucket_content(
            entities.GetSharedBucketContent(
                bucket_name="b", subdir="", user_email=OWNER
            )
        )
        assert (result[0].exportable, result[0].export_refusal) == (
            False,
            "export_unavailable",
        )

    def test_not_a_shared_bucket(self, env, project):
        project.return_value = sharing_project(parent="folders/1")
        with pytest.raises(exceptions.NotASharedBucketError):
            services.get_shared_bucket_content(
                entities.GetSharedBucketContent(
                    bucket_name="b", subdir="", user_email=OWNER
                )
            )

    def test_missing_bucket(self, env):
        env.get_bucket.side_effect = google_exceptions.NotFound("gone")
        with pytest.raises(exceptions.NotFoundError):
            services.get_shared_bucket_content(
                entities.GetSharedBucketContent(
                    bucket_name="b", subdir="", user_email=OWNER
                )
            )


@pytest.mark.parametrize("error", ["NotFound", "Forbidden", "PermissionDenied"])
def test_bucket_lookup_refuses_as_not_found(storage, error):
    """A bucket that does not exist and one this service cannot read get the
    same answer: it must not say whether the name exists."""
    storage.get_bucket.side_effect = getattr(google_exceptions, error)("x")
    with pytest.raises(exceptions.NotFoundError) as refusal:
        services._get_bucket_or_not_found("b")
    assert refusal.value.message == "The bucket does not exist."
    assert (refusal.value.code, refusal.value.status) == ("not_found", 404)


def forbidden(reason=None, domain=None):
    """A 403 carrying the structured error entry object storage sends."""
    entry = {"message": "refused"}
    if reason is not None:
        entry["reason"] = reason
    if domain is not None:
        entry["domain"] = domain
    return google_exceptions.Forbidden("refused", errors=[entry])


USAGE_LIMITS = ["rateLimitExceeded", "userRateLimitExceeded", "accountDisabled"]


class TestForbiddenIsNotAlwaysAboutAccess:
    """Object storage answers 403 for its usage limits too. Those say nothing
    about the bucket, so they must not be read as "it does not exist"."""

    @pytest.mark.parametrize("reason", ["forbidden", "insufficientPermissions", None])
    def test_an_access_refusal_is_not_a_usage_limit(self, reason):
        assert access.storage_usage_limit(forbidden(reason, "global")) is False

    @pytest.mark.parametrize("reason", USAGE_LIMITS + ["storageQuotaExceeded"])
    def test_a_usage_limit_is_recognised_by_its_reason(self, reason):
        assert access.storage_usage_limit(forbidden(reason, "usageLimits")) is True

    def test_an_unknown_reason_in_the_usage_limit_domain_counts(self):
        assert access.storage_usage_limit(forbidden("somethingNew", "usageLimits"))

    def test_permission_denied_carries_no_entry_and_is_an_access_refusal(self):
        assert (
            access.storage_usage_limit(google_exceptions.PermissionDenied("x")) is False
        )

    @pytest.mark.parametrize("reason", USAGE_LIMITS)
    def test_the_bucket_lookup_refuses_a_usage_limit_as_unavailable(
        self, storage, reason
    ):
        storage.get_bucket.side_effect = forbidden(reason, "usageLimits")
        with pytest.raises(exceptions.DependencyUnavailableError) as refusal:
            services._get_bucket_or_not_found("b")
        assert refusal.value.status == 503
        assert refusal.value.code == "dependency_unavailable"

    @pytest.mark.parametrize("reason", USAGE_LIMITS)
    def test_a_usage_limit_does_not_quietly_drop_a_mount(self, env, reason):
        """The workbench request has to fail: a workbench started without a
        bucket the user asked for would not be noticed."""
        env.get_bucket.side_effect = forbidden(reason, "usageLimits")
        with pytest.raises(exceptions.DependencyUnavailableError):
            services.specify_buckets_fusing_permissions(["b"], OWNER)

    def test_an_access_refusal_still_drops_only_that_mount(self, env, bucket):
        refused = forbidden("insufficientPermissions", "global")

        def get_bucket(name):
            if name == "other":
                raise refused
            return bucket

        env.get_bucket.side_effect = get_bucket
        assert services.specify_buckets_fusing_permissions(["b", "other"], OWNER) == {
            "b": enums.BucketPermissions.READ_WRITE
        }


class TestWrites:
    @pytest.mark.parametrize("email", [OWNER, RW_SHAREE, LEGACY_RW_SHAREE])
    def test_writers_can_upload_create_and_delete(self, env, bucket, email, mocker):
        blob = MagicMock()
        bucket.blob = MagicMock(return_value=blob)
        bucket.delete_blob = MagicMock()
        services.generate_signed_url(
            entities.GenerateSignedUrl(
                filename="m.pt", size=5, bucket_name="b", user_email=email
            )
        )
        blob.generate_signed_url.assert_called_once()
        services.create_shared_bucket_directory(
            entities.CreateSharedBucketDirectory(
                bucket_name="b", parent_path="", user_email=email, directory_name="d"
            )
        )
        blob.upload_from_string.assert_called_once_with("")
        services.delete_shared_bucket_content(
            entities.DeleteSharedBucketContent(
                bucket_name="b", full_path="m.pt", user_email=email
            )
        )
        bucket.delete_blob.assert_called_once_with("m.pt")

    @pytest.mark.parametrize("email", [RO_SHAREE, STRANGER])
    def test_read_only_sharee_and_stranger_cannot_write(self, env, bucket, email):
        bucket.blob = MagicMock()
        bucket.delete_blob = MagicMock()
        with pytest.raises(exceptions.InsufficientPermissionsError):
            services.generate_signed_url(
                entities.GenerateSignedUrl(
                    filename="m.pt", size=5, bucket_name="b", user_email=email
                )
            )
        with pytest.raises(exceptions.InsufficientPermissionsError):
            services.create_shared_bucket_directory(
                entities.CreateSharedBucketDirectory(
                    bucket_name="b",
                    parent_path="",
                    user_email=email,
                    directory_name="d",
                )
            )
        with pytest.raises(exceptions.InsufficientPermissionsError):
            services.delete_shared_bucket_content(
                entities.DeleteSharedBucketContent(
                    bucket_name="b", full_path="m.pt", user_email=email
                )
            )
        bucket.blob.assert_not_called()
        bucket.delete_blob.assert_not_called()

    def test_owner_label_without_binding_cannot_write(self, env, bucket):
        """A user named by the label but holding no binding (e.g. removed by
        an operator) gets nothing: the label alone grants no access."""
        bucket.bindings = [b for b in bucket.bindings if b["role"] != ADMIN]
        with pytest.raises(exceptions.InsufficientPermissionsError):
            services.generate_signed_url(
                entities.GenerateSignedUrl(
                    filename="m.pt", size=5, bucket_name="b", user_email=OWNER
                )
            )


# --------------------------------------------------------------------------
# Share and revoke (A3, A4)
# --------------------------------------------------------------------------


def _share(accessor, permissions, sharer=OWNER, project_id=SHARING_PROJECT_ID):
    return entities.ShareBucket(
        sharer_email=sharer,
        accessor_email=accessor,
        bucket_name="b",
        project_id=project_id,
        permissions=permissions,
    )


class TestShare:
    def test_read_share_grants_viewer(self, env, bucket, mock_db_session):
        _share_table(mock_db_session, None)
        services.share_bucket_to(_share(STRANGER, enums.BucketPermissions.READ))
        assert f"user:{STRANGER}" in bucket.members_of(VIEWER)
        assert f"user:{STRANGER}" not in bucket.members_of(OBJECT_ADMIN)
        mock_db_session.add.assert_called_once()

    def test_read_write_share_grants_object_admin_not_admin(
        self, env, bucket, mock_db_session
    ):
        _share_table(mock_db_session, None)
        services.share_bucket_to(_share(STRANGER, enums.BucketPermissions.READ_WRITE))
        assert f"user:{STRANGER}" in bucket.members_of(OBJECT_ADMIN)
        assert f"user:{STRANGER}" not in bucket.members_of(ADMIN)

    def test_mode_change_replaces_the_old_role(self, env, bucket, mock_db_session):
        existing = MagicMock(spec=models.SharingData)
        _share_table(mock_db_session, existing, RO_SHAREE.upper())
        services.share_bucket_to(_share(RO_SHAREE, enums.BucketPermissions.READ_WRITE))
        assert f"user:{RO_SHAREE}" in bucket.members_of(OBJECT_ADMIN)
        assert f"user:{RO_SHAREE}" not in bucket.members_of(VIEWER)
        assert existing.state == enums.SharingState.SHARED

    def test_downgrade_of_legacy_admin_sharee_removes_admin(
        self, env, bucket, mock_db_session
    ):
        _share_table(mock_db_session, MagicMock(), LEGACY_RW_SHAREE)
        services.share_bucket_to(_share(LEGACY_RW_SHAREE, enums.BucketPermissions.READ))
        assert f"user:{LEGACY_RW_SHAREE}" not in bucket.members_of(ADMIN)
        assert f"user:{LEGACY_RW_SHAREE}" in bucket.members_of(VIEWER)
        assert f"user:{OWNER}" in bucket.members_of(ADMIN)

    @pytest.mark.parametrize(
        "sharer", [RW_SHAREE, LEGACY_RW_SHAREE, RO_SHAREE, STRANGER]
    )
    def test_only_the_owner_can_share(self, env, bucket, sharer, mock_db_session):
        with pytest.raises(exceptions.InsufficientPermissionsError):
            services.share_bucket_to(
                _share("new@example.org", enums.BucketPermissions.READ, sharer=sharer)
            )
        assert bucket.set_policies == []
        mock_db_session.add.assert_not_called()

    def test_refuses_any_other_bucket(self, env, bucket, project, mock_db_session):
        bucket.labels = {}
        with pytest.raises(exceptions.NotASharedBucketError):
            services.share_bucket_to(_share(STRANGER, enums.BucketPermissions.READ))
        assert bucket.set_policies == []

    def test_refuses_bucket_in_another_project(self, env, bucket, mock_db_session):
        with pytest.raises(exceptions.NotFoundError):
            services.share_bucket_to(
                _share(STRANGER, enums.BucketPermissions.READ, project_id="other")
            )
        assert bucket.set_policies == []

    def test_cannot_share_with_the_owner(self, env, bucket, mock_db_session):
        with pytest.raises(exceptions.CannotShareWithOwnerError):
            services.share_bucket_to(_share(OWNER, enums.BucketPermissions.READ))
        assert f"user:{OWNER}" in bucket.members_of(ADMIN)


def _revoke(accessor, sharer=OWNER):
    return entities.RevokeSharedBucketAccess(
        sharer_email=sharer, accessor_email=accessor, bucket_name="b"
    )


class TestRevoke:
    @pytest.mark.parametrize(
        "accessor, role",
        [(RW_SHAREE, OBJECT_ADMIN), (LEGACY_RW_SHAREE, ADMIN), (RO_SHAREE, VIEWER)],
    )
    def test_revoke_removes_the_role_actually_granted(
        self, env, bucket, mock_db_session, accessor, role
    ):
        row = MagicMock(spec=models.SharingData)
        _share_table(mock_db_session, row, accessor)
        services.revoke_access_to_shared_bucket(_revoke(accessor))
        assert access.granted_roles(bucket.bindings, accessor) == set()
        assert row.state == enums.SharingState.REVOKED
        assert f"user:{OWNER}" in bucket.members_of(ADMIN)

    def test_revoke_without_active_share_is_not_found(
        self, env, bucket, mock_db_session
    ):
        _share_table(mock_db_session, None)
        with pytest.raises(exceptions.NotFoundError):
            services.revoke_access_to_shared_bucket(_revoke(RO_SHAREE))
        assert bucket.set_policies == []

    @pytest.mark.parametrize(
        "sharer", [RW_SHAREE, LEGACY_RW_SHAREE, RO_SHAREE, STRANGER]
    )
    def test_only_the_owner_can_revoke(self, env, bucket, sharer, mock_db_session):
        with pytest.raises(exceptions.InsufficientPermissionsError):
            services.revoke_access_to_shared_bucket(_revoke(RO_SHAREE, sharer=sharer))
        assert bucket.set_policies == []

    def test_owner_cannot_be_revoked(self, env, bucket, mock_db_session):
        with pytest.raises(exceptions.CannotShareWithOwnerError):
            services.revoke_access_to_shared_bucket(_revoke(OWNER))
        assert f"user:{OWNER}" in bucket.members_of(ADMIN)


# --------------------------------------------------------------------------
# Create, delete, detail, workbench mounts
# --------------------------------------------------------------------------


class TestCreateAndDelete:
    def test_new_buckets_use_iam_only_and_are_never_public(self, mocker, mock_config):
        client = MagicMock()
        new_bucket = MagicMock()
        new_bucket.labels = {}
        client.bucket.return_value = new_bucket
        mock_config.google_cloud_storage_client = client
        mock_config.gcp_cors_allowed_origins = "https://example.org"
        add_iam = mocker.patch.object(services, "_add_iam_permissions")

        services.create_shared_bucket(
            entities.SharedBucketCreation(
                user_defined_bucket_name="test-bucket",
                region=entities.Region.US_CENTRAL,
                workspace_project_id=SHARING_PROJECT_ID,
                user_email=OWNER,
            )
        )

        assert new_bucket.iam_configuration.uniform_bucket_level_access_enabled is True
        assert new_bucket.iam_configuration.public_access_prevention == "enforced"
        assert new_bucket.labels["cloud_identity_username"] == "owner"
        assert new_bucket.cors[0]["method"] == ["PUT", "OPTIONS"]
        client.create_bucket.assert_called_once()
        add_iam.assert_called_once_with(new_bucket, OWNER, enums.IamSharingRole.ADMIN)

    def test_delete_marks_shares_revoked(self, env, bucket, mock_db_session):
        rows = [MagicMock(spec=models.SharingData), MagicMock(spec=models.SharingData)]
        mock_db_session.query.return_value.filter_by.return_value.all.return_value = (
            rows
        )
        services.delete_shared_bucket(
            entities.SharedBucketDeletion(bucket_name="b", user_email=OWNER)
        )
        assert bucket.deleted
        assert all(row.state == enums.SharingState.REVOKED for row in rows)

    def test_delete_without_user_email_still_works(self, env, bucket, mock_db_session):
        mock_db_session.query.return_value.filter_by.return_value.all.return_value = []
        services.delete_shared_bucket(entities.SharedBucketDeletion(bucket_name="b"))
        assert bucket.deleted

    @pytest.mark.parametrize("email", [RW_SHAREE, RO_SHAREE, STRANGER])
    def test_only_the_owner_can_delete(self, env, bucket, email, mock_db_session):
        with pytest.raises(exceptions.InsufficientPermissionsError):
            services.delete_shared_bucket(
                entities.SharedBucketDeletion(bucket_name="b", user_email=email)
            )
        assert not bucket.deleted

    def test_delete_refuses_any_other_bucket(
        self, env, bucket, project, mock_db_session
    ):
        project.return_value = sharing_project(parent="folders/1")
        with pytest.raises(exceptions.NotASharedBucketError):
            services.delete_shared_bucket(
                entities.SharedBucketDeletion(bucket_name="b")
            )
        assert not bucket.deleted


class TestDetailAndMounts:
    @pytest.mark.parametrize(
        "email, is_owner, is_admin",
        [
            (OWNER, True, True),
            (RW_SHAREE, False, True),
            (LEGACY_RW_SHAREE, False, True),
            (RO_SHAREE, False, False),
        ],
    )
    def test_bucket_detail_flags(self, env, email, is_owner, is_admin):
        detail = services.get_bucket(
            entities.GetSharedBucket(bucket_name="b", user_email=email)
        )
        assert (detail.is_owner, detail.is_admin) == (is_owner, is_admin)

    def test_bucket_detail_for_stranger_is_empty(self, env):
        assert (
            services.get_bucket(
                entities.GetSharedBucket(bucket_name="b", user_email=STRANGER)
            )
            is None
        )

    @pytest.mark.parametrize(
        "email, mode",
        [
            (OWNER, enums.BucketPermissions.READ_WRITE),
            (RW_SHAREE, enums.BucketPermissions.READ_WRITE),
            (LEGACY_RW_SHAREE, enums.BucketPermissions.READ_WRITE),
            (RO_SHAREE, enums.BucketPermissions.READ),
        ],
    )
    def test_workbench_mount_modes(self, env, email, mode):
        assert services.specify_buckets_fusing_permissions(["b", ""], email) == {
            "b": mode
        }

    def test_no_mount_for_strangers_or_other_buckets(self, env, project):
        assert services.specify_buckets_fusing_permissions(["b"], STRANGER) == {}
        project.return_value = sharing_project(parent="folders/1")
        assert services.specify_buckets_fusing_permissions(["b"], OWNER) == {}

    @pytest.mark.parametrize("error", ["NotFound", "Forbidden", "PermissionDenied"])
    def test_no_mount_for_a_bucket_that_cannot_be_read(self, env, bucket, error):
        """A name this service cannot find or cannot read is left out of the
        mounts; the other requested buckets are still mounted."""
        refused = getattr(google_exceptions, error)("x")

        def get_bucket(name):
            if name == "other":
                raise refused
            return bucket

        env.get_bucket.side_effect = get_bucket
        assert services.specify_buckets_fusing_permissions(["b", "other"], OWNER) == {
            "b": enums.BucketPermissions.READ_WRITE
        }
        assert services.specify_buckets_fusing_permissions(["other"], OWNER) == {}

    def test_list_accessible_buckets_in_project(self, env, bucket):
        unlabelled = FakeBucket(name="other", labels={}, bindings=standard_bindings())
        env.list_buckets.return_value = [bucket, unlabelled]
        result = services.list_accessible_buckets_in_project(
            gcp_project_id=SHARING_PROJECT_ID, username="reader", caller_email=RO_SHAREE
        )
        assert [(b.bucket_name, b.is_owner, b.is_admin) for b in result] == [
            (bucket.name, False, False)
        ]


def _share_table(mock_db_session, row, accessor=None):
    """The share table holds ``row`` (or nothing for None) for the bucket,
    with ``accessor`` as its sharee."""
    rows = [] if row is None else [row]
    if row is not None:
        row.accessor_email = accessor
    mock_db_session.query.return_value.filter_by.return_value = rows
    return rows


def _share_rows(mock_db_session, *sharers, accessor=OWNER):
    """Active share rows of the bucket: (sharer, sharee) pairs."""
    rows = [(sharer, accessor) for sharer in sharers]
    mock_db_session.query.return_value.filter_by.return_value.all.return_value = rows
    return mock_db_session.query.return_value.filter_by


def test_active_share_lookup_reads_only_active_rows(mock_db_session):
    filter_by = _share_rows(mock_db_session)
    assert access.has_active_share("b", RW_SHAREE) is False
    filter_by.assert_called_once_with(bucket_name="b", state=enums.SharingState.SHARED)


@pytest.mark.parametrize(
    "sharee, asked, active",
    [
        (RW_SHAREE, RW_SHAREE, True),
        (RW_SHAREE.upper(), RW_SHAREE, True),
        (f" {RW_SHAREE} ", RW_SHAREE.title(), True),
        (RW_SHAREE, "writer@other.example", False),
        ("writer@other.example", RW_SHAREE, False),
        ("writer@other.example", "Writer@Other.Example", True),
    ],
)
def test_share_rows_match_by_identity(mock_db_session, sharee, asked, active):
    _share_rows(mock_db_session, OWNER, accessor=sharee)
    assert access.has_active_share("b", asked) is active


def test_share_table_failure_is_unavailable(mocker, mock_config):
    mocker.patch.object(access.app, "database_session", side_effect=RuntimeError)
    with pytest.raises(exceptions.OwnershipCheckUnavailableError):
        access.has_active_share("b", RW_SHAREE)


def test_self_share_rows_are_ignored(mock_db_session):
    _share_rows(mock_db_session, OWNER.upper())
    assert access.has_active_share("b", OWNER) is False
    _share_rows(mock_db_session, OWNER, "someone@example.org")
    assert access.has_active_share("b", OWNER) is True


class TestShareRowRules:
    """Write roles count only with an active share; self-shares never count."""

    def test_revoked_legacy_admin_sharee_has_no_access(
        self, env, bucket, recorded_sharees
    ):
        recorded_sharees.discard(LEGACY_RW_SHAREE)
        assert access.user_role(bucket, bucket.bindings, LEGACY_RW_SHAREE) is None
        with pytest.raises(exceptions.InsufficientPermissionsError):
            services.generate_signed_url(
                entities.GenerateSignedUrl(
                    filename="m.pt",
                    size=5,
                    bucket_name="b",
                    user_email=LEGACY_RW_SHAREE,
                )
            )
        with pytest.raises(exceptions.InsufficientPermissionsError):
            services.get_shared_bucket_content(
                entities.GetSharedBucketContent(
                    bucket_name="b", subdir="", user_email=LEGACY_RW_SHAREE
                )
            )

    def test_object_admin_without_active_share_has_no_access(
        self, env, bucket, recorded_sharees
    ):
        recorded_sharees.discard(RW_SHAREE)
        assert access.user_role(bucket, bucket.bindings, RW_SHAREE) is None

    def test_write_role_with_read_mode_share_is_read(self, env, bucket):
        bucket.bindings.append(
            {"role": VIEWER, "members": {f"user:{LEGACY_RW_SHAREE}"}}
        )
        assert (
            access.user_role(bucket, bucket.bindings, LEGACY_RW_SHAREE)
            == access.BucketRole.READ
        )

    def test_owner_with_a_self_share_row_stays_owner(
        self, storage, project, bucket, mock_db_session
    ):
        _share_rows(mock_db_session, OWNER)
        assert (
            access.user_role(bucket, bucket.bindings, OWNER) == access.BucketRole.OWNER
        )
