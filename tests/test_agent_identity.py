"""EH-11 regressions: the right panel gets employee facts, not a conversation title.

The audit found that ``rpAgentName()`` read ``#chatTitle`` (so the employee name
silently became the first message's first 26 characters) and that
``rpAgentHero()`` inferred "available" from one page-local busy flag.  These
tests pin the server-side projection that replaces that guesswork: stable
Employee/Position identity per organization, real Task/Run/Artifact facts, and
runtime facts kept separate from employment status.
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
    instance = open_api('sqlite:///' + (tmp_path / 'identity.db').as_posix(),
                        artifacts_dir=tmp_path / 'artifacts')
    yield instance
    instance._app.engine.dispose()


def _seed_employee(session, *, org='org-a', subject='alice',
                   employee='emp-1', position='pos-1', status='active',
                   valid_until=None, enabled=True):
    """Seed one real organization graph around a single employee."""
    session.add(Organization(org_id=org, title='A 组织', owner_principal_id=subject,
                             enabled=enabled))
    session.flush()
    session.add(OrganizationUnit(unit_id='unit-1', org_id=org, title='Unit'))
    session.add(BusinessSpace(space_id='space-1', org_id=org, title='Space'))
    session.flush()
    session.add(Membership(membership_id='mem-1', org_id=org, principal_id=subject,
                           grants_json='["work.execute"]', status='active'))
    session.flush()
    session.add(Position(position_id=position, org_id=org, unit_id='unit-1',
                         title='交付工程师', mission='交付',
                         action_ceiling_json='["work.execute","work.read"]'))
    session.add(EmployeeProfile(employee_id=employee, org_id=org,
                                membership_id='mem-1', display_name='小助',
                                status=status))
    session.flush()
    session.add(Assignment(assignment_id='asg-1', org_id=org, position_id=position,
                           membership_id='mem-1', employee_id=employee,
                           granted_by=subject, actions_json='["work.execute"]',
                           space_ids_json='["space-1"]', status='active',
                           valid_until=valid_until))


def test_employee_identity_comes_from_stored_rows_not_a_title(api):
    with api._session() as session:
        _seed_employee(session)
    result = api.agent_identity(org_id='org-a', subject='alice',
                                principal={'subject': 'alice', 'org_ids': ['org-a'],
                                           'admin': False})
    assert result['ok'], result
    data = result['data']
    assert data['display_name'] == '小助'
    assert data['employee_id'] == 'emp-1'
    assert data['employee_status'] == 'active'
    assert data['org_title'] == 'A 组织'
    assert [p['title'] for p in data['positions']] == ['交付工程师']
    # Effective actions are the intersection, not the claimed client set.
    assert data['positions'][0]['actions'] == ['work.execute']


def test_identity_rejects_foreign_org_and_claimed_subject(api):
    with api._session() as session:
        _seed_employee(session)
    foreign = api.agent_identity(org_id='org-a', subject='bob',
                                 principal={'subject': 'bob', 'org_ids': ['org-b']})
    assert foreign['ok'] is False
    assert foreign['reason_code'] == 'principal_org_not_authorized'
    spoofed = api.agent_identity(org_id='org-a', subject='alice',
                                 principal={'subject': 'bob', 'org_ids': ['org-a']})
    assert spoofed['ok'] is False
    assert spoofed['reason_code'] == 'principal_actor_mismatch'


def test_inactive_membership_employee_and_assignment_are_reported_as_unknown(api):
    with api._session() as session:
        _seed_employee(session)
        session.get(Membership, 'mem-1').status = 'revoked'
    revoked = api.agent_identity(org_id='org-a', subject='alice', principal=None)
    assert revoked['ok'], revoked
    assert revoked['data']['membership_status'] == 'inactive'
    assert 'membership' in revoked['data']['unknown']
    assert revoked['data']['positions'] == []


def test_paused_employee_stays_distinct_from_a_missing_employee(api):
    with api._session() as session:
        _seed_employee(session, status='paused')
    result = api.agent_identity(org_id='org-a', subject='alice', principal=None)
    assert result['ok'], result
    data = result['data']
    assert data['employee_status'] == 'paused'
    # The employee exists; only an active employee can hold live assignments.
    assert data['employee_id'] == 'emp-1'
    assert data['positions'] == []


def test_real_tasks_runs_and_artifacts_are_attached_to_the_position(api):
    with api._session() as session:
        _seed_employee(session)
    created = api.create_work_item(
        tenant='t', owner='alice', title='交付合同', goal='交付合同',
        acceptance=[{'kind': 'document'}], assignee_id='alice',
        assignee_name='小助', workflow_kind='delegated_delivery',
        org_id='org-a', space_id='space-1')
    assert created['ok'], created
    with api._session() as session:
        from evoharness.models import Task
        task = session.get(Task, created['data']['id'])
        task.assigned_position = 'pos-1'
        session.flush()
    result = api.agent_identity(org_id='org-a', subject='alice', principal=None)
    assert result['ok'], result
    data = result['data']
    assert data['tasks']['total'] == 1
    assert data['items'][0]['position_id'] == 'pos-1'
    assert data['items'][0]['title'] == '交付合同'
    # No run has started: the projection reports zero, it does not invent a state.
    assert data['runs']['by_state'] == {}
    assert data['artifacts']['total'] == 0


def test_tasks_of_other_positions_are_not_attributed(api):
    with api._session() as session:
        _seed_employee(session)
    created = api.create_work_item(
        tenant='t', owner='alice', title='别人的活', goal='别人的活',
        acceptance=[{'kind': 'document'}], assignee_id='alice',
        assignee_name='小助', workflow_kind='delegated_delivery',
        org_id='org-a', space_id='space-1')
    assert created['ok'], created
    with api._session() as session:
        from evoharness.models import Task
        task = session.get(Task, created['data']['id'])
        task.assigned_position = 'pos-other'
        session.flush()
    result = api.agent_identity(org_id='org-a', subject='alice', principal=None)
    assert result['data']['tasks']['total'] == 0
    assert result['data']['items'] == []


def test_runtime_facts_are_never_merged_into_employment_status():
    from server.app import _runtime_facts
    from starlette.requests import Request

    facts = _runtime_facts(Request({'type': 'http', 'server': ('127.0.0.1', 8800)}))
    # Model configuration is its own fact and must not be reported as identity
    # or employment state; a missing credential is listed under `unknown`.
    assert set(facts) == {'model_configured', 'allow_server_key', 'location', 'unknown'}
    assert facts['location'] == 'local'


def test_identity_route_is_behind_the_work_gate(tmp_path, monkeypatch):
    import importlib

    from fastapi.testclient import TestClient

    monkeypatch.setenv('EVOHARNESS_HOST', '0.0.0.0')
    monkeypatch.setenv('EVOHARNESS_HOSTED_TOKEN', 'fake-admin')
    monkeypatch.setenv('EVOHARNESS_WORKSPACE_MANAGED', '0')
    monkeypatch.setenv('EVOHARNESS_PUBLIC_DEMO', '0')
    # Keep the deployment database probe on an isolated file.
    monkeypatch.setenv('EVOHARNESS_DATABASE_URL',
                       'sqlite:///' + (tmp_path / 'deploy.db').as_posix())
    import server.app as web
    web = importlib.reload(web)
    api = open_api('sqlite:///' + (tmp_path / 'web.db').as_posix(),
                   artifacts_dir=tmp_path / 'artifacts')
    web._WORK_API = api
    web.HOSTED_PRINCIPALS = {
        'alice': {'subject': 'alice', 'org_ids': ['a'], 'admin': False},
    }
    # alice is a member of org a but was never provisioned an employee profile:
    # the page must say "no employee" instead of borrowing the chat title.
    with api._session() as session:
        session.add(Organization(org_id='a', title='A 组织', owner_principal_id='alice'))
        session.flush()
        session.add(Membership(membership_id='mem-a', org_id='a', principal_id='alice',
                               status='active'))
    try:
        with TestClient(web.app) as client:
            assert client.get('/api/work/identity?org=a').status_code == 401
            member = client.get('/api/work/identity?org=a',
                                headers={'Authorization': 'Bearer alice'})
            assert member.status_code == 200
            body = member.json()
            assert body['ok'], body
            assert 'employee' in body['data']['unknown']
            assert body['data']['display_name'] == ''
            assert body['data']['membership_id'] == 'mem-a'
            assert 'runtime' in body['data']
            # A foreign organization is refused, not silently emptied.
            assert client.get('/api/work/identity?org=b',
                              headers={'Authorization': 'Bearer alice'}).json()['ok'] is False
    finally:
        web._WORK_API = None
        api._app.engine.dispose()
        monkeypatch.setenv('EVOHARNESS_HOST', '127.0.0.1')
        monkeypatch.delenv('EVOHARNESS_HOSTED_TOKEN', raising=False)
        importlib.reload(web)
