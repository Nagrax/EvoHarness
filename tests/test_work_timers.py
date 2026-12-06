"""Task timers fire into inbox only; deterministic clock, no sleeping/models."""
import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from evoharness.models import Base, InboxEvent, Task, WorkTimer
from evoharness.work import timers

NOW = datetime(2026, 12, 2, 1, 0)


@pytest.fixture
def session():
    engine = create_engine('sqlite:///:memory:')
    Base.metadata.create_all(engine)
    with sessionmaker(engine, expire_on_commit=False).begin() as s:
        task = Task(tenant='t', task_key='k', owner='owner', title='check', action='check', chat_id='chat')
        s.add(task)
        s.flush()
        yield s, task
    engine.dispose()


def put(s, task, **kw):
    return timers.set_timer(s, task_id=task.id, owner='owner', note='look at tests', now=NOW, **kw)


def test_followup_fires_once_into_inbox_without_run(session):
    s, task = session
    row = put(s, task, due_at=NOW + timedelta(minutes=30))
    assert timers.fire_due(s, now=NOW + timedelta(minutes=29)) == []
    fired = timers.fire_due(s, now=NOW + timedelta(minutes=31))
    assert len(fired) == 1 and row.status == 'done'
    assert timers.fire_due(s, now=NOW + timedelta(days=2)) == []
    event = s.scalar(select(InboxEvent))
    assert event.status == 'pending' and event.event_type == 'timer'
    assert json.loads(event.payload_json)['trigger'] == 'timer'
    from evoharness.work.models import ExecutionRun
    assert list(s.scalars(select(ExecutionRun))) == []


def test_schedule_skips_missed_periods_and_uses_current_time(session):
    s, task = session
    row = put(s, task, kind='schedule', rule={'every_min': 10})
    late = NOW + timedelta(days=3)
    assert len(timers.fire_due(s, now=late)) == 1
    assert row.due_at == late + timedelta(minutes=10)
    assert timers.fire_due(s, now=late) == []
    assert len(list(s.scalars(select(InboxEvent)))) == 1


def test_daily_schedule_uses_named_timezone(session):
    s, task = session
    row = put(s, task, kind='schedule', rule={'daily': '09:00', 'timezone': 'Asia/Shanghai'})
    assert row.due_at == NOW + timedelta(days=1)


@pytest.mark.parametrize('kwargs,code', [
    ({'due_at': NOW}, 'timer_due_in_past'),
    ({'due_at': NOW + timedelta(minutes=5), 'run_trigger': 'event'}, 'timer_unattended_limit'),
    ({'kind': 'schedule', 'rule': {'every_min': 10}, 'run_trigger': 'timer'}, 'timer_unattended_limit'),
    ({'kind': 'schedule', 'rule': {'every_min': 4}}, 'timer_interval_too_short'),
    ({'kind': 'schedule', 'rule': {'daily': '25:00'}}, 'timer_rule_invalid'),
])
def test_invalid_and_unattended_timer_limits(session, kwargs, code):
    s, task = session
    with pytest.raises(timers.TimerError, match=code):
        put(s, task, **kwargs)
    assert list(s.scalars(select(WorkTimer))) == []


def test_limit_cancellation_and_owner_scope(session):
    s, task = session
    for _ in range(50):
        put(s, task, due_at=NOW + timedelta(minutes=30))
    with pytest.raises(timers.TimerError, match='timer_active_limit'):
        put(s, task, due_at=NOW + timedelta(minutes=30))
    row = s.scalar(select(WorkTimer))
    with pytest.raises(timers.TimerError, match='timer_scope_mismatch'):
        timers.cancel_timer(s, row.id, owner='foreign', task_id=task.id)
    assert timers.cancel_timer(s, row.id, owner='owner', task_id=task.id)
    assert put(s, task, due_at=NOW + timedelta(minutes=30)).status == 'active'
    assert timers.fire_due(s, now=NOW + timedelta(minutes=31))
    assert row.status == 'cancelled'


def test_operations_have_explicit_success_and_failure_receipts(session):
    s, task = session
    results = timers.apply_operations(s, task_id=task.id, owner='owner', now=NOW,
        run_trigger='event', operations=[{'in_seconds': 1800, 'note': 'follow up'},
            {'daily': '09:00', 'note': 'not authorized automatically'},
            {'in_seconds': 1800, 'note': ''}, {'op': 'wat'}])
    assert results[0]['ok'] and results[0]['timer_id']
    assert [r['reason_code'] for r in results[1:]] == [
        'timer_unattended_limit', 'timer_note_required', 'timer_operation_invalid']
    assert len(list(s.scalars(select(WorkTimer)))) == 1


def test_paused_task_preserves_its_timer_until_resumed(session):
    s, task = session
    row = put(s, task, kind='schedule', rule={'every_min': 10})
    task.status = 'paused'
    s.flush()
    assert timers.fire_due(s, now=NOW + timedelta(days=1)) == []
    assert row.status == 'active'
    task.status = 'queued'
    s.flush()
    assert len(timers.fire_due(s, now=NOW + timedelta(days=2))) == 1
    assert row.due_at == NOW + timedelta(days=2, minutes=10)


@pytest.mark.parametrize('finish', ['done', 'cancelled'])
def test_replayed_run_timer_operation_never_recreates_or_revives(session, finish):
    s, task = session
    operations = [{'in_seconds': 1800, 'note': 'follow up once'}]
    first = timers.apply_operations(s, task_id=task.id, owner='owner', operations=operations,
        run_trigger='event', now=NOW, batch_key='run:stable-run-id')
    row = s.get(WorkTimer, first[0]['timer_id'])
    if finish == 'done':
        timers.fire_due(s, now=NOW + timedelta(minutes=31))
    else:
        timers.cancel_timer(s, row.id, owner='owner', task_id=task.id)
    replay = timers.apply_operations(s, task_id=task.id, owner='owner', operations=operations,
        run_trigger='event', now=NOW + timedelta(hours=1), batch_key='run:stable-run-id')
    assert replay[0]['timer_id'] == first[0]['timer_id']
    assert replay[0]['reason_code'] == 'replayed'
    assert row.status == finish
    assert len(list(s.scalars(select(WorkTimer)))) == 1

def test_weekly_schedule_picks_next_listed_weekday(session):
    """Linger Routine 的「每周/工作日」两档要落到真实 rule 上，不能假装支持。"""
    s, task = session
    # NOW = 2026-12-02 01:00 UTC = 周三 09:00 Asia/Shanghai
    row = put(s, task, kind='schedule',
              rule={'weekly': '09:00', 'timezone': 'Asia/Shanghai', 'weekdays': ['monday']})
    assert row.due_at == NOW + timedelta(days=5)          # 下周一 09:00 CST
    assert len(timers.fire_due(s, now=row.due_at)) == 1
    assert row.due_at == NOW + timedelta(days=12)         # 再下一个周一
    weekdays = put(s, task, kind='schedule',
                   rule={'weekly': '09:00', 'timezone': 'Asia/Shanghai',
                         'weekdays': ['monday', 'tuesday', 'wednesday', 'thursday', 'friday']})
    assert weekdays.due_at == NOW + timedelta(days=1)     # 次日周四 09:00 CST


@pytest.mark.parametrize('rule', [
    {'weekly': '09:00'},
    {'weekly': '09:00', 'weekdays': []},
    {'weekly': '09:00', 'weekdays': ['funday']},
    {'weekly': '25:00', 'weekdays': ['monday']},
])
def test_weekly_rule_rejects_invalid_shape(session, rule):
    s, task = session
    with pytest.raises(timers.TimerError, match='timer_rule_invalid'):
        put(s, task, kind='schedule', rule=rule)
    assert list(s.scalars(select(WorkTimer))) == []
