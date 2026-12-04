"""事务内入队、提交后发送、回执与恢复。

关键顺序：业务状态与 outbox 同一事务提交；发送发生在提交之后；
只有真实回执才能把状态标为 sent。超时等模糊结果停在 delivery_unknown，
等待对账，禁止盲目重发。
"""
from __future__ import annotations

import json
import logging
import random
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from evoharness.clock import utcnow
from evoharness.governance import decisions as _governance
from evoharness.ids import new_claim_token, sha256_json, sha256_text
from evoharness.ports import IDEMPOTENCY_WINDOW_SECONDS, TransportResult
logger = logging.getLogger(__name__)

from evoharness.models import (
    DailyReport,
    Experience,
    ExperienceStatus,
    Message,
    Outbox,
    OutboxStatus,
    ReplyDraft,
    DraftStatus,
    Source,
)

MAX_ATTEMPTS = 5
LEASE_SECONDS = 120
# R09：waiting_authorization 的重试间隔。token 恢复/重新批准后由 worker
# 按 next_at 自动重试（沿用既有重试/对账语义，不丢意图）。
WAITING_AUTHORIZATION_BACKOFF_SECONDS = 300


@dataclass
class DispatchResult:
    outbox_id: int
    status: str
    receipt_id: str = ""
    error: str = ""


def intent_key(*parts: str) -> str:
    return "|".join(str(part) for part in parts)


def enqueue(
    session: Session,
    *,
    intent: str,
    tenant: str,
    kind: str,
    target_type: str,
    target_id: str,
    payload: dict,
    chat_id: str = "",
    policy_version: str = "",
    experience_id: int | None = None,
    source_id: int | None = None,
    idempotency_key: str = "",
    delivery_mode: str = "live",
    next_at: datetime | None = None,
) -> Outbox:
    if delivery_mode not in {"live", "dryrun"}:
        raise ValueError(f"invalid_delivery_mode:{delivery_mode}")
    existing = session.scalar(select(Outbox).where(Outbox.intent_key == intent))
    if existing is not None:
        return existing
    payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    row = Outbox(
        intent_key=intent,
        tenant=tenant,
        kind=kind,
        chat_id=chat_id,
        target_type=target_type,
        target_id=target_id,
        payload_json=payload_json,
        payload_hash=sha256_text(payload_json),
        policy_version=policy_version,
        experience_id=experience_id,
        source_id=source_id,
        auto=bool(payload.get("auto") or payload.get("trigger") in {"event", "timer"}),
        idempotency_key=idempotency_key or f"outbox-{sha256_text(intent)[:40]}",
        delivery_mode=delivery_mode,
        next_at=next_at or utcnow(),
    )
    session.add(row)
    session.flush()
    return row


def _precheck(session: Session, row: Outbox, *, policy=None) -> tuple[bool, str]:
    if policy is None:
        raise ValueError("policy_adapter_required")
    settings = policy
    if row.kind in {"reply", "correction"}:
        try:
            payload = json.loads(row.payload_json)
        except ValueError:
            payload = {}
        draft_id = int(payload.get("draft_id") or 0)
        draft = session.get(ReplyDraft, draft_id) if draft_id else None
        if draft is not None and draft.status in {
            DraftStatus.REJECTED,
            DraftStatus.CANCELLED,
            DraftStatus.SUPERSEDED,
        }:
            return False, "draft_not_approved"
        if draft is None and draft_id:
            return False, "draft_missing"
        message = session.scalar(
            select(Message).where(Message.message_id == row.target_id)
        )
        if message is not None and message.recalled:
            return False, "message_recalled"
        if row.source_id is not None:
            source = session.get(Source, row.source_id)
            if source is None or source.revoked_at is not None or not source.enabled:
                return False, "source_revoked"
            if not source.reply_allowed or not settings.reply_allowed_for(source.chat_id):
                return False, "reply_permission_missing"
            if not settings.business_reply_enabled:
                return False, "business_reply_disabled"
        if row.experience_id is not None:
            experience = session.get(Experience, row.experience_id)
            if experience is None:
                return False, "experience_missing"
            if experience.status not in {
                ExperienceStatus.APPROVED_AUTO,
                ExperienceStatus.ASSIST,
                ExperienceStatus.CANDIDATE,
            }:
                return False, "experience_not_available"
            if experience.valid_until is not None and experience.valid_until <= utcnow():
                return False, "experience_expired"
        try:
            payload = json.loads(row.payload_json)
        except ValueError:
            payload = {}
        if payload.get("auto") and not settings.auto_reply_enabled:
            return False, "auto_reply_paused"
    if not settings.writes_enabled and row.kind != "daily":
        return False, "writes_disabled"
    if row.kind == 'notice':
        from evoharness.work.notifications import validate
        return validate(session, row, json.loads(row.payload_json))
    return True, ""


def claim_next(session: Session, *, now: datetime | None = None, outbox_id: int | None = None,
               admission_checks=()) -> Outbox | None:
    now = now or utcnow()
    query = select(Outbox)
    if outbox_id is not None:
        query = query.where(Outbox.id == outbox_id)
    else:
        query = query.where(Outbox.merged_into.is_(None))
    candidate = session.scalar(
        query
        .where(
            Outbox.status.in_(
                [OutboxStatus.QUEUED, OutboxStatus.RETRY_WAIT, OutboxStatus.WAITING_AUTHORIZATION]
            ),
            Outbox.next_at <= now,
        )
        .order_by(Outbox.next_at, Outbox.id)
        .limit(1)
    )
    if candidate is None:
        return None
    token = new_claim_token()
    lease = now + timedelta(seconds=LEASE_SECONDS)
    result = session.execute(
        update(Outbox)
        .where(
            Outbox.id == candidate.id,
            Outbox.status.in_(
                [OutboxStatus.QUEUED, OutboxStatus.RETRY_WAIT, OutboxStatus.WAITING_AUTHORIZATION]
            ),
            Outbox.attempts == candidate.attempts,
            *admission_checks,
        )
        .values(
            status=OutboxStatus.SENDING,
            claim_token=token,
            lease_until=lease,
            attempts=candidate.attempts + 1,
            updated_at=now,
        )
    )
    session.flush()
    if result.rowcount != 1:
        return None
    session.refresh(candidate)
    return candidate


def _complete(
    session: Session, row: Outbox, token: str, values: dict
) -> bool:
    result = session.execute(
        update(Outbox)
        .where(
            Outbox.id == row.id,
            Outbox.status == OutboxStatus.SENDING,
            Outbox.claim_token == token,
        )
        .values(**values)
    )
    session.flush()
    return result.rowcount == 1


def _mark_sent_one(
    session: Session, row: Outbox, *, token: str, receipt_id: str,
    now: datetime | None = None, identity: str = "",
) -> bool:
    now = now or utcnow()
    ok = _complete(
        session,
        row,
        token,
        {
            "status": OutboxStatus.SENT,
            "receipt_message_id": receipt_id,
            "sent_at": now,
            # R09 回执对账：记录真实发送身份；fallback 用 bot 发出时不得伪装本人
            "sent_identity": str(identity or "")[:16],
            "claim_token": "",
            "lease_until": None,
            "last_error": "",
            "updated_at": now,
        },
    )
    if ok:
        if row.kind in {"reply", "correction"}:
            try:
                draft_id = int(json.loads(row.payload_json).get("draft_id") or 0)
            except (TypeError, ValueError):
                draft_id = 0
            draft = session.get(ReplyDraft, draft_id) if draft_id else None
            if draft is not None and draft.status in {DraftStatus.PENDING, DraftStatus.APPROVED}:
                draft.status = DraftStatus.SENT
                draft.sent_message_id = receipt_id
        elif row.kind == "daily":
            report = session.scalar(
                select(DailyReport).where(DailyReport.delivery_intent_key == row.intent_key)
            )
            if report is not None:
                report.status = "sent"
                report.delivered_at = now
    return ok


def _mark_waiting_authorization_one(
    session: Session, row: Outbox, *, token: str, reason: str,
    now: datetime | None = None,
) -> bool:
    """授权/身份缺口（R09）：意图转 waiting_authorization，不丢意图。

    last_error 记录具体缺失（token_unavailable / decision_payload_changed /
    decision_expired / action_not_in_decision / decision_grantee_mismatch…）；
    next_at 退避，token 恢复或重新批准后 worker 自动重试；draft 保持 APPROVED。
    """
    now = now or utcnow()
    return _complete(
        session,
        row,
        token,
        {
            "status": OutboxStatus.WAITING_AUTHORIZATION,
            "last_error": f"waiting_authorization:{reason}"[:2000],
            "next_at": now + timedelta(seconds=WAITING_AUTHORIZATION_BACKOFF_SECONDS),
            "claim_token": "",
            "lease_until": None,
            "updated_at": now,
        },
    )


def _mark_failure_one(
    session: Session,
    row: Outbox,
    *,
    token: str,
    result: TransportResult,
    now: datetime | None = None,
    jitter: Callable[[], float] | None = None,
) -> bool:
    now = now or utcnow()
    if result.outcome == "unknown":
        completed = _complete(
            session,
            row,
            token,
            {
                "status": OutboxStatus.DELIVERY_UNKNOWN,
                "last_error": result.error[:2000],
                "claim_token": "",
                "lease_until": None,
                "updated_at": now,
            },
        )
        if completed:
            from evoharness.work.event_sources import delivery_unknown
            delivery_unknown(session, row, now=now)
        return completed
    if result.outcome == "retryable" and row.attempts < MAX_ATTEMPTS:
        rand = jitter or (lambda: random.uniform(0, 1))
        base = result.retry_after or min(60.0, 2.0 ** max(0, row.attempts))
        delay = base + rand() * min(10.0, max(1.0, base / 2))
        return _complete(
            session,
            row,
            token,
            {
                "status": OutboxStatus.RETRY_WAIT,
                "next_at": now + timedelta(seconds=delay),
                "last_error": result.error[:2000],
                "claim_token": "",
                "lease_until": None,
                "updated_at": now,
            },
        )
    ok = _complete(
        session,
        row,
        token,
        {
            "status": OutboxStatus.FAILED,
            "last_error": result.error[:2000],
            "claim_token": "",
            "lease_until": None,
            "updated_at": now,
        },
    )
    if ok and row.kind in {"reply", "correction"}:
        try:
            draft_id = int(json.loads(row.payload_json).get("draft_id") or 0)
        except (TypeError, ValueError):
            draft_id = 0
        draft = session.get(ReplyDraft, draft_id) if draft_id else None
        if draft is not None and draft.status == DraftStatus.APPROVED:
            draft.status = DraftStatus.FAILED
            draft.note = result.error[:500]
    return ok


def recover_expired_leases(
    session: Session, *, now: datetime | None = None, policy=None
) -> list[int]:
    now = now or utcnow()
    recovered: list[int] = []
    if policy is None:
        raise ValueError("policy_adapter_required")
    settings = policy
    for row in session.scalars(
        select(Outbox).where(
            Outbox.status == OutboxStatus.SENDING,
            Outbox.lease_until.is_not(None),
            Outbox.lease_until < now,
        )
    ):
        if settings.deployment_mode == "offline":
            new_status = OutboxStatus.DELIVERY_UNKNOWN
        else:
            age = (now - row.updated_at).total_seconds()
            new_status = (
                OutboxStatus.QUEUED
                if age <= IDEMPOTENCY_WINDOW_SECONDS
                else OutboxStatus.DELIVERY_UNKNOWN
            )
        row.status = new_status
        row.last_error = "worker lease expired"
        row.claim_token = ""
        row.lease_until = None
        row.updated_at = now
        if new_status == OutboxStatus.DELIVERY_UNKNOWN:
            from evoharness.work.event_sources import delivery_unknown
            delivery_unknown(session, row, now=now)
        recovered.append(row.id)
    session.flush()
    return recovered


def _batch_rows(session: Session, row: Outbox) -> list[Outbox]:
    try:
        ids = json.loads(row.merged_ids_json or "[]")
    except (ValueError, TypeError):
        ids = []
    members = [row]
    for item_id in ids:
        item = session.get(Outbox, int(item_id))
        if item is None or item.merged_into != row.id:
            raise ValueError("outbox_merge_member_missing")
        members.append(item)
    return members


def _merge_key(row: Outbox) -> tuple | None:
    payload = json.loads(row.payload_json)
    if row.kind not in {"notice", "reply", "correction", "daily"}:
        return None
    if payload.get("card"):
        card = payload["card"]
        if not isinstance(card, dict) or not isinstance(card.get("elements"), list):
            return None
        shape = {key: value for key, value in card.items() if key != "elements"}
    elif isinstance(payload.get("text"), str):
        shape = None
    else:
        return None
    # Wakeup metadata describes independent facts, not sending authority. Keep
    # it unchanged on each intent while comparing actual identity fields; unknown
    # fields remain conservative until their contract is classified.
    business_fields = {"text", "card", "task_key", "taskKey", "task_id", "run_id",
                       "reason", "due", "entry", "revision", "notifySeq", "trigger", "work_notice"}
    authority = {key: value for key, value in payload.items() if key not in business_fields}
    return (row.tenant, row.target_type, row.target_id, row.chat_id, row.kind,
            row.delivery_mode, row.policy_version, row.source_id, row.experience_id,
            sha256_json(authority), sha256_json(shape))


def _pacing_claim(session: Session, *, now, outbox_id, policy, pacing, results, precheck):
    from evoharness.outbox_pacing import decision, resolve_policy, claim_checks
    query = select(Outbox).where(
        Outbox.status.in_([OutboxStatus.QUEUED, OutboxStatus.RETRY_WAIT,
                          OutboxStatus.WAITING_AUTHORIZATION]),
        Outbox.next_at <= now, Outbox.merged_into.is_(None))
    if outbox_id is not None:
        query = query.where(Outbox.id == outbox_id)
    candidates = list(session.scalars(query.order_by(Outbox.next_at, Outbox.id)))
    for candidate in candidates:
        ok, reason = _precheck_batch(session, candidate, precheck)
        if not ok:
            claimed = claim_next(session, now=now, outbox_id=candidate.id)
            if claimed is not None:
                # Reclaimed batches retain one token for cancellation/receipts.
                if json.loads(claimed.merged_ids_json or '[]'):
                    _claim_batch(session, claimed, now=now, precheck=precheck,
                                 policy=policy, pacing=pacing)
                _cancel_batch(session, claimed, f"precheck:{reason}")
                results.append(DispatchResult(claimed.id, OutboxStatus.CANCELLED, error=reason))
            continue
        configured = resolve_policy(policy, tenant=candidate.tenant, explicit=pacing, intent=candidate)
        reason = decision(session, candidate, now=now, policy=configured)
        if reason:
            if not any(item.outbox_id == candidate.id and item.status == "hold" for item in results):
                results.append(DispatchResult(candidate.id, "hold", error=reason))
            continue
        claimed = claim_next(session, now=now, outbox_id=candidate.id,
            admission_checks=claim_checks(candidate, now=now, policy=configured))
        if claimed is not None:
            return claimed
    return None


def _claim_batch(session: Session, row: Outbox, *, now, precheck, policy, pacing) -> None:
    from evoharness.outbox_pacing import is_unattended, resolve_policy
    existing = _batch_rows(session, row)
    if len(existing) > 1:
        # The delivery body is frozen once a batch has made its first attempt.
        # Retries retain exactly the same members and idempotency key.
        for member in existing[1:]:
            claimed = claim_next(session, now=now, outbox_id=member.id)
            if claimed is None:
                raise ValueError("outbox_merge_claim_lost")
            claimed.claim_token = row.claim_token
            claimed.lease_until = row.lease_until
        session.flush()
        return
    configured = resolve_policy(policy, tenant=row.tenant, explicit=pacing, intent=row)
    if (not configured.enabled or row.attempts != 1
            or (configured.scope == "unattended" and not is_unattended(row))):
        return
    key = _merge_key(row)
    if key is None:
        return
    candidates = list(session.scalars(select(Outbox).where(
        Outbox.tenant == row.tenant, Outbox.target_type == row.target_type,
        Outbox.target_id == row.target_id, Outbox.chat_id == row.chat_id,
        Outbox.kind == row.kind, Outbox.status == OutboxStatus.QUEUED,
        Outbox.merged_into.is_(None), Outbox.attempts == 0,
        Outbox.next_at <= now).order_by(Outbox.id).limit(100)))
    ids = []
    for candidate in candidates:
        if candidate.id == row.id or _merge_key(candidate) != key:
            continue
        if configured.scope == "unattended" and not is_unattended(candidate):
            continue
        ok, _reason = precheck(session, candidate)
        if not ok:
            continue
        claimed = claim_next(session, now=now, outbox_id=candidate.id)
        if claimed is None:
            continue
        claimed.merged_into = row.id
        claimed.claim_token = row.claim_token
        claimed.lease_until = row.lease_until
        ids.append(claimed.id)
    row.merged_ids_json = json.dumps(ids)
    session.flush()


def _precheck_batch(session: Session, row: Outbox, precheck) -> tuple[bool, str]:
    for member in _batch_rows(session, row):
        ok, reason = precheck(session, member)
        if not ok:
            return False, reason
    return True, ""


def _cancel_batch(session: Session, row: Outbox, reason: str) -> None:
    token = row.claim_token
    for member in _batch_rows(session, row):
        if member.claim_token != token or member.status != OutboxStatus.SENDING:
            continue
        member.status = OutboxStatus.CANCELLED
        member.last_error = reason
        member.claim_token = ""
        member.lease_until = None


def _delivery_payload(session: Session, row: Outbox) -> dict:
    members = _batch_rows(session, row)
    payload = json.loads(row.payload_json)
    if len(members) == 1:
        return payload
    if payload.get("card"):
        card = dict(payload["card"])
        elements = []
        for member in members:
            if elements:
                elements.append({"tag": "hr"})
            elements.extend(json.loads(member.payload_json)["card"]["elements"])
        card["elements"] = elements
        payload["card"] = card
    else:
        payload["text"] = "\n\n".join(json.loads(member.payload_json).get("text", "")
                                        for member in members)
    return payload


def mark_sent(session: Session, row: Outbox, *, token: str, receipt_id: str,
              now=None, identity="") -> bool:
    members = _batch_rows(session, row)
    ok = _mark_sent_one(session, row, token=token, receipt_id=receipt_id, now=now, identity=identity)
    if ok:
        for member in members[1:]:
            _mark_sent_one(session, member, token=token, receipt_id=receipt_id, now=now, identity=identity)
    return ok


def mark_failure(session: Session, row: Outbox, *, token: str, result: TransportResult,
                 now=None, jitter=None) -> bool:
    members = _batch_rows(session, row)
    ok = _mark_failure_one(session, row, token=token, result=result, now=now, jitter=jitter)
    if ok:
        for member in members[1:]:
            _mark_failure_one(session, member, token=token, result=result, now=now, jitter=jitter)
            # A batch has one retry deadline, not independent random deadlines.
            member.next_at = row.next_at
    return ok


def mark_waiting_authorization(session: Session, row: Outbox, *, token: str,
                               reason: str, now=None) -> bool:
    members = _batch_rows(session, row)
    ok = _mark_waiting_authorization_one(session, row, token=token, reason=reason, now=now)
    if ok:
        for member in members[1:]:
            _mark_waiting_authorization_one(session, member, token=token, reason=reason, now=now)
    return ok


def dispatch_outbox(
    session_factory,
    *,
    transport=None,
    limit: int = 20,
    now: datetime | None = None,
    outbox_id: int | None = None,
    policy=None, precheck=None, user_token_resolver=None, pacing=None,
) -> list[DispatchResult]:
    """领取→发送→落回执。每个阶段独立事务，网络调用期间不持有写事务。"""
    if transport is None:
        raise ValueError("transport_adapter_required")
    precheck = precheck or (lambda session, row: _precheck(session, row, policy=policy))
    results: list[DispatchResult] = []
    explicit_now = now
    for _ in range(limit):
        now = explicit_now or utcnow()
        session = session_factory()
        try:
            recovered = recover_expired_leases(session, now=now, policy=policy)
            session.commit()
            row = _pacing_claim(session, now=now, outbox_id=outbox_id,
                                policy=policy, pacing=pacing, results=results, precheck=precheck)
            if row is None:
                session.commit()
                break
            token = row.claim_token
            _claim_batch(session, row, now=now, precheck=precheck, policy=policy, pacing=pacing)
            ok, reason = _precheck_batch(session, row, precheck)
            if not ok:
                _cancel_batch(session, row, f"precheck:{reason}")
                session.commit()
                results.append(DispatchResult(row.id, OutboxStatus.CANCELLED, error=reason))
                continue
            # BP-02 dryrun 边界：传输层拒绝 dryrun 意图——不调 transport、
            # 不产生真实远端副作用；意图留痕取消 + 具体原因。
            if (row.delivery_mode or "live") == "dryrun":
                _cancel_batch(session, row, "dryrun_intent_blocked")
                session.commit()
                results.append(DispatchResult(
                    row.id, OutboxStatus.CANCELLED, error="dryrun_intent_blocked"))
                continue
            payload = json.loads(row.payload_json)
            kind = row.kind
            target = row.target_id
            idem = row.idempotency_key
            # 分身发送需要 chat_id（用户身份不支持 message_id），
            # 必须在 session 关闭前取出，别在闭包外访问 ORM 对象。
            row_chat_id = row.chat_id or ""
            # R09 发送身份冻结：发送前一刻解析本人 token（resolver 异常按
            # token 不可用处理），再经统一授权与身份校验定身份——不匹配不发送。
            token_for_user = ""
            send_identity = "bot"
            if kind in {"reply", "correction"}:
                if user_token_resolver:
                    # Persist the claim and release SQLite's writer before a
                    # resolver rotates tokens in its own short transaction.
                    # Recheck the claim and all authority after that network IO.
                    claimed_id = row.id
                    trusted_tenant = row.tenant
                    session.commit()
                    try:
                        token_for_user = str(user_token_resolver(session_factory,
                            {**payload, "_delivery_scope": {"tenant": trusted_tenant}}) or "")
                    except Exception as exc:  # noqa: BLE001 — resolver 异常 = token 不可用
                        logger.warning("user token resolver failed: %s", exc)
                        token_for_user = ""
                    session.expire_all()
                    row = session.get(Outbox, claimed_id)
                    if (row is None or row.claim_token != token
                            or row.status != OutboxStatus.SENDING):
                        session.rollback()
                        results.append(DispatchResult(claimed_id, "claim_lost", error="claim_lost"))
                        continue
                    ok, reason = _precheck_batch(session, row, precheck)
                    if not ok:
                        _cancel_batch(session, row, f"precheck:{reason}")
                        session.commit()
                        results.append(DispatchResult(row.id, OutboxStatus.CANCELLED, error=reason))
                        continue
                disposition, identity, gate_reason = _governance.resolve_send_identity(
                    session, row, payload=payload, user_token_valid=bool(token_for_user),
                    now=explicit_now or utcnow())
                if disposition == _governance.SEND_IDENTITY_SEND:
                    for member in _batch_rows(session, row)[1:]:
                        member_disposition, member_identity, member_reason = _governance.resolve_send_identity(
                            session, member, payload=json.loads(member.payload_json),
                            user_token_valid=bool(token_for_user), now=explicit_now or utcnow())
                        if member_disposition != disposition or member_identity != identity:
                            disposition = (member_disposition if member_disposition != _governance.SEND_IDENTITY_SEND
                                           else _governance.SEND_IDENTITY_WAITING)
                            gate_reason = member_reason or "merged_identity_mismatch"
                            break
                if disposition == _governance.SEND_IDENTITY_WAITING:
                    mark_waiting_authorization(session, row, token=token,
                                               reason=gate_reason, now=now)
                    session.commit()
                    results.append(DispatchResult(
                        row.id, OutboxStatus.WAITING_AUTHORIZATION,
                        error=f"waiting_authorization:{gate_reason}"))
                    continue
                if disposition == _governance.SEND_IDENTITY_CANCEL:
                    _cancel_batch(session, row, f"identity_gate:{gate_reason}")
                    session.commit()
                    results.append(DispatchResult(row.id, OutboxStatus.CANCELLED,
                                                  error=gate_reason))
                    continue
                send_identity = identity
            payload = _delivery_payload(session, row)
            session.commit()
        finally:
            session.close()

        if kind in {"reply", "correction"}:
            if payload.get("card"):
                result = transport.reply_card(
                    target, payload["card"], idem, bool(payload.get("reply_in_thread"))
                )
            else:
                text = payload.get("text", "")
                # 群聊里回复要 @ 提问者：飞书的"引用回复"在群里不显眼，
                # 别人看不出这句话是回给谁的。私聊不需要 @（就两个人）。
                mention = (payload.get("mention_open_id") or "").strip()
                if mention and not payload.get("is_p2p"):
                    text = f'<at user_id="{mention}"></at> {text}'
                # 数字分身：send_identity 由发送前身份冻结决定（user=已批准本人
                # 身份且 token 可用；bot=明确机器人身份，含获批 fallback）。
                # 传输层对 user 意图缺 token 明确报错，不再静默降级（防御纵深）。
                result = transport.reply_text(
                    target, text, idem, bool(payload.get("reply_in_thread")),
                    user_access_token=token_for_user if send_identity == "user" else "",
                    user_chat_id=row_chat_id,
                    send_identity=send_identity,
                )
        elif kind == "daily":
            result = transport.send_card(target, payload.get("card", {}), idem)
        elif kind == "notice":
            result = transport.send_text(target, payload.get("text", ""), idem)
        else:
            result = TransportResult("permanent", error=f"unknown_kind:{kind}")

        session = session_factory()
        try:
            row = session.get(Outbox, row.id)
            if row is None:
                continue
            if result.outcome == "sent" and not result.receipt_id:
                result = TransportResult("unknown", error="sent_without_receipt")
            completed_at = explicit_now or utcnow()
            if result.outcome == "sent" and result.receipt_id:
                mark_sent(session, row, token=token, receipt_id=result.receipt_id, now=completed_at,
                          identity=send_identity if kind in {"reply", "correction"} else "")
                status = OutboxStatus.SENT
            else:
                mark_failure(session, row, token=token, result=result, now=completed_at)
                status = row.status
            session.commit()
            results.append(
                DispatchResult(row.id, status, receipt_id=result.receipt_id, error=result.error)
            )
        finally:
            session.close()
    return results


def list_unresolved(session: Session, *, tenant: str | None = None) -> list[Outbox]:
    query = select(Outbox).where(
        Outbox.status.in_(
            [OutboxStatus.DELIVERY_UNKNOWN, OutboxStatus.FAILED, OutboxStatus.RETRY_WAIT,
             OutboxStatus.WAITING_AUTHORIZATION]
        )
    )
    if tenant:
        query = query.where(Outbox.tenant == tenant)
    return list(session.scalars(query.order_by(Outbox.updated_at.desc())))


def reconcile_unknown(
    session: Session, outbox_id: int, *, receipt_id: str, actor: str
) -> Outbox | None:
    """人工对账：只有拿到可核对的远端 message_id 才能标记 sent。"""
    row = session.get(Outbox, outbox_id)
    if row is None or row.status != OutboxStatus.DELIVERY_UNKNOWN:
        return None
    if not receipt_id:
        return None
    root = session.get(Outbox, row.merged_into) if row.merged_into is not None else row
    if root is None or root.status != OutboxStatus.DELIVERY_UNKNOWN:
        return None
    members = _batch_rows(session, root)
    if any(member.status != OutboxStatus.DELIVERY_UNKNOWN for member in members):
        return None
    for member in members:
        member.status = OutboxStatus.SENT
        member.receipt_message_id = receipt_id
        member.sent_at = utcnow()
        member.last_error = f"reconciled by {actor}"
    session.flush()
    return row
