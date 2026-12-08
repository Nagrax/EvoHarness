"""Managed personal chat: trusted profile, no Agent/tools/files/skill retrieval."""
from __future__ import annotations

import asyncio
import inspect
import json
import math
import re
import time
from dataclasses import dataclass, field

from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError

from evoharness.personal_chat import ChatError, PersonalChatStore, identity
from evoharness.governance.budget import BudgetError
from evoharness.governance.budget_gateway import record_context, require_record


@dataclass(frozen=True)
class PersonalChatConfig:
    api_base: str
    api_key: str = field(repr=False)
    model: str
    timeout_seconds: float = 90
    max_output_tokens: int = 2048
    default_token_limit: int = 0
    provider: object = field(default=None, repr=False)
    # 「思考强度」档位（Linger Runtime 设置的第四行）。空串 = 不传该参数，
    # 沿用网关默认；只有用户在 Runtime 设置里真的选了才带上。
    reasoning_effort: str = ""


@dataclass(frozen=True)
class PersonalChatReply:
    text: str
    usage_tokens: int | None = None


class OpenAIProvider:
    async def complete(self, config, messages):
        require_record(category="personal_chat")
        from openai import AsyncOpenAI
        # Explicit key/base, no SDK environment fallback, automatic retries or tools.
        async with AsyncOpenAI(api_key=config.api_key, base_url=config.api_base,
                               timeout=config.timeout_seconds, max_retries=0) as client:
            kwargs = {}
            effort = (getattr(config, "reasoning_effort", "") or "").strip()
            if effort:
                # 只有用户显式选过档位才带上；不选就不传，避免替网关做主。
                kwargs["reasoning_effort"] = effort
            response = await client.chat.completions.create(
                model=config.model, messages=messages, max_tokens=config.max_output_tokens,
                stream=False, **kwargs)
            message = response.choices[0].message
            if message.tool_calls or not isinstance(message.content, str) or not message.content.strip():
                raise ChatError("personal_chat_invalid_response")
            return PersonalChatReply(message.content,
                response.usage.total_tokens if response.usage else None)


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    message: str = Field(min_length=1, max_length=12000)


class StopRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")


class RenameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    title: str = Field(min_length=1, max_length=200)


class DeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")


def _event(kind, **payload):
    return "data: " + json.dumps({"type": kind, **payload}, ensure_ascii=False) + "\n\n"


def _principal(request):
    principal = getattr(request.state, "workspace_principal", None)
    identity(principal)
    return principal


def _error(code, status=400):
    return JSONResponse({"ok": False, "reason_code": code}, status_code=status)


async def _body(request, schema):
    # Framework validation errors echo invalid input, including rejected API keys.
    # Validate here to return only a bounded reason code instead.
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > 128000:
            raise ChatError("personal_chat_invalid_request")
    try:
        return schema.model_validate(json.loads(raw))
    except (ValueError, TypeError):
        raise ChatError("personal_chat_invalid_request") from None


def install(app, get_api, config_resolver):
    """Resolver(principal) -> PersonalChatConfig; schema migration is caller-owned."""
    def store():
        return PersonalChatStore(get_api()._app.session_factory)

    @app.get("/api/access/chat/history", include_in_schema=False)
    async def history(request: Request, session_id: str):
        try:
            principal = _principal(request)
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", session_id):
                return _error("personal_chat_invalid_session")
            messages = store().history(principal, session_id)
            return {"messages": [{"role": m["role"], "text": m["content"]} for m in messages]}
        except ChatError:
            return _error("personal_chat_login_required", 401)

    @app.get("/api/access/chat/sessions", include_in_schema=False)
    async def sessions(request: Request):
        try:
            return {"ok": True, "data": {"sessions": store().sessions(_principal(request))}}
        except ChatError:
            return _error("personal_chat_login_required", 401)

    @app.post("/api/access/chat/stop", include_in_schema=False)
    async def stop(request: Request):
        try:
            principal = _principal(request)
        except ChatError:
            return _error("personal_chat_login_required", 401)
        try:
            body = await _body(request, StopRequest)
            stopped = store().stop(principal, body.session_id)
            return {"ok": True, "stopped": stopped}
        except ChatError:
            return _error("personal_chat_invalid_request", 422)

    @app.post("/api/access/chat/rename", include_in_schema=False)
    async def rename_session(request: Request):
        """改会话标题（Linger 会话行菜单的「重命名」）。只作用于自己的会话。"""
        try:
            principal = _principal(request)
        except ChatError:
            return _error("personal_chat_login_required", 401)
        try:
            body = await _body(request, RenameRequest)
            renamed = store().rename(principal, body.session_id, body.title)
        except ChatError as exc:
            code = str(exc)
            return _error(code, 422 if code == "personal_chat_title_required" else 400)
        except Exception:
            return _error("personal_chat_storage_unavailable", 503)
        if not renamed:
            return _error("personal_chat_session_not_found", 404)
        return {"ok": True, "data": {"session_id": body.session_id,
                                     "title": body.title.strip()[:80]}}

    @app.post("/api/access/chat/delete", include_in_schema=False)
    async def delete_session(request: Request):
        """删会话（Linger 会话行菜单的「删除」）。生成中拒绝，不回滚其他主体。"""
        try:
            principal = _principal(request)
        except ChatError:
            return _error("personal_chat_login_required", 401)
        try:
            body = await _body(request, DeleteRequest)
            deleted = store().delete(principal, body.session_id)
        except ChatError as exc:
            return _error(str(exc), 409 if str(exc) == "personal_chat_busy" else 400)
        except Exception:
            return _error("personal_chat_storage_unavailable", 503)
        if not deleted:
            return _error("personal_chat_session_not_found", 404)
        return {"ok": True, "data": {"session_id": body.session_id}}

    @app.post("/api/access/chat", include_in_schema=False)
    async def chat(request: Request):
        try:
            principal = _principal(request)
        except ChatError:
            return _error("personal_chat_login_required", 401)
        try:
            body = await _body(request, ChatRequest)
        except ChatError:
            return _error("personal_chat_invalid_request", 422)
        if not body.message.strip():
            return _error("personal_chat_message_required")
        try:
            config = config_resolver(principal)
            if inspect.isawaitable(config):
                config = await config
            if (not isinstance(config, PersonalChatConfig) or not config.api_key or not config.model
                    or not config.api_base.startswith(("https://", "http://"))
                    or type(config.timeout_seconds) not in (int, float)
                    or not math.isfinite(config.timeout_seconds)
                    or not 0 < config.timeout_seconds <= 3600
                    or type(config.max_output_tokens) is not int
                    or not 1 <= config.max_output_tokens <= 8192
                    or type(config.default_token_limit) is not int or config.default_token_limit < 0):
                return _error("personal_chat_model_not_configured", 503)
        except Exception:
            return _error("personal_chat_model_not_configured", 503)
        state = store()
        try:
            token, messages, reservation = state.claim(principal, body.session_id, body.message,
                timeout_seconds=config.timeout_seconds, max_output_tokens=config.max_output_tokens,
                default_token_limit=config.default_token_limit)
        except ChatError as exc:
            return _error(str(exc), 409 if str(exc) == "personal_chat_busy" else 403)
        except BudgetError:
            return _error("personal_chat_budget_exhausted", 403)
        except IntegrityError:
            return _error("personal_chat_busy", 409)
        except Exception:
            return _error("personal_chat_storage_unavailable", 503)

        async def stream():
            started = time.monotonic()
            call = None
            settled = False
            try:
                yield _event("start", model=config.model)
                state.gateway.mark_executing(reservation.reservation_id)
                if state.stopped(principal, body.session_id, token):
                    raise ChatError("personal_chat_stopped")
                async def paid_call():
                    with record_context(reservation):
                        return await (config.provider or OpenAIProvider()).complete(config, messages)
                call = asyncio.create_task(paid_call())
                while not call.done():
                    if state.stopped(principal, body.session_id, token):
                        raise ChatError("personal_chat_stopped")
                    if time.monotonic() - started >= config.timeout_seconds:
                        raise ChatError("personal_chat_timeout")
                    await asyncio.wait({call}, timeout=min(.1, config.timeout_seconds))
                reply = await call
                if time.monotonic() - started >= config.timeout_seconds:
                    raise ChatError("personal_chat_timeout")
                if (not isinstance(reply, PersonalChatReply) or not isinstance(reply.text, str)
                        or not reply.text.strip() or len(reply.text.encode("utf-8")) > 128000
                        or (reply.usage_tokens is not None and
                            (type(reply.usage_tokens) is not int or reply.usage_tokens < 0))):
                    raise ChatError("personal_chat_invalid_response")
                if state.stopped(principal, body.session_id, token):
                    raise ChatError("personal_chat_stopped")
                text = reply.text.replace(config.api_key, "[credential redacted]")
                usage = reply.usage_tokens if reply.usage_tokens is not None else reservation.reserved_tokens
                state.gateway.settle(reservation, used_tokens=usage, ok=True,
                    usage_status="recorded" if reply.usage_tokens is not None else "unknown", outcome="ok")
                settled = True
                saved = state.finish(principal, body.session_id, token,
                    messages + [{"role": "assistant", "content": text}])
                if not saved:
                    raise ChatError("personal_chat_stopped")
                yield _event("text", data=text)
                yield _event("done", tokens={"total": reply.usage_tokens},
                             usage_status="recorded" if reply.usage_tokens is not None else "unknown",
                             reserved_tokens=reservation.reserved_tokens, turns=1,
                             elapsed=round(time.monotonic()-started, 1), saveError="")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                allowed = {"personal_chat_stopped", "personal_chat_timeout", "personal_chat_invalid_response"}
                code = str(exc) if isinstance(exc, ChatError) and str(exc) in allowed else "personal_chat_provider_failed"
                yield _event("error", data=code)
            finally:
                if call is not None and not call.done():
                    call.cancel()
                    try:
                        await call
                    except (asyncio.CancelledError, Exception):
                        pass
                try:
                    if not settled:
                        state.gateway.settle(reservation, used_tokens=reservation.reserved_tokens,
                            ok=False, usage_status="unknown", outcome="failed")
                finally:
                    state.finish(principal, body.session_id, token)
            yield _event("end")

        return StreamingResponse(stream(), media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
