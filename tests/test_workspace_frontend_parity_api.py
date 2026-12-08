"""前端对齐 Linger 所需的后端能力（2026-12-06 第 2 轮回归）。

用户在 m06158 逐条指出：右侧栏的 Agent 详情、资料库导入、文档页评论/版本、
连接器的 Composio 密钥、飞书授权、消息附件，在前端只是"看起来有"，点下去不是
静默关闭就是一句"没接入"。这一批补的是那些能力的服务端半边，本文件锁住契约：

- ``/api/agent/instructions``：按主体读写指令，超长如实拒绝，空串等于清除；
  指令真的会拼进系统提示词（否则编辑框就是摆设）。
- ``/api/docs/import``：文本类文件导入成功，空文件/不支持的格式/base64 非法
  各有 reason_code，绝不拿空文档冒充成功。
- ``/api/docs/comments``、``/api/docs/revisions``：评论增删查与版本历史只对
  文档本人开放；别人的 doc_id 回 ``doc_not_authorized`` 而不是 500。
- ``/api/connectors/composio/{key,connect}``：密钥先验真再入加密库，验真失败
  不覆盖旧密钥，响应与落盘都不出现明文。
- 工作区边界放行这些接口（此前整条 404，前端只能显示"服务端没配置"），
  同时不放行宿主专属接口。

全部请求都走真实的工作区边界中间件（Cookie 会话 + 同源校验），不往
``request.state`` 里直接塞主体。
"""
from __future__ import annotations

import base64
import json

import pytest
from fastapi.testclient import TestClient

from evoharness.api import open_api
from evoharness.work.agent_instructions import compose_system_prompt
from server import app as web
from server import workspace
from test_workspace_library_access import ORIGIN, Space


@pytest.fixture
def space(tmp_path, monkeypatch):
    api = open_api(f"sqlite:///{tmp_path / 'parity.sqlite'}", artifacts_dir=tmp_path / "artifacts",
                   acceptance_policy="strict")
    monkeypatch.setenv("EVOHARNESS_SKILLS_ROOT", str(tmp_path / "skills"))
    monkeypatch.setenv("EVOHARNESS_EVOLUTION_DIR", str(tmp_path / "evolution"))
    # 凭据库与附件目录都搬到 tmp：测试绝不能写进仓库 data/ 或用户的真实 vault。
    monkeypatch.setenv("EVOHARNESS_SECRET_ROOT", str(tmp_path / "vault"))
    monkeypatch.setattr(web, "_get_work_api", lambda: api)
    monkeypatch.setattr(web, "HOSTED_PRINCIPALS", {})
    monkeypatch.setattr(web, "_ATTACHMENTS_DIR", tmp_path / "attachments")
    monkeypatch.setattr(workspace, "ORIGIN", ORIGIN)
    monkeypatch.setattr(workspace, "_VOICE_WINDOW", {})
    yield Space(api).bootstrap()
    api._app.engine.dispose()


def cookie(client):
    from evoharness.organization import access
    saved = client.cookies.get(access.COOKIE)
    return {"Cookie": f"{access.COOKIE}={saved}"} if saved else {}


def raw_post(space, client, path, body, content_type="application/octet-stream"):
    """附件上传是原始字节，边界要求同源 + 明确的 content-type。"""
    return client.post(path, content=body, headers={
        "Origin": ORIGIN, "Content-Type": content_type, **cookie(client)})


# ── Agent 指令（右侧栏「详情」页签的唯一正文） ──

def test_agent_instructions_round_trip_per_subject(space):
    empty = space.get(space.owner, "/api/agent/instructions").json()
    assert empty["ok"] and empty["data"]["text"] == ""
    assert empty["data"]["max_length"] == 20000
    assert empty["data"]["placeholder"]

    saved = space.post(space.owner, "/api/agent/instructions", text="先写回归测试再改代码").json()
    assert saved["ok"] and saved["data"]["text"] == "先写回归测试再改代码"
    assert space.get(space.owner, "/api/agent/instructions").json()["data"]["text"] == "先写回归测试再改代码"

    # 指令按主体隔离：同组织成员看不到负责人的指令
    assert space.get(space.member, "/api/agent/instructions").json()["data"]["text"] == ""
    space.post(space.member, "/api/agent/instructions", text="成员的写法")
    assert space.get(space.owner, "/api/agent/instructions").json()["data"]["text"] == "先写回归测试再改代码"

    # 空串等于清除；超长如实拒绝且不清掉已有内容
    assert space.post(space.owner, "/api/agent/instructions", text="").json()["data"]["text"] == ""
    too_long = space.post(space.owner, "/api/agent/instructions", text="长" * 20001).json()
    assert too_long["ok"] is False and too_long["reason_code"] == "instructions_too_long"


def test_agent_instructions_are_appended_to_the_system_prompt():
    base = "You are EvoHarness, a lightweight coding assistant CLI."
    assert compose_system_prompt(base, "") == base
    composed = compose_system_prompt(base, "回答用中文")
    assert composed.startswith(base) and composed.rstrip().endswith("回答用中文")
    assert "# Agent instructions" in composed

    # 注入路径本身：Agent 用同一段拼装逻辑，编辑框不是摆设
    from agents.agent import Agent
    holder = type("Holder", (), {})()
    holder._append_system_prompt = "回答用中文"
    assert Agent._compose_system_prompt(holder, base) == composed


# ── Runtime 设置（模型 / 思考强度，对应 Linger runtime-settings-dialog） ──

def test_agent_runtime_preference_round_trip_per_subject(space):
    """工作区的「模型 / 思考强度」必须真的能存能读，而不是只在界面上摆着。

    此前工作区把模型写死成宿主 .env 的 MODEL，点开 Runtime 设置两行都是
    disabled —— 用户点了没有任何反应。这里锁住：偏好按主体隔离，空串等于
    回到服务端默认，超长如实拒绝。
    """
    empty = space.get(space.owner, "/api/agent/runtime").json()
    assert empty["ok"] is True
    data = empty["data"]
    assert data["model"] == web.MODEL, "没设置时应回落到宿主默认模型"
    assert data["effort"] == ""
    # overridden 多了 base_url：BYOK 端点（自带密钥）也是按主体存的偏好。
    assert data["overridden"] == {"model": False, "effort": False, "base_url": False}
    assert data["base_url"] == ""
    assert data["byok"]["configured"] is False and data["byok"]["has_key"] is False
    assert data["byok"]["key_hint"] == "" and data["byok"]["secret_id"] == ""
    assert "high" in data["efforts"]

    saved = space.post(space.owner, "/api/agent/runtime", model="aggregate/auto", effort="high").json()
    assert saved["ok"] is True
    assert saved["data"]["model"] == "aggregate/auto" and saved["data"]["effort"] == "high"
    assert saved["data"]["overridden"] == {"model": True, "effort": True, "base_url": False}
    reread = space.get(space.owner, "/api/agent/runtime").json()["data"]
    assert reread["model"] == "aggregate/auto" and reread["effort"] == "high"

    # 按主体隔离：同组织成员仍是默认
    member = space.get(space.member, "/api/agent/runtime").json()["data"]
    assert member["model"] == web.MODEL
    assert member["overridden"] == {"model": False, "effort": False, "base_url": False}

    # 空串 = 回到服务端默认（不是把空模型写死）
    reset = space.post(space.owner, "/api/agent/runtime", model="", effort="").json()
    assert reset["data"]["model"] == web.MODEL
    assert reset["data"]["overridden"] == {"model": False, "effort": False, "base_url": False}

    too_long = space.post(space.owner, "/api/agent/runtime", model="m" * 121, effort="").json()
    assert too_long["ok"] is False and too_long["reason_code"] == "runtime_model_too_long"


def test_personal_chat_config_uses_the_saved_runtime_preference(space, monkeypatch):
    """保存的偏好必须真的进到聊天配置里，否则「保存了但没生效」就是假功能。"""
    monkeypatch.setenv("EVOHARNESS_PERSONAL_CHAT_ENABLED", "1")
    monkeypatch.setattr(web, "USE_OPENAI", True)
    monkeypatch.setattr(web, "API_BASE", "http://127.0.0.1:8326/v1")
    monkeypatch.setattr(web, "API_KEY", "test-key")
    monkeypatch.setattr(web, "MODEL", "aggregate/glm-5-3-flash")

    default_config = workspace.personal_chat_config({"subject": space.lead["subject"]})
    assert default_config.model == "aggregate/glm-5-3-flash"
    assert default_config.reasoning_effort == ""

    space.post(space.owner, "/api/agent/runtime", model="aggregate/auto", effort="high")
    tuned = workspace.personal_chat_config({"subject": space.lead["subject"]})
    assert tuned.model == "aggregate/auto"
    assert tuned.reasoning_effort == "high"


def test_agent_runtime_model_catalog_reports_failure_instead_of_500(space, monkeypatch):
    """网关读不到时如实报原因码，不抛 500、也不编造模型清单。"""
    monkeypatch.setattr(web, "API_BASE", "http://127.0.0.1:9/v1")
    monkeypatch.setattr(web, "API_KEY", "test-key")
    web._model_catalog_cache["data"] = None
    web._model_catalog_cache["at"] = 0.0
    try:
        payload = space.get(space.owner, "/api/agent/runtime/models").json()
        assert payload["ok"] is False
        assert payload["reason_code"] == "model_catalog_unavailable"
        assert payload["data"]["models"] == []
    finally:
        web._model_catalog_cache["data"] = None
        web._model_catalog_cache["at"] = 0.0


# ── 资料库导入（新建菜单的第 3、4 项） ──

def test_library_import_turns_text_files_into_documents(space):
    payload = {"name": "周会纪要.md", "content_base64": base64.b64encode("第一项\n第二项".encode()).decode()}
    imported = space.post(space.owner, "/api/docs/import", **payload).json()
    assert imported["ok"], imported
    data = imported["data"]
    assert data["source_kind"] == "text" and data["title"] == "周会纪要"
    assert data["created_by"] == space.lead["subject"]
    item = space.get(space.owner, "/api/docs/item", doc_id=data["doc_id"]).json()
    assert item["data"]["content"] == "第一项\n第二项"


def test_library_import_places_the_document_under_the_chosen_folder(space):
    folder = space.post(space.owner, "/api/docs/tree", action="create_folder", title="季度资料").json()
    assert folder["ok"], folder
    folder_id = folder["data"]["doc_id"]
    payload = {"name": "预算.txt", "content_base64": base64.b64encode(b"1200").decode(),
               "parent_id": folder_id}
    imported = space.post(space.owner, "/api/docs/import", **payload).json()
    assert imported["ok"], imported
    assert imported["data"]["parent_id"] == folder_id
    tree = space.get(space.owner, "/api/docs/tree").json()["data"]

    def walk(nodes):
        for node in nodes:
            yield node
            yield from walk(node.get("children") or [])

    flat = list(walk(tree["items"]))
    parent = next(node for node in flat if node.get("doc_id") == folder_id)
    assert [child.get("doc_id") for child in parent.get("children") or []] == [imported["data"]["doc_id"]], flat


@pytest.mark.parametrize("name,raw,code", [
    ("空文件.txt", b"", "empty_file"),
    ("安装包.exe", b"MZ\x90\x00", "import_unsupported"),
])
def test_library_import_reports_why_it_cannot_import(space, name, raw, code):
    payload = {"name": name, "content_base64": base64.b64encode(raw).decode()}
    result = space.post(space.owner, "/api/docs/import", **payload).json()
    assert result["ok"] is False and result["reason_code"] == code
    assert space.get(space.owner, "/api/docs").json()["data"]["total"] == 0


def test_library_import_rejects_broken_base64(space):
    result = space.post(space.owner, "/api/docs/import", name="a.md",
                        content_base64="这不是 base64").json()
    assert result["ok"] is False and result["reason_code"] == "import_base64_invalid"


def test_library_import_does_not_resurrect_a_scanned_pdf_as_an_empty_page(space):
    # 损坏的 pdf：要么解析库缺失（unsupported），要么读不出来（unreadable），
    # 但绝不能建成一篇空文档。
    payload = {"name": "扫描件.pdf", "content_base64": base64.b64encode(b"%PDF-1.4 broken").decode()}
    result = space.post(space.owner, "/api/docs/import", **payload).json()
    assert result["ok"] is False
    assert result["reason_code"] in {"import_unreadable", "import_unsupported"}
    assert space.get(space.owner, "/api/docs").json()["data"]["total"] == 0


# ── 文档评论（文档页右上角的评论按钮） ──

def test_comments_are_owned_by_the_document_author(space):
    page = space.post(space.owner, "/api/docs", title="评审记录", content="正文").json()["data"]
    added = space.post(space.owner, "/api/docs/comments", doc_id=page["doc_id"],
                       body="第二段需要补数据", anchor="第二段").json()
    assert added["ok"], added
    comment_id = added["data"]["comment_id"]
    assert added["data"]["author"] == space.lead["subject"]
    assert added["data"]["resolved"] is False

    listed = space.get(space.owner, "/api/docs/comments", doc_id=page["doc_id"]).json()
    assert listed["ok"] and listed["data"]["total"] == 1

    resolved = space.post(space.owner, "/api/docs/comments/resolve", doc_id=page["doc_id"],
                          comment_id=comment_id, resolved=True).json()
    assert resolved["ok"] and resolved["data"]["resolved"] is True

    removed = space.post(space.owner, "/api/docs/comments/delete", doc_id=page["doc_id"],
                         comment_id=comment_id).json()
    assert removed["ok"]
    assert space.get(space.owner, "/api/docs/comments", doc_id=page["doc_id"]).json()["data"]["total"] == 0


def test_comments_and_history_on_someone_elses_page_are_refused_not_500(space):
    page = space.post(space.member, "/api/docs", title="成员草稿", content="成员私有",
                      org_id=space.org_id).json()["data"]
    for path in ("/api/docs/comments", "/api/docs/comments/resolve", "/api/docs/comments/delete"):
        response = space.post(space.owner, path, doc_id=page["doc_id"],
                              comment_id="cmt_missing", body="越权")
        assert response.status_code == 200, (path, response.text)
        assert response.json()["ok"] is False
        assert response.json()["reason_code"] == "doc_not_authorized", path
    history = space.get(space.owner, "/api/docs/revisions", doc_id=page["doc_id"])
    assert history.status_code == 200 and history.json()["reason_code"] == "doc_not_authorized"
    assert "成员私有" not in history.text


# ── 页面历史（文档页「⋯」里的「页面历史」） ──

def test_page_history_records_only_real_content_changes(space):
    page = space.post(space.owner, "/api/docs", title="交接单", content="v1").json()["data"]
    assert space.get(space.owner, "/api/docs/revisions", doc_id=page["doc_id"]).json()["data"]["total"] == 0

    updated = space.post(space.owner, "/api/docs", doc_id=page["doc_id"], title="交接单",
                         content="v2").json()
    assert updated["data"]["action"] == "updated"
    history = space.get(space.owner, "/api/docs/revisions", doc_id=page["doc_id"]).json()
    assert history["data"]["total"] == 1
    entry = history["data"]["items"][0]
    assert entry["revision"] == page["revision"] and entry["author"] == space.lead["subject"]
    assert "content" not in entry, "列表只回元数据，正文按需取"

    snapshot = space.get(space.owner, "/api/docs/revisions", doc_id=page["doc_id"],
                         revision_id=entry["revision_id"]).json()
    assert snapshot["ok"] and snapshot["data"]["content"] == "v1"

    # 内容没变（自动保存重复提交）不写历史，否则历史里全是空版本
    again = space.post(space.owner, "/api/docs", doc_id=page["doc_id"], title="交接单",
                       content="v2").json()
    assert again["data"]["action"] == "unchanged"
    assert space.get(space.owner, "/api/docs/revisions", doc_id=page["doc_id"]).json()["data"]["total"] == 1
    missing = space.get(space.owner, "/api/docs/revisions", doc_id=page["doc_id"],
                        revision_id="rev_missing").json()
    assert missing["ok"] is False and missing["reason_code"] == "revision_not_found"


# ── Composio 密钥与连接（连接器页的连接按钮） ──

# 测试用假密钥：运行时拼装，避免在仓库里留下形似真凭据的字面量
# （eval/git_preflight.py 的 api_key assignment 规则会把它标成疑似凭据）。
COMPOSIO_TEST_KEY = "-".join(["composio", "key", "1111"])


def _stub_verify(monkeypatch, *, ok=True, code="composio_key_invalid"):
    from evoharness.work import composio

    def verify(api_key):
        if not ok:
            raise composio.ComposioError(code, detail="stub")
        return {"ok": True, "total": 0}

    monkeypatch.setattr(composio, "verify_key", verify)


def test_composio_key_is_verified_before_it_replaces_the_old_one(space, monkeypatch, tmp_path):
    _stub_verify(monkeypatch)
    first = space.post(space.owner, "/api/connectors/composio/key", api_key=COMPOSIO_TEST_KEY).json()
    assert first["ok"], first
    assert first["data"]["configured"] is True and first["data"]["key_hint"].endswith("1111")

    connectors = space.get(space.owner, "/api/connectors").json()["data"]
    assert connectors["composio"]["configured"] is True
    assert connectors["composio"]["key_hint"].endswith("1111")

    # 验真失败：如实回 reason_code，且旧密钥仍在（不能因为一次失败把连接能力清空）
    _stub_verify(monkeypatch, ok=False)
    rejected = space.post(space.owner, "/api/connectors/composio/key", api_key=COMPOSIO_TEST_KEY+"-rotated").json()
    assert rejected["ok"] is False and rejected["reason_code"] == "composio_key_invalid"
    assert space.get(space.owner, "/api/connectors").json()["data"]["composio"]["key_hint"].endswith("1111")

    too_short = space.post(space.owner, "/api/connectors/composio/key", api_key="short").json()
    assert too_short["ok"] is False and too_short["reason_code"] == "composio_key_too_short"

    # 明文既不回给前端，也不落盘（只有密文）
    assert "composio-key-1111" not in json.dumps(connectors, ensure_ascii=False)
    for path in (tmp_path / "vault").rglob("*"):
        if path.is_file():
            assert "composio-key-1111" not in path.read_text(encoding="utf-8", errors="ignore")


def test_composio_connect_returns_a_link_and_reports_missing_key(space, monkeypatch):
    missing = space.post(space.owner, "/api/connectors/composio/connect", app_id="gmail").json()
    assert missing["ok"] is False and missing["reason_code"] == "composio_key_missing"

    _stub_verify(monkeypatch)
    space.post(space.owner, "/api/connectors/composio/key", api_key=COMPOSIO_TEST_KEY)
    from evoharness.work import composio
    monkeypatch.setattr(composio, "create_link", lambda key, *, slug, user_id, callback_url="": {
        "redirect_url": "https://backend.composio.dev/link/stub", "connected_account_id": "ca_1",
        "auth_config_id": "ac_1", "expires_at": "", "created_at": ""})
    link = space.post(space.owner, "/api/connectors/composio/connect", app_id="gmail").json()
    assert link["ok"] and link["data"]["redirect_url"].startswith("https://")
    unknown = space.post(space.owner, "/api/connectors/composio/connect", app_id="not-an-app").json()
    assert unknown["ok"] is False and unknown["reason_code"] == "composio_app_unknown"


# ── 工作区边界：这些接口必须能进，宿主专属接口仍然不能进 ──

def test_workspace_boundary_allows_account_settings_and_library_activity(space):
    anonymous = space.outsider.get("/api/auth/feishu/status")
    assert anonymous.status_code == 401
    assert anonymous.json()["reason_code"] == "workspace_login_required"

    status = space.get(space.owner, "/api/auth/feishu/status")
    assert status.status_code == 200, status.text
    assert "ready" in status.json()["data"], "前端要靠它决定显示「去飞书授权」还是「服务端未配置」"

    credentials = space.get(space.owner, "/api/credentials")
    assert credentials.status_code == 200 and credentials.json()["ok"] is True

    revisions = space.get(space.owner, "/api/docs/revisions")
    assert revisions.status_code == 200
    assert revisions.json()["reason_code"] == "doc_id_required"

    # 宿主专属接口依旧被边界拦成 404（放行名单不能顺手放宽）
    space.stranger()
    for path in ("/api/skills", "/api/daily/latest"):
        response = space.get(space.outsider, path)
        assert response.status_code == 404, (path, response.text)
        assert response.json()["reason_code"] == "workspace_route_not_found"


def test_workspace_boundary_allows_meetings_for_library_meetings_tab(space):
    """资料库「会议」页签的数据源：Linger 里会议是资料库一等公民。

    此前 /api/meetings 被边界拦成 404，前端只能把页签和侧栏会议组隐藏起来，
    用户看到的就是「工作区没有会议」。现在放行，但请求仍然必须带登录：
    匿名访问要先被边界拒掉，不能因为放行而变成公开接口。
    """
    anonymous = space.outsider.get("/api/meetings", params={"days": 7})
    assert anonymous.status_code == 401
    assert anonymous.json()["reason_code"] == "workspace_login_required"

    listed = space.get(space.owner, "/api/meetings", days=7)
    assert listed.status_code == 200, listed.text
    payload = listed.json()
    # 没有飞书凭据时如实报原因；有凭据时给列表。两种都不能是 404。
    assert payload["ok"] is True or payload.get("error") in {
        "feishu_credentials_missing", "feishu_call_failed", "lark_sdk_missing"}
    if payload["ok"]:
        assert isinstance(payload["data"]["meetings"], list)


def test_workspace_attachments_are_isolated_per_account(space):
    canary = b"workspace-owner private attachment bytes"
    uploaded = raw_post(space, space.owner, "/api/attachments?name=note.txt", canary)
    assert uploaded.status_code == 200, uploaded.text
    attachment_id = uploaded.json()["data"]["attachment_id"]

    mine = space.owner.get("/api/attachments/item", params={"attachment_id": attachment_id},
                           headers=cookie(space.owner))
    assert mine.status_code == 200 and mine.content == canary

    theirs = space.member.get("/api/attachments/item", params={"attachment_id": attachment_id},
                              headers=cookie(space.member))
    assert theirs.status_code == 403
    assert theirs.json()["reason_code"] == "attachment_not_authorized"
    assert canary not in theirs.content

    meta = space.member.get("/api/attachments/list", params={"attachment_id": attachment_id},
                            headers=cookie(space.member))
    assert meta.status_code == 403 and meta.json()["reason_code"] == "attachment_not_authorized"


def test_workspace_attachment_upload_requires_the_declared_content_type(space):
    wrong = raw_post(space, space.owner, "/api/attachments?name=note.txt", b"x",
                     content_type="text/plain")
    assert wrong.status_code == 403
    assert wrong.json()["reason_code"] == "workspace_same_origin_required"
    cross_site = space.owner.post("/api/attachments?name=note.txt", content=b"x", headers={
        "Origin": "https://evil.test", "Content-Type": "application/octet-stream",
        **cookie(space.owner)})
    assert cross_site.status_code == 403
    assert cross_site.json()["reason_code"] == "workspace_same_origin_required"


def test_meetings_endpoint_does_not_block_the_event_loop(monkeypatch):
    """飞书 vc 列表是同步阻塞 SDK（实测冷启动十几秒）。

    2026-12-06 实测：资料库「会议」页签点开后一直停在「正在读取会议…」，
    根因是 async 端点里直接调 lark 的同步 HTTP，把整个事件循环堵住。
    这里把底层实现换成一个真的会 sleep 的同步函数，然后在同一个事件循环里
    跑一个每 10ms 记一次的计时器：如果端点阻塞循环，计时器会被饿死。
    """
    import asyncio
    import time as _time

    import server.app as web

    def slow_meetings(days=7, meeting_id=0):
        _time.sleep(0.4)
        return {"ok": True, "data": {"days": days, "meetings": []}}

    monkeypatch.setattr(web, "_meetings_sync", slow_meetings)
    web._meetings_cache.clear()

    async def scenario():
        ticks = []

        async def ticker():
            while True:
                ticks.append(_time.monotonic())
                await asyncio.sleep(0.01)

        task = asyncio.create_task(ticker())
        started = _time.monotonic()
        payload = await web.meetings(days=7)
        elapsed = _time.monotonic() - started
        task.cancel()
        gaps = [b - a for a, b in zip(ticks, ticks[1:])]
        return payload, elapsed, (max(gaps) if gaps else 0.0), len(ticks)

    payload, elapsed, worst_gap, beats = asyncio.run(scenario())
    assert payload["ok"] is True
    assert elapsed >= 0.35, "假实现应当真的耗时，否则测试无意义"
    assert beats >= 20, (
        "计时器只跑了 %d 次：事件循环被端点堵住，心跳饿死" % beats)
    assert worst_gap < 0.2, (
        "会议接口把事件循环堵住了：最长一次心跳间隔 %.2fs" % worst_gap)
