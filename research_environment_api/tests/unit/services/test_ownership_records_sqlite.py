"""The two record queries behind workspace ownership, against a real SQL
database (SQLite in memory): the creation-record lookup and the
collaborator-record lookup."""

import pytest
from sqlalchemy import UUID, create_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from research_environment_api.background.enums import BuildType, WorkflowStatus
from research_environment_api.modules.app import app as core_app
from research_environment_api.modules.monitoring_management.models import (
    WorkbenchActivity,
)
from research_environment_api.modules.workbench_management.models import (
    CollaboratorStatus,
    WorkbenchCollaboratorData,
)
from research_environment_api.modules.workspace_management import ownership

OWNER = "owner@example.org"
OTHER = "other@example.org"
WORKSPACE = "owner-abcde"


@compiles(UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    return "CHAR(32)"


@pytest.fixture
def engine(mocker):
    engine = create_engine("sqlite://")
    WorkbenchActivity.__table__.create(engine)
    WorkbenchCollaboratorData.__table__.create(engine)
    mocker.patch.object(
        core_app, "database_session", side_effect=lambda: Session(engine)
    )
    return engine


def add(engine, row):
    with Session(engine) as session, session.begin():
        session.add(row)


def activity(
    engine,
    invoker=OWNER,
    workspace=WORKSPACE,
    build_type=BuildType.WORKSPACE_CREATION,
    **fields,
):
    add(
        engine,
        WorkbenchActivity(
            invoker_email=invoker,
            workspace_id=workspace,
            build_type=build_type,
            **fields,
        ),
    )


def collaborator(
    engine,
    email=OTHER,
    workspace=WORKSPACE,
    status=CollaboratorStatus.SUCCESS,
    service_account="sa-1",
):
    add(
        engine,
        WorkbenchCollaboratorData(
            workspace_project_id=workspace,
            service_account_name=service_account,
            collaborator_email=email,
            status=status,
        ),
    )


class TestCreationRecord:
    def state(self, user=OWNER, workspace=WORKSPACE, build_type=None):
        return ownership._creation_record_state(
            workspace, user, build_type or BuildType.WORKSPACE_CREATION
        )

    def test_no_rows(self, engine):
        assert self.state() == ownership.MISSING

    def test_record_naming_the_user(self, engine):
        activity(engine)
        assert self.state() == ownership.MATCH
        assert self.state(OWNER.upper()) == ownership.MATCH
        assert self.state(" Owner@Example.ORG ") == ownership.MATCH
        assert self.state("owner@new-domain.example") == ownership.DIFFERENT

    def test_record_naming_another_user(self, engine):
        activity(engine)
        assert self.state(OTHER) == ownership.DIFFERENT

    def test_only_records_of_this_workspace(self, engine):
        activity(engine, workspace="owner-zzzzz")
        activity(engine, invoker=OTHER, workspace="other-abcde")
        assert self.state() == ownership.MISSING
        assert self.state(OTHER) == ownership.MISSING

    @pytest.mark.parametrize(
        "other_type",
        [t for t in BuildType if t != BuildType.WORKSPACE_CREATION],
        ids=lambda t: t.name,
    )
    def test_only_creation_records(self, engine, other_type):
        """Workflows of any other type in the workspace (a collaborator's
        workbench, a deletion) are not creation records."""
        activity(engine, invoker=OTHER, build_type=other_type, workbench_id="wb-1")
        assert self.state(OTHER) == ownership.MISSING
        activity(engine)
        assert self.state(OTHER) == ownership.DIFFERENT
        assert self.state() == ownership.MATCH

    def test_shared_workspace_record_is_its_own_kind(self, engine):
        activity(engine, build_type=BuildType.SHARED_WORKSPACE_CREATION)
        assert self.state() == ownership.MISSING
        assert (
            self.state(build_type=BuildType.SHARED_WORKSPACE_CREATION)
            == ownership.MATCH
        )

    def test_any_status_of_the_creation_workflow(self, engine):
        activity(engine, build_status=WorkflowStatus.SUCCESS)
        assert self.state() == ownership.MATCH

    def test_several_creation_records(self, engine):
        activity(engine, invoker=OTHER)
        assert self.state() == ownership.DIFFERENT
        activity(engine)
        assert self.state() == ownership.MATCH
        assert self.state(OTHER) == ownership.MATCH
        assert self.state("third@example.org") == ownership.DIFFERENT

    def test_unreadable_table(self, mocker):
        engine = create_engine("sqlite://")
        mocker.patch.object(
            core_app, "database_session", side_effect=lambda: Session(engine)
        )
        assert self.state() == ownership.LOOKUP_FAILED


class TestCollaboratorRecord:
    def test_no_rows(self, engine):
        assert ownership._is_recorded_collaborator(WORKSPACE, OTHER) is False

    def test_recorded_collaborator(self, engine):
        collaborator(engine)
        assert ownership._is_recorded_collaborator(WORKSPACE, OTHER) is True

    def test_only_this_user(self, engine):
        collaborator(engine)
        assert ownership._is_recorded_collaborator(WORKSPACE, OWNER) is False
        assert (
            ownership._is_recorded_collaborator(WORKSPACE, "third@example.org") is False
        )

    def test_only_this_workspace(self, engine):
        collaborator(engine, workspace="someone-abcde")
        assert ownership._is_recorded_collaborator(WORKSPACE, OTHER) is False

    @pytest.mark.parametrize(
        "status", [CollaboratorStatus.FAILED, CollaboratorStatus.REMOVED]
    )
    def test_only_successful_additions(self, engine, status):
        collaborator(engine, status=status)
        assert ownership._is_recorded_collaborator(WORKSPACE, OTHER) is False
        collaborator(engine, service_account="sa-2")
        assert ownership._is_recorded_collaborator(WORKSPACE, OTHER) is True

    def test_unreadable_table(self, mocker):
        engine = create_engine("sqlite://")
        mocker.patch.object(
            core_app, "database_session", side_effect=lambda: Session(engine)
        )
        with pytest.raises(ownership.OwnershipCheckUnavailableError):
            ownership._is_recorded_collaborator(WORKSPACE, OTHER)
