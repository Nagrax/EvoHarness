"""Task-bound followups and schedules; firing only writes the persistent inbox."""
from __future__ import annotations

import json
import hashlib
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from evoharness.clock import utcnow
from evoharness.models import Task, WorkTimer, SystemState
from evoharness.work import inbox

MAX_ACTIVE = 50


class TimerError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _utc(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError as exc:
            raise TimerError('timer_date_invalid') from exc
    if not isinstance(value, datetime):
        raise TimerError('timer_date_invalid')
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


_WEEKDAY_NAMES = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday',
                  'saturday', 'sunday')


def _parse_hhmm(value):
    h, m = str(value).split(':')
    h, m = int(h), int(m)
    if not 0 <= h <= 23 or not 0 <= m <= 59:
        raise ValueError()
    return h, m


def _next(rule, now):
    if 'every_min' in rule:
        try:
            mins = float(rule['every_min'])
        except (TypeError, ValueError) as exc:
            raise TimerError('timer_rule_invalid') from exc
        if not 5 <= mins <= 525600:
            raise TimerError('timer_interval_too_short')
        return now + timedelta(minutes=mins)
    if 'daily' in rule or 'weekly' in rule:
        try:
            h, m = _parse_hhmm(rule['daily'] if 'daily' in rule else rule['weekly'])
            zone = ZoneInfo(str(rule.get('timezone') or 'Asia/Shanghai'))
            local = now.replace(tzinfo=timezone.utc).astimezone(zone)
            due = local.replace(hour=h, minute=m, second=0, microsecond=0)
            if 'daily' in rule:
                if due <= local:
                    due += timedelta(days=1)
                return due.astimezone(timezone.utc).replace(tzinfo=None)
            # weekly: 星期列表按 Linger cadence 的 weekdays（monday..sunday）表达。
            days = rule.get('weekdays')
            if not isinstance(days, list) or not days:
                raise ValueError()
            wanted = set()
            for day in days:
                if not isinstance(day, str) or day not in _WEEKDAY_NAMES:
                    raise ValueError()
                wanted.add(_WEEKDAY_NAMES.index(day))
            if not wanted:
                raise ValueError()
            # 0=周一，与 Linger WEEKDAYS 顺序一致；datetime.weekday() 也是 0=周一。
            for offset in range(0, 8):
                candidate = due + timedelta(days=offset)
                if candidate <= local:
                    continue
                if candidate.weekday() in wanted:
                    return candidate.astimezone(timezone.utc).replace(tzinfo=None)
            raise ValueError()
        except (ValueError, KeyError) as exc:
            raise TimerError('timer_rule_invalid') from exc
    raise TimerError('timer_rule_invalid')


def _task_owner(session, task_id, owner, *, active_required=True):
    task = session.get(Task, int(task_id))
    if task is None:
        raise TimerError('timer_task_not_found')
    if not owner or owner not in {task.owner, task.assignee_id}:
        raise TimerError('timer_owner_mismatch')
    if active_required and task.status in {'done', 'cancelled', 'paused'}:
        raise TimerError('timer_task_inactive')
    return task


def _lock_owner(session, tenant, owner):
    # Serialize count-and-insert across tasks for one owner. This is an advisory
    # transaction lock; WorkTimer rows remain the only timer state authority.
    key = 'timer-owner:' + hashlib.sha256((str(tenant) + '\0' + str(owner)).encode()).hexdigest()[:48]
    if session.get(SystemState, key) is None:
        try:
            with session.begin_nested():
                session.add(SystemState(key=key, value='lock'))
                session.flush()
        except IntegrityError:
            pass
    session.execute(update(SystemState).where(SystemState.key == key).values(value='lock'))


def set_timer(session, *, task_id, owner, kind='followup', due_at=None,
              rule=None, note, set_by='user', run_trigger='human', timer_id='', now=None):
    now = _utc(now or utcnow())
    task = _task_owner(session, task_id, owner)
    if kind not in {'followup', 'schedule'} or set_by not in {'user', 'agent'}:
        raise TimerError('timer_kind_invalid')
    if run_trigger not in {'human', 'event', 'timer'}:
        raise TimerError('timer_trigger_invalid')
    if not isinstance(note, str) or not note.strip():
        raise TimerError('timer_note_required')
    rule = dict(rule or {})
    if kind == 'schedule':
        next_due = _next(rule, now)
        due_at = _utc(due_at) if due_at is not None else next_due
    else:
        if rule:
            raise TimerError('timer_rule_invalid')
        due_at = _utc(due_at)
    if due_at <= now:
        raise TimerError('timer_due_in_past')
    if run_trigger != 'human' and (kind != 'followup' or due_at < now + timedelta(minutes=10)):
        raise TimerError('timer_unattended_limit')
    old = session.get(WorkTimer, str(timer_id)) if timer_id else None
    if old is not None and (old.task_id != task.id or old.owner != owner or old.tenant != task.tenant):
        raise TimerError('timer_scope_mismatch')
    _lock_owner(session, task.tenant, owner)
    active = list(session.scalars(select(WorkTimer).where(
        WorkTimer.tenant == task.tenant, WorkTimer.owner == owner, WorkTimer.status == 'active')))
    if (old is None or old.status != 'active') and len(active) >= MAX_ACTIVE:
        raise TimerError('timer_active_limit')
    row = old or WorkTimer(id=str(timer_id or uuid4().hex), tenant=task.tenant,
                           task_id=task.id, owner=owner, created_at=now)
    row.kind, row.due_at, row.note = kind, due_at, str(note).strip()[:2000]
    row.rule_json = json.dumps(rule, sort_keys=True)
    row.status, row.set_by, row.updated_at = 'active', set_by, now
    if old is None:
        session.add(row)
    session.flush()
    return row


def cancel_timer(session, timer_id, *, owner, task_id=None, now=None):
    row = session.get(WorkTimer, str(timer_id))
    if row is None:
        return False
    if row.owner != owner or (task_id is not None and row.task_id != int(task_id)):
        raise TimerError('timer_scope_mismatch')
    _task_owner(session, row.task_id, owner, active_required=False)
    if row.status == 'cancelled':
        return False
    row.status = 'cancelled'
    row.updated_at = now or utcnow()
    session.flush()
    return True


def apply_operations(session, *, task_id, owner, operations, run_trigger='human', now=None,
                     batch_key=''):
    now = _utc(now or utcnow())
    results = []
    for index, op in enumerate(operations):
        try:
            with session.begin_nested():
                operation_key = hashlib.sha256(json.dumps(
                    [str(task_id), str(owner), str(batch_key), index, op],
                    ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()[:32] if batch_key else ''
                result = _apply_operation(session, task_id=task_id, owner=owner,
                    op=op, run_trigger=run_trigger, now=now, operation_key=operation_key)
            results.append(result)
        except (TimerError, ValueError, TypeError, OverflowError) as exc:
            results.append({'ok': False, 'timer_id': '',
                            'reason_code': str(getattr(exc, 'code', 'timer_operation_invalid'))})
    return results


def _apply_operation(session, *, task_id, owner, op, run_trigger, now, operation_key=''):
    if not isinstance(op, dict):
        raise TimerError('timer_operation_invalid')
    if op.get('op') == 'cancel':
        if run_trigger != 'human':
            raise TimerError('timer_unattended_limit')
        changed = cancel_timer(session, op.get('timer_id', ''), owner=owner,
                               task_id=task_id, now=now)
        return {'ok': True, 'timer_id': str(op.get('timer_id') or ''),
                'reason_code': 'cancelled' if changed else 'unchanged'}
    if op.get('op', 'set') != 'set':
        raise TimerError('timer_operation_invalid')
    if operation_key:
        task = _task_owner(session, task_id, owner, active_required=False)
        _lock_owner(session, task.tenant, owner)
        old = session.get(WorkTimer, operation_key)
        if old is not None:
            if (old.task_id, old.tenant, old.owner) != (task.id, task.tenant, owner):
                raise TimerError('timer_scope_mismatch')
            return {'ok': True, 'timer_id': old.id, 'reason_code': 'replayed', 'status': old.status}
    due, kind, rule = None, 'followup', {}
    if 'in_seconds' in op:
        due = now + timedelta(seconds=float(op['in_seconds']))
    elif 'at' in op:
        due = _utc(op['at'])
    elif 'daily' in op:
        kind, rule = 'schedule', {'daily': op['daily'],
                                 'timezone': op.get('timezone', 'Asia/Shanghai')}
    elif 'every_min' in op:
        kind, rule = 'schedule', {'every_min': op['every_min']}
    else:
        raise TimerError('timer_operation_invalid')
    row = set_timer(session, task_id=task_id, owner=owner, kind=kind,
                    due_at=due, rule=rule, note=op.get('note', ''),
                    set_by='agent', run_trigger=run_trigger, now=now, timer_id=operation_key)
    return {'ok': True, 'timer_id': row.id, 'reason_code': 'created'}

def fire_due(session, *, now=None, limit=50):
    now = _utc(now or utcnow())
    rows = list(session.scalars(select(WorkTimer).where(
        WorkTimer.status == 'active', WorkTimer.due_at <= now).order_by(
        WorkTimer.due_at, WorkTimer.id).limit(max(1, int(limit)))))
    result = []
    for row in rows:
        task = session.get(Task, row.task_id)
        if task is not None and task.status == 'paused':
            # Pausing work pauses its timer; resuming still yields one followup,
            # with schedules advancing from the actual resumption time.
            continue
        if task is None or task.tenant != row.tenant or task.status in {'done', 'cancelled'}:
            row.status, row.updated_at = 'cancelled', now
            result.append({'timer_id': row.id, 'status': 'cancelled', 'reason_code': 'timer_task_inactive'})
            continue
        original_due = row.due_at
        event, created = inbox.enqueue(session, tenant=row.tenant,
            source_key=f'timer:{row.id}:{original_due.isoformat()}', kind='timer',
            task_id=row.task_id, payload={'timer_id': row.id, 'note': row.note},
            trigger='timer', now=now)
        row.fired_at, row.updated_at = now, now
        if row.kind == 'followup':
            row.status = 'done'
        else:
            row.due_at = _next(json.loads(row.rule_json), now)
        result.append({'timer_id': row.id, 'event_id': event.id, 'created': created,
                       'status': row.status})
    session.flush()
    return result
