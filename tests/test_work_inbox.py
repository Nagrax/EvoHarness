"""Durable inbox semantics in isolated databases, never a deployment DB."""
import json
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from evoharness.clock import utcnow
from evoharness.models import Base, InboxEvent, Task
from evoharness.work import inbox


@pytest.fixture
def session():
    engine = create_engine('sqlite:///:memory:')
    Base.metadata.create_all(engine)
    with sessionmaker(engine, expire_on_commit=False).begin() as session:
        task = Task(tenant='a', task_key='k', owner='owner', title='test', action='check', chat_id='chat')
        session.add(task)
        session.flush()
        yield session, task
    engine.dispose()


def add(session, task, key='e1', **kw):
    return inbox.enqueue(session, tenant=task.tenant, task_id=task.id,
                         source_key=key, kind='new_reply', **kw)


def test_work_consumer_does_not_claim_or_complete_channel_replay_rows(session):
    s, task = session
    channel = InboxEvent(tenant=task.tenant, event_id='channel-message',
        event_type='im.message.receive_v1', message_id='real-message')
    s.add(channel)
    s.flush()
    work, _ = add(s, task)
    assert inbox.health(s)['pending'] == 1
    assert [row.id for row in inbox.take(s)] == [work.id]
    assert channel.status == 'pending' and channel.processed_at is None
    channel.status = 'running'
    channel.lease_until = utcnow() - timedelta(seconds=10)
    assert inbox.recover(s) == []
    assert channel.status == 'running' and channel.processed_at is None


def test_source_replay_after_completion_keeps_original_id_and_no_payload(session):
    s, task = session
    first, created = add(s, task, payload={'note': 'synthetic-private-body'})
    assert created
    taken = inbox.take(s)
    assert [r.id for r in taken] == [first.id]
    assert first.attempts == 1
    inbox.complete(s, first)
    s.refresh(first)
    assert first.status == 'done' and first.payload_json == '{}'
    same, created = add(s, task, payload={'note': 'synthetic-private-body'})
    assert not created and same.id == first.id
    assert inbox.take(s) == []


def test_conflicting_source_is_rejected_and_tenants_do_not_collide(session):
    s, task = session
    first, _ = add(s, task, payload={'v': 1})
    with pytest.raises(inbox.InboxError, match='inbox_event_conflict'):
        add(s, task, payload={'v': 2})
    other = Task(tenant='b', task_key='k', owner='owner', title='test', action='check', chat_id='chat')
    s.add(other)
    s.flush()
    second, created = add(s, other, payload={'v': 1})
    assert created and second.id != first.id
    with pytest.raises(inbox.InboxError, match='scope_mismatch'):
        inbox.enqueue(s, tenant='b', source_key='x', task_id=task.id, kind='new_reply')


def test_batch_claim_is_exclusive_and_failure_is_bounded(session):
    s, task = session
    now = utcnow()
    row, _ = add(s, task, now=now)
    for attempt in range(1, 4):
        claimed = inbox.take(s, now=now)
        assert [r.id for r in claimed] == [row.id]
        assert inbox.take(s, now=now) == []
        assert row.attempts == attempt
        inbox.fail(s, row, error='temporary', now=now)
        s.refresh(row)
        assert row.status == ('failed' if attempt == 3 else 'pending')
        now += timedelta(seconds=10)
    assert inbox.take(s, now=now) == []


def test_crash_recovery_preserves_event_and_retries_once(session):
    s, task = session
    now = utcnow()
    row, _ = add(s, task, now=now)
    inbox.take(s, now=now, lease_seconds=5)
    assert inbox.recover(s, now=now + timedelta(seconds=4)) == []
    assert inbox.recover(s, now=now + timedelta(seconds=6)) == [row.id]
    taken = inbox.take(s, now=now + timedelta(seconds=6))
    assert len(taken) == 1 and taken[0].attempts == 2
    assert json.loads(taken[0].payload_json)['task_id'] == task.id


def test_migrate_v17_inbox_preserves_old_rows(tmp_path):
    from evoharness.migrations import migrate
    engine = create_engine('sqlite:///' + (tmp_path / 'old.db').as_posix())
    with engine.begin() as conn:
        conn.execute(text('CREATE TABLE system_state (key VARCHAR PRIMARY KEY, value TEXT, updated_at DATETIME)'))
        conn.execute(text("INSERT INTO system_state VALUES ('schema_version','17','2026-01-01')"))
        conn.execute(text('CREATE TABLE inbox_events (id INTEGER PRIMARY KEY, tenant VARCHAR, event_id VARCHAR UNIQUE, event_type VARCHAR, message_id VARCHAR, payload_hash VARCHAR, received_at DATETIME, processed_at DATETIME)'))
        conn.execute(text("INSERT INTO inbox_events VALUES (1,'a','old','new_reply','','','2026-01-01','2026-01-02')"))
    assert migrate(engine)['ok']
    with sessionmaker(engine).begin() as s:
        old = s.get(InboxEvent, 1)
        assert old.event_id == 'old' and old.status == 'done'
        assert old.done_at is not None and old.payload_json == '{}'
    assert migrate(engine)['changes'] == ['already-current']
    engine.dispose()
