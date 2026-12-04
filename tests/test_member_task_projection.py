"""EH-08 member projection: an employee must see the work assigned to them.

The audit found that in a managed workspace the member view offered library and
connector entry points the backend refused, while the things a member actually
needs — "what am I assigned, what is blocked, what must I decide" — were missing.

``work_view`` scopes a non-admin to ``Task.owner == subject``. That is right for a
human's personal todos, but a delegated task is owned by the *requester* and
carried by the assigned employee. Without an assignee projection the employee sees
an empty board while work is queued against them.
"""
from __future__ import annotations

import pytest

from evoharness.api import open_api
from evoharness.organization.models import (
    Assignment, BusinessSpace, EmployeeProfile, Membership, Organization,
    OrganizationUnit, Position,
)


@pytest.fixture
def api(tmp_path):
    instance = open_api('sqlite:///' + (tmp_path / 'member.db').as_posix(),
                        artifacts_dir=tmp_path / 'artifacts')
    yield instance
    instance._app.engine.dispose()


def _seed(api, *, org="org-a", employee_subject="employee-1", requester="alice"):
    with api._session() as session:
        session.add(Organization(org_id=org, title="A", owner_principal_id=requester))
        session.flush()
        session.add(OrganizationUnit(unit_id="unit-1", org_id=org, title="Unit"))
        session.add(BusinessSpace(space_id="space-1", org_id=org, title="Space"))
        session.flush()
        session.add(Membership(membership_id="mem-req", org_id=org, principal_id=requester,
                               grants_json='["work.execute"]', status="active"))
        session.add(Membership(membership_id="mem-emp", org_id=org, principal_id=employee_subject,
                               grants_json='["work.execute"]', status="active"))
        session.flush()
        session.add(Position(position_id="pos-1", org_id=org, unit_id="unit-1",
                             title="交付", action_ceiling_json='["work.execute"]'))
        session.add(EmployeeProfile(employee_id="emp-1", org_id=org,
                                    membership_id="mem-emp", display_name="员工一"))
        session.flush()
        session.add(Assignment(assignment_id="asg-1", org_id=org, position_id="pos-1",
                               membership_id="mem-emp", employee_id="emp-1",
                               granted_by=requester, actions_json='["work.execute"]',
                               space_ids_json='["space-1"]', status="active"))


def _delegate(api, *, org="org-a", requester="alice", assignee="employee-1", title="交付合同"):
    created = api.create_work_item(
        tenant="tenant", owner=requester, title=title, goal=title,
        acceptance=[{"kind": "document"}], assignee_id=assignee,
        assignee_name="员工一", workflow_kind="delegated_delivery",
        org_id=org, space_id="space-1")
    assert created["ok"], created
    return created["data"]["id"]


def test_assignee_sees_the_task_delegated_to_them(api):
    _seed(api)
    task_id = _delegate(api)
    employee = {"subject": "employee-1", "org_ids": ["org-a"], "tenant": "tenant"}
    result = api.work_view(tenant="tenant", owner="employee-1", org_id="org-a",
                           principal=employee)
    assert result["ok"], result
    seen = [row["id"] for bucket in result["data"]["buckets"].values() for row in bucket]
    assert task_id in seen, "the employee must see work assigned to them"


def test_requester_still_sees_their_own_task(api):
    _seed(api)
    task_id = _delegate(api)
    requester = {"subject": "alice", "org_ids": ["org-a"], "tenant": "tenant"}
    result = api.work_view(tenant="tenant", owner="alice", org_id="org-a",
                           principal=requester)
    assert result["ok"], result
    seen = [row["id"] for bucket in result["data"]["buckets"].values() for row in bucket]
    assert task_id in seen


def test_unrelated_member_does_not_see_it(api):
    _seed(api)
    task_id = _delegate(api)
    outsider = {"subject": "mallory", "org_ids": ["org-a"], "tenant": "tenant"}
    result = api.work_view(tenant="tenant", owner="mallory", org_id="org-a",
                           principal=outsider)
    assert result["ok"], result
    seen = [row["id"] for bucket in result["data"]["buckets"].values() for row in bucket]
    assert task_id not in seen, "membership alone must not expose someone else's task"


def test_foreign_org_member_is_refused(api):
    _seed(api)
    _delegate(api)
    outsider = {"subject": "employee-1", "org_ids": ["org-b"], "tenant": "tenant"}
    result = api.work_view(tenant="tenant", owner="employee-1", org_id="org-a",
                           principal=outsider)
    assert result["ok"] is False
    assert result["reason_code"] == "principal_org_not_authorized"


def test_assignee_projection_does_not_leak_other_org_tasks(api):
    _seed(api)
    mine = _delegate(api, org="org-a")
    # A different org with the same assignee name must not appear.
    with api._session() as session:
        session.add(Organization(org_id="org-b", title="B", owner_principal_id="bob"))
        session.flush()
    other = api.create_work_item(
        tenant="tenant", owner="bob", title="别的事", goal="别的事",
        acceptance=[{"kind": "document"}], assignee_id="employee-1",
        assignee_name="员工一", workflow_kind="delegated_delivery",
        org_id="org-b", space_id="")
    assert other["ok"], other
    employee = {"subject": "employee-1", "org_ids": ["org-a"], "tenant": "tenant"}
    result = api.work_view(tenant="tenant", owner="employee-1", org_id="org-a",
                           principal=employee)
    seen = [row["id"] for bucket in result["data"]["buckets"].values() for row in bucket]
    assert mine in seen
    assert other["data"]["id"] not in seen
