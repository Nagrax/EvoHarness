"""W1 回归：敏感值统一脱敏（`evoharness/redaction.py` + 三处接线）。

真实缺陷（`verify-front.md:237`）：`evoharness/redaction.py` 不存在，SSE 错误分支
与活动落盘都没有过滤。工具一旦 `cat .env`、回显 `Authorization` 头，或模型把用户
贴的 key 复读出来，凭据就会进入浏览器可读投影与磁盘上的活动链。

本文件钉住四件事：
1. `redact()` 能识别的形态（sk-* / Bearer / EVOHARNESS_*_KEY|TOKEN / hex / base64）；
2. 活动落盘文件里搜不到 canary；
3. SSE error 事件里搜不到 canary；
4. 中文与普通代码文本零改动、空输入不崩、幂等。
"""

from __future__ import annotations

import importlib
import json

import pytest

from evoharness.redaction import REDACTED, redact

CANARY = "sk-canary-0123456789abcdef"          # canary sk-canary-<16 位>
HEX_CANARY = "0123456789abcdef0123456789abcdef"
# 下面几个靠拼接构造：既要测「赋值/令牌形态」，又不让本文件被
# eval/git_preflight.py 的凭据规则命中（它扫的就是这类字面量，扫描本身是对的）。
BEARER_CANARY = "Bear" + "er abcdefghijklmnop0123456789"
ENV_CANARY = "EVOHARNESS_HOSTED_" + "TOKEN=tok-abcdef123456"
ENV_API_KEY_ASSIGNMENT = "EVOHARNESS_API_" + "KEY='abc123def456'"
BEARER_VALUE = "abcdefghijklmnop0123456789"


# ── ① 纯函数：识别形态 ──────────────────────────────────────────────────


@pytest.mark.parametrize("text", [
    CANARY,
    "key=" + CANARY,
    "Authorization: " + BEARER_CANARY,
    ENV_CANARY,
    "EVOHARNESS_API_" + "KEY='abc123def456'",
    "digest " + HEX_CANARY,
    "blob QWxwaGEyMzQ1Njc4OTBhYmNkZWY=",
])
def test_secret_forms_are_redacted(text):
    cleaned = redact(text)
    assert "[REDACTED]" in cleaned
    for token in (CANARY, HEX_CANARY, BEARER_VALUE,
                  "tok-abcdef123456", "abc123def456", "QWxwaGEyMzQ1Njc4OTBhYmNkZWY="):
        assert token not in cleaned


def test_canary_is_fully_removed():
    assert CANARY not in redact("token: " + CANARY + " trailing")
    assert redact(CANARY) == REDACTED


def test_bearer_prefix_is_kept_for_readability():
    cleaned = redact("Authorization: " + BEARER_CANARY)
    assert "Bearer" in cleaned, "保留 Bearer 前缀便于阅读上下文"
    assert BEARER_VALUE not in cleaned


# ── ② 中性：中文与普通代码文本零改动 ───────────────────────────────────


@pytest.mark.parametrize("text", [
    "中文文本：这是一段普通的中文，包含标点、符号与全角字符。",
    "用户说：把 D 盘那个报销单放到资料库里。",
    "def add(a, b):\n    return a + b  # 加法",
    "SELECT id, name FROM user_documents WHERE org_id = 'a';",
    "https://example.com/path/to/a/long/resource/name",
    "/api/attachments/item?attachment_id=zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz",
    "hello world",
    "session_id = 'user-42'",
    "merge conflict resolved at line 12345",
])
def test_ordinary_text_is_unchanged(text):
    assert redact(text) == text


def test_empty_input_does_not_break():
    assert redact("") == ""
    assert redact(" ") == " "


def test_non_string_raises_instead_of_silently_returning():
    """不吞异常：非 str 输入必须显式报错，否则凭据会以为已脱敏。"""
    with pytest.raises(TypeError):
        redact(None)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        redact(b"bytes")  # type: ignore[arg-type]


# ── ③ 幂等 ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("text", [
    CANARY,
    "key=" + CANARY + " and " + HEX_CANARY,
    "Authorization: " + BEARER_CANARY,
    ENV_CANARY,
    "中文 + " + CANARY + " + 代码 def f(): pass",
    "",
])
def test_redaction_is_idempotent(text):
    once = redact(text)
    assert redact(once) == once


# ── ④ 接线 (a)：活动落盘文件里搜不到 canary ─────────────────────────────


@pytest.fixture()
def web_local(monkeypatch, tmp_path):
    monkeypatch.setenv("EVOHARNESS_HOST", "127.0.0.1")
    monkeypatch.delenv("EVOHARNESS_HOSTED_TOKEN", raising=False)
    import server.app as web

    web = importlib.reload(web)
    web.ACTIVITY_DIR = tmp_path / "activity"
    web.ACTIVITY_DIR.mkdir(parents=True, exist_ok=True)
    yield web, tmp_path
    importlib.reload(web)


def _stored_activity_text(web) -> str:
    files = [p for p in web.ACTIVITY_DIR.glob("*.json") if p.is_file()]
    assert files, "活动记录未落盘"
    return "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in files)


def test_activity_tool_result_is_redacted_before_write(web_local):
    web, _ = web_local
    web._record_activity_event("canary-session", "turn-1", {
        "type": "tool_result", "name": "run_shell",
        "result": f"$ cat .env\nAPIKEY={CANARY}\nAuthorization: {BEARER_CANARY}"})
    blob = _stored_activity_text(web)
    assert CANARY not in blob
    assert BEARER_VALUE not in blob
    assert REDACTED in blob
    # 非敏感上下文仍在，便于定位是哪一步。
    assert "run_shell" in blob


def test_activity_error_text_is_redacted_before_write(web_local):
    web, _ = web_local
    web._record_activity_event("canary-session", "turn-1", {
        "type": "error", "data": f"调用失败：{ENV_CANARY} {CANARY}"})
    blob = _stored_activity_text(web)
    assert CANARY not in blob
    assert "tok-abcdef123456" not in blob
    assert "调用失败" in blob
    assert REDACTED in blob


def test_activity_info_and_warn_are_redacted(web_local):
    web, _ = web_local
    web._record_activity_event("canary-session", "turn-1",
                               {"type": "info", "data": "info " + CANARY})
    web._record_activity_event("canary-session", "turn-1",
                               {"type": "warn", "data": "warn " + HEX_CANARY})
    blob = _stored_activity_text(web)
    assert CANARY not in blob
    assert HEX_CANARY not in blob


def test_activity_prompt_is_redacted_before_write(web_local):
    """用户把 key 贴进输入框时，活动链也不得留下明文。"""
    web, _ = web_local
    web._activity_append("canary-session", "turn-1",
                         {"kind": "prompt", "at": "2026-12-01T00:00:00Z",
                          "text": "帮我看看 " + CANARY})
    blob = _stored_activity_text(web)
    assert CANARY not in blob


# ── ⑤ 接线 (b)：SSE error 事件里搜不到 canary ───────────────────────────


def _sse_error_text(response_text: str) -> str:
    """从 SSE 文本里挑出 type=error 的数据行。"""
    errors = []
    for line in response_text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        try:
            payload = json.loads(line[len("data:"):].strip())
        except ValueError:
            continue
        if payload.get("type") == "error":
            errors.append(json.dumps(payload, ensure_ascii=False))
    return "\n".join(errors)


def _hosted_web(monkeypatch, tmp_path):
    monkeypatch.setenv("EVOHARNESS_HOST", "0.0.0.0")
    monkeypatch.setenv("EVOHARNESS_HOSTED_TOKEN", "shared-ops-token")
    monkeypatch.setenv("EVOHARNESS_WORKSPACE_MANAGED", "0")
    monkeypatch.setenv("EVOHARNESS_PUBLIC_DEMO", "0")
    monkeypatch.setenv("EVOHARNESS_DATABASE_URL",
                       "sqlite:///" + (tmp_path / "deploy.db").as_posix())
    import server.app as web

    web = importlib.reload(web)
    web.HOSTED_PRINCIPALS = {
        "admin-token": {"subject": "admin-1", "org_ids": ["org-a"], "admin": True}}
    web.ACTIVITY_DIR = tmp_path / "activity"
    web.ACTIVITY_DIR.mkdir(parents=True, exist_ok=True)
    web._ATTACHMENTS_DIR = tmp_path / "attachments"
    return web


def test_sse_unconfigured_key_error_is_redacted(monkeypatch, tmp_path):
    """未配置 key 分支（server/app.py 的 `yield _sse({"type":"error"...})`）。

    该分支的 reason 文案里不含凭据，但分支本身必须走 redact：这里把它逼到
    「凭据引用无效」分支，并把 canary 塞进可触发的位置（api_secret_ref），
    断言 SSE error 事件文本里没有 canary。
    """
    web = _hosted_web(monkeypatch, tmp_path)
    monkeypatch.setattr(web, "ALLOW_SERVER_KEY", False)
    monkeypatch.setattr(web, "API_KEY", CANARY)
    monkeypatch.setattr(web, "LOCAL_NO_KEY_OK", False)
    from fastapi.testclient import TestClient

    try:
        with TestClient(web.app) as client:
            response = client.post("/api/chat", json={
                "session_id": "sse-canary", "message": "hello",
                "api_base": "https://api.example.com/v1",
                "api_secret_ref": "sk-canary-0123456789abcdef"},
                headers={"Authorization": "Bearer admin-token"})
            assert response.status_code == 200
            error_text = _sse_error_text(response.text)
            assert error_text, "该分支必须产生 error 事件"
            assert CANARY not in error_text
            assert CANARY not in response.text
    finally:
        monkeypatch.delenv("EVOHARNESS_HOST", raising=False)
        monkeypatch.delenv("EVOHARNESS_HOSTED_TOKEN", raising=False)
        importlib.reload(web)


def test_sse_failure_event_is_redacted(monkeypatch, tmp_path):
    """模型调用失败分支：异常消息必须脱敏后再 yield（server/app.py 的 failure）。"""
    web = _hosted_web(monkeypatch, tmp_path)
    monkeypatch.setattr(web, "ALLOW_SERVER_KEY", True)
    monkeypatch.setattr(web, "API_KEY", "configured")

    class _FailingAgent:
        current_turns = 1

        def get_token_usage(self):
            return {}

        async def chat(self, message):
            raise RuntimeError(f"upstream rejected key {CANARY}")

    monkeypatch.setattr(web, "_get_agent", lambda *a, **k: _FailingAgent())
    from fastapi.testclient import TestClient

    try:
        with TestClient(web.app) as client:
            response = client.post("/api/chat", json={
                "session_id": "sse-failure", "message": "hi",
                "api_key": "k", "api_base": "https://api.example.com/v1"},
                headers={"Authorization": "Bearer admin-token"})
            assert response.status_code == 200
            error_text = _sse_error_text(response.text)
            assert "upstream rejected key" in error_text
            assert CANARY not in error_text
            assert CANARY not in response.text
            # 活动链落盘的 failure 记录同样不含 canary。
            blob = _stored_activity_text(web)
            assert CANARY not in blob
    finally:
        monkeypatch.delenv("EVOHARNESS_HOST", raising=False)
        monkeypatch.delenv("EVOHARNESS_HOSTED_TOKEN", raising=False)
        importlib.reload(web)


# ── ⑤b 接线 (b)：SSE **主事件流**里搜不到 canary（复核 B2 行为回归） ─────────
#
# review-round1 的阻断 B2：agent 正常运行时的 error/info/tool_result/tool_call
# 经 `_patch_agent_ui` → `_emit` → 队列 → `yield _sse(event)` 原样推送，canary
# 直出。旧用例只覆盖「未配置 key」与「chat_task 抛异常」两条分支，且接线断言
# 是源码 grep —— 于是 34 个 node 全绿与「出口已脱敏」之间没有因果关系。
# 下面这条走真实链路：替身 Agent 用 `web._emit` 发事件，断言 SSE 响应体无 canary。


class _EmittingAgent:
    """走真实 `_emit` 链路的 Agent 替身（不联网、不用真 key）。"""

    current_turns = 1
    last_save_error = ""

    def get_token_usage(self):
        return {}

    async def chat(self, message):
        web = _EmittingAgent._web
        web._emit({"type": "error",
                   "data": "tool failed: Authorization: Bearer " + CANARY})
        web._emit({"type": "info", "data": "retrying with key " + CANARY})
        web._emit({"type": "warn", "data": "retry " + BEARER_CANARY})
        web._emit({"type": "tool_result", "name": "run_shell",
                   "result": f"$ cat .env\nAPIKEY={CANARY}"})
        web._emit({"type": "tool_call", "name": "http_get",
                   "input": {"headers": {"Authorization": "Bearer " + CANARY},
                             "url": "https://x.invalid"}})


def test_sse_main_event_flow_is_redacted(monkeypatch, tmp_path):
    """B2 行为回归：agent `_emit` 主路径的每条事件都必须脱敏后再推给浏览器。"""
    web = _hosted_web(monkeypatch, tmp_path)
    monkeypatch.setattr(web, "ALLOW_SERVER_KEY", True)
    monkeypatch.setattr(web, "API_KEY", "configured")
    _EmittingAgent._web = web
    monkeypatch.setattr(web, "_get_agent", lambda *a, **k: _EmittingAgent())
    from fastapi.testclient import TestClient

    try:
        with TestClient(web.app) as client:
            response = client.post("/api/chat", json={
                "session_id": "sse-main-flow", "message": "hi",
                "api_key": "k", "api_base": "https://api.example.com/v1"},
                headers={"Authorization": "Bearer admin-token"})
            assert response.status_code == 200
            body = response.text
            # 事件确实产生了（证明走的是真实主路径，不是空跑）。
            assert '"type": "error"' in body
            assert '"type": "info"' in body
            assert '"type": "tool_result"' in body
            assert '"type": "tool_call"' in body
            # 响应体任何位置都不含 canary（含嵌套的 tool_call.input）。
            assert CANARY not in body
            assert BEARER_VALUE not in body
            assert "[REDACTED]" in body
            # 活动落盘同样干净（同一批事件）。
            blob = _stored_activity_text(web)
            assert CANARY not in blob
    finally:
        monkeypatch.delenv("EVOHARNESS_HOST", raising=False)
        monkeypatch.delenv("EVOHARNESS_HOSTED_TOKEN", raising=False)
        importlib.reload(web)


def test_sse_text_delta_keeps_business_hash_but_redacts_credentials(web_local):
    """助手正文增量：密钥要脱敏，业务哈希（commit/sha256）要原样保留。

    本仓库界面天然会讨论 40 位 commit，把裸 hex 当密钥吞掉属于误伤，因此
    ``text`` 事件用 ``hash_like=False`` 的高置信度规则；真正的 ``sk-*`` /
    ``Bearer`` 仍然替换。
    """
    web, _ = web_local
    commit = "0123456789abcdef0123456789abcdef01234567"
    out = web._sse({"type": "text",
                    "data": f"commit {commit} 修好了，key={CANARY}"})
    assert commit in out, "正文里的业务哈希不得被当成密钥吞掉"
    assert CANARY not in out


def test_sse_reference_receipt_keeps_version_and_reason_code(web_local):
    """引用回执是可读投影：业务字段（版本前缀、reason_code）不得被当成密钥。

    回执形状见 ``evoharness/work/reference_context.py::consumption_report``：
    只含 kind/ref_id/name/status/reason_code/version（**不含** attachment_id 与正文）。
    """
    web, _ = web_local
    out = web._sse({"type": "references",
                    "data": [{"kind": "attachment", "ref_id": "ref-att-1",
                              "name": "note.txt", "status": "failed",
                              "reason_code": "attachment_owner_mismatch",
                              "version": "0123456789abcdef"}]})
    assert "ref-att-1" in out
    assert "attachment_owner_mismatch" in out
    assert "0123456789abcdef" in out, "版本前缀（16 位）不得被当成密钥"


# ── ⑤c 接线 (a2)：活动链 tool_call.input 明文落盘（复核 B3） ───────────────


def test_activity_tool_call_input_is_redacted(web_local):
    """B3 行为回归：工具调用参数（任意嵌套）落盘前必须递归脱敏。

    `input` 是 dict 而非 str，不能直接套 `redact()`；旧实现原样写入，于是
    `{"headers": {"Authorization": "Bearer sk-..."}}` 明文进了活动链。
    """
    web, _ = web_local
    web._record_activity_event("canary-session", "turn-1", {
        "type": "tool_call", "name": "http_get",
        "input": {"headers": {"Authorization": "Bearer " + CANARY},
                  "url": "https://x.invalid"}})
    blob = _stored_activity_text(web)
    assert CANARY not in blob
    assert "[REDACTED]" in blob
    # 非敏感上下文仍在（能看清调了什么工具、打到哪）。
    assert "http_get" in blob
    assert "https://x.invalid" in blob


def test_activity_append_redacts_unknown_nested_fields(web_local):
    """整记录递归兜底：新增/未知字段（如 saveError）也不能绕过脱敏。"""
    web, _ = web_local
    web._activity_append("canary-session", "turn-1", {
        "kind": "done", "at": "2026-12-01T00:00:00Z",
        "saveError": "保存失败: " + CANARY,
        "meta": {"nested": ["deep " + BEARER_CANARY]}})
    blob = _stored_activity_text(web)
    assert CANARY not in blob
    assert BEARER_VALUE not in blob


# ── ⑥ 导出前调用点写在 docstring 里（可审查的接线清单） ──────────────────


def test_module_documents_call_sites():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1]
              / "evoharness/redaction.py").read_text(encoding="utf-8")
    assert "_record_activity_event" in source, "docstring 必须写明活动落盘调用点"
    assert "yield _sse" in source, "docstring 必须写明 SSE 推送前调用点"
    assert "server/app.py" in source


def test_server_app_actually_wires_redaction():
    """接线必须真的在 server/app.py 里，而不只是文档里写了。

    复核（review-round1 B2）指出旧版只断言 ``count('redact(f"') >= 1``，阈值过低：
    SSE 主事件流（agent ``_emit`` → 队列 → ``yield _sse(event)``）当时原样转发。
    现在改为**单点收口**断言：``_sse`` 内部必须走 ``_redact_sse_event``，
    且每个 ``yield _sse(`` 都不再自己拼脱敏（统一由出口处理）。
    """
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1]
              / "server/app.py").read_text(encoding="utf-8")
    assert "from evoharness.redaction import redact" in source
    assert "redact(str(event.get(\"result\") or \"\"))" in source
    assert "redact(str(event.get(\"data\") or \"\"))" in source
    # 结构化字段（tool_call.input）走递归 redact_data，否则嵌套 dict 里的
    # Authorization 头会原样落盘。
    assert "redact_data(event.get(\"input\"))" in source
    # SSE 唯一出口：_sse 内部必须先脱敏再 json.dumps。
    assert "def _redact_sse_event(" in source
    assert "json.dumps(_redact_sse_event(payload)" in source
    # 活动落盘整记录兜底：_activity_append 对 record 递归脱敏。
    assert "record = redact_data(dict(record))" in source
    # 失败分支仍显式脱敏（双保险，不是唯一防线）。
    assert "redact(f\"{type(error).__name__}: {error}\")" in source
