"""Trusted source owners bridge existing facts into the persistent work inbox."""
import json
from types import SimpleNamespace

from sqlalchemy import select

from evoharness.clock import utcnow
from evoharness.models import InboxEvent, Message, Source, Task
from evoharness.organization.models import Organization
from evoharness.organization.service import OrganizationError, resolve_space
from evoharness.work import inbox, wakeups
from evoharness.work.intake_binding import WorkBindingError, resolve_work_binding


def scan_deadlines(session, *, now=None):
    now = now or utcnow()
    created = []
    for event in wakeups.deadline_events(session, now=now):
        task = session.scalar(select(Task).where(Task.tenant == event.tenant,
                                                 Task.task_key == event.task_key))
        if task is None or task.workflow_kind != 'delegated_delivery':
            continue
        key = f'deadline:{task.id}:{task.revision}:{task.due_at.isoformat()}'
        row, added = inbox.enqueue(session, tenant=task.tenant, task_id=task.id,
            source_key=key, kind='deadline_near', now=now,
            payload={'due_at': task.due_at.isoformat()})
        if added: created.append(row.id)
    return created


def feishu_message(session, message, source, *, app_id):
    """Called after admission/ingestion in the same channel transaction.

    A channel binding and an unambiguous task source reference are both required;
    message text, a matching chat alone, and self-reported task IDs grant nothing.
    """
    if (source is None or not source.enabled or source.revoked_at is not None
            or message.tenant != source.tenant or message.source_id != source.id
            or message.chat_id != source.chat_id or message.recalled or message.is_from_bot
            or (source.thread_id and message.thread_id != source.thread_id)):
        return {'created': False, 'reason': 'source_not_authorized'}
    try:
        scope = resolve_space(session, tenant_id=source.tenant, app_id=app_id,
                              channel_id=message.chat_id, thread_scope=message.thread_id)
        if not scope['read_grant']:
            return {'created': False, 'reason': 'channel_read_not_granted'}
        org = session.get(Organization, scope['org_id'])
        if org is None or not org.enabled:
            return {'created': False, 'reason': 'organization_paused_or_missing'}
        bound = resolve_work_binding(session,
            {'message_id': message.message_id, 'source_id': source.id},
            SimpleNamespace(tenant=source.tenant, org_ref=scope['org_id'], space_ref=scope['space_id']))
        task = session.get(Task, bound['task_id'])
        if task.owner != source.owner:
            return {'created': False, 'reason': 'source_owner_mismatch'}
        key = f'feishu:{app_id}:{message.message_id}:{message.revision}'
        existing = session.scalar(select(InboxEvent).where(InboxEvent.tenant == task.tenant,
                                                          InboxEvent.source_key == key))
        if existing is not None:
            return {'created': False, 'event_id': existing.event_id, 'reason': ''}
        row, created = inbox.enqueue(session, tenant=task.tenant, task_id=task.id,
            source_key=key,
            kind='new_reply', actor=message.sender_id,
            payload={'message_id': message.message_id, 'source_id': source.id,
                     'source_revision': message.revision, 'app_id': app_id,
                     'binding_revision': scope['binding_revision'], 'note': message.content_text})
        return {'created': created, 'event_id': row.event_id, 'reason': ''}
    except (OrganizationError, WorkBindingError) as exc:
        return {'created': False, 'reason': str(exc)}


def validate_message_event(session, task, source_key, payload):
    if not str(source_key).startswith('feishu:'):
        return ''
    source = session.get(Source, payload.get('source_id'))
    if (source is None or source.tenant != task.tenant or source.owner != task.owner
            or not source.enabled or source.revoked_at is not None):
        return 'inbox_source_revoked'
    message = session.scalar(select(Message).where(Message.tenant == task.tenant,
        Message.message_id == payload.get('message_id')))
    if (message is None or message.source_id != source.id or message.recalled
            or message.revision != payload.get('source_revision')):
        return 'inbox_source_changed'
    if (message.chat_id != source.chat_id or (source.thread_id and message.thread_id != source.thread_id)
            or message.msg_type not in {part.strip() for part in source.allowed_content_types.split(',')}):
        return 'inbox_source_scope_changed'
    try:
        scope = resolve_space(session, tenant_id=source.tenant, app_id=payload.get('app_id', ''),
            channel_id=message.chat_id, thread_scope=message.thread_id)
    except OrganizationError:
        return 'inbox_channel_binding_changed'
    if (not scope['read_grant'] or scope['org_id'] != task.org_id or scope['space_id'] != task.space_id
            or scope['binding_revision'] != payload.get('binding_revision')):
        return 'inbox_channel_binding_changed'
    return ''


def delivery_unknown(session, row, *, now=None):
    snapshot = json.loads(row.payload_json).get('work_notice')
    if not isinstance(snapshot, dict) or type(snapshot.get('task_id')) is not int:
        return None
    task = session.get(Task, snapshot['task_id'])
    if (task is None or task.tenant != row.tenant or task.org_id != snapshot.get('org_id')
            or task.space_id != snapshot.get('space_id')):
        return None
    key = f'delivery-unknown:{row.id}:{row.attempts}'
    existing = session.scalar(select(InboxEvent).where(InboxEvent.tenant == task.tenant,
                                                      InboxEvent.source_key == key))
    if existing is not None:
        return existing.id
    event, _ = inbox.enqueue(session, tenant=task.tenant, task_id=task.id,
        source_key=key, kind='delivery_unknown', now=now,
        payload={'outbox_id': row.id, 'delivery_state': 'delivery_unknown'})
    return event.id
