"""Offline regressions for user pages and shared runtime data boundaries."""
import importlib

import pytest

from evoharness.api import open_api
from evoharness.ids import sha256_text
from evoharness.work import user_docs as docs


@pytest.fixture
def api(tmp_path):
    instance = open_api('sqlite:///' + (tmp_path / 'library.db').as_posix(),
                        artifacts_dir=tmp_path / 'artifacts')
    yield instance
    instance._app.engine.dispose()


def save(db, **kwargs):
    return docs.save_document(db, **{'doc_id': '', 'title': 'same', 'content': 'fact',
                                     'org_id': 'a', 'space_id': '', **kwargs})


def test_same_content_is_independent_by_scope_and_idempotent(api):
    with api._session() as db:
        a = save(db, space_id='one')
        b = save(db, org_id='b', space_id='one')
        c = save(db, space_id='two')
        assert len({a['doc_id'], b['doc_id'], c['doc_id']}) == 3
        repeated = save(db, space_id='one')
        assert repeated['doc_id'] == a['doc_id']
        assert repeated['action'] == 'unchanged'
        assert repeated['revision'] == 1


@pytest.mark.parametrize('deleted', [False, True])
def test_known_id_cannot_overwrite_or_restore_in_other_scope(api, deleted):
    with api._session() as db:
        a = save(db)
        if deleted:
            docs.delete_document(db, doc_id=a['doc_id'])
        with pytest.raises(docs.DocumentError, match='document_scope_mismatch'):
            save(db, doc_id=a['doc_id'], org_id='b')
        row = db.get(docs.UserDocument, a['doc_id'])
        assert row.org_id == 'a'
        assert row.deleted == deleted
        assert row.revision == 1


def test_old_ids_and_revisions_survive_without_rekey(api):
    legacy = 'doc_' + sha256_text('same|fact')[:16]
    with api._session() as db:
        save(db, doc_id=legacy)
        assert save(db)['doc_id'] == legacy
        updated = save(db, doc_id=legacy, content='new fact')
        assert updated['revision'] == 2
        assert docs.get_document(db, doc_id=legacy)['content'] == 'new fact'
        assert save(db, org_id='b')['doc_id'] != legacy


@pytest.mark.parametrize('org,space', [('b', 'one'), ('a', 'two')])
def test_folder_create_and_move_reject_cross_scope(api, org, space):
    with api._session() as db:
        folder = docs.create_folder(db, title='folder', org_id='a', space_id='one')
        doc = save(db, org_id=org, space_id=space)
        with pytest.raises(docs.DocumentError, match='document_scope_mismatch'):
            docs.move_document(db, doc_id=doc['doc_id'], parent_id=folder['doc_id'])
        with pytest.raises(docs.DocumentError, match='document_scope_mismatch'):
            docs.create_folder(db, title='child', org_id=org, space_id=space,
                               parent_id=folder['doc_id'])
        assert docs.get_document(db, doc_id=doc['doc_id'])['parent_id'] == ''


def test_folder_requires_active_folder_parent_and_rejects_cycles(api):
    with api._session() as db:
        doc = save(db)
        with pytest.raises(docs.DocumentError, match='parent_not_folder'):
            docs.create_folder(db, title='child', org_id='a', parent_id=doc['doc_id'])
        parent = docs.create_folder(db, title='parent', org_id='a')
        child = docs.create_folder(db, title='child', org_id='a', parent_id=parent['doc_id'])
        with pytest.raises(docs.DocumentError, match='cycle_rejected'):
            docs.move_document(db, doc_id=parent['doc_id'], parent_id=child['doc_id'])
        docs.delete_document(db, doc_id=parent['doc_id'])
        with pytest.raises(docs.DocumentError, match='parent_not_found'):
            docs.create_folder(db, title='late child', org_id='a', parent_id=parent['doc_id'])


@pytest.fixture
def web_client(api, monkeypatch, tmp_path):
    monkeypatch.setenv('EVOHARNESS_HOST', '0.0.0.0')
    monkeypatch.setenv('EVOHARNESS_HOSTED_TOKEN', 'fake-admin')
    monkeypatch.setenv('EVOHARNESS_WORKSPACE_MANAGED', '0')
    monkeypatch.setenv('EVOHARNESS_PUBLIC_DEMO', '0')
    # 连接器接口会额外探测 EVOHARNESS_DATABASE_URL 指向的库（部署主库）。
    # 测试必须指向隔离库，否则会读到仓库里真实的 .env 部署数据。
    monkeypatch.setenv('EVOHARNESS_DATABASE_URL',
                       'sqlite:///' + (tmp_path / 'deploy.db').as_posix())
    import server.app as web
    web = importlib.reload(web)
    web._WORK_API = api
    web._ATTACHMENTS_DIR = tmp_path / 'attachments'
    web.HOSTED_PRINCIPALS = {
        'alice': {'subject': 'alice', 'org_ids': ['a'], 'admin': False},
        'bob': {'subject': 'bob', 'org_ids': ['a'], 'admin': False},
        'outsider': {'subject': 'outside', 'org_ids': ['b'], 'admin': False},
    }
    from fastapi.testclient import TestClient
    with TestClient(web.app) as client:
        yield web, client
    web._WORK_API = None
    monkeypatch.setenv('EVOHARNESS_HOST', '127.0.0.1')
    monkeypatch.delenv('EVOHARNESS_HOSTED_TOKEN', raising=False)
    importlib.reload(web)


def auth(who):
    return {'Authorization': 'Bearer ' + who}


@pytest.mark.parametrize('method,path', [
    ('GET', '/api/docs'), ('GET', '/api/docs/tree'),
    ('GET', '/api/docs/item?doc_id=known'), ('POST', '/api/docs'),
    ('POST', '/api/docs/tree'), ('POST', '/api/docs/delete'),
    ('POST', '/api/attachments'), ('GET', '/api/attachments/item'),
    ('GET', '/api/attachments/list'), ('GET', '/api/activity?session_id=known'),
])
def test_hosted_rejects_anonymous_data_endpoints(web_client, method, path):
    _, client = web_client
    response = client.request(method, path, json={} if method == 'POST' else None)
    assert response.status_code == 401
    assert response.json()['ok'] is False


def create(client, who='alice', **kwargs):
    return client.post('/api/docs', headers=auth(who), json={
        'title': 'same', 'content': 'private synthetic fact', 'org_id': 'a', **kwargs}).json()


def test_member_crud_uses_trusted_actor_and_own_page_scope(web_client):
    _, client = web_client
    item = create(client)['data']
    assert item['updated_by'] == 'alice'
    assert client.get('/api/docs?org=a', headers=auth('alice')).json()['data']['total'] == 1
    assert client.get('/api/docs?org=a', headers=auth('bob')).json()['data']['total'] == 0
    assert client.get('/api/docs/item', params={'doc_id': item['doc_id']},
                      headers=auth('alice')).json()['data']['content'] == 'private synthetic fact'
    forged = create(client, actor='bob')
    assert forged['reason_code'] == 'principal_actor_mismatch'
    bob = create(client, who='bob')['data']
    assert bob['doc_id'] != item['doc_id']
    renamed = client.post('/api/docs/tree', headers=auth('alice'), json={
        'action': 'rename', 'doc_id': item['doc_id'], 'title': 'renamed'}).json()
    assert renamed['ok'] and renamed['data']['updated_by'] == 'alice'
    assert client.post('/api/docs/delete', headers=auth('alice'),
                       json={'doc_id': item['doc_id']}).json()['ok']


@pytest.mark.parametrize('who', ['bob', 'outsider'])
@pytest.mark.parametrize('action', ['read', 'save', 'rename', 'move', 'delete'])
def test_known_page_id_is_not_authorization(web_client, who, action):
    _, client = web_client
    item = create(client)['data']
    doc_id = item['doc_id']
    if action == 'read':
        response = client.get('/api/docs/item', params={'doc_id': doc_id}, headers=auth(who))
    elif action == 'save':
        response = client.post('/api/docs', headers=auth(who), json={
            'doc_id': doc_id, 'org_id': 'a', 'content': 'overwritten'})
    elif action == 'delete':
        response = client.post('/api/docs/delete', headers=auth(who), json={'doc_id': doc_id})
    else:
        response = client.post('/api/docs/tree', headers=auth(who), json={
            'action': action, 'doc_id': doc_id, 'title': 'overwritten'})
    assert response.json()['ok'] is False
    assert 'private synthetic fact' not in response.text
    assert client.get('/api/docs/item', params={'doc_id': doc_id},
                      headers=auth('alice')).json()['data']['content'] == 'private synthetic fact'


def test_no_unscoped_member_lists_and_revocation_is_immediate(web_client):
    web, client = web_client
    item = create(client)['data']
    for path in ['/api/docs', '/api/docs/tree', '/api/docs?org=b']:
        assert client.get(path, headers=auth('alice')).json()['ok'] is False
    web.HOSTED_PRINCIPALS['alice']['org_ids'] = []
    assert client.get('/api/docs?org=a', headers=auth('alice')).json()['ok'] is False
    assert client.get('/api/docs/item', params={'doc_id': item['doc_id']},
                      headers=auth('alice')).json()['ok'] is False
    del web.HOSTED_PRINCIPALS['alice']
    assert client.get('/api/docs?org=a', headers=auth('alice')).status_code == 401


def test_shared_attachments_and_activity_follow_chat_admin_boundary(web_client):
    web, client = web_client
    uploaded = client.post('/api/attachments?name=fact.txt', content=b'synthetic bytes',
                           headers=auth('fake-admin')).json()
    assert uploaded['ok']
    aid = uploaded['data']['attachment_id']
    for who in ['alice', 'outsider']:
        for path in ['/api/attachments/item?attachment_id=' + aid,
                     '/api/attachments/list?attachment_id=' + aid,
                     '/api/activity?session_id=known']:
            response = client.get(path, headers=auth(who))
            assert response.status_code == 403
            assert 'synthetic bytes' not in response.text
        assert client.post('/api/attachments?name=x', content=b'bad',
                           headers=auth(who)).status_code == 403
    assert client.get('/api/attachments/item?attachment_id=' + aid,
                      headers=auth('fake-admin')).content == b'synthetic bytes'
    assert len(list(web._ATTACHMENTS_DIR.iterdir())) == 1


def test_space_ownership_and_disabling_apply_to_lists_and_known_ids(web_client):
    web, client = web_client
    from evoharness.organization.models import BusinessSpace, Organization
    with web._WORK_API._session() as db:
        for org in ['a', 'b']:
            db.add(Organization(org_id=org, title=org, owner_principal_id='alice'))
        db.flush()
        db.add(BusinessSpace(space_id='space-a', org_id='a', title='A'))
        db.add(BusinessSpace(space_id='space-b', org_id='b', title='B'))
    item = create(client, space_id='space-a')['data']
    assert create(client, space_id='space-b')['reason_code'] == 'space_not_authorized'
    assert client.get('/api/docs?org=a&space=space-b', headers=auth('alice')).json()['ok'] is False
    with web._WORK_API._session() as db:
        db.get(BusinessSpace, 'space-a').enabled = False
    assert client.get('/api/docs?org=a', headers=auth('alice')).json()['data']['items'] == []
    assert client.get('/api/docs/tree?org=a', headers=auth('alice')).json()['data']['items'] == []
    assert client.get('/api/docs/item', params={'doc_id': item['doc_id']},
                      headers=auth('alice')).json()['reason_code'] == 'space_not_authorized'
    assert create(client, doc_id=item['doc_id'], space_id='space-a')['ok'] is False


def test_deleting_legacy_malformed_tree_never_deletes_another_scope(api):
    with api._session() as db:
        folder = docs.create_folder(db, title='parent', org_id='a')
        foreign = save(db, org_id='b')
        # A pre-fix malformed parent reference must not turn a deletion into
        # an operation on another organization's document.
        db.get(docs.UserDocument, foreign['doc_id']).parent_id = folder['doc_id']
        db.flush()
        docs.delete_document(db, doc_id=folder['doc_id'])
        assert docs.get_document(db, doc_id=foreign['doc_id'])['content'] == 'fact'


@pytest.mark.parametrize('configured,history', [(False, False), (False, True), (True, True)])
def test_connector_catalog_and_channel_never_infer_connection_from_history(
        web_client, monkeypatch, tmp_path, configured, history):
    import sqlite3
    web, client = web_client
    monkeypatch.setattr(web, '_feishu_config', lambda: {
        'app_id': 'fake' if configured else '',
        'app_secret': 'synthetic' if configured else ''})
    path = tmp_path / 'channel.db'
    monkeypatch.setattr(web, '_FEISHU_DAILY_DB', path)
    if history:
        with sqlite3.connect(path) as db:
            db.execute('create table chats(id text)')
            db.execute("insert into chats values ('historical')")
    data = client.get('/api/connectors', headers=auth('fake-admin')).json()['data']
    channel = data['channels'][0]
    catalog = next(c for c in data['catalog'] if c['id'] == 'feishu')
    assert channel['connected'] == catalog['connected'] == False
    assert data['connected_count'] == 0
    assert channel['historical_data'] == history
    assert channel['state'] == catalog['state'] == (
        'configured_unverified' if configured else 'not_configured')
    assert channel['available_actions'] == catalog['available_actions'] == []


@pytest.mark.parametrize('scoped_table', [False, True])
def test_connector_counts_never_expose_unattributed_or_foreign_history(
        web_client, monkeypatch, tmp_path, scoped_table):
    import sqlite3
    web, client = web_client
    monkeypatch.setattr(web, '_feishu_config', lambda: {'app_id': '', 'app_secret': ''})
    path = tmp_path / 'channel.db'
    monkeypatch.setattr(web, '_FEISHU_DAILY_DB', path)
    with sqlite3.connect(path) as db:
        if scoped_table:
            db.execute('create table chats(id text, org_id text)')
            db.executemany('insert into chats values (?,?)', [('one', 'a'), ('two', 'b')])
        else:
            db.execute('create table chats(id text)')
            db.execute("insert into chats values ('private')")
    data = client.get('/api/connectors?org=a', headers=auth('fake-admin')).json()['data']
    assert data['channels'][0]['chats'] == (1 if scoped_table else 0)
    assert client.get('/api/connectors?org=a', headers=auth('alice')).status_code == 403


def test_capability_endpoint_uses_authenticated_identity_and_demo_hides_it(web_client, monkeypatch):
    web, client = web_client
    assert client.get('/api/work/capabilities').status_code == 401
    member = client.get('/api/work/capabilities', headers=auth('alice')).json()['data']
    assert member['identity']['subject'] == 'alice'
    assert member['mode'] == 'hosted-member'
    assert member['local_skill_tools'] is False
    assert member['documents']['read'] is True
    admin = client.get('/api/work/capabilities', headers=auth('fake-admin')).json()['data']
    assert admin['local_skill_tools'] is True
    monkeypatch.setattr(web, 'PUBLIC_DEMO', True)
    demo = client.get('/api/work/capabilities').json()['data']
    assert demo['mode'] == 'public-demo'
    assert demo['identity'] is None and demo['work']['write'] is False


def test_managed_capability_advertises_only_principal_scoped_routes(web_client):
    """2026-12-05 更正（U-10）：工作区账号开放资料库与连接器目录，宿主共享能力仍不开放。"""
    web, _ = web_client
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    app.include_router(web.app.router)

    @app.middleware('http')
    async def authenticated_workspace(request, call_next):
        request.state.workspace_principal = {'subject': 'member', 'org_ids': ['a']}
        return await call_next(request)

    response = TestClient(app).get('/api/work/capabilities')
    assert response.status_code == 200
    data = response.json()['data']
    assert data['mode'] == 'managed'
    assert data['work']['write'] is True
    assert data['documents'] == {'read': True, 'write': True, 'scope': 'principal-org-space'}
    assert data['connectors'] is True and data['personal_chat'] is True
    assert data['attachments'] is False and data['scoped_skills'] is True
    assert data['shared_chat'] is False and data['activity'] is False
    assert data['local_skill_tools'] is False
