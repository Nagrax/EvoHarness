"""A1 回环修正回归：/api/docs 管理员之间不得互读 + 凭据模块必须可入库。

两处都是复核（review-round1.md §5）实测出的阻断项，不是风格问题：

B2 —— 新的对象级授权层把 ``principal["admin"]`` 当成「可读所有人文档」的通行证，
于是 admin-2 能直接读到 admin-1 的私有文档正文（HTTP 200 + content），还能把
正文经 ``/api/chat`` 的 ``document_refs`` 注入 prompt（probe_f F6/F8 FAIL）。
这与同一宿主上附件/活动「管理员之间互斥」的语义相反，也与
``docs/OPERATIONS.md``「已知文档 ID 不产生访问权」冲突。修复后管理员与成员走
同一条 ``created_by`` 绑定：写、读、列表、引用解析四处一致。

B1 —— ``.gitignore`` 的 ``credentials*`` 前缀把源码目录
``evoharness/credentials/`` 一起忽略了（``git ls-files`` 为空），而
``server/app.py`` 有 6 处 import；干净检出会直接 ModuleNotFoundError。
本文件同时核验忽略规则和 Git 源文件清单；已提交的干净检出与未跟踪的新源码
都必须可见，不能把「没有未提交改动」误判为「被忽略」。
"""
from __future__ import annotations

import importlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

ADMIN1 = "admin-1-token"
ADMIN2 = "admin-2-token"
MEMBER = "member-token"
OUTSIDER = "outsider-token"
PRIVATE_FACT = "ADMIN1-DOC-PRIVATE-6b7c"


@pytest.fixture()
def hosted(monkeypatch, tmp_path):
    monkeypatch.setenv("EVOHARNESS_HOST", "0.0.0.0")
    monkeypatch.setenv("EVOHARNESS_HOSTED_TOKEN", "shared-ops-token")
    monkeypatch.setenv("EVOHARNESS_WORKSPACE_MANAGED", "0")
    monkeypatch.setenv("EVOHARNESS_PUBLIC_DEMO", "0")
    monkeypatch.setenv("EVOHARNESS_DATABASE_URL",
                       "sqlite:///" + (tmp_path / "deploy.db").as_posix())
    from evoharness.api import open_api
    instance = open_api("sqlite:///" + (tmp_path / "org.db").as_posix(),
                        artifacts_dir=tmp_path / "artifacts")
    import server.app as web

    web = importlib.reload(web)
    web._WORK_API = instance
    web.HOSTED_PRINCIPALS = {
        ADMIN1: {"subject": "admin-1", "org_ids": ["org-a"], "admin": True},
        ADMIN2: {"subject": "admin-2", "org_ids": ["org-a"], "admin": True},
        MEMBER: {"subject": "alice", "org_ids": ["org-a"], "admin": False},
        OUTSIDER: {"subject": "outsider", "org_ids": ["org-b"], "admin": False},
    }
    web._ATTACHMENTS_DIR = tmp_path / "attachments"
    web.ACTIVITY_DIR = tmp_path / "activity"
    web.ACTIVITY_DIR.mkdir(parents=True, exist_ok=True)
    web.ALLOW_SERVER_KEY = True
    web.API_KEY = "stub"
    prompts: list[str] = []

    class _RecordingAgent:
        current_turns = 1
        last_save_error = ""

        def get_token_usage(self):
            return {}

        async def chat(self, message):
            prompts.append(message)

    monkeypatch.setattr(web, "_get_agent", lambda *a, **k: _RecordingAgent())
    from fastapi.testclient import TestClient
    try:
        with TestClient(web.app) as client:
            yield web, client, prompts
    finally:
        instance._app.engine.dispose()
        web._WORK_API = None
        monkeypatch.setenv("EVOHARNESS_HOST", "127.0.0.1")
        monkeypatch.delenv("EVOHARNESS_HOSTED_TOKEN", raising=False)
        importlib.reload(web)


def auth(token: str) -> dict:
    return {"Authorization": "Bearer " + token}


def create_doc(client, *, who=ADMIN1, title="私有文档", content=PRIVATE_FACT,
               org="org-a"):
    response = client.post("/api/docs", headers=auth(who), json={
        "title": title, "content": content, "org_id": org, "space_id": ""})
    assert response.json()["ok"] is True, response.text
    return response.json()["data"]


# ── ① 同一 ID：本人可读、另一管理员被拒、响应不含正文 ───────────────────────


def test_owner_can_read_own_document(hosted):
    _, client, _ = hosted
    doc = create_doc(client)
    response = client.get("/api/docs/item", params={"doc_id": doc["doc_id"]},
                          headers=auth(ADMIN1))
    assert response.json()["ok"] is True
    assert response.json()["data"]["content"] == PRIVATE_FACT


@pytest.mark.parametrize("who", [ADMIN2, MEMBER, OUTSIDER])
def test_known_doc_id_is_not_authorization_for_anyone(hosted, who):
    """管理员不是例外：admin-2 读 admin-1 的页面必须被拒且不带正文。"""
    _, client, _ = hosted
    doc = create_doc(client)
    response = client.get("/api/docs/item", params={"doc_id": doc["doc_id"]},
                          headers=auth(who))
    body = response.json()
    assert body["ok"] is False
    assert body["data"] is None
    assert PRIVATE_FACT not in response.text


def test_write_and_delete_are_also_owner_bound(hosted):
    """读被拦住还不够：改写/删除也必须按 created_by 拒绝，且不留副作用。"""
    _, client, _ = hosted
    doc = create_doc(client)
    forged = client.post("/api/docs", headers=auth(ADMIN2), json={
        "doc_id": doc["doc_id"], "title": "被改写", "content": "OVERWRITTEN",
        "org_id": "org-a"})
    assert forged.json()["ok"] is False
    assert forged.json()["reason_code"] == "doc_not_authorized"
    renamed = client.post("/api/docs/tree", headers=auth(ADMIN2), json={
        "action": "rename", "doc_id": doc["doc_id"], "title": "被改名"})
    assert renamed.json()["ok"] is False
    deleted = client.post("/api/docs/delete", headers=auth(ADMIN2),
                          json={"doc_id": doc["doc_id"]})
    assert deleted.json()["ok"] is False
    # 原文档内容、标题都没动，本人仍可读。
    item = client.get("/api/docs/item", params={"doc_id": doc["doc_id"]},
                      headers=auth(ADMIN1)).json()["data"]
    assert item["content"] == PRIVATE_FACT and item["title"] == "私有文档"


def test_list_agrees_with_item_visibility(hosted):
    """列表与逐条读取同一条规则：不能出现「列出来但点开 403」的错位。"""
    _, client, _ = hosted
    doc = create_doc(client)
    mine = client.get("/api/docs", params={"org": "org-a"}, headers=auth(ADMIN1)).json()
    other = client.get("/api/docs", params={"org": "org-a"}, headers=auth(ADMIN2)).json()
    assert [row["doc_id"] for row in mine["data"]["items"]] == [doc["doc_id"]]
    assert other["data"]["items"] == []
    assert other["data"]["total"] == 0


# ── ② 旁路：chat 的 document_refs 不得把别人的正文注入 prompt ───────────────


def test_chat_document_reference_from_another_admin_fails_without_body(hosted):
    _, client, prompts = hosted
    doc = create_doc(client)
    response = client.post("/api/chat", headers=auth(ADMIN2), json={
        "session_id": "s-docs-boundary", "message": "读文档",
        "api_key": "sk-fake-not-used", "api_base": "https://api.example.invalid/v1",
        "permission_mode": "default",
        "document_refs": [{"doc_id": doc["doc_id"], "name": "私有文档",
                           "ref_id": "ref-foreign"}]})
    assert response.status_code == 200
    events = [json.loads(line[len("data: "):]) for line in response.text.splitlines()
              if line.startswith("data: ")]
    receipt = next(event["data"] for event in events
                   if event.get("type") == "references")
    assert receipt[0]["status"] == "failed"
    assert receipt[0]["reason_code"] == "doc_not_authorized"
    assert not any(PRIVATE_FACT in prompt for prompt in prompts)


def test_chat_document_reference_from_owner_still_consumes(hosted):
    """负向用例必须配一条正向对照：拒绝是因为归属，不是引用链路坏了。"""
    _, client, prompts = hosted
    doc = create_doc(client)
    response = client.post("/api/chat", headers=auth(ADMIN1), json={
        "session_id": "s-docs-boundary-own", "message": "读文档",
        "api_key": "sk-fake-not-used", "api_base": "https://api.example.invalid/v1",
        "permission_mode": "default",
        "document_refs": [{"doc_id": doc["doc_id"], "name": "私有文档",
                           "ref_id": "ref-own"}]})
    events = [json.loads(line[len("data: "):]) for line in response.text.splitlines()
              if line.startswith("data: ")]
    receipt = next(event["data"] for event in events
                   if event.get("type") == "references")
    assert receipt[0]["status"] == "consumed"
    assert prompts and PRIVATE_FACT in prompts[-1]


# ── ③ 仓库跟踪例外：凭据模块必须进版本库 ───────────────────────────────────


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(REPO), capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=120)


def test_credentials_module_is_not_ignored():
    """``credentials*`` 前缀曾把整个源码目录吞掉，干净检出会 import 失败。"""
    for relative in ("evoharness/credentials/__init__.py",
                     "evoharness/credentials/store.py"):
        assert (REPO / relative).is_file(), f"{relative} 不存在，凭据存储模块缺失"
        ignored = _git("check-ignore", "--no-index", "--quiet", relative)
        assert ignored.returncode == 1, (
            f"{relative} 仍被 .gitignore 忽略："
            f"{_git('check-ignore', '--no-index', '-v', relative).stdout.strip()}")
    visible = _git("ls-files", "--cached", "--others", "--exclude-standard", "--",
                   "evoharness/credentials").stdout
    listed = {line.strip() for line in visible.splitlines() if line.strip()}
    assert {"evoharness/credentials/__init__.py",
            "evoharness/credentials/store.py"} <= listed, (
        f"Git 清单看不到凭据模块（仍被忽略）：{visible!r}")


def test_credentials_module_imports_without_extra_state():
    """模块本身必须可导入：server/app.py 有 6 处 import，缺一个就起不来。"""
    sys.path.insert(0, str(REPO))
    from evoharness.credentials import SecretRef, SecretStore  # noqa: F401
    from evoharness.credentials.store import default_root  # noqa: F401
    assert callable(default_root) and isinstance(default_root(), Path)
