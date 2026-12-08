import string

from marshmallow import Schema, fields, validate

from research_environment_api.modules.workbench_management.entities import (
    Region,
)

from research_environment_api.modules.sharing_management.enums import BucketPermissions


class SharedBucketCreationRequest(Schema):
    region = fields.Enum(Region, by_value=True, required=True)
    workspace_project_id = fields.Str(required=True)
    user_email = fields.Str(required=True, validate=validate.Email())
    user_defined_bucket_name = fields.Str(
        required=True,
        validate=[
            validate.ContainsOnly(string.ascii_lowercase + string.digits + "-_"),
            validate.Length(min=1, max=32),
        ],
    )


class SharedBucketDeletionRequest(Schema):
    bucket_name = fields.Str(required=True)
    # Optional for compatibility; when given, the user must own the bucket.
    user_email = fields.Str(validate=validate.Email())


class ShareBucketRequest(Schema):
    sharer_email = fields.Str(required=True)
    project_id = fields.Str(required=True)
    accessor_email = fields.Str(required=True)
    bucket_name = fields.Str(required=True)
    permissions = fields.Enum(BucketPermissions, required=True, by_value=True)


class RevokeSharedBucketAccessRequest(Schema):
    sharer_email = fields.Str(required=True)
    accessor_email = fields.Str(required=True)
    bucket_name = fields.Str(required=True)


class SharedBucket(Schema):
    bucket_name = fields.Str(required=True)
    is_owner = fields.Bool(required=True)
    is_admin = fields.Bool(required=True)


class GetSharedBucketRequest(Schema):
    bucket_name = fields.Str(required=True)
    user_email = fields.Str(required=True, validate=validate.Email())


class SignedUrlGenerationRequest(Schema):
    filename = fields.Str(required=True)
    size = fields.Int(
        required=True, validate=validate.Range(min=0, min_inclusive=False)
    )
    bucket_name = fields.Str(required=True)
    user_email = fields.Str(required=True, validate=validate.Email())


class GetSharedBucketContentRequest(Schema):
    bucket_name = fields.Str(required=True)
    subdir = fields.Str(required=True)
    user_email = fields.Str(required=True, validate=validate.Email())


class CreateSharedBucketDirectoryRequest(Schema):
    bucket_name = fields.Str(required=True)
    parent_path = fields.Str(
        required=True,
        validate=validate.Regexp(regex=".*/$|^$", error="Not a directory"),
    )
    directory_name = fields.Str(required=True)
    user_email = fields.Str(required=True, validate=validate.Email())


class DeleteSharedBucketContentRequest(Schema):
    bucket_name = fields.Str(required=True)
    full_path = fields.Str(required=True)
    user_email = fields.Str(required=True, validate=validate.Email())


class SharedBucketObject(Schema):
    type = fields.Str(required=True)
    name = fields.Str(required=True)
    full_path = fields.Str(required=True)
    size = fields.Str()
    modification_time = fields.Str()
    size_bytes = fields.Int()
    generation = fields.Int()
    exportable = fields.Bool(required=True)
    export_refusal = fields.Str(allow_none=True)


class ExportSharedBucketObjectRequest(Schema):
    bucket_name = fields.Str(required=True)
    full_path = fields.Str(required=True, validate=validate.Length(min=1))
    user_email = fields.Str(required=True, validate=validate.Email())
    generation = fields.Int(load_default=None, allow_none=True)


class ExportSharedBucketObjectResponse(Schema):
    export_id = fields.Str(required=True)
    signed_url = fields.Str(required=True)
    expires_at = fields.Str(required=True)
    expires_in = fields.Int(required=True)
    filename = fields.Str(required=True)
    size = fields.Int(required=True)
    format = fields.Str(required=True)
    crc32c = fields.Str(allow_none=True)
    md5_hash = fields.Str(allow_none=True)


class ExportSettings(Schema):
    enabled = fields.Bool(required=True)
    allowed_extensions = fields.List(fields.Str(), required=True)
    max_bytes = fields.Int(required=True)
    link_expiry_seconds = fields.Int(required=True)
