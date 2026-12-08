"""The record queries behind workspace ownership, against the PostgreSQL
database of the integration suite: the creation-record lookup (workspaces and
shared workspaces) and the collaborator-record lookup, and the full owner
check with only the Resource Manager project supplied."""

from types import SimpleNamespace

import pytest

from research_environment_api.background.enums import BuildType
from research_environment_api.modules.app import app as core_app
from research_environment_api.modules.monitoring_management.models import (
    WorkbenchActivity,
)
from research_environment_api.modules.workbench_management.models import (
    CollaboratorStatus,
    WorkbenchCollaboratorData,
)
from research_environment_api.modules.workspace_management import ownership

# The functions themselves, before the suite's autouse fixture replaces them.
REAL_REQUIRE_WORKSPACE_OWNER = ownership.require_workspace_owner
REAL_REQUIRE_SHARED_WORKSPACE_OWNER = ownership.require_shared_workspace_owner
REAL_REQUIRE_TO_STOP = ownership.require_workspace_owner_to_stop

OWNER = "owner@example.com"
OTHER = "other@example.com"
WORKSPACE = "owner-pgrec1"


def add_activity(db_session, invoker=OWNER, build_type=BuildType.WORKSPACE_CREATION):
    db_session.add(
        WorkbenchActivity(
            invoker_email=invoker, workspace_id=WORKSPACE, build_type=build_type
        )
    )
    db_session.flush()


def workspace_project(parent):
    return SimpleNamespace(
        name="projects/123456789",
        state=SimpleNamespace(name="ACTIVE"),
        parent=parent,
        labels={ownership.OWNER_LABEL: "owner"},
    )


class TestCreationRecordOnPostgres:
    def test_missing_match_different(self, db_session):
        state = ownership._creation_record_state
        assert (
            state(WORKSPACE, OWNER, BuildType.WORKSPACE_CREATION) == ownership.MISSING
        )
        add_activity(db_session, invoker=OTHER)
        assert (
            state(WORKSPACE, OWNER, BuildType.WORKSPACE_CREATION) == ownership.DIFFERENT
        )
        add_activity(db_session)
        assert state(WORKSPACE, OWNER, BuildType.WORKSPACE_CREATION) == ownership.MATCH

    def test_shared_workspace_records(self, db_session):
        state = ownership._creation_record_state
        add_activity(db_session, build_type=BuildType.SHARED_WORKSPACE_CREATION)
        assert (
            state(WORKSPACE, OWNER, BuildType.WORKSPACE_CREATION) == ownership.MISSING
        )
        assert (
            state(WORKSPACE, OWNER, BuildType.SHARED_WORKSPACE_CREATION)
            == ownership.MATCH
        )

    def test_other_workflow_types_are_not_creation_records(self, db_session):
        db_session.add(
            WorkbenchActivity(
                invoker_email=OWNER,
                workspace_id=WORKSPACE,
                build_type=BuildType.WORKBENCH_STOP,
                workbench_id="wb-1",
            )
        )
        db_session.flush()
        assert (
            ownership._creation_record_state(
                WORKSPACE, OWNER, BuildType.WORKSPACE_CREATION
            )
            == ownership.MISSING
        )


class TestCollaboratorRecordOnPostgres:
    def test_recorded_collaborator(self, db_session):
        assert not ownership._is_recorded_collaborator(WORKSPACE, OTHER)
        db_session.add(
            WorkbenchCollaboratorData(
                workspace_project_id=WORKSPACE,
                service_account_name="sa-1",
                collaborator_email=OTHER,
                status=CollaboratorStatus.SUCCESS,
            )
        )
        db_session.flush()
        assert ownership._is_recorded_collaborator(WORKSPACE, OTHER)
        assert not ownership._is_recorded_collaborator(WORKSPACE, "third@example.com")


class TestOwnerCheckOnPostgres:
    """The owner checks with the project supplied in place of Resource Manager
    and everything else real."""

    @pytest.fixture
    def project(self, db_session, mocker):
        project = workspace_project(
            ownership._folder(core_app.config.workbenches_parent_project_id)
        )
        mocker.patch.object(ownership, "_get_project", return_value=project)
        return project

    @pytest.mark.parametrize("mode", ["log", "enforce"])
    def test_owner_with_a_record(self, db_session, project, monkeypatch, mode):
        monkeypatch.setenv("WORKSPACE_OWNER_RECORD_MODE", mode)
        add_activity(db_session)
        assert REAL_REQUIRE_WORKSPACE_OWNER(WORKSPACE, OWNER) is project
        assert REAL_REQUIRE_TO_STOP(WORKSPACE, OWNER) is project

    def test_enforce_without_a_record(self, db_session, project, monkeypatch):
        monkeypatch.setenv("WORKSPACE_OWNER_RECORD_MODE", "enforce")
        with pytest.raises(ownership.NotWorkspaceOwnerError):
            REAL_REQUIRE_WORKSPACE_OWNER(WORKSPACE, OWNER)
        assert REAL_REQUIRE_TO_STOP(WORKSPACE, OWNER) is project

    def test_enforce_with_another_users_record(self, db_session, project, monkeypatch):
        monkeypatch.setenv("WORKSPACE_OWNER_RECORD_MODE", "enforce")
        add_activity(db_session, invoker=OTHER)
        with pytest.raises(ownership.NotWorkspaceOwnerError):
            REAL_REQUIRE_TO_STOP(WORKSPACE, OWNER)

    def test_shared_workspace_owner(self, db_session, mocker, monkeypatch):
        monkeypatch.setenv("WORKSPACE_OWNER_RECORD_MODE", "enforce")
        project = workspace_project(
            ownership._folder(core_app.config.sharing_folder_id)
        )
        key, value = ownership.SHARING_PROJECT_LABEL
        project.labels[key] = value
        mocker.patch.object(ownership, "_get_project", return_value=project)
        add_activity(db_session, build_type=BuildType.SHARED_WORKSPACE_CREATION)
        assert REAL_REQUIRE_SHARED_WORKSPACE_OWNER(WORKSPACE, OWNER) is project
