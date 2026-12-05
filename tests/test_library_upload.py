"""Library upload: idempotent rows, ownership fence, folder placement."""
import pytest

from evoharness.api import open_api
from evoharness.work import user_docs as docs


@pytest.fixture
def api(tmp_path):
    instance = open_api('sqlite:///' + (tmp_path / 'lib.db').as_posix(),
                        artifacts_dir=tmp_path / 'artifacts')
    yield instance
    instance._app.engine.dispose()


def test_upload_is_idempotent_and_places_under_folder(api):
    with api._session() as db:
        folder = docs.create_folder(db, title='目录', org_id='a', actor='u')
        first = docs.upload_file(db, title='报告.pdf', org_id='a',
                                 parent_id=folder['doc_id'],
                                 content_hash='deadbeef', size=9,
                                 content_type='application/pdf', actor='u')
        second = docs.upload_file(db, title='报告.pdf', org_id='a',
                                  parent_id=folder['doc_id'],
                                  content_hash='deadbeef', size=9,
                                  content_type='application/pdf', actor='u')
        assert first['doc_id'] == second['doc_id']
        assert second['action'] == 'unchanged'
        assert first['kind'] == 'file'
        assert first['parent_id'] == folder['doc_id']
        assert first['content_type'] == 'application/pdf'
        assert first['size'] == 9
        # 上传文件不能被 Markdown 编辑器改写（既有防线，回归确认）
        with pytest.raises(docs.DocumentError, match='not_a_document'):
            docs.save_document(db, doc_id=first['doc_id'], title='x',
                               content='y', org_id='a', actor='u')
        # 软删后重传复活
        docs.delete_document(db, doc_id=first['doc_id'], actor='u')
        revived = docs.upload_file(db, title='报告.pdf', org_id='a',
                                   parent_id=folder['doc_id'],
                                   content_hash='deadbeef', size=9,
                                   content_type='application/pdf', actor='u')
        assert revived['action'] == 'restored'
