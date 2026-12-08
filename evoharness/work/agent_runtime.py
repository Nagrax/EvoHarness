"""个人对话的 Runtime 偏好（模型 / 思考强度 / BYOK 端点），对应 Linger 的
「Runtime 设置」与模型页的「BYOK」。

Linger 的 Runtime 设置对话框有四行：电脑 / Runtime / 模型 / 思考强度。前两行是
运行环境事实，后两行是用户可选项，保存后影响这个 Agent 之后每一轮对话。
Linger 的模型页另有一块 BYOK（自带密钥）：API 地址 / 路径 / 端点 / API 密钥 /
模型，指向用户自己的 OpenAI 兼容端点。

EvoHarness 工作区此前把模型写死成宿主 ``.env`` 的 ``MODEL``，前端只能显示
「当前模型由服务端统一提供」——用户点了没有任何反应。这里用现成的
``SystemState`` KV 表按主体存偏好，不新增表、不涨 schema 版本：

  key   = "agent_runtime:<sha256(subject)[:40]>"
  value = JSON {"model": "...", "effort": "...", "base_url": "..."}

API 密钥不写进这张表：它进 ``evoharness.credentials`` 的加密库，按主体 +
``provider="byok"`` 存，表里只留 ``has_key`` 的事实。这样读偏好不需要解密，
也不会把明文落到 KV 表里。

读取方：``server/workspace.py:personal_chat_config()`` 在构造
``PersonalChatConfig`` 时用这里的偏好覆盖宿主默认值，因此保存后下一轮对话
真的换了模型/端点，而不是只改前端的显示。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from evoharness.models import SystemState

KEY_PREFIX = "agent_runtime:"
MAX_MODEL_LENGTH = 120
MAX_EFFORT_LENGTH = 24
MAX_BASE_URL_LENGTH = 400
BYOK_PROVIDER = "byok"


class RuntimePreferenceError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _key(subject: str) -> str:
    # system_state.key 只有 64 字符，主体名可能很长：取散列前 40 位定长。
    digest = hashlib.sha256((subject or "local-owner").encode("utf-8")).hexdigest()[:40]
    return KEY_PREFIX + digest


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def read_preference(session: Session, *, subject: str) -> dict:
    """读出该主体的 Runtime 偏好；没有或损坏时返回空偏好（不是错误）。"""
    empty = {"model": "", "effort": "", "base_url": ""}
    row = session.get(SystemState, _key(subject))
    if row is None:
        return empty
    try:
        payload = json.loads(row.value or "{}")
    except (TypeError, ValueError):
        return empty
    if not isinstance(payload, dict):
        return empty
    return {
        "model": str(payload.get("model") or "")[:MAX_MODEL_LENGTH],
        "effort": str(payload.get("effort") or "")[:MAX_EFFORT_LENGTH],
        "base_url": str(payload.get("base_url") or "")[:MAX_BASE_URL_LENGTH],
    }


def _clean_base_url(value: str) -> str:
    """BYOK 端点只接受 http(s) 绝对地址；空串表示「用宿主默认网关」。"""
    text = str(value or "").strip().rstrip("/")
    if not text:
        return ""
    if len(text) > MAX_BASE_URL_LENGTH:
        raise RuntimePreferenceError("runtime_base_url_too_long")
    if not text.startswith(("https://", "http://")):
        raise RuntimePreferenceError("runtime_base_url_invalid")
    return text


def write_preference(session: Session, *, subject: str, model: str, effort: str,
                     base_url: str | None = None) -> dict:
    """覆盖写入（空串 = 用服务端默认）。返回归一化后的偏好。

    ``base_url`` 传 ``None`` 表示「这次不动端点」，传空串表示「清掉端点」。
    """
    clean_model = str(model or "").strip()
    clean_effort = str(effort or "").strip().lower()
    if len(clean_model) > MAX_MODEL_LENGTH:
        raise RuntimePreferenceError("runtime_model_too_long")
    if len(clean_effort) > MAX_EFFORT_LENGTH:
        raise RuntimePreferenceError("runtime_effort_too_long")
    key = _key(subject)
    row = session.get(SystemState, key)
    current = {"model": "", "effort": "", "base_url": ""}
    if row is not None:
        try:
            payload = json.loads(row.value or "{}")
        except (TypeError, ValueError):
            payload = {}
        if isinstance(payload, dict):
            current = {
                "model": str(payload.get("model") or "")[:MAX_MODEL_LENGTH],
                "effort": str(payload.get("effort") or "")[:MAX_EFFORT_LENGTH],
                "base_url": str(payload.get("base_url") or "")[:MAX_BASE_URL_LENGTH],
            }
    clean_base = current["base_url"] if base_url is None else _clean_base_url(base_url)
    value = json.dumps(
        {"model": clean_model, "effort": clean_effort, "base_url": clean_base},
        ensure_ascii=False,
    )
    if row is None:
        session.add(SystemState(key=key, value=value, updated_at=_utcnow()))
    else:
        row.value = value
        row.updated_at = _utcnow()
    session.flush()
    return {"model": clean_model, "effort": clean_effort, "base_url": clean_base}
