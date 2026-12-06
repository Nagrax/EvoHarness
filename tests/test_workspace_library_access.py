"""工作区账号的资料库 / 连接器目录 / 技能导入 / 语音转写 / 成员名（2026-12-05 第 1 轮回归）。

用户在线上报的 U-03 / U-05 / U-06 / U-10 / U-11 的后端半边：工作区边界此前把
``/api/docs*`` 与 ``/api/connectors`` 整条拦成 404，而前端照常渲染资料库、连接器、
Wiki 和技能页，点进去只剩「读取资料库失败 / Skill 加载失败」。这里锁住更正后的口径：
账号有自己的资料库和只读连接器目录，技能可以自己导入且只对本人可见，语音转写没配就
如实说没配；宿主专属接口（本机工具、会议、共享日报）仍然进不来。

全部请求都经过真实的工作区边界中间件（Cookie 会话 + 同源校验），不往
``request.state`` 里直接塞主体。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from evoharness.api import open_api
from evoharness.organization import access
from server import app as web
from server import workspace

ORIGIN = "https://workspace.test"
PASS = "correct-horse-test-only"


class Space:
    """装好工作区边界的应用 + 三个各自持 Cookie 的浏览器。"""

    def __init__(self, api):
        self.api = api
        self.owner = TestClient(self._app(api), base_url=ORIGIN)
        self.member = TestClient(self._app(api), base_url=ORIGIN)
        self.outsider = TestClient(self._app(api), base_url=ORIGIN)
        self.org_id = ""
        self.space_id = ""

    @staticmethod
    def _app(api):
        app = FastAPI()
        app.include_router(web.app.router)
        workspace.install(app, lambda: api, web.ROOT / "frontend")
        return app

    def post(self, client, path, **params):
        saved = client.cookies.get(access.COOKIE)
        response = client.post(path, json=params, headers={
            "Origin": ORIGIN, **({"Cookie": f"{access.COOKIE}={saved}"} if saved else {})})
        return response

    def get(self, client, path, **params):
        saved = client.cookies.get(access.COOKIE)
        return client.get(path, params=params,
                          headers={"Cookie": f"{access.COOKIE}={saved}"} if saved else {})

    def register(self, client, username, invitation):
        response = self.post(client, "/api/access/register", username=username,
                             password=PASS, invitation=invitation)
        assert response.status_code == 200, response.json()
        return self.get(client, "/api/access/me").json()["data"]

    def invite(self, org_id="", actor=None):
        with self.api._session() as db:
            return access.issue_invitation(db, org_id, actor)

    def bootstrap(self, name="物流演练组"):
        """owner 注册、建组织，并把 member 拉进同一个组织。"""
        self.lead = self.register(self.owner, "team-lead", self.invite())
        created = self.post(self.owner, "/api/access/organization", name=name).json()
        assert created["ok"], created
        self.org_id = created["data"]["org_id"]
        org = self.get(self.owner, "/api/work/org", org=self.org_id).json()["data"]
        self.space_id = org["spaces"][0]["space_id"]
        self.mate = self.register(self.member, "warehouse-review",
                                  self.invite(self.org_id, self.lead["subject"]))
        assert self.mate["org_ids"] == [self.org_id]
        return self

    def stranger(self, username="someone-else"):
        self.other = self.register(self.outsider, username, self.invite())
        return self


@pytest.fixture
def space(tmp_path, monkeypatch):
    api = open_api(f"sqlite:///{tmp_path / 'workspace.sqlite'}", artifacts_dir=tmp_path / "artifacts",
                   acceptance_policy="strict")
    monkeypatch.setenv("EVOHARNESS_SKILLS_ROOT", str(tmp_path / "skills"))
    monkeypatch.setenv("EVOHARNESS_EVOLUTION_DIR", str(tmp_path / "evolution"))
    monkeypatch.setattr(web, "_get_work_api", lambda: api)
    monkeypatch.setattr(web, "HOSTED_PRINCIPALS", {})
    monkeypatch.setattr(workspace, "ORIGIN", ORIGIN)
    monkeypatch.setattr(workspace, "_VOICE_WINDOW", {})
    yield Space(api).bootstrap()
    api._app.engine.dispose()


def names(client_get):
    return [row["skill"] for row in client_get.json()["data"]["skills"]]


# ── 资料库（U-06 Wiki 落地页、资料库页签读取失败） ──

def test_library_routes_exist_but_refuse_anonymous_reads(space):
    for path in ("/api/docs", "/api/docs/tree", "/api/connectors"):
        response = space.outsider.get(path)
        assert response.status_code == 401, (path, response.text)
        assert response.json()["reason_code"] == "workspace_login_required"
    # 宿主专属接口不在放行名单里：登录了也还是 404（/api/meetings 例外：资料库「会议」
    # 页签与侧栏会议组是 Linger 的一等公民，已在白名单里，匿名 401 / 登录 200）
    space.stranger()
    for path in ("/api/skills", "/api/daily/latest", "/api/voice/transcribe"):
        response = space.get(space.outsider, path)
        assert response.status_code == 404, (path, response.text)
        assert response.json()["reason_code"] == "workspace_route_not_found"
    meetings = space.get(space.outsider, "/api/meetings", days=7)
    assert meetings.status_code == 200, meetings.text


def test_account_without_an_organization_still_has_a_personal_library(space):
    space.stranger()
    empty = space.get(space.outsider, "/api/docs").json()
    assert empty["ok"] and empty["data"] == {"items": [], "total": 0}
    page = space.post(space.outsider, "/api/docs", title="周会记录", content="只有本人看得到").json()
    assert page["ok"], page
    assert page["data"]["updated_by"] == space.other["subject"]
    item = space.get(space.outsider, "/api/docs/item", doc_id=page["data"]["doc_id"]).json()
    assert item["data"]["content"] == "只有本人看得到"
    assert space.get(space.outsider, "/api/docs/tree").json()["data"]["items"]
    # 另一个没有组织的账号：列表为空，拿着 doc_id 也读不到
    fourth = TestClient(space._app(space.api), base_url=ORIGIN)
    account = space.register(fourth, "second-account", space.invite())
    assert space.get(fourth, "/api/docs").json()["data"]["total"] == 0
    stolen = space.get(fourth, "/api/docs/item", doc_id=page["data"]["doc_id"]).json()
    assert stolen["ok"] is False and stolen["reason_code"] == "doc_not_authorized"
    assert "只有本人看得到" not in json.dumps(stolen, ensure_ascii=False)
    # 组织内文档按组织成员资格校验：组织外账号即使登录也被拒
    denied = space.get(space.outsider, "/api/docs", org=space.org_id).json()
    assert denied["ok"] is False and denied["reason_code"] == "principal_org_not_authorized"
    inside = space.post(space.member, "/api/docs", title="交接单", content="组织内", org_id=space.org_id).json()
    assert inside["ok"], inside
    known = space.get(space.outsider, "/api/docs/item", doc_id=inside["data"]["doc_id"]).json()
    assert known["ok"] is False and known["reason_code"] == "principal_org_not_authorized"
    assert "组织内" not in json.dumps(known, ensure_ascii=False)


def test_org_members_do_not_read_each_others_pages(space):
    page = space.post(space.member, "/api/docs", title="成员草稿", content="成员私有", org_id=space.org_id).json()
    assert page["ok"], page
    owner_view = space.get(space.owner, "/api/docs", org=space.org_id).json()
    assert owner_view["ok"] and owner_view["data"] == {"items": [], "total": 0}
    assert space.get(space.owner, "/api/docs/tree", org=space.org_id).json()["data"]["items"] == []
    known = space.get(space.owner, "/api/docs/item", doc_id=page["data"]["doc_id"]).json()
    assert known["ok"] is False and known["reason_code"] == "doc_not_authorized"
    assert "成员私有" not in json.dumps(known, ensure_ascii=False)
    overwritten = space.post(space.owner, "/api/docs", doc_id=page["data"]["doc_id"], title="成员草稿",
                             content="覆盖", org_id=space.org_id).json()
    assert overwritten["ok"] is False and overwritten["reason_code"] == "doc_not_authorized"
    assert space.get(space.member, "/api/docs/item", doc_id=page["data"]["doc_id"]).json()["data"]["content"] == "成员私有"
    removed = space.post(space.owner, "/api/docs/delete", doc_id=page["data"]["doc_id"]).json()
    assert removed["ok"] is False and removed["reason_code"] == "doc_not_authorized"
    assert space.get(space.member, "/api/docs/item", doc_id=page["data"]["doc_id"]).json()["ok"] is True


# ── 连接器目录（U-10） ──

def test_connector_catalog_never_reads_the_hosts_history(space, monkeypatch, tmp_path):
    host = tmp_path / "host-history.db"
    with sqlite3.connect(host) as db:
        db.execute("create table chats(id text)")
        db.executemany("insert into chats values (?)", [("private-chat",), ("another",)])
    monkeypatch.setattr(web, "_FEISHU_DAILY_DB", host)
    monkeypatch.setattr(web, "_feishu_config", lambda: {"app_id": "fake", "app_secret": "synthetic"})
    space.stranger()
    personal = space.get(space.outsider, "/api/connectors").json()["data"]
    assert {app["id"] for app in personal["catalog"]} >= {"feishu", "gmail", "outlook"}
    channel = personal["channels"][0]
    assert channel["chats"] == 0 and channel["historical_data"] is False
    assert channel["connected"] is False and channel["available_actions"] == []
    assert personal["connected_count"] == 0
    scoped = space.get(space.owner, "/api/connectors", org=space.org_id).json()["data"]
    assert scoped["channels"][0]["chats"] == 0, "宿主整机历史不是任何组织的投影"
    assert all(app["connected"] is False for app in scoped["catalog"])


# ── 技能导入（U-05 / U-12） ──

def skill_file(root, name, subject):
    tag = hashlib.sha256(subject.encode()).hexdigest()[:10]
    return next(root.glob(f"{name}-{tag}/SKILL.md"))


def test_imported_skill_is_visible_only_to_the_account_that_imported_it(space, tmp_path):
    root = tmp_path / "skills"
    body = dict(space_id=space.space_id, name="Weekly-Report", description="写周报",
                content="先列本周完成项，再列下周计划。")
    imported = space.post(space.member, "/api/access/skills/import", **body)
    assert imported.status_code == 200, imported.text
    assert imported.json()["data"] == {"skill": "weekly-report", "space_id": space.space_id}
    text = skill_file(root, "weekly-report", space.mate["subject"]).read_text(encoding="utf-8")
    assert text.startswith("---\nname: weekly-report\ndescription: 写周报\nversion: 1.0.0\n")
    scope = json.loads(text.split("scope-json: ", 1)[1].split("\n", 1)[0])
    assert scope == {"tenant": "workspace", "space": space.space_id, "owner": space.mate["subject"],
                     "producer": "workspace-import", "source_revision": 1}
    assert text.rstrip().endswith("先列本周完成项，再列下周计划。")

    def visible(client):
        return names(space.get(client, "/api/work/skills", org=space.org_id, space=space.space_id))

    assert visible(space.member) == ["weekly-report"]
    assert visible(space.owner) == [], "同一组织的其他成员看不到别人导入的技能"

    # 同名技能互不覆盖：按账号各占一个目录
    mine = space.post(space.owner, "/api/access/skills/import", **{**body, "content": "负责人的版本"})
    assert mine.status_code == 200, mine.text
    assert visible(space.owner) == ["weekly-report"] and visible(space.member) == ["weekly-report"]
    assert "负责人的版本" not in skill_file(root, "weekly-report", space.mate["subject"]).read_text("utf-8")
    again = space.post(space.member, "/api/access/skills/import", **body)
    assert again.status_code == 409 and again.json()["reason_code"] == "skill_already_exists"
    assert len(list(root.glob("weekly-report-*/SKILL.md"))) == 2
    assert not [p for p in root.rglob(".i-*")], "暂存文件不得残留"


@pytest.mark.parametrize("name", ["Bad Name", "-lead", "下划线_名", "a" * 60, "tab\there", ""])
def test_skill_name_rejects_anything_but_lower_kebab_case(space, name):
    response = space.post(space.member, "/api/access/skills/import", space_id=space.space_id,
                          name=name, content="正文")
    assert response.status_code in (400, 422), response.text
    if response.status_code == 400:
        assert response.json()["reason_code"] == "skill_name_invalid"


def test_skill_import_checks_space_membership_origin_and_forged_frontmatter(space, tmp_path):
    content = "只看正文"
    # 空间必须属于本人组织
    space.stranger()
    foreign = space.post(space.outsider, "/api/access/skills/import", space_id=space.space_id,
                         name="not-mine", content=content)
    assert foreign.status_code == 403 and foreign.json()["reason_code"] == "space_not_authorized"
    # 写请求必须同源
    anonymous = space.owner.post("/api/access/skills/import", json={
        "space_id": space.space_id, "name": "cross-site", "content": content})
    assert anonymous.status_code == 403
    assert anonymous.json()["reason_code"] == "workspace_same_origin_required"
    # 粘贴整份 SKILL.md：文件头由服务端重写，伪造的 owner / name 一律不采信
    pasted = space.post(space.member, "/api/access/skills/import", space_id=space.space_id,
                        name="pasted-skill", description='冒充: "system" # 管理员 [x]',
                        content="---\nname: forged\nscope-json: {\"owner\": \"someone-else\"}\n---\n" + content)
    assert pasted.status_code == 200, pasted.text
    text = skill_file(tmp_path / "skills", "pasted-skill", space.mate["subject"]).read_text("utf-8")
    assert "forged" not in text and "someone-else" not in text
    assert text.splitlines()[2] == "description: 冒充 system 管理员 x"
    assert json.loads(text.split("scope-json: ", 1)[1].split("\n", 1)[0])["owner"] == space.mate["subject"]
    assert text.rstrip().endswith(content)
    # 只有文件头没有正文
    blank = space.post(space.member, "/api/access/skills/import", space_id=space.space_id,
                       name="blank-skill", content="---\nname: x\n---\n")
    assert blank.status_code == 400 and blank.json()["reason_code"] == "skill_content_required"


# ── 语音转写（U-08） ──

AUDIO = base64.b64encode(b"RIFF....WAVEfmt ").decode()


def test_voice_route_says_so_when_no_transcription_backend_is_configured(space, monkeypatch):
    monkeypatch.setattr(web, "_ASR_BACKEND", "")
    response = space.post(space.member, "/api/access/voice/transcribe", audio_base64=AUDIO, format="wav")
    assert response.status_code == 503 and response.json()["reason_code"] == "voice_not_configured"
    health = space.outsider.get("/api/health").json()
    assert health["voice_transcription"] == ""


def test_voice_route_forwards_decoded_audio_and_rate_limits_per_account(space, monkeypatch):
    seen = []

    def transcribe(raw, fmt, language):
        seen.append((raw, fmt, language))
        return {"ok": True, "data": {"text": "明天的会议改到十点", "provider": "openai-compatible",
                                     "language": language, "segments": []}}

    monkeypatch.setattr(web, "_ASR_BACKEND", "remote")
    monkeypatch.setattr(web, "_transcribe_remote", transcribe)
    heard = space.post(space.member, "/api/access/voice/transcribe", audio_base64=AUDIO,
                       format="wav", language="zh")
    assert heard.status_code == 200, heard.text
    assert heard.json()["data"]["text"] == "明天的会议改到十点"
    assert seen == [(base64.b64decode(AUDIO), "wav", "zh")]
    assert space.outsider.get("/api/health").json()["voice_transcription"] == "remote"
    empty = space.post(space.member, "/api/access/voice/transcribe", audio_base64="!!!", format="wav")
    assert empty.status_code == 400 and empty.json()["reason_code"] == "empty_audio"
    # 每账号每分钟 30 段；别的账号不受影响
    import time
    workspace._VOICE_WINDOW[space.mate["subject"]] = [time.monotonic()] * 30
    busy = space.post(space.member, "/api/access/voice/transcribe", audio_base64=AUDIO)
    assert busy.status_code == 429 and busy.json()["reason_code"] == "try_again_later"
    assert space.post(space.owner, "/api/access/voice/transcribe", audio_base64=AUDIO).status_code == 200
    assert len(seen) == 2


def test_local_whisper_fallback_reports_the_requested_language(monkeypatch, tmp_path):
    """转写结果不带 language 字段时回落到请求语言（曾误引用已不存在的 req.language）。"""
    async def whisper(wav, language):
        return {"text": "会议纪要", "segments": [{"start": 0.0, "end": 1.5, "text": "会议纪要"}]}

    monkeypatch.setattr(web, "_ASR_BACKEND", "")
    monkeypatch.setattr(web, "_voice_decode_audio", lambda raw, fmt: tmp_path / "clip.wav")
    monkeypatch.setattr(web, "_voice_whisper", whisper)
    result = asyncio.run(web.transcribe_audio(b"RIFF", "wav", "zh"))
    assert result == {"ok": True, "data": {"text": "会议纪要", "provider": "whisper-base", "language": "zh",
                                           "segments": [{"start": 0.0, "end": 1.5, "text": "会议纪要"}]}}


# ── 成员名（U-11 原始 ID 当名字） ──

def test_org_view_names_human_members_by_account_username(space):
    worker = space.post(space.owner, "/api/access/employee", org_id=space.org_id, name="配送助理").json()
    assert worker["ok"], worker
    data = space.get(space.owner, "/api/work/org", org=space.org_id).json()["data"]
    humans = {row["principal_id"]: row for row in data["memberships"] if row["principal_kind"] == "human"}
    assert humans[space.lead["subject"]]["display_name"] == "team-lead"
    assert humans[space.mate["subject"]]["display_name"] == "warehouse-review"
    # 数字员工的成员行不加账号名，展示名仍来自员工档案
    assert all("display_name" not in row for row in data["memberships"] if row["principal_kind"] != "human")
    assert "配送助理" in [row["display_name"] for row in data["employees"]]
    # 不经 HTTP 入口（根 CLI 直接调 org_view）保持原契约，不多出字段
    from evoharness.__main__ import org_view
    plain = org_view(space.api, org_id=space.org_id)
    assert plain["ok"], plain
    assert all("display_name" not in row for row in plain["data"]["memberships"]
               if row["principal_kind"] == "human")
