from research_environment_api.modules.app import app
from research_environment_api.modules.identities import same_identity
from research_environment_api.modules.logger import logger
from research_environment_api.modules.sharing_management import (
    access,
    entities,
    enums,
    models,
)
from research_environment_api.modules.sharing_management.exceptions import (
    CannotShareWithOwnerError,
    DependencyUnavailableError,
    InsufficientPermissionsError,
    NotASharedBucketError,
    NotFoundError,
)

from typing import Iterable, Optional

from google.api_core import exceptions as google_exceptions
from google.cloud.storage import Bucket as GCPBucket


__all__ = [
    "InsufficientPermissionsError",
    "NotASharedBucketError",
    "NotFoundError",
]


GCP_ROLE_ACCESS_MAPPING = {
    entities.BucketPermissions.READ_WRITE: enums.IamSharingRole.WRITER,
    entities.BucketPermissions.READ: enums.IamSharingRole.USER,
}

# Every role a sharee may hold, including the storage.admin that read-write
# shares were granted before WRITER was used. Revoking removes all of them.
SHAREE_ROLES = (
    enums.IamSharingRole.ADMIN,
    enums.IamSharingRole.WRITER,
    enums.IamSharingRole.USER,
)


def _get_bucket_or_not_found(bucket_name: str) -> GCPBucket:
    storage_client = app.config.google_cloud_storage_client
    try:
        return storage_client.get_bucket(bucket_name)
    except google_exceptions.NotFound:
        raise NotFoundError("The bucket does not exist.")
    # A bucket this service cannot read is not one of its shared buckets, and
    # the answer must not say whether the name exists: refused as not found.
    # Forbidden covers PermissionDenied, which subclasses it; a 403 that is
    # one of object storage's usage limits is not an answer about the bucket.
    except google_exceptions.Forbidden as error:
        if access.storage_usage_limit(error):
            raise DependencyUnavailableError(detail="storage usage limit")
        raise NotFoundError("The bucket does not exist.")


def _authorize(
    bucket_name: str, user_email: str, allowed_roles: Iterable[access.BucketRole]
) -> tuple[GCPBucket, access.BucketRole]:
    """Load a platform shared bucket and check the user's role on it.

    Raises NotFoundError, NotASharedBucketError or InsufficientPermissionsError.
    """
    bucket = _get_bucket_or_not_found(bucket_name)
    if not access.is_platform_shared_bucket(bucket):
        raise NotASharedBucketError
    role = access.user_role(bucket, access.bucket_bindings(bucket), user_email)
    if role is None or role not in set(allowed_roles):
        raise InsufficientPermissionsError
    return bucket, role


ANY_ROLE = (
    access.BucketRole.OWNER,
    access.BucketRole.READ_WRITE,
    access.BucketRole.READ,
)


def list_accessible_buckets_in_project(
    gcp_project_id: str, username: str, caller_email: str
) -> Iterable[entities.SharedBucket]:
    storage_client = app.config.google_cloud_storage_client
    buckets = storage_client.list_buckets(project=gcp_project_id)
    shared_buckets = []
    for bucket in buckets:
        # The project comes from the sharing-folder listing; buckets in it
        # without the owner label were not created by the platform.
        if not (bucket.labels or {}).get(access.OWNER_LABEL):
            continue
        role = access.user_role(bucket, access.bucket_bindings(bucket), caller_email)
        if role is None:
            continue
        shared_buckets.append(entities.SharedBucket.from_role(bucket, role))
    return shared_buckets


def create_shared_bucket(shared_bucket_creation: entities.SharedBucketCreation):
    storage_client = app.config.google_cloud_storage_client
    bucket = storage_client.bucket(shared_bucket_creation.bucket_name)
    bucket.storage_class = shared_bucket_creation.storage_class
    bucket.cors = [
        {
            "maxAgeSeconds": 3600,
            "method": ["PUT", "OPTIONS"],
            "origin": [app.config.gcp_cors_allowed_origins],
            "responseHeader": [
                "Content-Type",
                "Access-Control-Allow-Origin",
                "X-Upload-Content-Length",
                "x-goog-resumable",
            ],
        }
    ]
    # Access is managed by bucket IAM only: no object ACLs, never public.
    bucket.iam_configuration.uniform_bucket_level_access_enabled = True
    bucket.iam_configuration.public_access_prevention = "enforced"

    labels = bucket.labels.copy()
    labels[access.OWNER_LABEL] = shared_bucket_creation.username
    bucket.labels = labels

    storage_client.create_bucket(
        bucket,
        location=shared_bucket_creation.region.value.upper(),
        project=shared_bucket_creation.workspace_project_id,
    )
    _add_iam_permissions(
        bucket, shared_bucket_creation.user_email, enums.IamSharingRole.ADMIN
    )


def delete_shared_bucket(shared_bucket_deletion: entities.SharedBucketDeletion):
    bucket = _get_bucket_or_not_found(shared_bucket_deletion.bucket_name)
    if not access.is_platform_shared_bucket(bucket):
        raise NotASharedBucketError
    if shared_bucket_deletion.user_email is not None:
        role = access.user_role(
            bucket, access.bucket_bindings(bucket), shared_bucket_deletion.user_email
        )
        if role != access.BucketRole.OWNER:
            raise InsufficientPermissionsError
    with app.database_session() as session:
        with session.begin():
            sharing_metadata = (
                session.query(models.SharingData)
                .filter_by(bucket_name=shared_bucket_deletion.bucket_name)
                .all()
            )

            bucket.delete(force=True)
            for bucket_metadata in sharing_metadata:
                bucket_metadata.state = enums.SharingState.REVOKED


def share_bucket_to(share_bucket: entities.ShareBucket):
    bucket, _ = _authorize(
        share_bucket.bucket_name, share_bucket.sharer_email, [access.BucketRole.OWNER]
    )
    project_id = access.bucket_project_id(bucket)
    if project_id and project_id != share_bucket.project_id:
        raise NotFoundError("The bucket is not in the given shared workspace.")
    if same_identity(share_bucket.accessor_email, share_bucket.sharer_email):
        raise CannotShareWithOwnerError

    granted_role = GCP_ROLE_ACCESS_MAPPING[share_bucket.permissions]
    with app.database_session() as session:
        with session.begin():
            sharing_metadata = next(
                (
                    row
                    for row in session.query(models.SharingData).filter_by(
                        bucket_name=share_bucket.bucket_name
                    )
                    if same_identity(row.accessor_email, share_bucket.accessor_email)
                ),
                None,
            )
            if sharing_metadata:
                sharing_metadata.state = enums.SharingState.SHARED
            else:
                sharing_metadata = models.SharingData(
                    sharer_email=share_bucket.sharer_email,
                    accessor_email=share_bucket.accessor_email,
                    bucket_name=share_bucket.bucket_name,
                    project_id=share_bucket.project_id,
                    state=enums.SharingState.SHARED,
                )

                session.add(sharing_metadata)
            # One write: drop any other sharee role (a mode change, or a legacy
            # storage.admin) and grant the role for the requested mode.
            _set_sharee_role(bucket, share_bucket.accessor_email, granted_role)


def revoke_access_to_shared_bucket(
    revoke_shared_bucket_access: entities.RevokeSharedBucketAccess,
):
    bucket, _ = _authorize(
        revoke_shared_bucket_access.bucket_name,
        revoke_shared_bucket_access.sharer_email,
        [access.BucketRole.OWNER],
    )
    if same_identity(
        revoke_shared_bucket_access.accessor_email,
        revoke_shared_bucket_access.sharer_email,
    ):
        raise CannotShareWithOwnerError
    with app.database_session() as session:
        with session.begin():
            sharing_metadata = next(
                (
                    row
                    for row in session.query(models.SharingData).filter_by(
                        bucket_name=revoke_shared_bucket_access.bucket_name,
                        state=enums.SharingState.SHARED,
                    )
                    if same_identity(
                        row.accessor_email, revoke_shared_bucket_access.accessor_email
                    )
                ),
                None,
            )
            if sharing_metadata is None:
                raise NotFoundError("There is no active share for this user.")

            # Remove every sharee role the user holds, whichever was granted.
            _set_sharee_role(bucket, revoke_shared_bucket_access.accessor_email, None)
            sharing_metadata.state = enums.SharingState.REVOKED


def generate_signed_url(generate_signed_url_entity: entities.GenerateSignedUrl):
    bucket, _ = _authorize(
        generate_signed_url_entity.bucket_name,
        generate_signed_url_entity.user_email,
        access.WRITE_ROLES,
    )
    blob = bucket.blob(generate_signed_url_entity.filename.strip("/"))
    signed_url = blob.generate_signed_url(
        api_access_endpoint="https://storage.googleapis.com",
        expiration=int(app.config.gcp_signed_url_expiration_time),
        method="PUT",
        headers={"X-Upload-Content-Length": str(generate_signed_url_entity.size)},
        version="v4",
    )

    return signed_url


def get_shared_bucket_content(
    get_shared_bucket_content_entity: entities.GetSharedBucketContent,
) -> Iterable[entities.SharedBucketObject]:
    # Imported here: the export module imports this one.
    from research_environment_api.modules.sharing_management import export

    _authorize(
        get_shared_bucket_content_entity.bucket_name,
        get_shared_bucket_content_entity.user_email,
        ANY_ROLE,
    )
    storage_client = app.config.google_cloud_storage_client

    bucket_blobs = storage_client.list_blobs(
        get_shared_bucket_content_entity.bucket_name,
        prefix=get_shared_bucket_content_entity.subdir,
        delimiter="/",
    )

    files = []
    for blob in bucket_blobs:
        if blob.size == 0:
            continue
        exportable, export_refusal = export.quick_exportability(blob.name, blob.size)
        files.append(
            entities.SharedBucketObject(
                type=entities.BucketObjectType(entities.BucketObjectType.FILE),
                name=blob.name.split("/")[-1],
                size=_readable_size(blob.size),
                modification_time=blob.updated.strftime("%Y-%m-%d"),
                full_path=blob.name,
                size_bytes=blob.size,
                generation=blob.generation,
                exportable=exportable,
                export_refusal=export_refusal,
            )
        )

    directories = [
        entities.SharedBucketObject(
            type=entities.BucketObjectType(entities.BucketObjectType.DIRECTORY),
            name=prefix.split("/")[-2],
            full_path=prefix,
            exportable=False,
        )
        for prefix in bucket_blobs.prefixes
    ]
    return files + directories


def create_shared_bucket_directory(
    create_shared_bucket_directory_entity: entities.CreateSharedBucketDirectory,
):
    bucket, _ = _authorize(
        create_shared_bucket_directory_entity.bucket_name,
        create_shared_bucket_directory_entity.user_email,
        access.WRITE_ROLES,
    )
    blob = bucket.blob(create_shared_bucket_directory_entity.directory_path)
    blob.upload_from_string("")


def delete_shared_bucket_content(
    delete_shared_bucket_content_entity: entities.DeleteSharedBucketContent,
):
    bucket, _ = _authorize(
        delete_shared_bucket_content_entity.bucket_name,
        delete_shared_bucket_content_entity.user_email,
        access.WRITE_ROLES,
    )
    storage_client = app.config.google_cloud_storage_client
    if delete_shared_bucket_content_entity.full_path.endswith("/"):
        blobs = storage_client.list_blobs(
            delete_shared_bucket_content_entity.bucket_name,
            prefix=delete_shared_bucket_content_entity.full_path,
        )
        bucket.delete_blobs(list(blobs))
    else:
        bucket.delete_blob(delete_shared_bucket_content_entity.full_path)


def specify_buckets_fusing_permissions(bucket_list: list[str], caller_email: str):
    return {
        bucket: permissions
        for bucket in bucket_list
        if bucket
        and (permissions := _specify_bucket_fusing_permissions(bucket, caller_email))
    }


def get_bucket(
    get_bucket_entity: entities.GetSharedBucket,
) -> Optional[entities.SharedBucket]:
    bucket = _get_bucket_or_not_found(get_bucket_entity.bucket_name)
    if not access.is_platform_shared_bucket(bucket):
        return None
    role = access.user_role(
        bucket, access.bucket_bindings(bucket), get_bucket_entity.user_email
    )
    if role is None:
        return None

    return entities.SharedBucket.from_role(bucket, role)


def _specify_bucket_fusing_permissions(
    bucket_name: str, caller_email: str
) -> Optional[enums.BucketPermissions]:
    """The mount mode for a workbench: read_write for the owner and read-write
    sharees, read for read-only sharees, nothing for any other bucket."""
    storage_client = app.config.google_cloud_storage_client
    try:
        bucket = storage_client.get_bucket(bucket_name)
    # A bucket this service cannot find, or may not read, is not one of its
    # shared buckets: it is left out of the mounts rather than failing the
    # whole request. Forbidden covers PermissionDenied, which subclasses it.
    except google_exceptions.NotFound:
        logger.warning("Not mounting %s: the bucket does not exist", bucket_name)
        return None
    except google_exceptions.Forbidden as error:
        # One of object storage's usage limits is not an answer about the
        # bucket, so the request has to fail and be retried: a workbench
        # started without a bucket that was asked for would not be noticed.
        if access.storage_usage_limit(error):
            raise DependencyUnavailableError(detail="storage usage limit")
        logger.warning("Not mounting %s: the bucket could not be read", bucket_name)
        return None
    if not access.is_platform_shared_bucket(bucket):
        logger.warning("Not mounting %s: not a shared bucket", bucket_name)
        return None
    role = access.user_role(bucket, access.bucket_bindings(bucket), caller_email)
    if role in access.WRITE_ROLES:
        return enums.BucketPermissions.READ_WRITE
    if role == access.BucketRole.READ:
        return enums.BucketPermissions.READ
    return None


def _readable_size(num, suffix="B"):
    for unit in ["", "K", "M", "G", "T", "P", "E", "Z"]:
        if abs(num) < 1024:
            readsize = "{0:g}".format(num)

            if "." not in readsize:
                return readsize + " " + unit + suffix
            else:
                return "{:3.1f} {:s}{:s}".format(num, unit, suffix)

        num /= 1024.0
    return "{:.1f}{:s}{:s}".format(num, "Y", suffix)


def _add_iam_permissions(
    bucket: GCPBucket, user_email: str, role: enums.IamSharingRole
):
    policy = bucket.get_iam_policy(requested_policy_version=3)
    user_binding = _get_storage_user_binding_role(policy, role)
    if not user_binding:
        policy.bindings.append({"role": role.value, "members": {f"user:{user_email}"}})
        bucket.set_iam_policy(policy)
        return

    user_member = f"user:{user_email}"
    if user_member not in user_binding["members"]:
        user_binding["members"].add(user_member)
        bucket.set_iam_policy(policy)
        return


def _set_sharee_role(
    bucket: GCPBucket, user_email: str, role: Optional[enums.IamSharingRole]
):
    """Make ``role`` the only sharee role ``user_email`` holds on the bucket
    (``None`` removes all of them), in one read-modify-write of the policy.
    The policy's etag makes a concurrent change fail instead of being lost."""
    policy = bucket.get_iam_policy(requested_policy_version=3)
    member = f"user:{user_email}"
    changed = False
    for binding in policy.bindings:
        if binding["role"] not in SHAREE_ROLES or binding["role"] == role:
            continue
        if member in binding["members"]:
            binding["members"].discard(member)
            changed = True
    if role is not None:
        binding = _get_storage_user_binding_role(policy, role)
        if binding is None:
            policy.bindings.append({"role": role.value, "members": {member}})
            changed = True
        elif member not in binding["members"]:
            binding["members"].add(member)
            changed = True
    # Drop bindings left without members: IAM rejects empty bindings.
    policy.bindings = [b for b in policy.bindings if b["members"]]
    if changed:
        bucket.set_iam_policy(policy)


def _remove_iam_permissions(
    bucket: GCPBucket, user_email: str, role: enums.IamSharingRole
):
    policy = bucket.get_iam_policy(requested_policy_version=3)

    user_binding = _get_storage_user_binding_role(policy, role)
    if not user_binding:
        return

    user_member = f"user:{user_email}"
    if user_member not in user_binding["members"]:
        return
    user_binding["members"].discard(user_member)
    bucket.set_iam_policy(policy)


def _get_storage_user_binding_role(policy, role: str):
    return next(
        filter(
            lambda binding: binding["role"] == role,
            policy.bindings,
        ),
        None,
    )
