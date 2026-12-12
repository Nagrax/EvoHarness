"""Legacy channel adapter over the single product outbox implementation."""
import logging
import json
from dataclasses import replace
from zale import outbox as _core
from zale.outbox_pacing import resolve_policy
from zale.outbox import *
from zale.governance import decisions as _governance
from app.core.config import get_settings
from app.feishu.transport import get_transport
logger = logging.getLogger(__name__)

def _precheck(session, row):
    ok, reason = _core._precheck(session, row, policy=get_settings())
    if not ok:
        return False, reason
    if row.kind == "reply":
        from app.domain.policy import ReplyTooLong, enforce_reply_budget
        try:
            enforce_reply_budget(json.loads(row.payload_json).get("text") or "")
        except ReplyTooLong:
            return False, "reply_budget"
    # DE-41 发送前治理重验：撤权/暂停及时传到发送层（决定被撤回/被替代或
    # 所在组织已暂停即拦截）。无治理绑定的意图沿用既有口径；delivery_unknown
    # 等真实回执状态不被本检查改写。
    return _governance.check_send_allowed(session, row)

def recover_expired_leases(session, *, now=None):
    return _core.recover_expired_leases(session, now=now, policy=get_settings())

def _resolve_user_token(session_factory, payload: dict) -> str:
    """解析这条回复该用谁的 user_access_token。

    优先用 payload 里显式带的 `twin_open_id`（草稿归属人）；解析失败或异常
    返回空串（= token 不可用）。是否降级机器人身份**不在这里决定**：核心
    发送链在发送前做身份冻结（R09），token 不可用且批准未显式 allow_bot_
    fallback 时意图转 waiting_authorization，只有获批才允许 bot fallback。
    """
    open_id = (payload.get("twin_open_id") or "").strip()
    if not open_id:
        return ""
    session = session_factory()
    try:
        from app.services import identity as identity_module
        settings = get_settings()
        # Actual Feishu app namespaces always use cli_ IDs. Offline/legacy
        # adapters can still inspect their explicitly unbound local fixtures.
        app_id = settings.feishu_app_id if settings.feishu_app_id.startswith("cli_") else ""
        tenant = str((payload.get("_delivery_scope") or {}).get("tenant")
                     or settings.tenant_id)
        with session.begin():
            return identity_module.usable_access_token(
                session, open_id, tenant=tenant, app_id=app_id) or ""
    except Exception as exc:  # noqa: BLE001 — 失败静默返回空串，可查日志
        logger.warning("分身身份解析失败（token 不可用，交身份冻结决策）：%s", exc)
        return ""
    finally:
        session.close()



def _reply_pacing(row):
    settings = get_settings()
    configured = resolve_policy(settings, tenant=row.tenant)
    payload = json.loads(row.payload_json)
    if (row.kind == "reply" and row.target_type == "message"
            and payload.get("delivery_cause") == "incoming_reply"
            and configured.scope == "unattended"):
        # Direct replies retain the channel's approved response window. The
        # common recipient gap/cap and all authority/identity checks still apply.
        configured = replace(configured,
            timezone=settings.daily_report_timezone,
            quiet_start=f"{settings.auto_reply_end_hour % 24:02d}:00",
            quiet_end=f"{settings.auto_reply_start_hour:02d}:00")
    return configured


def dispatch_outbox(session_factory, *, transport=None, limit=20, now=None, outbox_id=None):
    return _core.dispatch_outbox(session_factory, transport=transport or get_transport(),
        limit=limit, now=now, outbox_id=outbox_id, policy=get_settings(),
        precheck=_precheck, user_token_resolver=_resolve_user_token, pacing=_reply_pacing)
