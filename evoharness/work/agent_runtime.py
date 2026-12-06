"""个人对话的 Runtime 偏好（模型 + 思考强度），对应 Linger 的「Runtime 设置」。

Linger 的 Runtime 设置对话框有四行：电脑 / Runtime / 模型 / 思考强度。前两行是
运行环境事实，后两行是用户可选项，保存后影响这个 Agent 之后每一轮对话。

EvoHarness 工作区此前把模型写死成宿主 ``.env`` 的 ``MODEL``，前端只能显示
「当前模型由服务端统一提供」——用户点了没有任何反应。这里用现成的
``SystemState`` KV 表按主体存偏好，不新增表、不涨 schema 版本：

  key   = "agent_runtime:<sha256(subject)[:40]>"
  value = JSON {"model": "...", "effort": "..."}

读取方：``server/workspace.py:personal_chat_config()`` 在构造
``PersonalChatConfig`` 时用这里的偏好覆盖宿主默认值，因此保存后下一轮对话
真的换了模型，而不是只改前端的显示。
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
    row = session.get(SystemState, _key(subject))
    if row is None:
        return {"model": "", "effort": ""}
    try:
        payload = json.loads(row.value or "{}")
    except (TypeError, ValueError):
        return {"model": "", "effort": ""}
    if not isinstance(payload, dict):
        return {"model": "", "effort": ""}
    return {
        "model": str(payload.get("model") or "")[:MAX_MODEL_LENGTH],
        "effort": str(payload.get("effort") or "")[:MAX_EFFORT_LENGTH],
    }


def write_preference(session: Session, *, subject: str, model: str, effort: str) -> dict:
    """覆盖写入（空串 = 用服务端默认）。返回归一化后的偏好。"""
    clean_model = str(model or "").strip()
    clean_effort = str(effort or "").strip().lower()
    if len(clean_model) > MAX_MODEL_LENGTH:
        raise RuntimePreferenceError("runtime_model_too_long")
    if len(clean_effort) > MAX_EFFORT_LENGTH:
        raise RuntimePreferenceError("runtime_effort_too_long")
    value = json.dumps({"model": clean_model, "effort": clean_effort}, ensure_ascii=False)
    key = _key(subject)
    row = session.get(SystemState, key)
    if row is None:
        session.add(SystemState(key=key, value=value, updated_at=_utcnow()))
    else:
        row.value = value
        row.updated_at = _utcnow()
    session.flush()
    return {"model": clean_model, "effort": clean_effort}
