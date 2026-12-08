from research_environment_api.modules.sharing_management.exceptions import SharingError
from research_environment_api.web.sharing_management import sharing_management_bp


@sharing_management_bp.errorhandler(SharingError)
def handle_sharing_error(error: SharingError):
    body = error.to_dict()
    # "detail" is diagnostic text for the record and logs, not for the caller.
    body.pop("detail", None)
    headers = {}
    if "retry_after_seconds" in body:
        headers["Retry-After"] = str(body["retry_after_seconds"])
    return body, error.status, headers
