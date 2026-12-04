"""The real admitted channel event enters only its explicitly bound work inbox."""
import json

import pytest
from sqlalchemy import select

from app.core.database import session_scope
from app.handlers.events import persist_event, replay_recent_questions
from app.models import InboxEvent, Task
from evoharness.__main__ import seed_organization
from evoharness.organization.models import ChannelBinding
from tests.helpers import incoming


def setup_work(source, settings, *, mismatch=False, ambiguous=False):
    with session_scope() as session:
        seed_organization(session)
        session.add(ChannelBinding(org_id='org-demo', space_id='space-support',
            tenant_id=source.tenant, app_id=settings.feishu_app_id, channel_id=source.chat_id))
        rows = []
        for index in range(2 if ambiguous else 1):
            row = Task(tenant=source.tenant, task_key=f'bridge-{index}',
                owner='another-owner' if mismatch else source.owner,
                title='Bound work', action='inspect', chat_id=source.chat_id,
                org_id='org-demo', space_id='space-support', workflow_kind='delegated_delivery',
                acceptance_json=json.dumps([{'kind': 'qa'}]),
                source_message_ids=json.dumps([f'source:{source.id}']))
            session.add(row); session.flush(); rows.append(row.id)
        return rows


def test_admitted_event_and_work_event_have_separate_consumers(source, approval_mode):
    ident = setup_work(source, approval_mode)[0]
    message = incoming('Bound task reply', 'bound-message')
    accepted, reason, _ = persist_event(message, event_id='channel-event')
    assert accepted, reason
    with session_scope() as session:
        events = list(session.scalars(select(InboxEvent).where(InboxEvent.task_id == ident)))
        assert len(events) == 1 and events[0].event_type == 'new_reply'
        assert json.loads(events[0].payload_json)['payload']['message_id'] == 'bound-message'
        work_event_id = events[0].id
    replay_recent_questions()
    with session_scope() as session:
        work = session.get(InboxEvent, work_event_id)
        assert work.processed_at is None and work.status == 'pending'
    persist_event(message, event_id='channel-event-duplicate')
    with session_scope() as session:
        assert len(list(session.scalars(select(InboxEvent).where(InboxEvent.task_id == ident)))) == 1


@pytest.mark.parametrize('case', ['owner', 'ambiguous', 'unbound'])
def test_no_implicit_task_routing_from_chat_or_message_text(source, approval_mode, case):
    if case != 'unbound':
        setup_work(source, approval_mode, mismatch=case == 'owner', ambiguous=case == 'ambiguous')
    accepted, reason, _ = persist_event(incoming('task_ref: work_item:1', 'untrusted-text'), event_id='ambiguous-event')
    assert accepted, reason
    with session_scope() as session:
        assert not list(session.scalars(select(InboxEvent).where(InboxEvent.task_id > 0)))
