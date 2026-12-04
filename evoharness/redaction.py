"""凭据文本脱敏（纯函数，零依赖、可幂等重复调用）。

真实问题：执行链（``~/.evoharness/activity/*.json``）与 SSE 事件会把工具输出、
异常消息原样交给浏览器/落盘。工具一旦 ``cat .env``、回显 ``Authorization`` 头，
或模型把用户贴的 key 复读出来，凭据就会进入可读投影（审核 EH-12 的负向要求）。

本模块只做一件事：把「看起来是凭据」的片段替换为 ``[REDACTED]``。它**不做**
任何权限判定，不读写文件、不发网络请求、不依赖日志，因此可以被安全地放在
落盘与推送之前的必经路径上。

识别的形态：
  · ``sk-`` 前缀密钥（OpenAI/Anthropic 风格，含 ``sk-ant-``、``sk-proj-``）；
  · ``Bearer`` 令牌（HTTP Authorization 值的常见回显形态）；
  · ``EVOHARNESS_*_KEY`` / ``EVOHARNESS_*_TOKEN`` 形态的 ``key=value`` / ``key: value``；
  · 长度 >= 24 的十六进制串（多为 key/hash 形态的密钥）；
  · 长度 >= 24 且同时含大写、小写、数字的 base64 串（过滤普通英文单词/路径）。

导出前调用点（当前仓库内的实际接线，新增调用点请一并更新本段）：
  · ``server/app.py::_sse`` —— **SSE 唯一出口**。所有 ``yield _sse(...)``
    （agent ``_emit`` 主事件流的 error/info/warn/tool_result/tool_call、未配置
    模型 key 的提示、``chat_task`` 抛出的 failure、finally 排空队列）都先经
    ``_redact_sse_event()`` 再序列化，单点收口，新增分支无法绕过；
  · ``server/app.py::_record_activity_event`` —— ``tool_result.result``、
    ``error/warn/info.text``、``tool_call.input`` 落盘前显式脱敏；
  · ``server/app.py::_activity_append`` —— 活动链落盘前对整条记录递归
    ``redact_data()`` 兜底（覆盖 ``saveError`` 等任意嵌套字段）。

仓库内没有「导出」函数（无导出入口），因此不做导出前接线：只保留本模块并
在上面列明真实调用点，供审查逐条核对，不硬造一个没有调用方的导出路径。

契约：
  · 幂等：``redact(redact(x)) == redact(x)``（替换物本身不再命中任何规则）；
  · 中性：普通中文、普通代码文本零改动；
  · 空输入返回空串；
  · 不吞异常：参数不是 ``str`` 时抛 ``TypeError``，不在内部 try/except 里静默
    返回原文（否则凭据会以为已脱敏而实际泄漏）。
"""

from __future__ import annotations

import re

__all__ = ["REDACTED", "redact", "redact_data"]

# 替换物：不含任何被规则命中的字符，保证二次调用不再变化（幂等）。
REDACTED = "[REDACTED]"

# ``sk-`` 前缀密钥：sk- + 至少 8 个密钥字符。``sk-ant-api03-...``、``sk-proj-...``
# 都被这一条覆盖；左侧边界避免匹配到 ``task-sk-...`` 这类普通标识符中段。
_SK_TOKEN = re.compile(r"(?<![0-9A-Za-z_-])sk-[A-Za-z0-9][A-Za-z0-9_\-]{7,}")

# ``Bearer <token>``：只替换令牌本身，保留 ``Bearer `` 便于阅读上下文。
_BEARER_TOKEN = re.compile(
    r"(?i)\b(Bearer\s+)([A-Za-z0-9\-._~+/]{8,}={0,2})")

# ``EVOHARNESS_*_KEY`` / ``..._TOKEN`` 的赋值形态（``=`` 或 ``:``，值可带引号）。
# 值首字符排除 ``[``：替换物 ``[REDACTED]`` 不得再次命中（幂等）。
_ENV_SECRET = re.compile(
    r"(?i)\b(EVOHARNESS_[A-Z0-9_]*(?:KEY|TOKEN))(\s*[=:]\s*)([\"']?)"
    r"([^\s\"',;}\]\[]{6,})([\"']?)")

# 十六进制密钥串（>=24 位）；两侧不得紧邻字母数字，避免切碎更长的标识符。
_HEX_SECRET = re.compile(r"(?<![0-9A-Za-z])[0-9A-Fa-f]{24,}(?![0-9A-Za-z])")

# base64 形态（>=24 位，可带 ``=`` 补位）。候选再用 _looks_like_key 过滤，
# 避免把普通小写单词/路径/中文拼音串误判成密钥。
_BASE64_CANDIDATE = re.compile(
    r"(?<![0-9A-Za-z+/])[A-Za-z0-9+/]{24,}={0,2}(?![0-9A-Za-z+/=])")


def _looks_like_key(token: str) -> bool:
    """base64 候选是否像密钥：必须同时含大写、小写、数字三类字符。

    纯小写长串（普通单词/路径/拼音）与纯十六进制（已被 _HEX_SECRET 命中）
    都不算，保证「普通代码文本零改动」。
    """
    has_upper = any(ch.isupper() for ch in token)
    has_lower = any(ch.islower() for ch in token)
    has_digit = any(ch.isdigit() for ch in token)
    return has_upper and has_lower and has_digit


def _sub_base64(match: "re.Match[str]") -> str:
    token = match.group(0)
    return REDACTED if _looks_like_key(token) else token


def redact(text: str, *, hash_like: bool = True) -> str:
    """把文本里的凭据片段替换为 ``[REDACTED]``；非凭据文本原样返回。

    ``hash_like=False`` 只保留「高置信度凭据形态」的规则（``sk-*`` / ``Bearer`` /
    ``EVOHARNESS_*_KEY|TOKEN`` 赋值），**不**处理裸 hex / 混合大小写 base64 长串。
    用于助手正文增量（SSE ``text`` 事件）：正文是模型输出、要原样显示，而本仓库
    界面天然会讨论 40 位 commit / sha256 哈希，把裸 hex 当密钥吞掉属于误伤。
    工具输出、错误消息、活动落盘等路径仍用默认全规则（``hash_like=True``）。

    幂等、无副作用、不吞异常。
    """
    if not isinstance(text, str):
        raise TypeError(f"redact() expects str, got {type(text).__name__}")
    if not text:
        return text
    cleaned = _SK_TOKEN.sub(REDACTED, text)
    cleaned = _BEARER_TOKEN.sub(lambda m: m.group(1) + REDACTED, cleaned)
    cleaned = _ENV_SECRET.sub(
        lambda m: m.group(1) + m.group(2) + m.group(3) + REDACTED + m.group(5),
        cleaned)
    if not hash_like:
        return cleaned
    cleaned = _HEX_SECRET.sub(REDACTED, cleaned)
    cleaned = _BASE64_CANDIDATE.sub(_sub_base64, cleaned)
    return cleaned


def redact_data(value, *, max_depth: int = 32, hash_like: bool = True):
    """结构化脱敏：对 dict / list / tuple / str 递归套 ``redact()``。

    工具调用参数（``tool_call.input``）是任意嵌套结构（headers、body、url…），
    凭据常常出现在 ``{"headers": {"Authorization": "Bearer ..."}}`` 这样的深层
    字符串值里，不能直接对 dict 调 ``redact()``。本函数返回**新对象**，不修改
    入参（调用方可能还在用原始事件）。

    ``hash_like=False`` 透传给 ``redact()``（只保留高置信度凭据形态），用于载有
    业务标识（attachment_id 之类的 32/64 位 hex）的事件字段，避免把 ID 当密钥。
    非字符串叶子（int/bool/None/float 等）原样返回；超过 ``max_depth`` 的深层
    结构原样返回（避免恶意/异常深的 JSON 递归爆栈）。幂等由 ``redact`` 保证。
    """
    if isinstance(value, str):
        return redact(value, hash_like=hash_like)
    if max_depth <= 0:
        return value
    if isinstance(value, dict):
        return {key: redact_data(item, max_depth=max_depth - 1,
                                 hash_like=hash_like)
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_data(item, max_depth=max_depth - 1, hash_like=hash_like)
                for item in value]
    return value
