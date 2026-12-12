"""每日流水线：授权会话同步、历史补采、任务/经验更新与日报。"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.clock import current_logical_date, previous_day_window, utcnow
from app.core.config import get_settings
from app.core.database import session_scope
from app.domain import admission, intake, reports
from app.domain import outbox as outbox_module
from app.domain import review as review_module
from app.domain import tasks as tasks_module
from app.feishu.transport import get_transport
from app.models import Message, Source, SystemState
from app.services.reply_engine import process_incoming, upsert_chat

logger = logging.getLogger(__name__)


def _infer_chat_type(settings, chat_id: str) -> str:
    """无会话元数据时推断类型。

    坑（2026-11-10 接入实证）：p2p chat_id 同样是 oc_ 前缀，按前缀判群会把
    owner 私聊登记成 group，随后按"群聊必须 @"的规则静默丢弃 owner 消息。
    显式配置的 owner 会话必须先判 p2p。
    """
    if chat_id and chat_id == (settings.feishu_owner_chat_id or "").strip():
        return "p2p"
    return "group" if chat_id.startswith("oc_") else "p2p"


def bootstrap_sources(session: Session, *, transport=None) -> list[Source]:
    settings = get_settings()
    transport = transport or get_transport()
    discovered: list[dict] = []
    discovery_ok = False
    try:
        discovered = transport.list_chats()
        discovery_ok = True
    except Exception as exc:  # noqa: BLE001
        logger.warning("列举会话失败，使用白名单登记来源: %s", exc)
    by_chat = {item["chat_id"]: item for item in discovered}
    chat_ids = set(settings.whitelist) | set(settings.reply_allowed_chats)
    chat_ids |= set(by_chat)
    # owner 会话是显式授权：即便没写进逗号白名单、也拿不到 list_chats，
    # 也必须登记来源，否则实时消息会因 source_missing 被静默丢弃。
    if (settings.feishu_owner_chat_id or "").strip():
        chat_ids.add(settings.feishu_owner_chat_id.strip())
    sources: list[Source] = []
    for chat_id in sorted(chat_ids):
        if not settings.is_whitelisted(chat_id):
            continue
        info = by_chat.get(chat_id, {})
        chat_type = info.get("chat_type") or _infer_chat_type(settings, chat_id)
        upsert_chat(session, chat_id, chat_type, info.get("name", ""))
        source = admission.ensure_source(
            session,
            tenant=settings.tenant_id,
            owner=settings.feishu_owner_open_id,
            chat_id=chat_id,
            source_type=chat_type,
            discovery="bot_list" if chat_id in by_chat else "manual",
            read_identity="bot",
            reply_identity=settings.feishu_reply_identity,
            reply_allowed=settings.reply_allowed_for(chat_id),
        )
        # 配置移除会话后，已有 Source 也必须同步撤权。
        source.reply_allowed = settings.reply_allowed_for(chat_id)
        source.reply_identity = settings.feishu_reply_identity
        # 历史行可能按 oc_ 前缀误登记成 group（见 _infer_chat_type），每次同步修正。
        if source.source_type != chat_type:
            source.source_type = chat_type
        sources.append(source)
    _reconcile_group_revocations(session, by_chat, sources, discovery_ok=discovery_ok)
    session.flush()
    return sources


def _reconcile_group_revocations(
    session: Session, by_chat: dict, sources: list[Source], *, discovery_ok: bool
) -> None:
    """群来源撤权对账（F01 实机发现的缺口）。

    机器人被移出群或群解散后，list_chats 不再返回该群；此前系统没有任何代码
    路径写入 revoked_at，来源会永久保持 enabled 并继续出现在日报与预检里。
    - 发现成功且群不再可见 → 记 revoked_at（admission/outbox/健康/日报据此阻断）；
    - 群重新可见 → 清除 revoked_at（重新入群恢复）；
    - 列举失败（discovery_ok=False）时不做批量撤权，避免抖动误杀。
    p2p 来源不在 bot_list 里，不参与本对账。
    """
    if not discovery_ok:
        return
    seen = set(sources)
    existing = list(
        session.scalars(
            select(Source).where(
                Source.tenant == get_settings().tenant_id, Source.source_type == "group"
            )
        )
    )
    for source in existing:
        if source.thread_id:
            continue
        if source.chat_id in by_chat:
            if source.revoked_at is not None:
                source.revoked_at = None
        elif source.revoked_at is None:
            source.revoked_at = utcnow()


def _process_historical_messages(
    session: Session, source: Source, start_ms: int, end_ms: int
) -> int:
    messages = list(
        session.scalars(
            select(Message)
            .where(
                Message.tenant == source.tenant,
                Message.chat_id == source.chat_id,
                Message.create_time >= start_ms,
                Message.create_time < end_ms,
                Message.recalled.is_(False),
                Message.is_from_bot.is_(False),
            )
            .order_by(Message.create_time)
        )
    )
    processed = 0
    for message in messages:
        if message.handled:
            continue
        incoming = type(
            "HistoricalIncoming",
            (),
            {
                "message_id": message.message_id,
                "chat_id": message.chat_id,
                "chat_type": source.source_type,
                "sender_id": message.sender_id,
                "sender_type": "user",
                "msg_type": message.msg_type,
                "text": message.content_text,
                "create_time": message.create_time,
                "thread_id": message.thread_id,
                "sender_name": message.sender_name,
                "mention_ids": [],
                "mention_names": [],
                "raw": message.raw_json,
                "event_time_ms": message.event_time_ms,
                "is_from_bot": False,
                "mentions_bot": message.is_mention,
                "bot_open_id": get_settings().feishu_bot_open_id,
            },
        )()
        process_incoming(
            session, incoming, source=source, shadow_override=True, now=utcnow()
        )
        processed += 1
    return processed


def sync_and_process(session: Session, *, transport=None, target_date: date | None = None) -> dict:
    settings = get_settings()
    transport = transport or get_transport()
    target_date = target_date or (current_logical_date(settings.daily_report_timezone) - timedelta(days=1))
    start_ms, end_ms = previous_day_window(target_date, settings.daily_report_timezone)
    sources = [source for source in bootstrap_sources(session, transport=transport)]
    result = {"sources": len(sources), "synced": 0, "partial": 0, "processed": 0}
    for source in sources:
        if source.revoked_at is not None or not source.enabled:
            continue
        sync = intake.sync_source_window(
            session,
            source,
            start_ms=start_ms,
            end_ms=end_ms,
            fetcher=transport,
            overlap_ms=300_000,
        )
        result["synced"] += 1
        if sync.status != "complete":
            result["partial"] += 1
            logger.warning("来源 %s 补采未完成: %s", source.chat_id, sync.error)
            continue
        result["processed"] += _process_historical_messages(session, source, start_ms, end_ms)
    return result


def _owner_identity(session) -> str:
    """报告归属者标识：优先配置/学到的 open_id，没有就用 chat_id 兜底。

    报告归属必须稳定：同一 owner 的不同轮次不能生成两份日报，
    所以这里与投递目标（chat_id/邮箱）分开计算。
    """
    settings = get_settings()
    try:
        from app.services.owner_bootstrap import resolve_owner_open_id

        learned = resolve_owner_open_id(session)
    except Exception:  # noqa: BLE001
        learned = ""
    return (
        learned
        or (settings.feishu_owner_open_id or "").strip()
        or (settings.feishu_owner_chat_id or "").strip()
    )


def _recipients(session) -> list:
    """日报收件人清单（至少包含 owner，否则一条都不发）。

    返回带 identity（报告归属与去重键）与 delivery_target（飞书投递目标）
    的轻量对象：归属键要稳定（同一人不能出两份报告），投递目标要可用
    （open_id 可能未知，退 chat_id / 邮箱）。
    """
    from dataclasses import dataclass

    from app.services import roster as roster_module

    @dataclass
    class Recipient:
        identity: str
        target_type: str
        target_id: str

    settings = get_settings()
    result: list[Recipient] = []

    roster = roster_module.build_roster(session)
    if roster.owner is not None:
        target_type, target_id = settings.owner_target()
        result.append(
            Recipient(
                identity=roster.owner.open_id or target_id,
                target_type=target_type or "chat_id",
                target_id=target_id or roster.owner.chat_id,
            )
        )
    for user in roster.users:
        if not user.open_id:
            continue
        result.append(
            Recipient(
                identity=user.open_id,
                target_type="chat_id" if user.chat_id.startswith("oc_") else "open_id",
                target_id=user.chat_id or user.open_id,
            )
        )
    if not result:
        # 极端兜底：没有任何使用者信息时仍按旧行为发给 owner 目标，
        # 否则配置不全的部署会静默地一条日报都不发。
        target_type, target_id = settings.owner_target()
        if target_id:
            result.append(Recipient(identity=target_id, target_type=target_type,
                                    target_id=target_id))
    return result


def _last_report_date(session: Session, tenant: str, owner: str) -> date | None:
    rows = list(
        session.scalars(
            select(reports.DailyReport)
            .where(reports.DailyReport.tenant == tenant, reports.DailyReport.owner == owner)
            .order_by(reports.DailyReport.logical_date.desc())
            .limit(1)
        )
    )
    if not rows:
        return None
    return date.fromisoformat(rows[0].logical_date)


def run_daily_pipeline(
    *,
    now: datetime | None = None,
    transport=None,
    report_date: date | None = None,
) -> dict:
    settings = get_settings()
    now = now or utcnow()
    transport = transport or get_transport()
    report_date = report_date or current_logical_date(settings.daily_report_timezone)
    summary = {"reports": [], "outbox": [], "sync": {}}
    try:
        with session_scope() as session:
            summary["expiredDrafts"] = review_module.expire_stale_drafts(session, now=now)
            owner_id = _owner_identity(session)
            last = _last_report_date(session, settings.tenant_id, owner_id)
            start = (last + timedelta(days=1)) if last else report_date
            # 已生成当天日报后仍要重算最近一天，才能吸收迟到消息/回执。
            if start > report_date:
                start = report_date
            if start < report_date - timedelta(days=7):
                start = report_date - timedelta(days=7)
            sync_results = []
            sync_cursor = start
            while sync_cursor <= report_date:
                sync_results.append(
                    sync_and_process(
                        session, transport=transport,
                        target_date=sync_cursor - timedelta(days=1),
                    )
                )
                sync_cursor += timedelta(days=1)
            summary["sync"] = {
                "runs": sync_results,
                "sources": max((item["sources"] for item in sync_results), default=0),
                "processed": sum(item["processed"] for item in sync_results),
                "partial": sum(item["partial"] for item in sync_results),
            }
            cursor = start
            while cursor <= report_date:
                # 多用户：给每位使用者各出一份（内容按人裁剪），
                # 而不是只给 owner 出一份。收件人来自实际互动数据。
                for recipient in _recipients(session):
                    generated = reports.generate_report(
                        session,
                        logical_date=cursor,
                        tenant=settings.tenant_id,
                        owner=recipient.identity,
                        timezone=settings.daily_report_timezone,
                        delivery_target=(recipient.target_type, recipient.target_id),
                    )
                    summary["reports"].append(
                        {
                            "date": cursor.isoformat(),
                            "recipient": recipient.identity[-8:] or "-",
                            "created": generated.created,
                            "revised": generated.revised,
                            "outbox_id": generated.outbox_id,
                        }
                    )
                cursor += timedelta(days=1)
    except Exception as exc:  # noqa: BLE001 - 调度器不能中断
        logger.exception("每日流水线失败")
        summary["error"] = str(exc)
        return summary
    try:
        result = outbox_module.dispatch_outbox(
            __import__("app.core.database", fromlist=["SessionLocal"]).SessionLocal,
            transport=transport,
        )
        summary["outbox"] = [
            {"id": item.outbox_id, "status": item.status, "error": item.error}
            for item in result
        ]
    except Exception as exc:  # noqa: BLE001
        logger.exception("日报投递失败")
        summary["error"] = str(exc)
    return summary


def _day_window() -> tuple[int, int]:
    """兼容旧调用：昨天自然日窗口。"""
    settings = get_settings()
    today = current_logical_date(settings.daily_report_timezone)
    return previous_day_window(today - timedelta(days=1), settings.daily_report_timezone)


def _chat_allowed(chat_id: str) -> bool:
    return get_settings().is_whitelisted(chat_id)


def run_daily_pipeline_compat() -> None:
    run_daily_pipeline()
