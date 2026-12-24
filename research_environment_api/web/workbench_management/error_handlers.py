"""The workbench routes call the sharing service (the shared-bucket mount
lookup and its access check), so a refusal of that package has to be
answered here too, in the same shape the sharing routes answer it: a failed
access check is 503 ownership_check_unavailable and a failed dependency is
503 dependency_unavailable, not an unhandled 500.
"""

from research_environment_api.modules.logger import logger
from research_environment_api.modules.monitoring_management import (
    exceptions as monitoring_exceptions,
)
from research_environment_api.web import error_responses
from research_environment_api.web.workbench_management import (
    workbench_management_bp,
)

error_responses.register(workbench_management_bp)


@workbench_management_bp.errorhandler(monitoring_exceptions.QuotaExceededError)
def handle_quota_exceeded_error(error):
    # 409: the request is well-formed, and retrying it unchanged cannot
    # succeed until the quota or the requested shape changes. A quota
    # refusal is an expected outcome, so log it at WARNING without a
    # traceback and keep the actionable message in the response.
    logger.warning("Workbench quota exceeded: %s", error.description)
    return {"error": error.description}, 409
