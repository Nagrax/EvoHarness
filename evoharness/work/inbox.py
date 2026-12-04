"""Persistent task events; the WorkWorker owns the single active consumer."""
from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from evoharness.clock import utcnow
from evoharness.models import InboxEvent, Task

MAX_ATTEMPTS = 3
KINDS = frozenset({'dependency_resolved', 'new_reply', 'ci_finished', 'deadline_near', 'timer', 'delivery_unknown'})


class InboxError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def enqueue(session, *, tenant, source_key, kind, task_id, actor='', payload=None,
            trigger='event', now=None):
    now = now or utcnow()
    task = session.get(Task, int(task_id))
    if task is None or task.tenant != tenant:
        raise InboxError('inbox_task_scope_mismatch')
    if kind not in KINDS or trigger not in {'event', 'timer'}:
        raise InboxError('inbox_event_kind_invalid')
    if not str(source_key).strip():
        raise InboxError('inbox_source_key_required')
    body = {'task_id': task.id, 'revision': task.revision, 'actor': str(actor),
            'trigger': trigger, 'payload': dict(payload or {})}
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    digest = hashlib.sha256(raw.encode('utf-8')).hexdigest()
    event_id = hashlib.sha256((str(tenant) + '\0' + str(source_key)).encode('utf-8')).hexdigest()
    old = session.scalar(select(InboxEvent).where(InboxEvent.event_id == event_id))
    if old is not None:
        if old.payload_hash != digest or old.event_type != kind or old.task_id != task.id:
            raise InboxError('inbox_event_conflict')
        return old, False
    row = InboxEvent(tenant=tenant, event_id=event_id, event_type=kind,
                     source_key=str(source_key), task_id=task.id, payload_json=raw,
                     payload_hash=digest, status='pending', attempts=0,
                     received_at=now, next_at=now)
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
    except IntegrityError:
        old = session.scalar(select(InboxEvent).where(InboxEvent.event_id == event_id))
        if old is None:
            raise
        if old.payload_hash != digest or old.event_type != kind or old.task_id != task.id:
            raise InboxError('inbox_event_conflict')
        return old, False
    return row, True


def take(session, *, limit=50, now=None, lease_seconds=120):
    now = now or utcnow()
    candidates = list(session.scalars(select(InboxEvent).where(
        InboxEvent.task_id > 0, InboxEvent.source_key != '',
        InboxEvent.status == 'pending', InboxEvent.next_at <= now,
        InboxEvent.attempts < MAX_ATTEMPTS).order_by(
        InboxEvent.received_at, InboxEvent.id).limit(max(1, min(200, int(limit))))))
    taken = []
    for row in candidates:
        token = uuid4().hex
        changed = session.execute(update(InboxEvent).where(
            InboxEvent.id == row.id, InboxEvent.status == 'pending',
            InboxEvent.attempts == row.attempts).values(
                status='running', attempts=row.attempts + 1, claim_token=token,
                lease_until=now + timedelta(seconds=max(1, int(lease_seconds))))).rowcount
        if changed == 1:
            session.flush()
            session.refresh(row)
            taken.append(row)
    return taken


def complete(session, row, *, now=None):
    changed = session.execute(update(InboxEvent).where(
        InboxEvent.id == row.id, InboxEvent.status == 'running',
        InboxEvent.claim_token == row.claim_token).values(
            status='done', processed_at=now or utcnow(), done_at=now or utcnow(),
            payload_json='{}', claim_token='', lease_until=None, last_error='')).rowcount
    if changed != 1:
        raise InboxError('inbox_claim_lost')
    session.flush()


def fail(session, row, *, error, now=None):
    now = now or utcnow()
    changed = session.execute(update(InboxEvent).where(
        InboxEvent.id == row.id, InboxEvent.status == 'running',
        InboxEvent.claim_token == row.claim_token).values(
            status='failed' if row.attempts >= MAX_ATTEMPTS else 'pending',
            next_at=now + timedelta(seconds=min(300, 2 ** row.attempts)),
            claim_token='', lease_until=None, last_error=str(error)[:500])).rowcount
    if changed != 1:
        raise InboxError('inbox_claim_lost')
    session.flush()


def recover(session, *, now=None):
    now = now or utcnow()
    rows = list(session.scalars(select(InboxEvent).where(
        InboxEvent.task_id > 0, InboxEvent.source_key != '',
        InboxEvent.status == 'running', InboxEvent.lease_until <= now)))
    for row in rows:
        row.status = 'failed' if row.attempts >= MAX_ATTEMPTS else 'pending'
        row.claim_token = ''
        row.lease_until = None
        row.next_at = now
        row.last_error = 'inbox_lease_expired'
    session.flush()
    return [row.id for row in rows]


def defer(session, row, *, reason, now=None, seconds=30):
    """A capacity/authorization wait preserves the event without spending retries."""
    now = now or utcnow()
    changed = session.execute(update(InboxEvent).where(
        InboxEvent.id == row.id, InboxEvent.status == 'running',
        InboxEvent.claim_token == row.claim_token).values(
            status='pending', attempts=max(0, row.attempts - 1),
            next_at=now + timedelta(seconds=seconds), claim_token='', lease_until=None,
            last_error=str(reason)[:500])).rowcount
    if changed != 1:
        raise InboxError('inbox_claim_lost')
    session.flush()


def health(session, *, now=None):
    now = now or utcnow()
    rows = list(session.scalars(select(InboxEvent).where(
        InboxEvent.task_id > 0, InboxEvent.source_key != '',
        InboxEvent.status == 'pending').order_by(InboxEvent.received_at)))
    return {'pending': len(rows), 'oldest_pending_age_seconds':
            max(0.0, (now - rows[0].received_at).total_seconds()) if rows else None}
