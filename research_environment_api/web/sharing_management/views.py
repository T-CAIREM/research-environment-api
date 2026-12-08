from flask import g, request

from research_environment_api.modules.sharing_management import (
    entities,
    export,
    export_release,
    services,
)
from research_environment_api.web.sharing_management import (
    sharing_management_bp,
    schemas,
)
from research_environment_api.modules.workspace_management import ownership
from research_environment_api.web.decorators import validate_token


@sharing_management_bp.post("/bucket/create")
@validate_token
def create_shared_bucket():
    """Creates shared bucket.
    ---
    post:
      tags:
        - sharing_management
      description: Creates the specified shared workspace.
      requestBody:
        content:
          application/json:
            schema: SharedBucketCreationRequest
      responses:
        200:
          description: Returns an empty object.
          content:
            application/json:
              schema:
    """
    body = request.get_json()
    shared_bucket_creation_request = schemas.SharedBucketCreationRequest().load(body)
    ownership.require_shared_workspace_owner(
        shared_bucket_creation_request["workspace_project_id"],
        shared_bucket_creation_request["user_email"],
    )
    shared_bucket_creation_entity = entities.SharedBucketCreation(
        **shared_bucket_creation_request
    )

    services.create_shared_bucket(shared_bucket_creation_entity)

    return {}, 201


@sharing_management_bp.delete("/bucket/delete")
@validate_token
def delete_shared_bucket():
    """Deletes shared bucket.
    ---
    delete:
      tags:
        - sharing_management
      description: Deletes the specified shared bucket.
      requestBody:
        content:
          application/json:
            schema: SharedBucketDeletionRequest
      responses:
        200:
          description: Returns an empty object.
          content:
            application/json:
              schema:
    """
    body = request.get_json()
    shared_bucket_deletion_request = schemas.SharedBucketDeletionRequest().load(body)
    ownership.require_acting_user(
        shared_bucket_deletion_request.get("user_email"), "Bucket deletion"
    )
    shared_bucket_deletion_entity = entities.SharedBucketDeletion(
        **shared_bucket_deletion_request
    )

    services.delete_shared_bucket(shared_bucket_deletion_entity)

    return {}, 200


@sharing_management_bp.post("/bucket/share")
@validate_token
def share_bucket():
    """Shares bucket.
    ---
    post:
      tags:
        - sharing_management
      description: Shares a bucket.
      requestBody:
        content:
          application/json:
            schema: ShareBucketRequest
      responses:
        200:
          description: Returns an empty object.
          content:
            application/json:
              schema:
    """
    body = request.get_json()
    share_bucket_request = schemas.ShareBucketRequest().load(body)
    share_bucket_entity = entities.ShareBucket(**share_bucket_request)

    services.share_bucket_to(share_bucket_entity)

    return {}, 200


@sharing_management_bp.post("/bucket/revoke_access")
@validate_token
def revoke_access_to_shared_bucket():
    """Revokes a user's access to shared bucket.
    ---
    post:
      tags:
        - sharing_management
      description: Revokes a user's access to shared bucket.
      requestBody:
        content:
          application/json:
            schema: RevokeSharedBucketAccessRequest
      responses:
        200:
          description: Returns an empty object.
          content:
            application/json:
              schema:
    """
    body = request.get_json()
    revoke_shared_bucket_access_request = (
        schemas.RevokeSharedBucketAccessRequest().load(body)
    )
    revoke_shared_bucket_access_entity = entities.RevokeSharedBucketAccess(
        **revoke_shared_bucket_access_request
    )

    services.revoke_access_to_shared_bucket(revoke_shared_bucket_access_entity)

    return {}, 200


@sharing_management_bp.post("/bucket/generate_signed_url")
@validate_token
def generate_signed_url():
    """Generate signed url for a shared bucket to upload files.
    ---
    post:
      tags:
        - sharing_management
      description: Generates signed url for a shared bucket to upload files.
      requestBody:
        content:
          application/json:
            schema: SignedUrlGenerationRequest
      responses:
        200:
          description: Returns a signed url.
          content:
            application/json:
              schema:
    """
    body = request.get_json()
    signed_url_generation_request = schemas.SignedUrlGenerationRequest().load(body)
    signed_url_generation_entity = entities.GenerateSignedUrl(
        **signed_url_generation_request
    )

    signed_url = services.generate_signed_url(signed_url_generation_entity)

    return {"signed_url": signed_url}, 200


@sharing_management_bp.post("/bucket/export")
@validate_token
def export_shared_bucket_object():
    """Export a model file from a shared bucket.
    ---
    post:
      tags:
        - sharing_management
      description: Validates a model file in a shared bucket, keeps a copy and
        returns a short-lived download link for that copy. Refusals carry a
        stable code in "error".
      requestBody:
        content:
          application/json:
            schema: ExportSharedBucketObjectRequest
      responses:
        200:
          description: Returns the download link.
          content:
            application/json:
              schema: ExportSharedBucketObjectResponse
    """
    body = request.get_json()
    export_request = schemas.ExportSharedBucketObjectRequest().load(body)
    export_entity = entities.ExportSharedBucketObject(
        **export_request, caller=getattr(g, "caller", None)
    )

    result = export.export_object(export_entity)

    state = result.get("state")
    if state in ("checking", "pending_release"):
        return schemas.ExportRequestView().dump(result), 202
    if state == "released":
        return schemas.ExportRequestView().dump(result), 200
    return schemas.ExportSharedBucketObjectResponse().dump(result), 200


@sharing_management_bp.get("/export/settings")
@validate_token
def get_export_settings():
    """Export settings for the file manager.
    ---
    get:
      tags:
        - sharing_management
      description: Whether export is on, the accepted extensions, the size cap
        and the link lifetime.
      responses:
        200:
          description: Returns the export settings.
          content:
            application/json:
              schema: ExportSettings
    """
    return schemas.ExportSettings().dump(export.export_settings()), 200


@sharing_management_bp.get("/<bucket_name>")
@validate_token
def get_shared_bucket_content(bucket_name: str):
    """Get content of a directory inside GCP bucket.
    ---
    get:
      tags:
        - sharing_management
      description: Gets content of a directory inside GCP bucket.
      requestBody:
        content:
          application/json:
            schema: GetSharedBucketContentRequest
      responses:
        200:
          description: Returns bucket content.
          content:
            application/json:
              schema: SharedBucketObject
    """
    subdir = request.args.get("subdir") or ""
    user_email = request.args.get("user_email")
    get_shared_bucket_content_request = schemas.GetSharedBucketContentRequest().load(
        {"bucket_name": bucket_name, "subdir": subdir, "user_email": user_email}
    )
    get_shared_bucket_content_entity = entities.GetSharedBucketContent(
        **get_shared_bucket_content_request
    )

    files_and_directories = services.get_shared_bucket_content(
        get_shared_bucket_content_entity
    )
    shared_bucket_objects = schemas.SharedBucketObject(many=True).dump(
        files_and_directories
    )
    return shared_bucket_objects, 200


@sharing_management_bp.post("/bucket/content/create")
@validate_token
def create_shared_bucket_directory():
    """Create a directory in a GCP bucket.
    ---
    post:
      tags:
        - sharing_management
      description: Creates a directory in a GCP bucket.
      requestBody:
        content:
          application/json:
            schema: CreateSharedBucketDirectoryRequest
      responses:
        200:
          description: Returns an empty object.
          content:
            application/json:
              schema:
    """
    body = request.get_json()
    create_shared_bucket_directory_request = (
        schemas.CreateSharedBucketDirectoryRequest().load(body)
    )

    create_shared_bucket_directory_entity = entities.CreateSharedBucketDirectory(
        **create_shared_bucket_directory_request
    )

    services.create_shared_bucket_directory(create_shared_bucket_directory_entity)

    return {}, 200


@sharing_management_bp.delete("/bucket/content/delete")
@validate_token
def delete_shared_bucket_content():
    """Delete shared bucket content.
    ---
    post:
      tags:
        - sharing_management
      description: Deletes shared bucket file or directory.
      requestBody:
        content:
          application/json:
            schema: DeleteSharedBucketContentRequest
      responses:
        200:
          description: Returns an empty object.
          content:
            application/json:
              schema:
    """
    body = request.get_json()
    delete_shared_bucket_content_request = (
        schemas.DeleteSharedBucketContentRequest().load(body)
    )

    delete_shared_bucket_content_entity = entities.DeleteSharedBucketContent(
        **delete_shared_bucket_content_request
    )

    services.delete_shared_bucket_content(delete_shared_bucket_content_entity)

    return {}, 200


@sharing_management_bp.get("/<email>/<bucket_name>")
@validate_token
def get_shared_bucket(email: str, bucket_name: str):
    """Gets shared bucket.
    ---
    post:
      tags:
        - sharing_management
      description: Gets shared bucket.
      requestBody:
        content:
          application/json:
            schema: GetSharedBucketRequest
      responses:
        200:
          description: Return shared bucket.
          content:
            application/json:
              schema: SharedBucket
    """
    get_shared_bucket_request = schemas.GetSharedBucketRequest().load(
        {"bucket_name": bucket_name, "user_email": email}
    )

    get_shared_bucket_entity = entities.GetSharedBucket(**get_shared_bucket_request)

    shared_bucket = services.get_bucket(get_shared_bucket_entity)
    serialized_shared_bucket = schemas.SharedBucket().dump(shared_bucket)

    return serialized_shared_bucket, 200


# --------------------------------------------------------------------------
# Export requests held for staff release
# --------------------------------------------------------------------------


@sharing_management_bp.get("/export/requests")
@validate_token
def list_export_requests():
    """The requester's export requests of the last 30 days.
    ---
    get:
      tags:
        - sharing_management
      parameters:
        - in: query
          name: user_email
          schema:
            type: string
          required: true
      responses:
        200:
          content:
            application/json:
              schema: ExportRequestList
    """
    user_email = ownership.require_acting_user(
        request.args.get("user_email"), "Export request list"
    )
    if not user_email:
        raise ownership.ActingUserRequiredError
    exports = export_release.list_requests(user_email)
    return schemas.ExportRequestList().dump({"exports": exports}), 200


@sharing_management_bp.get("/export/requests/<export_id>")
@validate_token
def get_export_request(export_id: str):
    """One of the requester's export requests.
    ---
    get:
      tags:
        - sharing_management
      parameters:
        - in: query
          name: user_email
          schema:
            type: string
          required: true
      responses:
        200:
          content:
            application/json:
              schema: ExportRequestView
    """
    user_email = request.args.get("user_email")
    if not user_email:
        raise ownership.ActingUserRequiredError
    view = export_release.get_request(export_id, user_email)
    return schemas.ExportRequestView().dump(view), 200


@sharing_management_bp.post("/export/requests/<export_id>/link")
@validate_token
def get_export_link(export_id: str):
    """A short-lived download link for a released export request.
    ---
    post:
      tags:
        - sharing_management
      requestBody:
        content:
          application/json:
            schema: ExportLinkRequest
      responses:
        200:
          content:
            application/json:
              schema: ExportSharedBucketObjectResponse
    """
    body = schemas.ExportLinkRequest().load(request.get_json())
    result = export_release.issue_link(export_id, body["user_email"])
    return schemas.ExportSharedBucketObjectResponse().dump(result), 200


@sharing_management_bp.get("/export/review")
@validate_token
def list_export_reviews():
    """Export requests for reviewers in one state, ordered by when each
    entered it (oldest first). ``cursor`` is the previous page's
    ``next_cursor``; a cursor that does not decode answers 404 ``not_found``.
    ---
    get:
      tags:
        - sharing_management
      parameters:
        - in: query
          name: staff_email
          schema:
            type: string
          required: true
        - in: query
          name: state
          schema:
            type: string
        - in: query
          name: limit
          schema:
            type: integer
        - in: query
          name: cursor
          schema:
            type: string
      responses:
        200:
          content:
            application/json:
              schema: ExportReviewList
        404:
          description: The cursor does not decode (not_found).
    """
    staff_email = _staff_query()
    try:
        limit = int(request.args.get("limit") or 50)
    except ValueError:
        limit = 50
    result = export_release.staff_list(
        staff_email,
        request.args.get("state"),
        limit,
        request.args.get("cursor"),
    )
    return schemas.ExportReviewList().dump(result), 200


@sharing_management_bp.get("/export/review/<export_id>")
@validate_token
def get_export_review(export_id: str):
    """One export request for a reviewer.
    ---
    get:
      tags:
        - sharing_management
      parameters:
        - in: query
          name: staff_email
          schema:
            type: string
          required: true
      responses:
        200:
          content:
            application/json:
              schema: ExportReviewView
    """
    view = export_release.staff_get(_staff_query(), export_id)
    return schemas.ExportReviewView().dump(view), 200


@sharing_management_bp.post("/export/review/<export_id>/release")
@validate_token
def release_export(export_id: str):
    """Release a held export request.
    ---
    post:
      tags:
        - sharing_management
      requestBody:
        content:
          application/json:
            schema: ExportReviewRequest
      responses:
        200:
          content:
            application/json:
              schema: ExportReviewView
    """
    body = _staff_body(schemas.ExportReviewRequest())
    view = export_release.release(body["staff_email"], export_id, body.get("note"))
    return schemas.ExportReviewView().dump(view), 200


@sharing_management_bp.post("/export/review/<export_id>/deny")
@validate_token
def deny_export(export_id: str):
    """Deny a held export request.
    ---
    post:
      tags:
        - sharing_management
      requestBody:
        content:
          application/json:
            schema: ExportDenyRequest
      responses:
        200:
          content:
            application/json:
              schema: ExportReviewView
    """
    body = _staff_body(schemas.ExportDenyRequest())
    view = export_release.deny(
        body["staff_email"],
        export_id,
        body["deny_reason"],
        body.get("note"),
        body.get("requester_note"),
    )
    return schemas.ExportReviewView().dump(view), 200


@sharing_management_bp.post("/export/review/<export_id>/inspect")
@validate_token
def inspect_export(export_id: str):
    """A short-lived link to the checked copy, for a reviewer.
    ---
    post:
      tags:
        - sharing_management
      requestBody:
        content:
          application/json:
            schema: ExportInspectRequest
      responses:
        200:
          content:
            application/json:
              schema: ExportInspectResponse
    """
    body = _staff_body(schemas.ExportInspectRequest())
    result = export_release.inspect(body["staff_email"], export_id)
    return schemas.ExportInspectResponse().dump(result), 200


def _staff_body(schema, body=None) -> dict:
    if body is None:
        body = request.get_json() or {}
    if not body.get("staff_email"):
        from research_environment_api.modules.sharing_management.exceptions import (
            StaffEmailRequiredError,
        )

        raise StaffEmailRequiredError
    return schema.load(body)


def _staff_query() -> str:
    """The reviewer named in the query string, checked as the POST routes
    check it (a full address)."""
    body = {"staff_email": request.args.get("staff_email")}
    return _staff_body(schemas.ExportStaffRequest(), body)["staff_email"]
