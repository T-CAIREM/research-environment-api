"""Workbench builds pass each shared bucket's share mode to terraform."""

import pytest

from research_environment_api.background import build_templates

PERMISSIONS_ENV = "TF_VAR_sharing_bucket_permissions=${_SHARING_BUCKET_PERMISSIONS}"
IDENTIFIERS_ENV = "TF_VAR_sharing_bucket_identifiers=${_SHARING_BUCKET_IDENTIFIERS}"


def _step(steps, step_id):
    return next(step for step in steps if step["id"] == step_id)


@pytest.mark.parametrize(
    "steps, step_id",
    [
        (
            build_templates.CREATE_JUPYTER_WORKBENCH_STEPS,
            "jupyter_workbench_creation_terraform_plan",
        ),
        (
            build_templates.CREATE_COLLABORATIVE_WORKBENCH_STEPS,
            "collaborative_workbench_creation_terraform_plan",
        ),
        (
            build_templates.CREATE_RSTUDIO_WORKBENCH_STEPS,
            "rstudio_workbench_creation_terraform_plan",
        ),
        (
            build_templates.UPDATE_RSTUDIO_WORKBENCH_STEPS,
            "rstudio_workbench_update_terraform_apply",
        ),
    ],
)
def test_terraform_steps_pass_share_modes(steps, step_id):
    env = _step(steps, step_id)["env"]
    assert PERMISSIONS_ENV in env
    # Same order as the identifiers, right after them.
    assert env.index(PERMISSIONS_ENV) == env.index(IDENTIFIERS_ENV) + 1
