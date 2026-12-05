"""Capability projections agree with runtime route boundaries."""
import pytest

from server.capabilities import runtime_capabilities


@pytest.mark.parametrize('mode,hosted,managed,demo,principal,shared,documents,write', [
    ('local', False, False, False, None, True, True, True),
    ('hosted-admin', True, False, False, {'subject': 'root', 'admin': True}, True, True, True),
    ('hosted-member', True, False, False, {'subject': 'alice', 'org_ids': ['a']}, False, True, True),
    # managed：资料库按部署方决定开放（LIBRARY_API 白名单）→ documents=True；
    # 共享宿主运行时仍不宣传 → shared=False
    ('managed', True, True, False, {'subject': 'alice', 'org_ids': ['a']}, False, True, True),
    ('public-demo', True, False, True, {'subject': 'root', 'admin': True}, False, False, False),
])
def test_five_assemblies(mode, hosted, managed, demo, principal, shared, documents, write):
    data = runtime_capabilities(hosted=hosted, managed=managed, demo=demo, principal=principal)
    assert data['mode'] == mode
    for key in ['shared_chat', 'attachments', 'activity', 'connectors', 'local_skill_tools']:
        assert data[key] == shared
    assert data['documents']['read'] == documents
    assert data['work']['write'] == write
    if demo:
        assert data['identity'] is None


def test_identity_is_only_the_authenticated_subject_and_detached():
    principal = {'subject': 'alice', 'org_ids': ['a'], 'tenant_id': 'tenant', 'api_key': 'fake'}
    data = runtime_capabilities(hosted=True, managed=False, demo=False, principal=principal)
    assert data['identity'] == {'subject': 'alice', 'org_ids': ['a'], 'tenant': 'tenant'}
    data['identity']['org_ids'].append('b')
    assert principal['org_ids'] == ['a']


def test_unified_backend_contract_executes_capability_cases(monkeypatch):
    from eval.backend_contract import capability_cases
    from fastapi.testclient import TestClient
    import server.app as web

    monkeypatch.setattr(web, 'DEPLOYMENT_MODE', 'local-single-user')
    monkeypatch.setattr(web, 'PUBLIC_DEMO', False)
    monkeypatch.setattr(web, 'WORKSPACE_MANAGED', False)
    records = []
    def record(name, endpoint, kind, ok, detail, error=''):
        records.append({'name': name, 'endpoint': endpoint, 'kind': kind, 'ok': ok})
    with TestClient(web.app) as client:
        capability_cases(client, web, record)
    assert len(records) == 4
    assert all(row['ok'] for row in records), records
    assert {row['kind'] for row in records} == {'happy', 'security'}
    assert web.DEPLOYMENT_MODE == 'local-single-user'


def test_backend_contract_isolates_storage_and_disables_model_calls(tmp_path, monkeypatch):
    from eval.backend_contract import _isolate_env, daily_fixture
    import os
    import sqlite3

    monkeypatch.setenv('EVOHARNESS_DATABASE_URL', 'sqlite:///synthetic-production.db')
    env = _isolate_env(tmp_path)
    assert env['EVOHARNESS_DATABASE_URL'] == env['DATABASE_URL']
    assert env['EVOHARNESS_DATABASE_URL'].startswith('sqlite:///' + tmp_path.resolve().as_posix())
    assert env['EVOHARNESS_ALLOW_SERVER_KEY'] == '0'
    assert env['EVOHARNESS_ALLOW_LOCAL_NO_KEY'] == '0'
    assert not env['APIKEY'] and not env['OPENAI_API_KEY'] and not env['ANTHROPIC_API_KEY']
    assert os.environ['EVOHARNESS_DATABASE_URL'] == 'sqlite:///synthetic-production.db'
    path = tmp_path / 'synthetic-channel.db'
    daily_fixture(path)
    with sqlite3.connect(path) as db:
        assert db.execute('select logical_date from daily_reports order by logical_date desc').fetchall() == [
            ('2026-01-02',), ('2026-01-01',)]
