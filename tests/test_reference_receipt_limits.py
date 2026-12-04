"""Every submitted reference is accounted for without reading beyond the window."""
import hashlib
import json

import pytest

from test_chat_reference_e2e import (
    web_client, chat, event_of, save_doc, upload,
)


@pytest.mark.parametrize('kind', ['document', 'attachment'])
def test_count_limit_is_reported_in_same_receipt_without_reading_excess(web_client, monkeypatch, kind):
    web, client, agent = web_client
    import evoharness.work.reference_context as resolver
    calls = []
    function_name = 'resolve_' + kind + '_reference'
    original = getattr(resolver, function_name)

    def recording(*args, **kwargs):
        calls.append(kwargs['ref_id'])
        return original(*args, **kwargs)

    monkeypatch.setattr(resolver, function_name, recording)
    refs = []
    for index in range(23):
        payload = f'COUNT-BOUNDARY-{kind}-{index}'
        if kind == 'document':
            doc = save_doc(web, content=payload)
            ref = {'doc_id': doc['doc_id']}
        else:
            result = upload(web, client, name=f'count{index}.txt', data=payload.encode()).json()
            assert result['ok']
            ref = {'attachment_id': result['data']['attachment_id']}
        refs.append({**ref, 'ref_id': f'count-{index}'})
    events = chat(client, {kind + '_refs': refs})
    frames = [item for item in events if item['type'] == 'references']
    assert len(frames) == 1
    receipt = frames[0]
    assert len(receipt['data']) == 20
    assert len(receipt['rejected_references']) == 3
    assert calls == [f'count-{i}' for i in range(20)]
    rejected = receipt['rejected_references']
    assert [item['source_index'] for item in rejected] == [20, 21, 22]
    assert [item['ref_id'] for item in rejected] == ['count-20', 'count-21', 'count-22']
    assert all(item['reason_code'] == 'reference_count_limit' for item in rejected)
    assert all(item['status'] == 'failed' for item in rejected)
    assert all('content' not in item for item in receipt['data'] + rejected)
    for index in range(20, 23):
        assert f'COUNT-BOUNDARY-{kind}-{index}' not in agent.prompts[0]


@pytest.mark.parametrize('kind', ['document', 'attachment'])
def test_malformed_reference_has_own_failure_receipt(web_client, kind):
    _web, client, agent = web_client
    values = [None, 7, 'RAW-MALFORMED-BODY', ['nested'], True]
    events = chat(client, {kind + '_refs': values})
    frame = event_of(events, 'references')
    assert len(frame['data']) == len(values)
    assert 'rejected_references' not in frame
    assert [item['source_index'] for item in frame['data']] == list(range(len(values)))
    assert [item['ref_id'] for item in frame['data']] == [f'{kind}:{i}' for i in range(len(values))]
    assert all(item['status'] == 'failed' for item in frame['data'])
    assert all(item['reason_code'] == 'reference_invalid' for item in frame['data'])
    assert 'RAW-MALFORMED-BODY' not in json.dumps(frame)
    assert 'RAW-MALFORMED-BODY' not in agent.prompts[0]
    event_of(events, 'done')


@pytest.mark.parametrize('kind', ['document', 'attachment'])
def test_character_truncation_reports_exact_consumed_prefix(web_client, kind):
    web, client, agent = web_client
    from evoharness.work.reference_context import MAX_DOC_CHARS, MAX_ATTACHMENT_CHARS
    limit = MAX_DOC_CHARS if kind == 'document' else MAX_ATTACHMENT_CHARS
    original = '界' * limit + 'UNREAD-TAIL'
    if kind == 'document':
        doc = save_doc(web, content=original)
        ref = {'doc_id': doc['doc_id'], 'revision': doc['revision']}
    else:
        payload = original.encode('utf-8')
        result = upload(web, client, name='unicode.txt', data=payload).json()
        assert result['ok']
        ref = {'attachment_id': result['data']['attachment_id'],
               'sha256': hashlib.sha256(payload).hexdigest()}
    events = chat(client, {kind + '_refs': [{**ref, 'ref_id': 'partial'}]})
    receipt = event_of(events, 'references')['data'][0]
    assert receipt['status'] == 'consumed'
    assert receipt['reason_code'] == 'reference_content_truncated'
    assert receipt['truncated'] is True
    assert receipt['source_chars'] == len(original)
    assert receipt['consumed_chars'] == limit
    assert receipt['source_index'] == 0
    assert 'content' not in receipt
    assert '界' * limit in agent.prompts[0]
    assert 'UNREAD-TAIL' not in agent.prompts[0]
    assert f'reference_content_truncated: {limit}/{len(original)} chars' in agent.prompts[0]


def test_exact_character_limit_is_not_reported_as_truncated(web_client):
    web, client, agent = web_client
    from evoharness.work.reference_context import MAX_DOC_CHARS
    doc = save_doc(web, content='z' * MAX_DOC_CHARS)
    events = chat(client, {'document_refs': [{'doc_id': doc['doc_id']}]})
    receipt = event_of(events, 'references')['data'][0]
    assert receipt['truncated'] is False
    assert receipt['consumed_chars'] == receipt['source_chars'] == MAX_DOC_CHARS
    assert receipt['reason_code'] == ''
    assert 'reference_content_truncated' not in agent.prompts[0]


def test_count_limit_does_not_leak_foreign_document_metadata(web_client):
    web, client, agent = web_client
    own = save_doc(web, content='OWN')
    foreign = save_doc(web, content='FOREIGN-SECRET-TAIL', title='FOREIGN-PRIVATE-TITLE',
                       subject='hosted-admin-2')
    refs = [{'doc_id': own['doc_id'], 'ref_id': f'own-{i}'} for i in range(20)]
    refs.append({'doc_id': foreign['doc_id'], 'ref_id': 'overflow-foreign'})
    events = chat(client, {'document_refs': refs})
    receipt = event_of(events, 'references')
    assert receipt['rejected_references'][0]['reason_code'] == 'reference_count_limit'
    assert receipt['rejected_references'][0]['version'] == ''
    assert 'FOREIGN-PRIVATE-TITLE' not in json.dumps(receipt)
    assert 'FOREIGN-SECRET-TAIL' not in agent.prompts[0]
