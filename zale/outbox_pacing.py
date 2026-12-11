"""Deterministic attention limits for unattended outbound deliveries."""
from __future__ import annotations

from zale.compat import env_get, state_root

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from zoneinfo import ZoneInfo

from sqlalchemy import select, func, or_, and_
from sqlalchemy.orm import aliased

from zale.models import Outbox, OutboxStatus


def _minute(value: str) -> int:
    hour, minute = map(int, value.split(':'))
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ValueError('outbox_quiet_time_invalid')
    return hour * 60 + minute


@dataclass(frozen=True)
class PacingPolicy:
    scope: str = 'unattended'
    timezone: str = 'Asia/Shanghai'
    quiet_start: str = '23:00'
    quiet_end: str = '08:00'
    min_gap_seconds: int = 600
    daily_cap: int = 20
    enabled: bool = True

    def __post_init__(self):
        if self.scope not in {'unattended', 'all'}:
            raise ValueError('outbox_pacing_scope_invalid')
        if self.min_gap_seconds < 0 or self.daily_cap < 1:
            raise ValueError('outbox_pacing_limits_invalid')
        ZoneInfo(self.timezone)
        _minute(self.quiet_start)
        _minute(self.quiet_end)


def resolve_policy(policy=None, *, tenant='', explicit=None, intent=None) -> PacingPolicy:
    if callable(explicit):
        explicit = explicit(intent)
    if explicit is not None:
        return explicit if isinstance(explicit, PacingPolicy) else PacingPolicy(**explicit)
    resolver = getattr(policy, 'outbox_pacing_for', None)
    configured = resolver(tenant) if callable(resolver) else getattr(policy, 'outbox_pacing', None)
    if configured is not None:
        return configured if isinstance(configured, PacingPolicy) else PacingPolicy(**configured)
    values = {}
    for field, env in [('scope','SCOPE'), ('timezone','TIMEZONE'),
                       ('quiet_start','QUIET_START'), ('quiet_end','QUIET_END'),
                       ('min_gap_seconds','MIN_GAP_SECONDS'), ('daily_cap','DAILY_CAP')]:
        value = env_get('ZALE_OUTBOX_' + env)
        if value:
            values[field] = int(value) if field in {'min_gap_seconds','daily_cap'} else value
    return PacingPolicy(**values)


def is_unattended(row: Outbox) -> bool:
    try:
        payload = json.loads(row.payload_json)
    except (ValueError, TypeError):
        payload = {}
    return bool(row.auto or payload.get('trigger') in {'event', 'timer'})


def in_quiet_hours(now: datetime, *, timezone_name: str,
                   start='23:00', end='08:00') -> bool:
    local = now.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(timezone_name)) if now.tzinfo is None else now.astimezone(ZoneInfo(timezone_name))
    current = local.hour * 60 + local.minute
    lower, upper = _minute(start), _minute(end)
    if lower == upper:
        return False
    return lower <= current < upper if lower < upper else current >= lower or current < upper


def admission(*, now: datetime, policy: PacingPolicy,
              last_sent: datetime | None = None, sent_today: int = 0) -> str:
    if not policy.enabled:
        return ''
    if in_quiet_hours(now, timezone_name=policy.timezone,
                      start=policy.quiet_start, end=policy.quiet_end):
        return 'quiet'
    normalized = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    if last_sent is not None:
        previous = last_sent.replace(tzinfo=timezone.utc) if last_sent.tzinfo is None else last_sent.astimezone(timezone.utc)
        if (normalized - previous).total_seconds() < policy.min_gap_seconds:
            return 'gap'
    if sent_today >= policy.daily_cap:
        return 'cap'
    return ''


def _recipient_scope(row: Outbox, model=Outbox) -> list:
    # Message IDs identify reply endpoints, not the person's/group's attention
    # budget. Replies and chat sends to one conversation share the same limits.
    conversation = row.chat_id or (row.target_id if row.target_type == 'chat' else '')
    if conversation and row.target_type in {'message', 'chat'}:
        destination = or_(
            and_(model.target_type == 'message', model.chat_id == conversation),
            and_(model.target_type == 'chat', model.target_id == conversation))
        return [model.tenant == row.tenant, destination]
    return [model.tenant == row.tenant, model.target_type == row.target_type,
            model.target_id == row.target_id, model.chat_id == row.chat_id]


def decision(session, row: Outbox, *, now: datetime, policy: PacingPolicy) -> str:
    # Reconciliation is never dispatched automatically; an actual retry keeps
    # its original identity and idempotency key and bypasses attention limits.
    if (not policy.enabled or row.status != OutboxStatus.QUEUED or row.attempts > 0
            or row.delivery_mode == 'dryrun'
            or (policy.scope == 'unattended' and not is_unattended(row))):
        return ''
    reason = admission(now=now, policy=policy)
    if reason:
        return reason
    local = (now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now).astimezone(ZoneInfo(policy.timezone))
    start = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).replace(tzinfo=None)
    normalized = now.astimezone(timezone.utc).replace(tzinfo=None) if now.tzinfo else now
    lower = min(start, normalized - timedelta(seconds=policy.min_gap_seconds))
    recent = list(session.scalars(select(Outbox).where(
        *_recipient_scope(row),
        Outbox.status == OutboxStatus.SENT, Outbox.sent_at >= lower,
        Outbox.merged_into.is_(None))))
    if policy.scope == 'unattended':
        recent = [item for item in recent if is_unattended(item)]
    return admission(now=now, policy=policy,
                     last_sent=max((item.sent_at for item in recent), default=None),
                     sent_today=sum(item.sent_at >= start for item in recent))


def claim_checks(row: Outbox, *, now: datetime, policy: PacingPolicy) -> list:
    """Repeat database-sensitive admission in the atomic claim statement.

    A separate dispatcher must not pass the same stale read and claim another
    message for this recipient before the first send commits its receipt.
    """
    if (not policy.enabled or row.status != OutboxStatus.QUEUED or row.attempts > 0
            or row.delivery_mode == 'dryrun'
            or (policy.scope == 'unattended' and not is_unattended(row))):
        return []
    other = aliased(Outbox)
    scope = [*_recipient_scope(row, other), other.merged_into.is_(None), other.id != row.id]
    if policy.scope == 'unattended':
        scope.append(other.auto.is_(True))
    active = select(other.id).where(*scope, other.status == OutboxStatus.SENDING,
                                    other.lease_until > now).exists()
    normalized = now.astimezone(timezone.utc).replace(tzinfo=None) if now.tzinfo else now
    local = normalized.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(policy.timezone))
    start = local.replace(hour=0,minute=0,second=0,microsecond=0).astimezone(timezone.utc).replace(tzinfo=None)
    recent = select(other.id).where(*scope, other.status == OutboxStatus.SENT,
        other.sent_at > normalized - timedelta(seconds=policy.min_gap_seconds)).exists()
    count = select(func.count(other.id)).where(*scope, other.status == OutboxStatus.SENT,
                                              other.sent_at >= start).scalar_subquery()
    return [~active, ~recent, count < policy.daily_cap]
