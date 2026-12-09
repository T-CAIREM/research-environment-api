"""The workbench routes call the sharing service (the shared-bucket mount
lookup and its access check), so a refusal of that package has to be
answered here too, in the same shape the sharing routes answer it: a failed
access check is 503 ownership_check_unavailable and a failed dependency is
503 dependency_unavailable, not an unhandled 500.
"""

from research_environment_api.web import error_responses
from research_environment_api.web.workbench_management import (
    workbench_management_bp,
)

error_responses.register(workbench_management_bp)
