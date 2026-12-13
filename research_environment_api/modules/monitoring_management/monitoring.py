from typing import Iterable

from sqlalchemy import func

from research_environment_api.background import enums
from research_environment_api.modules.app import app
from research_environment_api.modules.monitoring_management import models


# Active workflows are listed in a fixed order so that, when more than one is
# in progress for a workbench, the same one decides its status on every
# listing and on every worker. Ids are random, so the order says nothing about
# which workflow is newest; nothing recorded about a workflow does.


def list_active_workflows(user_email: str) -> Iterable[models.WorkbenchActivity]:
    with app.database_session() as session:
        workbench_activities = (
            session.query(models.WorkbenchActivity)
            .filter_by(
                invoker_email=user_email, build_status=enums.WorkflowStatus.IN_PROGRESS
            )
            .order_by(models.WorkbenchActivity.id)
            .all()
        )
    return workbench_activities


def list_all_active_workflows() -> Iterable[models.WorkbenchActivity]:
    with app.database_session() as session:
        workbench_activities = (
            session.query(models.WorkbenchActivity)
            .filter_by(build_status=enums.WorkflowStatus.IN_PROGRESS)
            .order_by(models.WorkbenchActivity.id)
            .all()
        )
    return workbench_activities


def mark_workflows_succeeded(workflow_ids: Iterable[str]) -> int:
    """Record these workflows as successful, the status a task chain writes
    when its work ends well, and return how many were changed.

    Only a workflow still recorded as in progress is changed, as the safety-net
    check does: a status already written, a failure included, is never
    overwritten, and when several callers mark the same workflow at once only
    the first one changes it.
    """
    with app.database_session() as session:
        with session.begin():
            return (
                session.query(models.WorkbenchActivity)
                .filter(
                    models.WorkbenchActivity.id.in_(list(workflow_ids)),
                    models.WorkbenchActivity.build_status
                    == enums.WorkflowStatus.IN_PROGRESS,
                )
                .update(
                    {"build_status": enums.WorkflowStatus.SUCCESS},
                    synchronize_session=False,
                )
            )


def get_workflow(workflow_id: str) -> models.WorkbenchActivity:
    with app.database_session() as session:
        workbench_activity = (
            session.query(models.WorkbenchActivity).filter_by(id=workflow_id).one()
        )
    return workbench_activity


def list_workbench_monitoring_data_entries() -> (
    Iterable[models.WorkbenchMonitoringData]
):
    with app.database_session() as session:
        workbench_monitoring_data_entries = session.query(
            models.WorkbenchMonitoringData
        ).all()

    return workbench_monitoring_data_entries


def get_active_users_per_dataset() -> Iterable[models.WorkbenchMonitoringData]:
    with app.database_session() as session:
        active_users_per_dataset_entries = (
            session.query(
                models.WorkbenchMonitoringData.dataset_identifier,
                func.array_agg(models.WorkbenchMonitoringData.user_email).label(
                    "user_emails"
                ),
            )
            .filter(models.WorkbenchMonitoringData.deleted_at.is_(None))
            .group_by(models.WorkbenchMonitoringData.dataset_identifier)
            .all()
        )

    return active_users_per_dataset_entries
