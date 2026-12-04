"""Attention limits never weaken authority, identity or receipt requirements."""
from datetime import datetime, timedelta
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from evoharness import outbox
from evoharness.models import Base, Outbox, OutboxStatus
from evoharness.outbox_pacing import PacingPolicy, admission, in_quiet_hours, claim_checks
from evoharness.ports import TransportResult

NOW = datetime(2026,12,2,4)  # 12:00 Asia/Shanghai
QUIET = datetime(2026,12,2,16)  # 00:00 Asia/Shanghai
POLICY = SimpleNamespace(deployment_mode='offline', writes_enabled=True,
    business_reply_enabled=True, auto_reply_enabled=True,
    reply_allowed_for=lambda _chat: True)


class Transport:
    def __init__(self, outcomes=None):
        self.calls = []
        self.outcomes = list(outcomes or [])
    def send_text(self, target, text, key):
        self.calls.append((target,text,key))
        return self.outcomes.pop(0) if self.outcomes else TransportResult('sent',receipt_id='receipt-'+str(len(self.calls)))
    def send_card(self, target, card, key):
        return self.send_text(target, card, key)
    def reply_text(self, target, text, key, *_args, **_kwargs):
        return self.send_text(target,text,key)


@pytest.fixture
def env(tmp_path):
    engine=create_engine('sqlite:///'+(tmp_path/'outbox.db').as_posix())
    Base.metadata.create_all(engine)
    factory=sessionmaker(engine, expire_on_commit=False)
    yield factory
    engine.dispose()


def enqueue(factory, intent='notice-1', *, auto=True, tenant='tenant-a', target='chat-a',
            kind='notice', text='fact', payload=None, now=NOW, mode='live'):
    with factory.begin() as session:
        row=outbox.enqueue(session,intent=intent,tenant=tenant,kind=kind,
            target_type='chat',target_id=target,chat_id=target,
            payload=payload or {'text':text,'auto':auto},next_at=now,
            delivery_mode=mode)
        return row.id


def dispatch(factory, *, now=NOW, transport=None, pacing=None, **kwargs):
    transport=transport or Transport()
    result=outbox.dispatch_outbox(factory,transport=transport,policy=POLICY,
                                 pacing=pacing,now=now,**kwargs)
    return transport,result


def test_pure_policy_and_timezone_boundaries():
    config=PacingPolicy()
    assert admission(now=QUIET,policy=config)=='quiet'
    assert in_quiet_hours(datetime(2026,12,2,15),timezone_name='Asia/Shanghai')
    assert not in_quiet_hours(datetime(2026,12,2,0),timezone_name='Asia/Shanghai')
    assert admission(now=NOW,policy=config,last_sent=NOW-timedelta(minutes=9))=='gap'
    assert admission(now=NOW,policy=config,last_sent=NOW-timedelta(minutes=10))==''
    assert admission(now=NOW,policy=config,sent_today=20)=='cap'
    assert admission(now=NOW,policy=config,sent_today=19)==''


@pytest.mark.parametrize('reason',['quiet','gap','cap'])
def test_hold_keeps_status_attempts_and_error_unchanged(env,reason):
    now=QUIET if reason=='quiet' else NOW
    config=PacingPolicy(min_gap_seconds=600 if reason=='gap' else 0,daily_cap=2)
    if reason in {'gap','cap'}:
        for index in range(1 if reason=='gap' else 2):
            row_id=enqueue(env,f'sent-{index}',now=now-timedelta(minutes=5+index))
            with env.begin() as session:
                row=session.get(Outbox,row_id)
                row.status='sent';row.sent_at=now-timedelta(minutes=5+index)
    pending=enqueue(env,'pending',now=now)
    transport,results=dispatch(env,now=now,pacing=config)
    assert not transport.calls
    assert [(row.status,row.error) for row in results]==[('hold',reason)]
    with env() as session:
        row=session.get(Outbox,pending)
        assert row.status=='queued' and row.attempts==0 and row.last_error==''
        assert row.claim_token=='' and row.lease_until is None


def test_manual_delivery_is_immediate_but_all_scope_is_configurable(env):
    enqueue(env,'manual',auto=False,now=QUIET)
    transport,results=dispatch(env,now=QUIET)
    assert len(transport.calls)==1 and results[0].status=='sent'
    enqueue(env,'all-scope',auto=False,now=QUIET)
    transport,results=dispatch(env,now=QUIET,pacing=PacingPolicy(scope='all'))
    assert not transport.calls and results[0].error=='quiet'


def test_revocation_is_processed_before_quiet_hold(env):
    pending = enqueue(env, 'revoked-at-night', now=QUIET)
    transport, results = dispatch(env, now=QUIET,
        precheck=lambda *_: (False, 'source_revoked'))
    assert not transport.calls
    assert [(result.status, result.error) for result in results] == [('cancelled', 'source_revoked')]
    with env() as session:
        assert session.get(Outbox, pending).status == 'cancelled'


@pytest.mark.parametrize('limit', ['gap', 'cap'])
def test_different_reply_messages_share_recipient_limits(env, limit):
    with env.begin() as session:
        for message in ['question-one', 'question-two']:
            outbox.enqueue(session, intent=message, tenant='tenant-a', kind='reply',
                target_type='message', target_id=message, chat_id='same-chat',
                payload={'text': message, 'auto': True}, next_at=NOW)
        outbox.enqueue(session, intent='other-chat', tenant='tenant-a', kind='reply',
            target_type='message', target_id='question-three', chat_id='other-chat',
            payload={'text': 'separate recipient', 'auto': True}, next_at=NOW)
    transport, results = dispatch(env, pacing=PacingPolicy(
        min_gap_seconds=600 if limit == 'gap' else 0, daily_cap=1 if limit == 'cap' else 20))
    assert [call[0] for call in transport.calls] == ['question-one', 'question-three']
    assert sum(row.status == 'hold' and row.error == limit for row in results) == 1
    with env() as session:
        held = session.scalar(select(Outbox).where(Outbox.target_id == 'question-two'))
        assert held.status == 'queued' and held.attempts == 0


def test_retry_and_unknown_reconciliation_ignore_quiet_hours(env):
    retry=enqueue(env,'retry',now=QUIET)
    unknown=enqueue(env,'unknown',now=QUIET)
    with env.begin() as session:
        row=session.get(Outbox,retry);row.status='retry_wait';row.attempts=1
        row=session.get(Outbox,unknown);row.status='delivery_unknown';row.attempts=1
    transport,results=dispatch(env,now=QUIET)
    assert len(transport.calls)==1 and results[0].status=='sent'
    with env.begin() as session:
        row=outbox.reconcile_unknown(session,unknown,receipt_id='reconciled',actor='owner')
        assert row.status=='sent' and row.receipt_message_id=='reconciled'


def test_same_authority_pending_notices_merge_with_all_intent_receipts(env):
    ids=[enqueue(env,f'merge-{i}',text=f'FACT-{i}') for i in range(3)]
    transport,results=dispatch(env)
    assert len(transport.calls)==1 and len(results)==1
    assert transport.calls[0][1]=='FACT-0\n\nFACT-1\n\nFACT-2'
    with env() as session:
        rows=[session.get(Outbox,i) for i in ids]
        assert all(row.status=='sent' and row.attempts==1 for row in rows)
        assert len({row.receipt_message_id for row in rows})==1
        assert json.loads(rows[0].merged_ids_json)==ids[1:]
        assert [row.merged_into for row in rows]==[None,ids[0],ids[0]]
        assert [json.loads(row.payload_json)['text'] for row in rows]==['FACT-0','FACT-1','FACT-2']
        assert len({row.intent_key for row in rows})==3


@pytest.mark.parametrize('difference',['tenant','identity','source','dryrun'])
def test_merge_never_crosses_scope_identity_source_or_dryrun(env,difference):
    first=enqueue(env,'a',text='A')
    args={'text':'B'}
    if difference=='tenant':args['tenant']='tenant-b'
    if difference=='identity':args['payload']={'text':'B','auto':True,'twin_open_id':'another-user'}
    if difference=='dryrun':args['mode']='dryrun'
    second=enqueue(env,'b',**args)
    if difference=='source':
        with env.begin() as session:
            # No foreign-key enforcement in this isolated synthetic DB; the
            # custom precheck isolates the merge identity comparison itself.
            session.get(Outbox,second).source_id=77
    transport,results=dispatch(env,pacing=PacingPolicy(min_gap_seconds=0),precheck=lambda *_:(True,''))
    assert len(transport.calls)==(1 if difference=='dryrun' else 2)
    with env() as session:
        assert session.get(Outbox,second).merged_into is None
        if difference=='dryrun':assert session.get(Outbox,second).status=='cancelled'


def test_revoked_pending_member_is_not_in_merged_delivery(env):
    first=enqueue(env,'allowed',text='ALLOWED')
    second=enqueue(env,'revoked',text='REVOKED')
    def check(_session,row):
        return (False,'source_revoked') if row.id==second else (True,'')
    transport,results=dispatch(env,precheck=check,pacing=PacingPolicy(min_gap_seconds=0))
    assert [call[1] for call in transport.calls]==['ALLOWED']
    with env() as session:
        assert session.get(Outbox,second).status=='cancelled'
        assert session.get(Outbox,second).merged_into is None


def test_merged_retry_keeps_payload_identity_and_single_receipt(env):
    ids=[enqueue(env,f'retry-{i}',text=f'part-{i}') for i in range(2)]
    transport=Transport([TransportResult('retryable',error='weak network',retry_after=1),
                         TransportResult('sent',receipt_id='merged-receipt')])
    dispatch(env,transport=transport,limit=1)
    with env() as session:
        rows=[session.get(Outbox,i) for i in ids]
        assert all(row.status=='retry_wait' for row in rows)
        retry_at=rows[0].next_at
    # Force a quiet hour after the retry deadline; retries bypass pacing.
    dispatch(env,transport=transport,now=QUIET,limit=1)
    assert len(transport.calls)==2
    assert transport.calls[0]==transport.calls[1]
    with env() as session:
        rows=[session.get(Outbox,i) for i in ids]
        assert all(row.status=='sent' and row.attempts==2 for row in rows)
        assert all(row.receipt_message_id=='merged-receipt' for row in rows)


def test_unknown_batch_requires_reconciliation_and_updates_every_intent(env):
    ids=[enqueue(env,f'unknown-{i}',text=f'part-{i}') for i in range(2)]
    transport=Transport([TransportResult('unknown',error='timeout')])
    dispatch(env,transport=transport)
    dispatch(env,transport=transport,now=QUIET)
    assert len(transport.calls)==1
    with env.begin() as session:
        assert all(session.get(Outbox,i).status=='delivery_unknown' for i in ids)
        # A receipt presented against either member reconciles the same batch.
        assert outbox.reconcile_unknown(session,ids[1],receipt_id='remote-proof',actor='owner')
        assert all(session.get(Outbox,i).status=='sent' for i in ids)
        assert all(session.get(Outbox,i).receipt_message_id=='remote-proof' for i in ids)


def test_compatible_card_elements_are_preserved_in_one_delivery(env):
    for index in range(2):
        enqueue(env,f'card-{index}',kind='daily',payload={'auto':True,'card':{
            'header':{'title':{'tag':'plain_text','content':'Daily'}},
            'elements':[{'tag':'div','text':{'tag':'plain_text','content':f'FACT-{index}'}}]}})
    transport,_=dispatch(env)
    assert len(transport.calls)==1
    card=transport.calls[0][1]
    assert len(card['elements'])==3
    assert card['elements'][0]['text']['content']=='FACT-0'
    assert card['elements'][2]['text']['content']=='FACT-1'


@pytest.mark.parametrize('phase',['inflight','gap','cap'])
def test_atomic_claim_rechecks_stale_admission_against_other_dispatcher(env,phase):
    ids=[enqueue(env,f'race-{i}',text=f'fact-{i}') for i in range(2)]
    config=PacingPolicy(min_gap_seconds=0 if phase=='cap' else 600,
                        daily_cap=1 if phase=='cap' else 20)
    with env() as first, env() as second:
        candidate=second.get(Outbox,ids[1])
        stale_checks=claim_checks(candidate,now=NOW,policy=config)
        root=outbox.claim_next(first,now=NOW,outbox_id=ids[0],
            admission_checks=claim_checks(first.get(Outbox,ids[0]),now=NOW,policy=config))
        assert root is not None
        first.commit()
        if phase in {'gap','cap'}:
            assert outbox.mark_sent(first,root,token=root.claim_token,
                                    receipt_id='proof',now=NOW)
            first.commit()
        assert outbox.claim_next(second,now=NOW,outbox_id=ids[1],
                                  admission_checks=stale_checks) is None
        second.commit()
    with env() as session:
        queued=session.get(Outbox,ids[1])
        assert queued.status=='queued' and queued.attempts==0


def test_real_wakeup_metadata_can_merge_across_tasks_without_losing_evidence(env):
    ids=[]
    for index,reason in enumerate(['new_reply','ci_finished']):
        ids.append(enqueue(env,f'wake|TASK-{index}|1',payload={
            'auto':True,'trigger':'event' if index==0 else 'timer',
            'text':f'【TASK-{index}】负责人 alice：{reason}',
            'owner':'alice','task_key':f'TASK-{index}','reason':reason,
            'due':f'2026-12-{10+index}','entry':f'/work/TASK-{index}',
            'revision':index+1,'notifySeq':index+1}))
    transport,_=dispatch(env)
    assert len(transport.calls)==1
    assert all(f'TASK-{i}' in transport.calls[0][1] for i in range(2))
    with env() as session:
        rows=[session.get(Outbox,i) for i in ids]
        assert all(row.status=='sent' and row.receipt_message_id for row in rows)
        assert [json.loads(row.payload_json)['task_key'] for row in rows]==['TASK-0','TASK-1']
        assert [json.loads(row.payload_json)['revision'] for row in rows]==[1,2]
        assert rows[1].merged_into==rows[0].id


@pytest.mark.parametrize('fixed_clock',[False,True])
def test_delivery_receipt_uses_completion_time_unless_clock_explicitly_injected(env,monkeypatch,fixed_clock):
    clock={'now':NOW}
    monkeypatch.setattr(outbox,'utcnow',lambda:clock['now'])
    ident=enqueue(env,'slow-send')
    class SlowTransport(Transport):
        def send_text(self,*args):
            clock['now']=NOW+timedelta(minutes=12)
            return super().send_text(*args)
    transport=SlowTransport()
    result=outbox.dispatch_outbox(env,transport=transport,policy=POLICY,limit=1,
                                 **({'now':NOW} if fixed_clock else {}))
    assert result[0].status=='sent'
    with env() as session:
        assert session.get(Outbox,ident).sent_at==(NOW if fixed_clock else clock['now'])
    if not fixed_clock:
        enqueue(env,'after-slow-send',now=clock['now'])
        result=outbox.dispatch_outbox(env,transport=transport,policy=POLICY,limit=1)
        assert result[0].status=='hold' and result[0].error=='gap'
        assert len(transport.calls)==1
