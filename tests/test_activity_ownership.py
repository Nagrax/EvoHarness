"""审核 EH-05 回归：/api/activity 会话归属（管理员之间也不得互读执行链）。

真实缺陷（`verify-auth.md:61` / `probe_verify_a4.py` 实测）：`/api/activity` 只做
`_reject_unsafe_session_id`，完全不看会话归属，`_shared_runtime_gate` 也只要求
「管理员」。于是 admin-2 能读到 admin-1 会话的提示文本与执行链。

修复口径：
- 写入（`_activity_append`）时记录可信主体：文件级 `owner` + 轮次级 `owner`；
- 读取时校验：同一主体放行，其他主体（**含另一个管理员**）403
  `activity_not_authorized`，响应不含提示文本/执行链内容；
- 无归属的历史记录：保持「仅管理员可见」的既有降级（hosted 下共享运行时门
  已经拦掉非管理员），不是「对所有管理员放行」的借口 —— 有归属的一律按归属走。
- local 模式没有 Principal 语义：不加新限制。
"""

from __future__ import annotations

import importlib
import json

import pytest

PRIVATE_PROMPT = "admin-1 私人提示：报销单在 D 盘"
TOOL_RESULT = "admin-1 私有工具输出"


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
        "admin-1-token": {"subject": "admin-1", "org_ids": ["org-a"], "admin": True},
        "admin-2-token": {"subject": "admin-2", "org_ids": ["org-a"], "admin": True},
        "member-token": {"subject": "alice", "org_ids": ["org-a"], "admin": False},
    }
    web._ATTACHMENTS_DIR = tmp_path / "attachments"
    web.ACTIVITY_DIR = tmp_path / "activity"
    web.ACTIVITY_DIR.mkdir(parents=True, exist_ok=True)
    return web


@pytest.fixture()
def hosted(monkeypatch, tmp_path):
    web = _hosted_web(monkeypatch, tmp_path)
    from fastapi.testclient import TestClient

    with TestClient(web.app) as client:
        yield web, client
    monkeypatch.setenv("EVOHARNESS_HOST", "127.0.0.1")
    monkeypatch.delenv("EVOHARNESS_HOSTED_TOKEN", raising=False)
    importlib.reload(web)


def auth(token: str) -> dict:
    return {"Authorization": "Bearer " + token}


def _write_activity(web, session_id="s-admin-1", owner="admin-1", turn_id="t1"):
    """模拟一轮真实写入：prompt + tool_result 都带可信主体。"""
    web._activity_append(session_id, turn_id,
                         {"kind": "prompt", "at": "2026-12-01T00:00:00Z",
                          "text": PRIVATE_PROMPT}, owner=owner)
    web._record_activity_event(session_id, turn_id,
                               {"type": "tool_result", "name": "read_file",
                                "result": TOOL_RESULT}, owner=owner)


# ── ① 写入侧：可信主体被记进落盘文件 ────────────────────────────────────


def test_write_records_trusted_owner(hosted):
    web, _ = hosted
    _write_activity(web)
    stored = json.loads((web.ACTIVITY_DIR / "s-admin-1.json").read_text(encoding="utf-8"))
    assert stored["owner"] == "admin-1"
    assert stored["turns"][0]["owner"] == "admin-1"


def test_owner_is_not_overwritten_by_later_writer(hosted):
    """后写入者不能「抢」走别人会话的归属（否则等于自己给自己发权限）。"""
    web, _ = hosted
    _write_activity(web)
    web._activity_append("s-admin-1", "t2", {
        "kind": "prompt", "at": "2026-12-01T00:01:00Z", "text": "admin-2 写入"},
        owner="admin-2")
    stored = json.loads((web.ACTIVITY_DIR / "s-admin-1.json").read_text(encoding="utf-8"))
    assert stored["owner"] == "admin-1"


# ── ② 读取侧：同一主体放行，另一管理员 403 且无提示文本 ───────────────────


def test_owner_can_read_own_activity(hosted):
    web, client = hosted
    _write_activity(web)
    response = client.get("/api/activity", params={"session_id": "s-admin-1"},
                          headers=auth("admin-1-token"))
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert PRIVATE_PROMPT in json.dumps(body, ensure_ascii=False)
    assert TOOL_RESULT in json.dumps(body, ensure_ascii=False)


def test_other_admin_cannot_read_and_response_has_no_prompt_text(hosted):
    """本条是审核 EH-05 的核心缺口：admin-2 读 admin-1 的会话必须 403。"""
    web, client = hosted
    _write_activity(web)
    response = client.get("/api/activity", params={"session_id": "s-admin-1"},
                          headers=auth("admin-2-token"))
    assert response.status_code == 403
    body = response.json()
    assert body["ok"] is False
    assert body["reason_code"] == "activity_not_authorized"
    # 响应体只有机器可读字段：不含提示文本、工具输出、任何提示文案。
    assert PRIVATE_PROMPT not in response.text
    assert TOOL_RESULT not in response.text
    assert set(body) == {"ok", "reason_code"}


def test_other_admin_cannot_read_single_turn_by_message_id(hosted):
    web, client = hosted
    _write_activity(web)
    response = client.get("/api/activity",
                          params={"session_id": "s-admin-1", "message_id": "t1"},
                          headers=auth("admin-2-token"))
    assert response.status_code == 403
    assert response.json()["reason_code"] == "activity_not_authorized"
    assert PRIVATE_PROMPT not in response.text


def test_member_cannot_read_any_activity(hosted):
    """成员在共享运行时门外就被拒（401/403），且不泄露提示文本。"""
    web, client = hosted
    _write_activity(web)
    response = client.get("/api/activity", params={"session_id": "s-admin-1"},
                          headers=auth("member-token"))
    assert response.status_code == 403
    assert PRIVATE_PROMPT not in response.text


def test_anonymous_cannot_read_activity(hosted):
    web, client = hosted
    _write_activity(web)
    response = client.get("/api/activity", params={"session_id": "s-admin-1"})
    assert response.status_code == 401
    assert PRIVATE_PROMPT not in response.text


# ── ③ 无归属的历史记录：仍按「仅管理员可见」降级，不静默放行 ───────────────


def test_unowned_legacy_records_stay_admin_only(hosted):
    """无归属旧记录：管理员可读（既有语义），成员仍被共享运行时门拒绝。"""
    web, client = hosted
    # 修复前的落盘格式：没有 owner 字段。
    (web.ACTIVITY_DIR / "s-legacy.json").write_text(json.dumps({
        "turns": [{"id": "t1", "startedAt": "2026-01-01T00:00:00Z", "records": [
            {"kind": "prompt", "text": "历史记录无归属"}]}]}, ensure_ascii=False),
        encoding="utf-8")
    admin = client.get("/api/activity", params={"session_id": "s-legacy"},
                       headers=auth("admin-1-token"))
    assert admin.status_code == 200
    assert admin.json()["ok"] is True
    member = client.get("/api/activity", params={"session_id": "s-legacy"},
                        headers=auth("member-token"))
    assert member.status_code == 403
    assert "历史记录无归属" not in member.text


def test_unowned_records_are_not_granted_to_any_admin_as_owned(hosted):
    """无归属 ≠ 归属化：落盘缺 owner 时读取端不得凭空认领给某个管理员。"""
    from starlette.requests import Request

    web, client = hosted
    (web.ACTIVITY_DIR / "s-legacy2.json").write_text(json.dumps({
        "turns": [{"id": "t1", "startedAt": "2026-01-01T00:00:00Z",
                   "records": [{"kind": "prompt", "text": "x"}]}]},
        ensure_ascii=False), encoding="utf-8")
    data = web._activity_read("s-legacy2")
    assert web._activity_owner(data) == ""
    admin_req = Request({"type": "http", "server": ("0.0.0.0", 8800),
                         "headers": [(b"authorization", b"Bearer admin-2-token")]})
    assert web._activity_denial(admin_req, data) is None
    # 非管理员：即使有归属缺失也不得放行（降级为「仅管理员可见」，不是对所有人放行）。
    member_req = Request({"type": "http", "server": ("0.0.0.0", 8800),
                          "headers": [(b"authorization", b"Bearer member-token")]})
    denied = web._activity_denial(member_req, data)
    assert denied is not None and denied["reason_code"] == "activity_not_authorized"


# ── ④ local 模式行为不变 ────────────────────────────────────────────────


def test_local_mode_keeps_existing_activity_access(monkeypatch, tmp_path):
    """local 单用户没有主体语义：owner 为空，读取不加新限制。"""
    monkeypatch.setenv("EVOHARNESS_HOST", "127.0.0.1")
    monkeypatch.delenv("EVOHARNESS_HOSTED_TOKEN", raising=False)
    monkeypatch.setenv("EVOHARNESS_WORKSPACE_MANAGED", "0")
    monkeypatch.setenv("EVOHARNESS_PUBLIC_DEMO", "0")
    import server.app as web

    web = importlib.reload(web)
    web.ACTIVITY_DIR = tmp_path / "activity"
    web.ACTIVITY_DIR.mkdir(parents=True, exist_ok=True)
    from fastapi.testclient import TestClient

    try:
        web.DEPLOYMENT_MODE = "local-single-user"
        web._activity_append("s-local", "t1",
                             {"kind": "prompt", "at": "2026-12-01T00:00:00Z",
                              "text": "本机提示"})
        with TestClient(web.app, base_url="http://127.0.0.1") as client:
            response = client.get("/api/activity", params={"session_id": "s-local"})
            assert response.status_code == 200
            assert response.json()["ok"] is True
            assert "本机提示" in response.text
    finally:
        importlib.reload(web)


# ── ⑤ 非法 session_id 仍 400（不下沉为归属问题） ──────────────────────────


def test_unsafe_session_id_is_still_rejected(hosted):
    web, client = hosted
    response = client.get("/api/activity", params={"session_id": "../../evil"},
                          headers=auth("admin-1-token"))
    assert response.status_code == 400
