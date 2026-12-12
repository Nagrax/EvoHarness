"""Trusted source owners bridge existing facts into the persistent work inbox."""
import json
from types import SimpleNamespace

from sqlalchemy import select

from zale.clock import utcnow
from zale.models import InboxEvent, Message, Source, Task, TaskEvent
from zale.organization.models import Organization
from zale.organization.service import OrganizationError, resolve_space
from zale.work import inbox, wakeups
from zale.work.intake_binding import WorkBindingError, resolve_work_binding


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


def record_thread_event(session, task_id, kind, *, key, detail, actor):
    refs = json.dumps([key])
    if session.scalar(select(TaskEvent.id).where(TaskEvent.task_id == task_id,
            TaskEvent.event_type == kind, TaskEvent.evidence_message_ids == refs)) is None:
        session.add(TaskEvent(task_id=task_id, event_type=kind, detail=detail,
                              actor=actor, evidence_message_ids=refs))
        session.flush()


def feishu_message(session, message, source, *, app_id, subscribed_only=False, unavailable=False):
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
            {'message_id': message.message_id, 'source_id': source.id,
             'thread_key': message.thread_key},
            SimpleNamespace(tenant=source.tenant, owner=source.owner,
                            org_ref=scope['org_id'], space_ref=scope['space_id']))
        subscribed = bool(bound.get('bypass_assessment'))
        if subscribed_only and not subscribed:
            return {'created': False, 'reason': 'no_subscription'}
        key = f'feishu:{app_id}:{message.message_id}:{message.revision}'
        if not unavailable:
            for ident in bound.get('context_task_ids', ()):
                record_thread_event(session, ident, 'thread_context', key=key,
                                    actor=message.sender_id, detail=message.content_text)
        if 'task_id' not in bound:
            return {'created': False, 'bypass_assessment': True, 'reason': 'context_only'}
        task = session.get(Task, bound['task_id'])
        if task.owner != source.owner:
            return {'created': False, 'reason': 'source_owner_mismatch'}
        if unavailable:
            record_thread_event(session, task.id, 'assessment_unavailable', key=key,
                                actor='assessment', detail='assessment_unavailable')
            return {'created': False, 'reason': 'assessment_unavailable'}
        # Only the exact, authorized origin can establish a subscription.
        # A broad source:<id> match does not imply ownership of every root in a group.
        from zale.config import work_subscription_enabled
        from zale.work.models import TaskThread
        if (not subscribed and work_subscription_enabled() and message.thread_key
                and message.message_id in task.source_ids()):
            session.add(TaskThread(tenant=task.tenant, task_id=task.id,
                                   thread_key=message.thread_key, role="own"))
            session.flush()
        existing = session.scalar(select(InboxEvent).where(InboxEvent.tenant == task.tenant,
                                                          InboxEvent.source_key == key))
        if existing is not None:
            return {'created': False, 'event_id': existing.event_id, 'reason': '', 'bypass_assessment': subscribed}
        row, created = inbox.enqueue(session, tenant=task.tenant, task_id=task.id,
            source_key=key,
            kind='new_reply', actor=message.sender_id,
            payload={'message_id': message.message_id, 'source_id': source.id,
                     'bypass_assessment': subscribed,
                     'source_revision': message.revision, 'app_id': app_id,
                     'binding_revision': scope['binding_revision'], 'note': message.content_text})
        return {'created': created, 'event_id': row.event_id, 'reason': '', 'bypass_assessment': subscribed}
    except (OrganizationError, WorkBindingError) as exc:
        return {'created': False, 'reason': str(exc)}


def validate_message_event(session, task, source_key, payload):
    if str(source_key).startswith("github:"):
        from zale.config import work_subscription_enabled
        from zale.work.intake_binding import subscriptions
        if (not work_subscription_enabled() or task.org_id != payload.get("org")
                or task.space_id != payload.get("space")):
            return "inbox_source_scope_changed"
        if payload.get("subscription"):
            own, _ = subscriptions(session, payload["subscription"], tenant=task.tenant,
                                   org=task.org_id, space=task.space_id)
            if not own or own.id != task.id:
                return "inbox_source_revoked"
        return ""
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
    if payload.get("bypass_assessment"):
        from zale.work.intake_binding import subscriptions
        own, _ = subscriptions(session, message.thread_key, tenant=task.tenant,
                               org=task.org_id, space=task.space_id, owner=source.owner)
        if not own or own.id != task.id:
            return "inbox_source_revoked"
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


def github_event(session, event, *, tenant, org, space, task_id=None):
    """The host supplies authorized scope. Never trust scope or task IDs from GitHub."""
    from zale.channels.github import GithubChannel
    from zale.config import work_subscription_enabled
    from zale.work.intake_binding import subscriptions
    from zale.ids import sha256_json

    trigger = GithubChannel().translate(event)
    if not trigger or not work_subscription_enabled() or not all((tenant, org, space)):
        return None
    key = trigger.thread_key
    task, contexts = subscriptions(session, key, tenant=tenant, org=org, space=space)
    if not task and not contexts and ":review:" in key:
        key = key.split(":review:")[0]
        task, contexts = subscriptions(session, key, tenant=tenant, org=org, space=space)
    if task_id is not None:
        if task and task.id != task_id:
            raise WorkBindingError("ambiguous_work_binding")
        if not task and not contexts:
            task = session.get(Task, task_id)
            if (not task or (task.tenant, task.org_id, task.space_id) != (tenant, org, space)
                    or task.status in {"done", "cancelled"}):
                raise WorkBindingError("work_binding_scope_mismatch")
            key = ""
    source_key = "github:" + sha256_json([tenant, org, space, trigger.source_key])
    for reader in contexts:
        record_thread_event(session, reader.id, "thread_context", key=source_key,
                            detail=event.body, actor=event.actor)
    if not task:
        if not contexts:
            # TaskEvent requires an existing FK. Keep unbound audit outside the work queue.
            ident = "unbound:" + source_key
            if not session.scalar(select(InboxEvent.id).where(InboxEvent.event_id == ident)):
                session.add(InboxEvent(tenant=tenant, event_id=ident, event_type="github_unbound",
                    task_id=0, status="done", processed_at=utcnow(), done_at=utcnow(),
                    payload_json=json.dumps({"thread_key": key, "org": org, "space": space})))
                session.flush()
        return None
    if event.kind == "pr_closed":
        record_thread_event(session, task.id, "delivery_closed", key=source_key, actor=event.actor,
                            detail=json.dumps({"merged": event.raw.get("merged") is True}))
        return None
    existing = session.scalar(select(InboxEvent).where(InboxEvent.tenant == tenant,
                                                      InboxEvent.source_key == source_key))
    if existing:
        if existing.task_id != task.id:
            raise WorkBindingError("ambiguous_work_binding")
        return existing
    row, _ = inbox.enqueue(session, tenant=tenant, task_id=task.id, kind=trigger.kind,
        source_key=source_key, actor=event.actor, payload={
            "thread_key": trigger.thread_key, "subscription": key, "org": org, "space": space,
            "note": event.body, "url": event.url, "conclusion": event.raw.get("conclusion", "")})
    return row


def poll_github(session, reader, *, repo, since, tenant, org, space):
    from zale.channels.github import repo_name

    events = reader.list_events(repo=repo, since=since)
    for event in events:
        if repo_name(event.repo) != repo_name(repo):
            raise WorkBindingError("github_repository_mismatch")
        github_event(session, event, tenant=tenant, org=org, space=space)
    return len(events)
