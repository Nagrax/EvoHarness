"""Agent 指令的持久化（对应 Linger 的 Agent Instructions）。

Linger 的 Agent 详情页只有一段「指令」正文，用户可以在那里编辑这个 Agent
的工作方式。EvoHarness 此前右侧栏的「指令」是前端拼出来的模式文案，既不能
编辑也无法影响模型——这是自创内容，不是真能力。

这里用现成的 `SystemState` KV 表按主体存指令，不新增表、不涨 schema 版本：
  key   = "agent_instructions:<subject>"
  value = 指令正文（最多 20000 字符）

注入路径：`server/app.py:_get_agent()` 读到这里的内容后作为
`custom_system_prompt` 传给 `Agent`，`agents/agent.py` 会用它在
`build_system_prompt()` 之上追加（见 `_compose_system_prompt`）。
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from evoharness.models import SystemState

KEY_PREFIX = "agent_instructions:"
MAX_LENGTH = 20000


class InstructionsError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _key(subject: str) -> str:
    # system_state.key 只有 64 字符，主体名可能很长：取散列前 40 位定长。
    digest = hashlib.sha256((subject or "local-owner").encode("utf-8")).hexdigest()[:40]
    return KEY_PREFIX + digest


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def read_instructions(session: Session, *, subject: str) -> str:
    """读出该主体的指令；没有则返回空串（不是错误）。"""
    row = session.get(SystemState, _key(subject))
    if row is None:
        return ""
    return str(row.value or "")


def write_instructions(session: Session, *, subject: str, text: str) -> str:
    """覆盖写入（空串 = 清除）。返回归一化后的正文。"""
    if len(text or "") > MAX_LENGTH:
        raise InstructionsError("instructions_too_long")
    value = (text or "").replace("\r\n", "\n").strip()
    key = _key(subject)
    row = session.get(SystemState, key)
    if row is None:
        session.add(SystemState(key=key, value=value, updated_at=_utcnow()))
    else:
        row.value = value
        row.updated_at = _utcnow()
    session.flush()
    return value


def compose_system_prompt(base: str, instructions: str) -> str:
    """把用户指令追加到基础系统提示词之后。

    放在最后而不是替换：EvoHarness 的工具协议、权限规则、上下文折叠说明都在
    基础提示词里，替换掉会让 Agent 失去工具能力。用户指令只做"怎么做事"的
    补充，与 Linger 的 Agent Instructions 语义一致。
    """
    text = (instructions or "").strip()
    if not text:
        return base
    return (
        base
        + "\n\n# Agent instructions\n"
        + "The operator wrote the following instructions for how you should work "
        + "in this workspace. Follow them when they do not conflict with the "
        + "tool protocol or safety rules above.\n\n"
        + text
        + "\n"
    )
