"""Production authorization and persistent event-to-Run wiring, offline."""
import io
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from evoharness.__main__ import main
from evoharness.api import WorkApi
from evoharness.application import Application
from evoharness.clock import utcnow
from evoharness.governance import budget
from evoharness.models import InboxEvent, Task
from evoharness.work import inbox, timers
from evoharness.work.models import ExecutionRun
from evoharness.work.worker import WorkWorker, WorkerConfig
from ops.single_active import SingleActiveRefused


@pytest.fixture
def env(tmp_path):
    url = 'sqlite:///' + (tmp_path / 'events.db').as_posix()
    output = io.StringIO()
    assert main(['--db', url, '--json', 'init', '--org-id', 'org-demo'], stdout=output) == 0
    app = Application.open(url)
    api = WorkApi(app, artifacts_dir=tmp_path / 'artifacts')
    with app.transaction() as s:
        budget.set_limit(s, scope_kind='org', scope_id='org-demo', limit_tokens=100000)
        budget.set_limit(s, scope_kind='space', scope_id='space-support', limit_tokens=100000)
    worker = WorkWorker(app.session_factory, SimpleNamespace(), api._authorize_adapter(),
        event_context_factory=api.event_run_context,
        config=WorkerConfig(worker_id='events-one', event_output_root=str(tmp_path / 'runs')))
    # Keep the real event phase and production authorization; execution itself
    # is covered by executor/adapter regressions with a scripted provider.
    worker.process_run = lambda run_id: {'run_id': run_id}
    yield SimpleNamespace(app=app, api=api, worker=worker, tmp=tmp_path)
    worker.release_single_active()
    app.engine.dispose()


def task(env, *, approved=True, title='Investigate tests'):
    result = env.api.create_work_item(tenant='local', owner='founder', title=title,
        action='inspect', goal='Read the test results', acceptance=[{'kind': 'qa', 'criteria': 'Report evidence'}],
        workflow_kind='delegated_delivery', org_id='org-demo', space_id='space-support', chat_id='synthetic-chat')
    assert result['ok'], result
    ident = result['data']['id']
    assert env.api.transition_work_item(ident, to_state='queued', actor='founder')['ok']
    with env.app.transaction() as s:
        s.get(Task, ident).assigned_position = 'pos-support'
    if approved:
        approve(env, ident)
    return ident


def approve(env, ident):
    payload = env.api.run_request_payload(ident)['data']
    result = env.api.submit_approval(org_id='org-demo', actor_id='founder',
        target_type='work_item', target_id=str(ident), target_revision=payload['target_revision'],
        payload=payload['payload'], actions=['work.execute'], grantee_id='ai-support')
    assert result['ok'], result


def enqueue(env, ident, key='event-one'):
    with env.app.transaction() as s:
        row, _ = inbox.enqueue(s, tenant='local', task_id=ident, source_key=key,
                              kind='new_reply', payload={'note': 'UNIQUE-EVENT-FACT'})
        return row.id


@pytest.mark.parametrize('change,reason', [
    ('none', ''), ('revision', 'work_notice_revision_changed'),
    ('paused', 'work_notice_task_inactive'),
    ('org', 'work_notice_scope_inactive'), ('space', 'work_notice_scope_inactive'),
    ('recipient', 'work_notice_recipient_inactive'),
    ('assignment', 'work_notice_assignment_inactive'),
    ('destination', 'work_notice_destination_changed'),
])
def test_queued_work_notice_rechecks_live_facts_before_dispatch(env, change, reason):
    from evoharness import outbox
    from evoharness.models import Outbox
    from evoharness.organization.models import Assignment, BusinessSpace, Membership, Organization
    from evoharness.ports import TransportResult
    from evoharness.work.notifications import binding
    from evoharness.work.wakeups import resolve_recipient

    ident = task(env)
    with env.app.transaction() as s:
        current = s.get(Task, ident)
        snapshot = binding(s, current, resolve_recipient(current))
        row = outbox.enqueue(s, intent=f'wakeup|notice-{ident}', tenant=current.tenant,
            kind='notice', target_type='chat', target_id=current.chat_id, chat_id=current.chat_id,
            payload={'auto': True, 'text': 'PRIVATE WORK NOTICE', 'work_notice': snapshot})
        row_id = row.id
    with env.app.transaction() as s:
        current = s.get(Task, ident)
        if change == 'revision': current.revision += 1
        if change == 'paused': current.status = 'paused'
        if change == 'org': s.get(Organization, current.org_id).enabled = False
        if change == 'space': s.get(BusinessSpace, current.space_id).enabled = False
        if change == 'recipient':
            for membership in s.scalars(select(Membership).where(
                    Membership.membership_id.in_(snapshot['membership_ids']))):
                membership.status = 'revoked'
        if change == 'assignment':
            for assignment in snapshot['assignments']:
                s.get(Assignment, assignment['assignment_id']).status = 'revoked'
        if change == 'destination': current.chat_id = 'other-chat'
    sent = []
    transport = SimpleNamespace(send_text=lambda *args: (sent.append(args) or TransportResult('sent', receipt_id='verified')))
    policy = SimpleNamespace(deployment_mode='offline', writes_enabled=True)
    results = outbox.dispatch_outbox(env.app.session_factory, transport=transport,
                                     policy=policy, pacing={'enabled': False})
    assert len(sent) == (0 if reason else 1)
    assert results[0].status == ('cancelled' if reason else 'sent')
    if reason: assert results[0].error == reason
    with env.app.transaction() as s:
        assert s.get(Outbox, row_id).status == ('cancelled' if reason else 'sent')


def test_deadline_scan_enters_real_worker_inbox_once(env):
    ident = task(env)
    with env.app.transaction() as s:
        s.get(Task, ident).due_at = utcnow() + timedelta(hours=1)
    first = env.worker.run_once()
    assert len(first['inbox']['deadlines']) == 1
    with env.app.transaction() as s:
        events = list(s.scalars(select(InboxEvent).where(InboxEvent.task_id == ident)))
        assert len(events) == 1 and events[0].status == 'done'
        assert len(list(s.scalars(select(ExecutionRun).where(ExecutionRun.task_id == ident)))) == 1
    assert env.worker.run_once()['inbox']['deadlines'] == []


def test_unknown_delivery_enters_observation_inbox_without_resending(env):
    from evoharness import outbox
    from evoharness.models import Outbox
    from evoharness.ports import TransportResult
    from evoharness.work.notifications import binding
    ident = task(env)
    with env.app.transaction() as s:
        current = s.get(Task, ident)
        notice = outbox.enqueue(s, intent='wakeup|unknown', tenant=current.tenant,
            kind='notice', target_type='chat', target_id=current.chat_id, chat_id=current.chat_id,
            payload={'auto': True, 'text': 'UNCERTAIN', 'work_notice': binding(s, current, 'founder')})
        notice_id = notice.id
    sent = []
    transport = SimpleNamespace(send_text=lambda *args: (sent.append(args) or TransportResult('unknown', error='lost receipt')))
    for _ in range(2):
        outbox.dispatch_outbox(env.app.session_factory, transport=transport,
            policy=SimpleNamespace(deployment_mode='offline', writes_enabled=True), pacing={'enabled': False})
    assert len(sent) == 1
    result = env.worker.run_once()
    assert result['inbox']['reconciliation_required'] == [{'outbox_id': notice_id, 'delivery_state': 'delivery_unknown'}]
    with env.app.transaction() as s:
        assert s.get(Outbox, notice_id).status == 'delivery_unknown'
        assert not list(s.scalars(select(ExecutionRun).where(ExecutionRun.task_id == ident)))


def test_once_consumes_pending_events_before_selecting_one_run(env, monkeypatch):
    from evoharness.work import worker_cli
    ident = task(env)
    event = enqueue(env, ident)
    monkeypatch.setattr(worker_cli, 'build_worker', lambda *args, **kwargs: env.worker)
    result = worker_cli.worker_once(env.app, env.api, profile='fake')
    assert len(result['processed']) == 1 and not result['inbox']['failed']
    with env.app.transaction() as s:
        assert s.get(InboxEvent, event).status == 'done'


@pytest.mark.parametrize('change', ['none', 'before_send', 'after_retry'])
def test_different_task_notices_merge_but_each_retains_live_authority(env, change):
    from evoharness import outbox
    from evoharness.models import Outbox
    from evoharness.ports import TransportResult
    from evoharness.work.notifications import binding
    now = utcnow()
    tasks = [task(env, title='Task A'), task(env, title='Task B')]
    ids = []
    with env.app.transaction() as s:
        for ident in tasks:
            current = s.get(Task, ident)
            row = outbox.enqueue(s, intent=f'wakeup|{ident}', tenant='local', kind='notice',
                target_type='chat', target_id=current.chat_id, chat_id=current.chat_id,
                payload={'auto': True, 'owner': 'founder', 'text': f'FACT {ident}',
                         'work_notice': binding(s, current, 'founder')}, next_at=now)
            ids.append(row.id)
    calls = []
    outcomes = [TransportResult('retryable', error='temporary', retry_after=1)] if change == 'after_retry' else []
    def send(*args):
        calls.append(args)
        return outcomes.pop(0) if outcomes else TransportResult('sent', receipt_id='batch-receipt')
    transport = SimpleNamespace(send_text=send)
    policy = SimpleNamespace(deployment_mode='offline', writes_enabled=True)
    pacing = {'quiet_start': '00:00', 'quiet_end': '00:00', 'min_gap_seconds': 0}
    if change == 'before_send':
        with env.app.transaction() as s: s.get(Task, tasks[1]).status = 'paused'
    outbox.dispatch_outbox(env.app.session_factory, transport=transport, policy=policy, pacing=pacing, now=now)
    if change == 'after_retry':
        with env.app.transaction() as s:
            s.get(Task, tasks[1]).status = 'paused'
            retry_at = s.get(Outbox, ids[0]).next_at
        outbox.dispatch_outbox(env.app.session_factory, transport=transport, policy=policy,
                              pacing=pacing, now=retry_at + timedelta(seconds=1))
    assert len(calls) == 1
    with env.app.transaction() as s:
        rows = [s.get(Outbox, ident) for ident in ids]
        assert [row.status for row in rows] == (
            ['cancelled', 'cancelled'] if change == 'after_retry' else
            ['sent', 'cancelled'] if change == 'before_send' else ['sent', 'sent'])
        if change != 'before_send':
            assert json.loads(rows[0].merged_ids_json) == [ids[1]]
            assert all(f'FACT {ident}' in calls[0][1] for ident in tasks)


def test_worker_reports_unwired_notice_delivery_and_accepts_injected_dispatcher(env):
    from evoharness import outbox
    from evoharness.ports import TransportResult
    with env.app.transaction() as s:
        outbox.enqueue(s, intent='local-test-notice', tenant='local', kind='notice',
            target_type='chat', target_id='synthetic-chat', payload={'text': 'ONE'})
    result = env.worker.run_once()
    assert result['notifications']['state'] == 'waiting_channel'
    assert result['notifications']['pending'] == 1
    sent = []
    transport = SimpleNamespace(send_text=lambda *args: (sent.append(args) or TransportResult('sent', receipt_id='one')))
    env.worker.notification_dispatch = lambda factory: [r.status for r in outbox.dispatch_outbox(
        factory, transport=transport, policy=SimpleNamespace(deployment_mode='offline', writes_enabled=True))]
    result = env.worker.run_once()
    assert result['notifications']['dispatched'] == ['sent']
    assert result['notifications']['pending'] == 0 and len(sent) == 1


def test_notification_adapter_outage_does_not_stop_work_consumer_or_expose_secrets(env):
    ident = task(env)
    enqueue(env, ident)
    def unavailable(_factory):
        raise ConnectionError('synthetic-provider-secret must not reach health')
    env.worker.notification_dispatch = unavailable
    result = env.worker.run_once()
    assert len(result['processed']) == 1
    assert result['notifications']['state'] == 'dispatch_failed'
    assert result['notifications']['error_type'] == 'ConnectionError'
    assert 'synthetic-provider-secret' not in json.dumps(result)
    assert env.worker.run_once()['notifications']['state'] == 'dispatch_failed'


@pytest.mark.parametrize('change', ['source', 'revision', 'recall', 'binding', 'source_chat', 'source_thread', 'content_type'])
@pytest.mark.parametrize('after_claim', [False, True])
def test_feishu_work_source_reverified_before_run_and_at_action_boundary(env, change, after_claim):
    from evoharness.governance.authorization import AuthorizationError
    from evoharness.models import Message, Source
    from evoharness.organization.models import ChannelBinding
    from evoharness.work import scheduling
    from evoharness.work.event_sources import feishu_message
    ident = task(env)
    with env.app.transaction() as s:
        source = Source(tenant='local', owner='founder', chat_id='synthetic-chat', source_type='p2p')
        s.add(source); s.flush(); source_id = source.id
        message = Message(tenant='local', message_id='authorized-message', source_id=source.id,
                          chat_id=source.chat_id, sender_id='other-member', content_text='Inspect this',
                          create_time=int(utcnow().timestamp()))
        s.add(message)
        channel = ChannelBinding(org_id='org-demo', space_id='space-support', tenant_id='local',
                                 app_id='test-app', channel_id=source.chat_id)
        s.add(channel); s.flush(); channel_id = channel.id
        s.get(Task, ident).source_message_ids = json.dumps([f'source:{source.id}'])
        result = feishu_message(s, message, source, app_id='test-app')
        assert result['created'], result
    if after_claim:
        result = env.worker.run_once()
        assert not result['inbox']['failed'], result
        with env.app.transaction() as s:
            run = s.scalar(select(ExecutionRun).where(ExecutionRun.task_id == ident))
            context = json.loads(run.context_json)
            assert scheduling.validate_event_assignment(s, context)
    with env.app.transaction() as s:
        if change == 'source': s.get(Source, source_id).revoked_at = utcnow()
        if change == 'source_chat': s.get(Source, source_id).chat_id = 'other-chat'
        if change == 'source_thread': s.get(Source, source_id).thread_id = 'other-thread'
        if change == 'content_type': s.get(Source, source_id).allowed_content_types = 'post'
        if change == 'binding': s.get(ChannelBinding, channel_id).read_grant = False
        message = s.scalar(select(Message).where(Message.message_id == 'authorized-message'))
        if change == 'revision': message.revision += 1
        if change == 'recall': message.recalled = True
    if after_claim:
        with env.app.transaction() as s:
            with pytest.raises(AuthorizationError, match='inbox_'):
                scheduling.validate_event_assignment(s, context)
    else:
        result = env.worker.run_once()
        assert not result['inbox']['failed'], result
        assert any(entry['reason'].startswith('inbox_') for entry in result['inbox']['skipped'])
        with env.app.transaction() as s:
            assert not list(s.scalars(select(ExecutionRun).where(ExecutionRun.task_id == ident)))


def test_batch_event_builds_one_real_authorized_run_with_source_material(env):
    ident = task(env)
    first = enqueue(env, ident)
    second = enqueue(env, ident, 'event-two')
    result = env.worker.run_once()
    assert not result['inbox']['failed'], result
    with env.app.transaction() as s:
        runs = list(s.scalars(select(ExecutionRun)))
        assert len(runs) == 1
        context = json.loads(runs[0].context_json)
        assert context['trigger'] == 'event'
        assert context['authorization']['grantee_id'] == 'ai-support'
        assert len(context['inbox_events']) == 2
        assert context['inbox_events'][0]['payload']['note'] == 'UNIQUE-EVENT-FACT'
        assert env.api._authorize_adapter()(s, context, 'work.execute') is True
        assert [s.get(InboxEvent, i).status for i in [first, second]] == ['done', 'done']
    enqueue(env, ident)
    env.worker.run_once()
    with env.app.transaction() as s:
        assert len(list(s.scalars(select(ExecutionRun)))) == 1


@pytest.mark.parametrize('initial_state', ['queued', 'waiting_authorization', 'waiting_budget'])
def test_missing_approval_waits_without_losing_event_then_recovers(env, initial_state):
    ident = task(env, approved=False)
    with env.app.transaction() as s:
        s.get(Task, ident).status = initial_state
    event = enqueue(env, ident)
    env.worker.run_once()
    with env.app.transaction() as s:
        assert list(s.scalars(select(ExecutionRun))) == []
        row = s.get(InboxEvent, event)
        assert row.status == 'pending' and row.attempts == 0
        row.next_at = utcnow() - timedelta(seconds=1)
    approve(env, ident)
    result = env.worker.run_once()
    assert not result['inbox']['failed'], result
    with env.app.transaction() as s:
        assert s.get(InboxEvent, event).status == 'done'
        assert len(list(s.scalars(select(ExecutionRun)))) == 1


def test_timer_after_delivery_can_start_readonly_followup(env, monkeypatch):
    ident = task(env)
    now = utcnow()
    with env.app.transaction() as s:
        s.get(Task, ident).status = 'waiting_acceptance'
        timer = timers.set_timer(s, task_id=ident, owner='founder',
            note='CHECK-TEST-RESULTS', due_at=now + timedelta(minutes=30), now=now)
    monkeypatch.setattr('evoharness.clock.utcnow', lambda: now + timedelta(minutes=31))
    result = env.worker.run_once()
    assert not result['inbox']['failed'], result
    with env.app.transaction() as s:
        run = s.scalar(select(ExecutionRun))
        assert run is not None, result
        context = json.loads(run.context_json)
        assert context['trigger'] == 'timer'
        assert context['inbox_events'][0]['payload']['note'] == 'CHECK-TEST-RESULTS'
        assert s.get(Task, ident).status == 'waiting_acceptance'


def test_second_worker_cannot_consume_same_inbox(env):
    ident = task(env)
    enqueue(env, ident)
    env.worker.acquire_single_active()
    other = WorkWorker(env.app.session_factory, SimpleNamespace(), env.api._authorize_adapter(),
        event_context_factory=env.api.event_run_context, config=WorkerConfig(worker_id='events-two'))
    with pytest.raises(SingleActiveRefused):
        other.run_once()
    with env.app.transaction() as s:
        assert s.scalar(select(InboxEvent)).status == 'pending'
        assert list(s.scalars(select(ExecutionRun))) == []


def test_event_phase_failure_does_not_starve_approved_queue(env, monkeypatch):
    ident = task(env)
    result = env.api.start_run(ident, actor_id='ai-support', output_root=str(env.tmp / 'manual'))
    assert result['ok'], result
    monkeypatch.setattr(env.worker, 'process_events', lambda: (_ for _ in ()).throw(ValueError('broken-event')))
    result = env.worker.run_once()
    assert len(result['processed']) == 1
    assert 'broken-event' in result['inbox']['failed'][0]['reason']


def test_timer_api_is_reachable_and_enforces_task_owner(env):
    ident = task(env)
    other = task(env, title='Other task')
    created = env.api.set_work_timer(ident, actor='founder', note='SYNTHETIC-TIMER-NOTE',
                                    due_at=(utcnow() + timedelta(minutes=30)).isoformat())
    assert created['ok'], created
    timer_id = created['data']['timer_id']
    listed = env.api.list_work_timers(ident, actor='founder')
    assert [row['timer_id'] for row in listed['data']['timers']] == [timer_id]
    denied = env.api.list_work_timers(ident, actor='outsider', principal={
        'subject': 'outsider', 'org_ids': ['org-demo'], 'tenant': 'local', 'admin': False})
    assert not denied['ok'] and 'SYNTHETIC-TIMER-NOTE' not in json.dumps(denied)
    wrong = env.api.cancel_work_timer(other, timer_id=timer_id, actor='founder')
    assert not wrong['ok'] and wrong['reason_code'] == 'timer_scope_mismatch'
    assert env.api.cancel_work_timer(ident, timer_id=timer_id, actor='founder')['ok']
    assert env.api.list_work_timers(ident, actor='founder')['data']['timers'][0]['status'] == 'cancelled'


def test_clarification_response_queues_only_with_real_approval(env):
    ident = task(env)
    with env.app.transaction() as s:
        s.get(Task, ident).status = 'needs_confirmation'
    result = env.api.resolve_clarification(ident, actor='founder', answer_message_id='answer-one')
    assert result['ok'], result
    result = env.worker.run_once()
    assert not result['inbox']['failed'], result
    with env.app.transaction() as s:
        assert s.scalar(select(ExecutionRun)) is not None, result


def test_unattended_run_rechecks_live_assignment_after_queueing(env):
    from evoharness.organization.models import Membership
    ident = task(env)
    enqueue(env, ident)
    env.worker.run_once()
    with env.app.transaction() as s:
        run = s.scalar(select(ExecutionRun))
        context = json.loads(run.context_json)
        s.get(Membership, 'm-ai-support').status = 'inactive'
        s.flush()
        with pytest.raises(ValueError, match='event_assignment_inactive'):
            env.api._authorize_adapter()(s, context, 'work.execute')
