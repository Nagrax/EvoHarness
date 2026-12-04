"""EH-11: the employee work projection must report the *latest* run, correctly.

Two things the audit's "digital employee" theme needs to be true:

- the projection reports the employee's real Task/Run/Artifact facts, and
- "current run state" is the most recent run, not whichever row SQLite happened to
  return last. An unordered query made that accidental.

Artifact counts must also be per-employee, not a global total.
"""
from __future__ import annotations

import pytest

from evoharness.api import open_api
from evoharness.models import Task
from evoharness.organization.models import (
    Assignment, BusinessSpace, EmployeeProfile, Membership, Organization,
    OrganizationUnit, Position,
)
from evoharness.work.models import Artifact, ExecutionRun


@pytest.fixture
def api(tmp_path):
    instance = open_api('sqlite:///' + (tmp_path / 'runs.db').as_posix(),
                        artifacts_dir=tmp_path / 'artifacts')
    yield instance
    instance._app.engine.dispose()


def _seed(api, *, subject="alice", employee="emp-1", position="pos-1"):
    with api._session() as session:
        session.add(Organization(org_id="org-a", title="A", owner_principal_id=subject))
        session.flush()
        session.add(OrganizationUnit(unit_id="unit-1", org_id="org-a", title="U"))
        session.add(BusinessSpace(space_id="space-1", org_id="org-a", title="S"))
        session.flush()
        session.add(Membership(membership_id="mem-1", org_id="org-a",
                               principal_id=subject, grants_json='["work.execute"]'))
        session.flush()
        session.add(Position(position_id=position, org_id="org-a", unit_id="unit-1",
                             title="交付", action_ceiling_json='["work.execute"]'))
        session.add(EmployeeProfile(employee_id=employee, org_id="org-a",
                                    membership_id="mem-1", display_name="员工一"))
        session.flush()
        session.add(Assignment(assignment_id="asg-1", org_id="org-a",
                               position_id=position, membership_id="mem-1",
                               employee_id=employee, granted_by=subject,
                               actions_json='["work.execute"]',
                               space_ids_json='["space-1"]', status="active"))


def _task(api, *, org="org-a", position="pos-1", title="交付合同"):
    created = api.create_work_item(
        tenant="t", owner="alice", title=title, goal=title,
        acceptance=[{"kind": "document"}], assignee_id="alice",
        assignee_name="员工一", workflow_kind="delegated_delivery",
        org_id=org, space_id="space-1")
    assert created["ok"], created
    task_id = created["data"]["id"]
    with api._session() as session:
        session.get(Task, task_id).assigned_position = position
    return task_id


def _add_run(api, task_id, *, run_id, state, created_at):
    with api._session() as session:
        session.add(ExecutionRun(
            id=run_id, task_id=task_id, tenant="t", task_revision=1,
            idempotency_key=run_id, actor_id="alice", context_json="{}",
            context_hash="0" * 64, output_root="/tmp", state=state,
            created_at=created_at))


def _add_artifact(api, run_id, *, artifact_id, kind="answer"):
    with api._session() as session:
        session.add(Artifact(id=artifact_id, run_id=run_id, generation=0,
                             task_revision=1, kind=kind,
                             path=f"/tmp/{artifact_id}",
                             sha256="0" * 64, scope_hash="0" * 64))


def test_latest_run_state_is_the_newest_run_not_query_order(api):
    _seed(api)
    task_id = _task(api)
    from datetime import datetime, timedelta
    base = datetime(2026, 1, 1, 12, 0, 0)
    # Insert newest first so "last row" would pick the wrong one.
    _add_run(api, task_id, run_id="run-new", state="running", created_at=base + timedelta(hours=2))
    _add_run(api, task_id, run_id="run-old", state="failed", created_at=base)

    result = api.agent_identity(org_id="org-a", subject="alice", principal=None)
    assert result["ok"], result
    item = result["data"]["items"][0]
    assert item["run_state"] == "running", (
        f"expected the newest run state, got {item['run_state']!r}"
    )


def test_artifact_count_is_scoped_to_this_employees_tasks(api):
    _seed(api)
    mine = _task(api)
    # Another position in the same org, not this employee's.
    other = _task(api, title="别人的活", position="pos-other")
    _add_run(api, mine, run_id="run-mine", state="running",
             created_at=__import__("datetime").datetime(2026, 1, 1))
    _add_run(api, other, run_id="run-other", state="running",
             created_at=__import__("datetime").datetime(2026, 1, 1))
    _add_artifact(api, "run-mine", artifact_id="art-mine")
    _add_artifact(api, "run-other", artifact_id="art-other-1")
    _add_artifact(api, "run-other", artifact_id="art-other-2")

    result = api.agent_identity(org_id="org-a", subject="alice", principal=None)
    data = result["data"]
    assert data["tasks"]["total"] == 1
    assert data["artifacts"]["total"] == 1, "must not count another position's artifacts"
    assert data["items"][0]["artifact_count"] == 1


def test_runs_by_state_counts_only_this_employees_runs(api):
    _seed(api)
    mine = _task(api)
    other = _task(api, title="别人的活", position="pos-other")
    from datetime import datetime
    _add_run(api, mine, run_id="r1", state="running", created_at=datetime(2026, 1, 1))
    _add_run(api, mine, run_id="r2", state="failed", created_at=datetime(2026, 1, 2))
    _add_run(api, other, run_id="r3", state="running", created_at=datetime(2026, 1, 3))

    result = api.agent_identity(org_id="org-a", subject="alice", principal=None)
    counts = result["data"]["runs"]["by_state"]
    assert counts.get("running") == 1, counts
    assert counts.get("failed") == 1, counts


def test_no_tasks_means_zero_not_a_fabricated_state(api):
    _seed(api)
    result = api.agent_identity(org_id="org-a", subject="alice", principal=None)
    data = result["data"]
    assert data["tasks"]["total"] == 0
    assert data["runs"]["by_state"] == {}
    assert data["artifacts"]["total"] == 0
    assert data["items"] == []
