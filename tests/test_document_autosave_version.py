"""Autosave keeps the author identity and fences stale or deleted drafts."""
import pytest
from sqlalchemy.orm import Session

from evoharness.api import open_api
from evoharness.work import user_docs as docs


@pytest.fixture
def api(tmp_path):
    instance = open_api('sqlite:///' + (tmp_path / 'autosave.db').as_posix(),
                        artifacts_dir=tmp_path / 'artifacts')
    yield instance
    instance._app.engine.dispose()


def create(db):
    return docs.save_document(db, doc_id='', title='Page', content='first',
                              org_id='a', actor='author')


def save(db, item, **kwargs):
    return docs.save_document(db, doc_id=item['doc_id'], title='Page',
                              org_id='a', actor='editor',
                              content=kwargs.pop('content', 'second'),
                              expected_revision=kwargs.pop('revision', 1), **kwargs)


def test_author_stays_stable_and_stale_draft_cannot_overwrite(api):
    with api._session() as db:
        item = create(db)
        changed = save(db, item)
        assert changed['created_by'] == 'author'
        assert changed['updated_by'] == 'editor'
        assert changed['revision'] == 2
        with pytest.raises(docs.DocumentError, match='doc_revision_mismatch'):
            save(db, item, content='stale draft')
        assert docs.get_document(db, doc_id=item['doc_id'])['content'] == 'second'


def test_same_revision_same_content_is_idempotent(api):
    with api._session() as db:
        item = create(db)
        repeated = save(db, item, content='first')
        assert repeated['action'] == 'unchanged'
        assert repeated['revision'] == 1


def test_library_rename_fences_a_draft_opened_before_the_rename(api):
    with api._session() as db:
        item = create(db)
        renamed = docs.rename_document(db, doc_id=item['doc_id'], title='Renamed', actor='author')
        assert renamed['revision'] == 2
        with pytest.raises(docs.DocumentError, match='doc_revision_mismatch'):
            save(db, item, content='old editor draft')
        current = docs.get_document(db, doc_id=item['doc_id'])
        assert current['title'] == 'Renamed' and current['content'] == 'first'


def test_noop_rename_preserves_version_and_accepts_current_draft(api):
    with api._session() as db:
        item = create(db)
        assert docs.rename_document(db, doc_id=item['doc_id'], title='Page')['revision'] == 1
        assert save(db, item)['revision'] == 2


def test_stale_rename_increments_the_database_version_without_losing_body(api):
    with api._session() as db:
        item = create(db)
    with Session(api._app.engine, expire_on_commit=False) as stale:
        cached = stale.get(docs.UserDocument, item['doc_id'])
        assert cached.revision == 1
        stale.commit()
        with api._session() as db:
            assert save(db, item)['revision'] == 2
        changed = docs.rename_document(stale, doc_id=item['doc_id'], title='Renamed')
        assert changed['revision'] == 3
        stale.commit()
    with api._session() as db:
        current = docs.get_document(db, doc_id=item['doc_id'])
        assert current['content'] == 'second' and current['title'] == 'Renamed'
        with pytest.raises(docs.DocumentError, match='doc_revision_mismatch'):
            save(db, item, revision=2, content='outdated after rename')


def test_deleted_page_cannot_be_restored_by_autosave(api):
    with api._session() as db:
        item = create(db)
        docs.delete_document(db, doc_id=item['doc_id'])
        with pytest.raises(docs.DocumentError, match='doc_not_found'):
            save(db, item)
        assert db.get(docs.UserDocument, item['doc_id']).deleted is True


@pytest.mark.parametrize('revision', [0, -1, True, '1'])
def test_invalid_revision_is_rejected_without_mutating(api, revision):
    with api._session() as db:
        item = create(db)
        with pytest.raises(docs.DocumentError, match='doc_revision_invalid'):
            save(db, item, revision=revision)
        assert docs.get_document(db, doc_id=item['doc_id'])['content'] == 'first'


def test_cached_row_is_not_authority_for_compare_and_swap(api):
    with api._session() as db:
        item = create(db)
    with Session(api._app.engine, expire_on_commit=False) as stale:
        cached = stale.get(docs.UserDocument, item['doc_id'])
        assert cached.revision == 1
        stale.commit()
        # Keep an explicitly stale ORM object while a separate writer commits.
        with api._session() as current:
            save(current, item)
        with pytest.raises(docs.DocumentError, match='doc_revision_mismatch'):
            save(stale, item, content='lost update')
        stale.rollback()
    with api._session() as db:
        assert docs.get_document(db, doc_id=item['doc_id'])['content'] == 'second'


def test_http_autosave_transmits_revision_and_trusted_author(api, monkeypatch, tmp_path):
    import importlib
    from fastapi.testclient import TestClient
    monkeypatch.setenv('EVOHARNESS_HOST', '0.0.0.0')
    monkeypatch.setenv('EVOHARNESS_HOSTED_TOKEN', 'fake-autosave')
    monkeypatch.setenv('EVOHARNESS_WORKSPACE_MANAGED', '0')
    monkeypatch.setenv('EVOHARNESS_PUBLIC_DEMO', '0')
    monkeypatch.setenv('EVOHARNESS_DATABASE_URL',
                       'sqlite:///' + (tmp_path / 'deployment.db').as_posix())
    import server.app as web
    web = importlib.reload(web)
    web._WORK_API = api
    web.HOSTED_PRINCIPALS = {
        'fake-autosave': {'subject': 'author', 'org_ids': ['a'], 'admin': False}}
    headers = {'Authorization': 'Bearer fake-autosave'}
    try:
        with TestClient(web.app) as client:
            initial = client.post('/api/docs', headers=headers, json={
                'org_id': 'a', 'title': 'Page', 'content': 'first'}).json()
            assert initial['ok'] and initial['data']['created_by'] == 'author'
            payload = {'org_id': 'a', 'doc_id': initial['data']['doc_id'],
                       'title': 'Page', 'content': 'second', 'expected_revision': 1}
            changed = client.post('/api/docs', headers=headers, json=payload).json()
            assert changed['ok'] and changed['data']['revision'] == 2
            stale = client.post('/api/docs', headers=headers, json=payload).json()
            assert not stale['ok'] and stale['reason_code'] == 'doc_revision_mismatch'
            payload['expected_revision'] = True
            assert client.post('/api/docs', headers=headers, json=payload).status_code == 422
    finally:
        web._WORK_API = None
        monkeypatch.setenv('EVOHARNESS_HOST', '127.0.0.1')
        monkeypatch.delenv('EVOHARNESS_HOSTED_TOKEN', raising=False)
        importlib.reload(web)
