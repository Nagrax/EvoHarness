"""EH-10 end-to-end regressions over the real ``POST /api/chat`` wiring.

The unit tests in ``test_reference_consumption.py`` prove the resolver rules in
isolation.  They cannot prove the *server wiring* (``_resolve_chat_references``
+ the ``references`` SSE receipt) actually runs on a real request, injects the
consumed bodies into the model prompt, reports failures without breaking the
turn, and never leaks bodies into the receipt.

This module drives the real FastAPI app with ``TestClient``:

* isolated sqlite database + isolated attachments directory (same pattern as
  ``tests/test_library_authorization.py``; ``EVOHARNESS_DATABASE_URL`` is pointed
  at a temp file so no repository ``.env`` data is touched);
* hosted mode with a fake ``HOSTED_PRINCIPALS`` registry and fake admin tokens;
* the Agent is replaced by a recording double, so no model call happens and no
  real key is used (the request still carries a fake BYOK key, which is what a
  client sends; the stub means it is never used).

Known gaps this file deliberately does *not* claim as done (see the delivery
summary; product code was not modified here):

1. Over-count refs (docs > 20 or attachments > 20) are silently truncated by
   ``server/app.py::_resolve_chat_references`` (``doc_refs[:20]`` /
   ``att_refs[:20]``) instead of being reported as explicit failures.  The
   tests below lock the enforced bound (over-limit material must never reach the
   prompt), not the missing reason code.
2. Over-character-limit bodies are silently truncated (``MAX_DOC_CHARS`` /
   ``MAX_ATTACHMENT_CHARS``) instead of producing an explicit failure.  Same
   treatment: the bound is locked, the missing reason code is reported upstream.
"""
from __future__ import annotations

import importlib
import json

import pytest

ADMIN_TOKEN = "fake-admin"
ADMIN2_TOKEN = "admin-2"
# /api/chat 在 hosted 模式只允许管理员，而自建文档按 created_by 绑定单一主体
# （管理员之间也不得互读，见 tests/test_library_authorization.py）。因此本文件的
# 文档夹具必须属于「真的会发这条 chat 请求的主体」，否则测的就不是引用解析，
# 而是另一条 Authorization 规则。
ADMIN_PRINCIPAL = {"subject": "hosted-admin", "org_ids": [], "admin": True}


class _RecordingAgent:
    """Minimal Agent stand-in: records the prompt, emits nothing to the queue."""

    current_turns = 1
    last_save_error = ""

    def __init__(self):
        self.prompts: list[str] = []

    async def chat(self, message: str) -> None:
        self.prompts.append(message)

    def get_token_usage(self) -> dict:
        return {}

    def abort(self) -> None:  # pragma: no cover - only used on eviction
        pass


@pytest.fixture
def web_client(monkeypatch, tmp_path):
    from evoharness.api import open_api
    instance = open_api('sqlite:///' + (tmp_path / 'chat-ref.db').as_posix(),
                        artifacts_dir=tmp_path / 'artifacts')
    monkeypatch.setenv('EVOHARNESS_HOST', '0.0.0.0')
    monkeypatch.setenv('EVOHARNESS_HOSTED_TOKEN', ADMIN_TOKEN)
    monkeypatch.setenv('EVOHARNESS_WORKSPACE_MANAGED', '0')
    monkeypatch.setenv('EVOHARNESS_PUBLIC_DEMO', '0')
    # 连接器接口会探测部署主库；测试必须指向隔离库，不能读仓库 .env 的真实数据。
    monkeypatch.setenv('EVOHARNESS_DATABASE_URL',
                       'sqlite:///' + (tmp_path / 'deploy.db').as_posix())
    import server.app as web
    web = importlib.reload(web)
    web._WORK_API = instance
    web._ATTACHMENTS_DIR = tmp_path / 'attachments'
    # 活动轨迹默认写 ~/.evoharness/activity：测试必须隔离，不能污染本机状态。
    monkeypatch.setattr(web, 'ACTIVITY_DIR', tmp_path / 'activity')
    web.HOSTED_PRINCIPALS = {
        'alice': {'subject': 'alice', 'org_ids': ['a'], 'admin': False},
        ADMIN_TOKEN: {'subject': 'hosted-admin', 'org_ids': [], 'admin': True},
        ADMIN2_TOKEN: {'subject': 'hosted-admin-2', 'org_ids': [], 'admin': True},
    }
    agent = _RecordingAgent()
    monkeypatch.setattr(web, '_get_agent', lambda *a, **k: agent)
    from fastapi.testclient import TestClient
    with TestClient(web.app) as client:
        yield web, client, agent
    instance._app.engine.dispose()
    web._WORK_API = None
    monkeypatch.setenv('EVOHARNESS_HOST', '127.0.0.1')
    monkeypatch.delenv('EVOHARNESS_HOSTED_TOKEN', raising=False)
    importlib.reload(web)


def auth(who: str = ADMIN_TOKEN) -> dict:
    return {'Authorization': 'Bearer ' + who}


def parse_sse(text: str) -> list[dict]:
    events = []
    for line in text.splitlines():
        if line.startswith('data: '):
            events.append(json.loads(line[len('data: '):]))
    return events


def event_of(events: list[dict], kind: str) -> dict:
    for event in events:
        if event.get('type') == kind:
            return event
    raise AssertionError(f'no {kind} event in {[e.get("type") for e in events]}')


def chat(client, refs: dict, *, who: str = ADMIN_TOKEN, session_id: str = 's-ref-e2e'):
    """POST /api/chat exactly like the product frontend does (fake key, stub model)."""
    payload = {
        'session_id': session_id,
        'message': 'summarize the references',
        # 假 key：真实模型由 _get_agent 的录制替身替代，绝不发出网络请求。
        'api_key': 'sk-fake-e2e-not-used',
        'api_base': 'https://api.example.invalid/v1',
        'permission_mode': 'default',
        **refs,
    }
    response = client.post('/api/chat', headers=auth(who), json=payload)
    assert response.status_code == 200, response.text
    return parse_sse(response.text)


def save_doc(web, *, content: str, title: str = 'fact', org: str = 'a',
             subject: str = 'hosted-admin') -> dict:
    """建一篇属于 ``subject`` 的文档；默认属于会发 chat 请求的管理员主体。"""
    from evoharness.work import user_docs as docs
    principal = (ADMIN_PRINCIPAL if subject == ADMIN_PRINCIPAL["subject"]
                 else {"subject": subject, "org_ids": [org], "admin": False})
    with web._WORK_API._session() as session:
        return docs.save_document(
            session, doc_id='', title=title, content=content, org_id=org,
            space_id='', actor=subject, principal=principal)


def delete_doc(web, doc_id: str) -> None:
    from evoharness.work import user_docs as docs
    with web._WORK_API._session() as session:
        docs.delete_document(session, doc_id=doc_id, actor='hosted-admin',
                             principal=ADMIN_PRINCIPAL)


def upload(web, client, *, name: str, data: bytes, who: str = ADMIN_TOKEN):
    return client.post('/api/attachments?name=' + name, content=data, headers=auth(who))


# ---------------------------------------------------------------------------
# a) 有效引用：SSE 回执 + 正文进入模型请求
# ---------------------------------------------------------------------------


def test_valid_document_reference_is_consumed_and_injected(web_client):
    web, client, agent = web_client
    doc = save_doc(web, content='UNIQUE-DOC-FACT-42')
    events = chat(client, {'document_refs': [
        {'doc_id': doc['doc_id'], 'revision': doc['revision'], 'name': 'facts',
         'ref_id': 'ref-doc-1'}]})
    types = [event['type'] for event in events]
    assert types.index('start') < types.index('references')
    receipt = event_of(events, 'references')['data']
    assert isinstance(receipt, list) and len(receipt) == 1
    item = receipt[0]
    assert item['kind'] == 'document'
    assert item['status'] == 'consumed'
    assert item['ref_id'] == 'ref-doc-1'
    assert item['version'] == str(doc['revision'])
    assert 'content' not in item  # 回执不含正文
    # 模型请求体（即 agent.chat 的入参）包含引用正文与版本标注
    assert len(agent.prompts) == 1
    prompt = agent.prompts[0]
    assert 'UNIQUE-DOC-FACT-42' in prompt
    assert '引用资料' in prompt and 'v' + str(doc['revision']) in prompt
    assert prompt.rstrip().endswith('summarize the references')
    # 整轮正常结束
    event_of(events, 'done')
    event_of(events, 'end')


def test_valid_attachment_reference_is_consumed_and_injected(web_client):
    web, client, agent = web_client
    payload = b'ATTACHMENT-UNIQUE-FACT-7\n'
    uploaded = upload(web, client, name='note.txt', data=payload).json()
    assert uploaded['ok'], uploaded
    att_id = uploaded['data']['attachment_id']
    # 上传回执返回的 sha256 不暴露给客户端；引用时由服务端按真实字节校验。
    events = chat(client, {'attachment_refs': [
        {'attachment_id': att_id, 'name': 'note.txt', 'ref_id': 'ref-att-1'}]})
    receipt = event_of(events, 'references')['data']
    assert len(receipt) == 1
    item = receipt[0]
    assert item['kind'] == 'attachment' and item['status'] == 'consumed'
    assert item['version']  # 内容哈希前缀，证明绑定的是真实字节
    assert 'ATTACHMENT-UNIQUE-FACT-7' in agent.prompts[0]
    event_of(events, 'done')


# ---------------------------------------------------------------------------
# b) 失败引用：该条失败但整轮不阻断
# ---------------------------------------------------------------------------


def test_deleted_document_fails_the_reference_but_not_the_turn(web_client):
    web, client, agent = web_client
    doc = save_doc(web, content='DELETED-DOC-FACT')
    delete_doc(web, doc['doc_id'])
    events = chat(client, {'document_refs': [
        {'doc_id': doc['doc_id'], 'name': 'gone', 'ref_id': 'ref-deleted'}]})
    receipt = event_of(events, 'references')['data']
    assert receipt[0]['status'] == 'failed'
    assert receipt[0]['reason_code'] == 'doc_unavailable'
    # 失败引用不得注入正文；整轮仍然完成
    assert 'DELETED-DOC-FACT' not in agent.prompts[0]
    event_of(events, 'done')
    event_of(events, 'end')


def test_foreign_attachment_owner_fails_the_reference_but_not_the_turn(web_client):
    """跨主体越权：admin-1 上传的附件被 admin-2 引用 → owner_mismatch。

    hosted 模式下 /api/chat 本身只允许管理员（共享运行时门），所以文档的
    org/owner 拒绝只能由 resolver 单测覆盖（test_reference_consumption.py）；
    附件按「上传主体」绑定，因此跨主体拒绝可以在真实请求里复现。
    """
    web, client, agent = web_client
    uploaded = upload(web, client, name='secret.txt', data=b'OTHER-ADMIN-SECRET')
    assert uploaded.json()['ok']
    att_id = uploaded.json()['data']['attachment_id']
    events = chat(client, {'attachment_refs': [
        {'attachment_id': att_id, 'ref_id': 'ref-foreign'}]}, who=ADMIN2_TOKEN)
    receipt = event_of(events, 'references')['data']
    assert receipt[0]['status'] == 'failed'
    assert receipt[0]['reason_code'] == 'attachment_owner_mismatch'
    assert 'OTHER-ADMIN-SECRET' not in agent.prompts[0]
    event_of(events, 'done')


def test_resolver_exception_is_reported_and_does_not_break_the_turn(web_client, monkeypatch):
    """_resolve_chat_references 的 catch-all 分支（reason_code=resolve_error:*）。"""
    web, client, agent = web_client
    doc = save_doc(web, content='WHATEVER')
    import evoharness.work.reference_context as reference_context

    def boom(*args, **kwargs):
        raise RuntimeError('synthetic resolver failure')

    monkeypatch.setattr(reference_context, 'get_document', boom)
    events = chat(client, {'document_refs': [
        {'doc_id': doc['doc_id'], 'name': 'broken', 'ref_id': 'ref-boom'}]})
    receipt = event_of(events, 'references')['data']
    assert receipt[0]['status'] == 'failed'
    assert receipt[0]['reason_code'] == 'resolve_error:RuntimeError'
    assert 'WHATEVER' not in agent.prompts[0]
    event_of(events, 'done')
    event_of(events, 'end')


def test_mixed_references_report_each_result_independently(web_client):
    web, client, agent = web_client
    good = save_doc(web, content='GOOD-REF-FACT')
    gone = save_doc(web, content='GONE-REF-FACT')
    delete_doc(web, gone['doc_id'])
    events = chat(client, {'document_refs': [
        {'doc_id': good['doc_id'], 'ref_id': 'ref-good'},
        {'doc_id': gone['doc_id'], 'ref_id': 'ref-gone'}]})
    receipt = event_of(events, 'references')['data']
    assert [item['ref_id'] for item in receipt] == ['ref-good', 'ref-gone']
    assert [item['status'] for item in receipt] == ['consumed', 'failed']
    assert receipt[1]['reason_code'] == 'doc_unavailable'
    assert 'GOOD-REF-FACT' in agent.prompts[0]
    assert 'GONE-REF-FACT' not in agent.prompts[0]


# ---------------------------------------------------------------------------
# c) 版本不匹配
# ---------------------------------------------------------------------------


def test_stale_document_revision_fails_with_the_right_reason(web_client):
    web, client, agent = web_client
    doc = save_doc(web, content='VERSIONED-FACT')
    events = chat(client, {'document_refs': [
        {'doc_id': doc['doc_id'], 'revision': int(doc['revision']) + 1,
         'ref_id': 'ref-stale'}]})
    receipt = event_of(events, 'references')['data']
    assert receipt[0]['status'] == 'failed'
    assert receipt[0]['reason_code'] == 'doc_revision_mismatch'
    assert receipt[0]['version'] == ''
    assert 'VERSIONED-FACT' not in agent.prompts[0]
    event_of(events, 'done')


def test_attachment_sha_mismatch_fails_with_the_right_reason(web_client):
    web, client, agent = web_client
    uploaded = upload(web, client, name='facts.txt', data=b'SHA-BOUND-FACT').json()
    assert uploaded['ok']
    events = chat(client, {'attachment_refs': [
        {'attachment_id': uploaded['data']['attachment_id'],
         'sha256': '0' * 64, 'ref_id': 'ref-sha'}]})
    receipt = event_of(events, 'references')['data']
    assert receipt[0]['status'] == 'failed'
    assert receipt[0]['reason_code'] == 'attachment_hash_mismatch'
    assert 'SHA-BOUND-FACT' not in agent.prompts[0]


# ---------------------------------------------------------------------------
# d) 数量上限 / 字符上限：超限材料不得进入模型请求
# ---------------------------------------------------------------------------


def test_over_count_documents_are_capped_and_never_injected(web_client):
    """已知缺口：第 21 条被静默丢弃、无 reason_code（见模块 docstring 缺口 1）。

    这里锁定的是安全不变量：超过上限的引用内容绝不会进入模型请求，回执条数
    也不会超过上限。
    """
    web, client, agent = web_client
    refs = []
    for index in range(21):
        doc = save_doc(web, content=f'UNIQ-OVER-COUNT-{index:02d}-TOKEN')
        refs.append({'doc_id': doc['doc_id'], 'name': f'doc{index:02d}',
                     'ref_id': f'r{index:02d}'})
    events = chat(client, {'document_refs': refs})
    receipt = event_of(events, 'references')['data']
    assert len(receipt) == 20, f'引用数量上限未生效: {len(receipt)}'
    assert all(item['status'] == 'consumed' for item in receipt)
    prompt = agent.prompts[0]
    assert 'UNIQ-OVER-COUNT-19-TOKEN' in prompt
    assert 'UNIQ-OVER-COUNT-20-TOKEN' not in prompt  # 第 21 条不得注入
    event_of(events, 'done')


def test_over_count_attachments_are_capped_and_never_injected(web_client):
    web, client, agent = web_client
    refs = []
    for index in range(21):
        uploaded = upload(web, client, name=f'a{index:02d}.txt',
                          data=f'UNIQ-OVER-ATT-{index:02d}-TOKEN'.encode()).json()
        assert uploaded['ok']
        refs.append({'attachment_id': uploaded['data']['attachment_id'],
                     'ref_id': f'a{index:02d}'})
    events = chat(client, {'attachment_refs': refs})
    receipt = event_of(events, 'references')['data']
    assert len(receipt) == 20
    prompt = agent.prompts[0]
    assert 'UNIQ-OVER-ATT-19-TOKEN' in prompt
    assert 'UNIQ-OVER-ATT-20-TOKEN' not in prompt


def test_over_char_limit_document_body_is_bounded(web_client):
    """已知缺口：正文被静默截断而非显式失败（见模块 docstring 缺口 2）。

    锁定：超过 MAX_DOC_CHARS 的尾部内容绝不进入模型请求。
    """
    from evoharness.work.reference_context import MAX_DOC_CHARS
    web, client, agent = web_client
    doc = save_doc(web, content='HEAD-IN-LIMIT ' + 'x' * (MAX_DOC_CHARS + 200)
                   + ' TAIL-OVER-CHAR-LIMIT')
    events = chat(client, {'document_refs': [
        {'doc_id': doc['doc_id'], 'ref_id': 'ref-long'}]})
    receipt = event_of(events, 'references')['data']
    assert receipt[0]['status'] == 'consumed'
    prompt = agent.prompts[0]
    assert 'HEAD-IN-LIMIT' in prompt
    assert 'TAIL-OVER-CHAR-LIMIT' not in prompt


def test_over_char_limit_attachment_body_is_bounded(web_client):
    from evoharness.work.reference_context import MAX_ATTACHMENT_CHARS
    web, client, agent = web_client
    body = b'HEAD-IN-LIMIT\n' + b'y' * (MAX_ATTACHMENT_CHARS + 200) + b'\nTAIL-OVER-CHAR-LIMIT'
    uploaded = upload(web, client, name='long.txt', data=body).json()
    assert uploaded['ok']
    events = chat(client, {'attachment_refs': [
        {'attachment_id': uploaded['data']['attachment_id'], 'ref_id': 'ref-long-att'}]})
    receipt = event_of(events, 'references')['data']
    assert receipt[0]['status'] == 'consumed'
    prompt = agent.prompts[0]
    assert 'HEAD-IN-LIMIT' in prompt
    assert 'TAIL-OVER-CHAR-LIMIT' not in prompt


# ---------------------------------------------------------------------------
# e) 上传失败路径：明确失败，不静默丢弃
# ---------------------------------------------------------------------------


def test_empty_upload_is_rejected_with_a_reason(web_client):
    _web, client, _agent = web_client
    response = upload(_web, client, name='empty.txt', data=b'')
    body = response.json()
    assert body['ok'] is False
    assert body['reason_code'] == 'empty_body'


def test_oversize_upload_is_rejected_with_413_and_reason(web_client, monkeypatch):
    web, client, _agent = web_client
    monkeypatch.setattr(web, '_ATTACHMENT_MAX_BYTES', 4)
    response = upload(web, client, name='big.txt', data=b'12345')
    assert response.status_code == 413
    body = response.json()
    assert body['ok'] is False
    assert body['reason_code'] == 'attachment_too_large'
    assert body['limit_bytes'] == 4
    assert body['size_bytes'] == 5


def test_storage_failure_is_reported_not_silently_dropped(web_client, monkeypatch, tmp_path):
    web, client, _agent = web_client
    blocked = tmp_path / 'not-a-directory'
    blocked.write_text('x', encoding='utf-8')
    monkeypatch.setattr(web, '_ATTACHMENTS_DIR', blocked)
    response = upload(web, client, name='fact.txt', data=b'data')
    body = response.json()
    assert body['ok'] is False
    assert body['reason_code'] == 'attachment_write_failed'
    assert body['data'] is None


def test_reference_to_a_failed_upload_is_reported_not_dropped(web_client):
    """上传没成功 → 客户端手里没有 id；引用一个不存在的 id 必须显式失败。"""
    web, client, agent = web_client
    events = chat(client, {'attachment_refs': [
        {'attachment_id': 'f' * 32, 'name': 'missing.txt', 'ref_id': 'ref-missing'}]})
    receipt = event_of(events, 'references')['data']
    assert receipt[0]['status'] == 'failed'
    assert receipt[0]['reason_code'] == 'attachment_unavailable'
    # 失败引用既不注入正文，也不留「引用资料」标题残块
    assert '引用资料' not in agent.prompts[0]
    assert 'missing.txt' not in agent.prompts[0]
    event_of(events, 'done')
