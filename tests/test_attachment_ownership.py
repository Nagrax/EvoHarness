"""审核 EH-05 回归：附件主体级授权（管理员之间也不得互读）。

真实缺陷（审核报告 EH-05 未满足项，`verify-auth.md:58-60` / `probe_verify_a4.py` 实测）：
`/api/attachments` 只有 `_shared_runtime_gate` 的「hosted 仅管理员」一层；
上传时虽然把 `owner` 写进了 `.meta.json`（`server/app.py`），但读取端
`/api/attachments/item|list` 完全不做 principal 校验 —— **admin-2 能读到
admin-1 上传附件的原始字节**。

修复口径：
- 上传时 `.meta.json` 记录 `owner`（可信主体）与 `org_ids`（可信主体组织）；
- item/list 读取时：有 owner 必须是同一 owner（**管理员也不例外**）；
- owner 为空（local 模式 / 修复前历史附件）保持既有行为不变。

本文件用两个 admin 主体 + 一个成员 + 一个外组织主体实测读写矩阵，
并断言拒绝响应里既没有文件字节，也没有提示文本。
"""

from __future__ import annotations

import importlib

import pytest

CANARY_BYTES = b"admin-1 private attachment bytes synthetic"


def _hosted_web(monkeypatch, tmp_path):
    """以 hosted 模式加载 server.app，并注册 4 类主体。"""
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
        "outsider-token": {"subject": "outsider", "org_ids": ["org-b"], "admin": False},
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


def upload(client, who="admin-1-token", name="note.txt", body=CANARY_BYTES):
    response = client.post("/api/attachments", params={"name": name},
                           content=body, headers=auth(who))
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True
    return payload["data"]["attachment_id"]


# ── ① 上传者自己可读（管理员之间不得互读的前提下，本人必须还能用） ─────────


def test_uploader_can_read_own_attachment(hosted):
    web, client = hosted
    attachment_id = upload(client)
    item = client.get("/api/attachments/item",
                      params={"attachment_id": attachment_id},
                      headers=auth("admin-1-token"))
    assert item.status_code == 200
    assert item.content == CANARY_BYTES
    listing = client.get("/api/attachments/list",
                         params={"attachment_id": attachment_id},
                         headers=auth("admin-1-token"))
    assert listing.status_code == 200
    data = listing.json()["data"]
    assert data["attachment_id"] == attachment_id
    assert data["name"] == "note.txt"
    assert data["size"] == len(CANARY_BYTES)


def test_meta_records_trusted_owner_and_orgs(hosted):
    """元数据必须带可信主体与组织，供读取端校验（而不是只有 name/size/sha256）。"""
    import json

    web, client = hosted
    attachment_id = upload(client)
    meta = json.loads((web._ATTACHMENTS_DIR / attachment_id / ".meta.json")
                      .read_text(encoding="utf-8"))
    assert meta["owner"] == "admin-1"
    assert meta["org_ids"] == ["org-a"]
    assert meta["sha256"]
    assert meta["size"] == len(CANARY_BYTES)


# ── ② 另一管理员不可读（本条是审核 EH-05 的核心缺口） ─────────────────────


@pytest.mark.parametrize("path", ["/api/attachments/item", "/api/attachments/list"])
def test_other_admin_is_denied_and_body_has_no_bytes(hosted, path):
    web, client = hosted
    attachment_id = upload(client)
    response = client.get(path, params={"attachment_id": attachment_id},
                          headers=auth("admin-2-token"))
    assert response.status_code == 403
    body = response.json()
    assert body["ok"] is False
    assert body["reason_code"] == "attachment_not_authorized"
    # 拒绝响应不得包含文件字节，也不得回显文件名/提示文案。
    assert CANARY_BYTES.decode() not in response.text
    assert "note.txt" not in response.text
    assert set(body) == {"ok", "reason_code", "data"}
    # 原主仍可读：拒绝另一个管理员不能连带破坏上传者自己的访问。
    own = client.get("/api/attachments/item",
                     params={"attachment_id": attachment_id},
                     headers=auth("admin-1-token"))
    assert own.status_code == 200 and own.content == CANARY_BYTES


# ── ③ 成员 / 外组织被拒（共享运行时门仍然生效，且不泄露字节） ──────────────


@pytest.mark.parametrize("who", ["member-token", "outsider-token", ""])
@pytest.mark.parametrize("path", ["/api/attachments/item", "/api/attachments/list"])
def test_member_and_anonymous_cannot_read(hosted, who, path):
    web, client = hosted
    attachment_id = upload(client)
    headers = auth(who) if who else {}
    response = client.get(path, params={"attachment_id": attachment_id},
                          headers=headers)
    assert response.status_code in (401, 403)
    assert CANARY_BYTES.decode() not in response.text
    assert response.json()["ok"] is False


def test_member_cannot_upload(hosted):
    """成员上传仍被共享运行时门拒绝（本步不改该口径，只确保没被放宽）。"""
    web, client = hosted
    response = client.post("/api/attachments", params={"name": "x"},
                           content=b"member bytes", headers=auth("member-token"))
    assert response.status_code == 403
    assert response.json()["ok"] is False


# ── ④ local 模式（owner 为空）行为不变 ───────────────────────────────────


def test_local_mode_owner_empty_keeps_existing_behavior(monkeypatch, tmp_path):
    """local 单用户没有主体语义：meta.owner 为空，读取不做主体限制。"""
    import json

    monkeypatch.setenv("EVOHARNESS_HOST", "127.0.0.1")
    monkeypatch.delenv("EVOHARNESS_HOSTED_TOKEN", raising=False)
    monkeypatch.setenv("EVOHARNESS_WORKSPACE_MANAGED", "0")
    monkeypatch.setenv("EVOHARNESS_PUBLIC_DEMO", "0")
    import server.app as web

    web = importlib.reload(web)
    web._ATTACHMENTS_DIR = tmp_path / "attachments"
    from fastapi.testclient import TestClient

    try:
        # TestClient 默认 server=('testserver', 50000)，不是回环 → 需显式 local。
        web.DEPLOYMENT_MODE = "local-single-user"
        with TestClient(web.app, base_url="http://127.0.0.1") as client:
            payload = client.post("/api/attachments", params={"name": "local.txt"},
                                  content=b"local single user bytes").json()
            assert payload["ok"] is True
            attachment_id = payload["data"]["attachment_id"]
            meta = json.loads((web._ATTACHMENTS_DIR / attachment_id / ".meta.json")
                              .read_text(encoding="utf-8"))
            assert meta["owner"] == ""
            assert meta["org_ids"] == []
            item = client.get("/api/attachments/item",
                              params={"attachment_id": attachment_id})
            assert item.status_code == 200
            assert item.content == b"local single user bytes"
            listing = client.get("/api/attachments/list",
                                 params={"attachment_id": attachment_id})
            assert listing.status_code == 200
            assert listing.json()["data"]["name"] == "local.txt"
    finally:
        importlib.reload(web)


def test_legacy_attachment_without_owner_stays_readable(hosted):
    """修复前上传的历史附件没有 owner 字段：按「owner 空」保持既有行为。"""
    import hashlib
    import json

    web, client = hosted
    attachment_id = "0123456789abcdef0123456789abcdef"
    folder = web._ATTACHMENTS_DIR / attachment_id
    folder.mkdir(parents=True, exist_ok=True)
    body = b"legacy attachment without owner"
    (folder / "legacy.txt").write_bytes(body)
    (folder / ".meta.json").write_text(json.dumps({
        "name": "legacy.txt", "size": len(body),
        "owner": "", "sha256": hashlib.sha256(body).hexdigest(),
    }), encoding="utf-8")
    response = client.get("/api/attachments/item",
                          params={"attachment_id": attachment_id},
                          headers=auth("admin-2-token"))
    assert response.status_code == 200
    assert response.content == body


# ── ⑤ 已知 ID 不等于授权：换组织后的旧附件 ──────────────────────────────


def test_org_binding_denies_member_reading_foreign_org_attachment(hosted):
    """附件记录的组织与读取者组织无交集时拒绝（换组织后旧附件不可见）。

    成员当前到不了附件端点（共享运行时门先给 403 admin_required），所以这条
    约束在端点内无法通过 HTTP 触发；直接对判定函数做单元级验证，钉住规则本身。
    """
    from starlette.requests import Request

    web, client = hosted
    req = Request({"type": "http", "server": ("0.0.0.0", 8800),
                   "headers": [(b"authorization", b"Bearer alice-moved-token")]})
    meta = {"name": "note.txt", "size": 10, "owner": "alice",
            "org_ids": ["org-a"]}
    web.HOSTED_PRINCIPALS["alice-moved-token"] = {
        "subject": "alice", "org_ids": ["org-b"], "admin": False}
    try:
        denied = web._attachment_denial(req, meta)
        assert denied is not None
        assert denied["reason_code"] == "attachment_not_authorized"
        # 同一 owner 且组织仍有交集时放行（换组织不是封杀同一主体）。
        web.HOSTED_PRINCIPALS["alice-moved-token"]["org_ids"] = ["org-a", "org-b"]
        assert web._attachment_denial(req, meta) is None
        # owner 不匹配时即使组织相交也拒绝（owner 是主约束，管理员也不例外）。
        meta_same_org = {"owner": "admin-1", "org_ids": ["org-a"]}
        assert web._attachment_denial(req, meta_same_org) is not None
    finally:
        web.HOSTED_PRINCIPALS.pop("alice-moved-token", None)


# ── ⑥ 契约细节：非法 id / 不存在 仍走原可读失败信封（不是 403） ───────────


@pytest.mark.parametrize("path", ["/api/attachments/item", "/api/attachments/list"])
@pytest.mark.parametrize("bad_id,reason", [
    ("../../server/app.py", "bad_attachment_id"),
    ("NOT-HEX-AT-ALL", "bad_attachment_id"),
    ("ffffffffffffffffffffffffffffffff", "attachment_not_found"),
])
def test_invalid_or_missing_id_keeps_readable_failure(hosted, path, bad_id, reason):
    web, client = hosted
    response = client.get(path, params={"attachment_id": bad_id},
                          headers=auth("admin-1-token"))
    assert response.status_code == 200
    assert response.json()["ok"] is False
    assert response.json()["reason_code"] == reason
