"""Task notice snapshots are routing facts, never a substitute for live authority."""
from sqlalchemy import select

from evoharness.clock import utcnow
from evoharness.models import Outbox, OutboxStatus, Task
from evoharness.organization.models import BusinessSpace, Membership, Organization
from evoharness.organization.service import _live
from evoharness.work import scheduling, wakeups


def binding(session, task: Task, recipient: str) -> dict:
    members = list(session.scalars(select(Membership).where(
        Membership.org_id == task.org_id, Membership.principal_id == recipient)))
    return {'task_id': task.id, 'task_key': task.task_key, 'revision': task.revision,
            'org_id': task.org_id, 'space_id': task.space_id, 'recipient': recipient,
            'membership_ids': sorted(member.membership_id for member in members if _live(member, utcnow())),
            'assignments': scheduling.qualified_assignments(session, task)}


def validate(session, row, payload: dict) -> tuple[bool, str]:
    snapshot = payload.get('work_notice')
    if snapshot is None:
        # Old wakeup intents lack enough authority to send safely. Unrelated
        # channel notices keep their existing adapter authorization contract.
        if row.kind == 'notice' and row.intent_key.startswith('wakeup|') and payload.get('task_key'):
            return False, 'work_notice_binding_required'
        return True, ''
    if not isinstance(snapshot, dict):
        return False, 'work_notice_binding_invalid'
    ident = snapshot.get('task_id')
    task = session.get(Task, ident) if isinstance(ident, int) and not isinstance(ident, bool) else None
    if (task is None or task.tenant != row.tenant or task.task_key != snapshot.get('task_key')
            or task.org_id != snapshot.get('org_id') or task.space_id != snapshot.get('space_id')):
        return False, 'work_notice_scope_changed'
    if task.revision != snapshot.get('revision'):
        return False, 'work_notice_revision_changed'
    if task.status in {'done', 'cancelled', 'paused'}:
        return False, 'work_notice_task_inactive'
    org = session.get(Organization, task.org_id)
    space = session.get(BusinessSpace, task.space_id)
    if org is None or not org.enabled or space is None or not space.enabled or space.org_id != task.org_id:
        return False, 'work_notice_scope_inactive'
    recipient = snapshot.get('recipient')
    if not recipient or recipient != wakeups.resolve_recipient(task):
        return False, 'work_notice_recipient_changed'
    members = list(session.scalars(select(Membership).where(
        Membership.org_id == task.org_id, Membership.principal_id == recipient)))
    if not any(member.membership_id in snapshot.get('membership_ids', [])
               and _live(member, utcnow()) for member in members):
        return False, 'work_notice_recipient_inactive'
    previous = snapshot.get('assignments', [])
    if not any(item in previous for item in scheduling.qualified_assignments(session, task)):
        return False, 'work_notice_assignment_inactive'
    if row.target_type != 'chat' or row.target_id != task.chat_id or row.chat_id != task.chat_id:
        return False, 'work_notice_destination_changed'
    return True, ''


def health(session, *, dispatcher_available=False) -> dict:
    pending = list(session.scalars(select(Outbox).where(Outbox.kind == 'notice',
        Outbox.status.in_([OutboxStatus.QUEUED, OutboxStatus.RETRY_WAIT, OutboxStatus.WAITING_AUTHORIZATION]),
        Outbox.merged_into.is_(None)).order_by(Outbox.created_at)))
    unknown = list(session.scalars(select(Outbox.id).where(Outbox.kind == 'notice',
        Outbox.status == OutboxStatus.DELIVERY_UNKNOWN, Outbox.merged_into.is_(None))))
    return {'pending': len(pending), 'delivery_unknown': len(unknown),
            'oldest_pending_age_seconds': max(0, (utcnow() - pending[0].created_at).total_seconds()) if pending else None,
            'state': 'dispatcher_available' if dispatcher_available else 'waiting_channel' if pending else 'idle',
            'delivery_owner': 'worker_adapter' if dispatcher_available else 'external_channel_adapter'}
