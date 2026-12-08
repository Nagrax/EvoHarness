"""Account-owned, tool-free chat storage and mandatory budget admission.

Tables are imported by migrations; this module never creates a schema at request time.
"""
from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import String, Text, Boolean, DateTime, Integer, select, update, or_, insert, exists, literal
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from evoharness.clock import utcnow
from evoharness.models import Base
from evoharness.governance.models import BudgetLimit
from evoharness.governance.budget_gateway import BudgetGateway


class ChatError(ValueError):
    pass


def identity(principal):
    tenant = str((principal or {}).get("tenant") or "").strip()
    subject = str((principal or {}).get("subject") or "").strip()
    if not tenant or not subject or max(len(tenant), len(subject)) > 128:
        raise ChatError("personal_chat_login_required")
    return tenant, subject


def personal_chat_budget_scope(principal):
    """A principal budget scope, not a business organization or caller-controlled ID."""
    return "pc:" + hashlib.sha256(json.dumps(identity(principal)).encode()).hexdigest()[:60]


class PersonalChatSession(Base):
    __tablename__ = "personal_chat_sessions"
    tenant: Mapped[str] = mapped_column(String(128), primary_key=True)
    subject: Mapped[str] = mapped_column(String(128), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    title: Mapped[str] = mapped_column(String(80), default="")
    messages_json: Mapped[str] = mapped_column(Text, default="[]")
    updated_at: Mapped[object] = mapped_column(DateTime, default=utcnow)
    active_token: Mapped[str] = mapped_column(String(32), default="")
    lease_until: Mapped[object | None] = mapped_column(DateTime, nullable=True)
    stop_requested: Mapped[bool] = mapped_column(Boolean, default=False)


class PersonalChatBudgetPolicy(Base):
    __tablename__ = "personal_chat_budget_policies"
    scope_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source: Mapped[str] = mapped_column(String(120))
    initial_limit: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[object] = mapped_column(DateTime, default=utcnow)


class PersonalChatStore:
    def __init__(self, session_factory):
        self.factory = session_factory
        self.gateway = BudgetGateway(session_factory)

    @staticmethod
    def _where(principal, session_id):
        tenant, subject = identity(principal)
        return (PersonalChatSession.tenant == tenant,
                PersonalChatSession.subject == subject,
                PersonalChatSession.session_id == session_id)

    def history(self, principal, session_id):
        with self.factory() as db:
            row = db.scalar(select(PersonalChatSession).where(*self._where(principal, session_id)))
            return json.loads(row.messages_json) if row else []

    def sessions(self, principal):
        tenant, subject = identity(principal)
        with self.factory() as db:
            rows = db.scalars(select(PersonalChatSession).where(
                PersonalChatSession.tenant == tenant, PersonalChatSession.subject == subject
            ).order_by(PersonalChatSession.updated_at.desc()).limit(100))
            return [{"id": r.session_id, "title": r.title,
                     "updated_at": r.updated_at.isoformat()} for r in rows]

    def claim(self, principal, session_id, message, *, timeout_seconds, max_output_tokens,
              default_token_limit=0):
        token = uuid4().hex
        scope = personal_chat_budget_scope(principal)
        now = utcnow()
        with self.factory.begin() as db:
            if default_token_limit > 0:
                table = BudgetLimit.__table__
                try:
                    # Savepoint also handles concurrent first-use INSERT on databases
                    # whose uniqueness checks race with NOT EXISTS. Never UPDATE a limit.
                    with db.begin_nested():
                        inserted = db.execute(insert(table).from_select(
                            [table.c.scope_kind, table.c.scope_id, table.c.limit_tokens, table.c.revision],
                            select(literal("principal"), literal(scope), literal(default_token_limit), literal(1))
                            .where(~exists(select(table.c.id).where(
                                table.c.scope_kind == "principal", table.c.scope_id == scope)))))
                        if inserted.rowcount:
                            db.add(PersonalChatBudgetPolicy(scope_id=scope,
                                source="deployment.personal_chat.default_token_limit",
                                initial_limit=default_token_limit))
                            db.flush()
                except IntegrityError:
                    pass
            # Principal budgets are optional in the generic gateway. Personal paid
            # chat explicitly requires one, in the same transaction as admission.
            limit = db.scalar(select(BudgetLimit).where(
                BudgetLimit.scope_kind == "principal", BudgetLimit.scope_id == scope).with_for_update())
            if limit is None:
                raise ChatError("personal_chat_budget_not_configured")
            row = db.scalar(select(PersonalChatSession).where(*self._where(principal, session_id)))
            if row is None:
                tenant, subject = identity(principal)
                row = PersonalChatSession(tenant=tenant, subject=subject, session_id=session_id,
                                          title=message[:80], messages_json="[]", active_token="")
                db.add(row)
                db.flush()
            changed = db.execute(update(PersonalChatSession).where(
                *self._where(principal, session_id),
                or_(PersonalChatSession.active_token == "", PersonalChatSession.lease_until < now)
            ).values(active_token=token, lease_until=now + timedelta(seconds=timeout_seconds + 30),
                     stop_requested=False))
            if changed.rowcount != 1:
                raise ChatError("personal_chat_busy")
            # Another turn may finish after the initial SELECT but before our
            # conditional claim. The successful UPDATE owns the row now; refresh
            # its history under that lock so prompt and reservation use fresh data.
            db.refresh(row)
            messages = json.loads(row.messages_json) + [{"role": "user", "content": message}]
            encoded = json.dumps(messages, ensure_ascii=False).encode("utf-8")
            if len(encoded) > 48000:
                raise ChatError("personal_chat_context_limit")
            # Byte count conservatively bounds text tokens; include wire/message
            # overhead and the provider-enforced maximum output, not a cheap guess.
            reservation = self.gateway.reserve(principal_id=scope, category="personal_chat",
                tokens=len(encoded) + 1024 + max_output_tokens, call_id=token,
                request_hash=hashlib.sha256(encoded).hexdigest(), session=db)
        return token, messages, reservation

    def stopped(self, principal, session_id, token):
        with self.factory() as db:
            row = db.scalar(select(PersonalChatSession).where(*self._where(principal, session_id)))
            return not row or row.active_token != token or row.stop_requested

    def stop(self, principal, session_id):
        with self.factory.begin() as db:
            result = db.execute(update(PersonalChatSession).where(
                *self._where(principal, session_id), PersonalChatSession.active_token != ""
            ).values(stop_requested=True))
            return bool(result.rowcount)

    def rename(self, principal, session_id, title):
        """改会话标题。空标题拒绝；超长按列宽截断而不是报错。

        标题是用户在列表里唯一能认会话的东西，所以这里先 strip 再判空：
        全空白等于没填，静默截断成空标题会让会话在列表里变成"新消息"。
        """
        clean = str(title or "").strip()
        if not clean:
            raise ChatError("personal_chat_title_required")
        with self.factory.begin() as db:
            result = db.execute(update(PersonalChatSession).where(
                *self._where(principal, session_id)
            ).values(title=clean[:80]))
            return bool(result.rowcount)

    def delete(self, principal, session_id):
        """删会话。正在生成（active_token 非空且租约未过）时拒绝。

        拒绝而不是强杀：强杀会让还在跑的 provider 调用把结果写到一个已经不存在
        的行上；调用方拿到 False 就回 personal_chat_busy，让用户先停止再删。
        """
        now = utcnow()
        with self.factory.begin() as db:
            row = db.scalar(select(PersonalChatSession).where(
                *self._where(principal, session_id)))
            if row is None:
                return False
            busy = bool(row.active_token) and row.lease_until is not None and row.lease_until > now
            if busy:
                raise ChatError("personal_chat_busy")
            db.delete(row)
            return True

    def finish(self, principal, session_id, token, messages=None):
        with self.factory.begin() as db:
            values = {"active_token": "", "lease_until": None, "stop_requested": False}
            if messages is not None:
                values.update(messages_json=json.dumps(messages, ensure_ascii=False), updated_at=utcnow())
            result = db.execute(update(PersonalChatSession).where(
                *self._where(principal, session_id), PersonalChatSession.active_token == token,
                *([PersonalChatSession.stop_requested.is_(False)] if messages is not None else [])
            ).values(**values))
            return bool(result.rowcount)
