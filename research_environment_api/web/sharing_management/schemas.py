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
    state = fields.Str()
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
    # File types a client that knows only this field may offer: the types an
    # automatic content check covers. Its meaning never widens.
    allowed_extensions = fields.List(fields.Str(), required=True)
    # The same list under the name that says what it is. A client reading it
    # can tell a file an automatic check covers from one it does not.
    checked_extensions = fields.List(fields.Str(), required=True)
    # Whether every file type is accepted, those no automatic check covers
    # included. Such a file is held for a staff decision, never released on a
    # check. A client that does not know this field offers only
    # allowed_extensions, which is correct though narrower.
    every_type_accepted = fields.Bool(required=True)
    max_bytes = fields.Int(required=True)
    link_expiry_seconds = fields.Int(required=True)
    release_mode = fields.Str(allow_none=True)


class ExportRequestView(Schema):
    """An export request as its requester sees it."""

    export_id = fields.Str(required=True)
    state = fields.Str(required=True)
    code = fields.Str()
    filename = fields.Str()
    bucket_name = fields.Str()
    object_name = fields.Str()
    size = fields.Int(allow_none=True)
    format = fields.Str(allow_none=True)
    requested_at = fields.Str(allow_none=True)
    hold_expires_at = fields.Str(allow_none=True)
    reviewed_at = fields.Str(allow_none=True)
    # Links can be obtained until then; a link issued before it works for
    # its own lifetime, which can end after it.
    link_window_ends_at = fields.Str(allow_none=True)
    deny_reason = fields.Str(allow_none=True)
    deny_note = fields.Str(allow_none=True)
    # For state expired: unreviewed (nobody reviewed it in time) or
    # link_window (released, and the time to obtain links has ended).
    expired_reason = fields.Str(allow_none=True)
    error = fields.Str(allow_none=True)


class ExportRequestList(Schema):
    exports = fields.List(fields.Nested(ExportRequestView), required=True)


class ExportLinkRequest(Schema):
    user_email = fields.Str(required=True, validate=validate.Email())


class ExportAction(Schema):
    action = fields.Str()
    actor = fields.Str()
    at = fields.Str(allow_none=True)
    deny_reason = fields.Str(allow_none=True)
    note = fields.Str(allow_none=True)


class ExportReviewView(ExportRequestView):
    """An export request as a reviewer sees it."""

    user_email = fields.Str()
    workspace_project_number = fields.Str(allow_none=True)
    object_generation = fields.Int(allow_none=True)
    crc32c = fields.Str(allow_none=True)
    md5_hash = fields.Str(allow_none=True)
    check = fields.Dict(allow_none=True)
    check_summary = fields.Dict(allow_none=True)
    history = fields.Dict()
    reviewed_by = fields.Str(allow_none=True)
    review_note = fields.Str(allow_none=True)
    # When the request entered its state; the review queue is ordered by it.
    state_changed_at = fields.Str(allow_none=True)
    actions = fields.List(fields.Nested(ExportAction))


class ExportReviewList(Schema):
    exports = fields.List(fields.Nested(ExportReviewView), required=True)
    total = fields.Int(required=True)
    next_cursor = fields.Str(allow_none=True)


NOTE_MAX_LENGTH = 1000


class ExportStaffRequest(Schema):
    staff_email = fields.Str(required=True, validate=validate.Email())


class ExportReviewRequest(ExportStaffRequest):
    note = fields.Str(
        load_default=None,
        allow_none=True,
        validate=validate.Length(max=NOTE_MAX_LENGTH),
    )


class ExportDenyRequest(ExportReviewRequest):
    deny_reason = fields.Str(required=True)
    requester_note = fields.Str(
        load_default=None,
        allow_none=True,
        validate=validate.Length(max=NOTE_MAX_LENGTH),
    )


class ExportInspectRequest(ExportStaffRequest):
    pass


class ExportInspectResponse(Schema):
    signed_url = fields.Str(required=True)
    expires_at = fields.Str(required=True)
    expires_in = fields.Int(required=True)
