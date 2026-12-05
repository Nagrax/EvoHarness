"""Invite-only workspace: library API is exposed per-member and fenced.

The workspace boundary is a whitelist; these tests pin the new LIBRARY_API
surface (docs + upload/download) and the byte-upload exemption, and make sure
everything else about the boundary keeps its old shape: same-origin gate,
404 for non-whitelisted shared runtime, owner-only file reads.
"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from evoharness.api import open_api
from evoharness.organization import access
from server import app as web
from server import workspace


ORIGIN = "https://workspace.test"
TEST_PASSPHRASE = "correct-horse-test-only"


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    """(api, owner, member, outsider)：共享同一 Application 与三份登录态。"""
    monkeypatch.setenv("EVOHARNESS_SKILLS_ROOT", str(tmp_path / "skills"))
    monkeypatch.setenv("EVOHARNESS_EVOLUTION_DIR", str(tmp_path / "evolution"))
    api = open_api(f"sqlite:///{(tmp_path / 'ws.sqlite').as_posix()}",
                   artifacts_dir=tmp_path / "artifacts")
    monkeypatch.setattr(web, "_get_work_api", lambda: api)
    monkeypatch.setattr(workspace, "ORIGIN", ORIGIN)
    app = FastAPI()
    app.include_router(web.app.router)
    workspace.install(app, lambda: api, web.ROOT / "frontend")
    clients = [TestClient(app, base_url=ORIGIN) for _ in range(3)]
    yield (api, *clients)
    api._app.engine.dispose()


def _post(client, path, **params):
    saved = client.cookies.get(access.COOKIE)
    return client.post(path, json=params, headers={"Origin": ORIGIN,
                       **({"Cookie": f"{access.COOKIE}={saved}"} if saved else {})})


def _get(client, path, **params):
    saved = client.cookies.get(access.COOKIE)
    return client.get(path, params=params,
                      headers={"Cookie": f"{access.COOKIE}={saved}"} if saved else {})


def _register(client, username, invitation):
    response = _post(client, "/api/access/register", username=username,
                     password=TEST_PASSPHRASE, invitation=invitation)
    assert response.status_code == 200, response.json()
    return _get(client, "/api/access/me").json()["data"]


def _login_owner(ctx, name="团队负责人"):
    """注册第一个成员并建组织；返回 (org_id, owner_client)。"""
    api, owner, *_ = ctx
    with api._session() as db:
        invite = access.issue_invitation(db)
    _register(owner, "team-lead", invite)
    org_id = _post(owner, "/api/access/organization", name=name).json()["data"]["org_id"]
    return org_id, owner


def _upload(client, org_id, *, origin=ORIGIN, content_type="application/octet-stream",
            content=b"hello", name="入库单.txt"):
    saved = client.cookies.get(access.COOKIE)
    # origin=None 表示「根本不带 Origin 头」——同源校验的真实攻击面
    headers = {"content-type": content_type,
               **({"Cookie": f"{access.COOKIE}={saved}"} if saved else {})}
    if origin is not None:
        headers["Origin"] = origin
    return client.post("/api/docs/upload", params={"name": name, "org": org_id,
                       "actor": ""}, content=content, headers=headers)


def test_workspace_library_requires_login(ctx):
    _, _, _, outsider = ctx
    assert outsider.get("/api/docs/tree", params={"org": "org-x"}).status_code == 401


def test_workspace_member_can_upload_and_download_files(ctx):
    org_id, owner = _login_owner(ctx, name="上传演练组")
    payload = "工作区上传内容\n".encode("utf-8") * 4
    upload = _upload(owner, org_id, content=payload)
    assert upload.status_code == 200, upload.text
    data = upload.json()["data"]
    assert data["kind"] == "file" and data["doc_id"].startswith("file_")
    assert data["content_type"] == "text/plain" and data["size"] == len(payload)

    # 列表能看到；下载是 FileResponse 原始字节，不经 JSON 信封
    tree = _get(owner, "/api/docs/tree", org=org_id).json()
    assert tree["ok"] and any(n["doc_id"] == data["doc_id"] for n in tree["data"]["items"])
    download = _get(owner, "/api/docs/file", doc_id=data["doc_id"])
    assert download.status_code == 200 and download.content == payload


def test_upload_boundary_keeps_same_origin_and_content_type_rules(ctx):
    org_id, owner = _login_owner(ctx, name="边界演练组")
    # 缺 Origin：同源校验照旧拒绝（XHR 同源会自动带，绕过即攻击面）
    assert _upload(owner, org_id, origin=None).status_code == 403
    # 豁免只扩大到 octet-stream：text/plain 之类的写请求照旧被拒。
    # （JSON 本来就放行——端点把它当原始字节读，自身再卡 50 MiB 与主体校验）
    assert _upload(owner, org_id, content_type="text/plain").status_code == 403
    assert _upload(owner, org_id).status_code == 200


def test_shared_runtime_stays_off_the_whitelist(ctx):
    _, owner = _login_owner(ctx, name="白名单演练组")
    # 共享运行时没有主体投影：资料库放行不得顺手放开它们
    assert _get(owner, "/api/attachments/item", attachment_id="a" * 32).status_code == 404
    assert _get(owner, "/api/history").status_code == 404


def test_workspace_file_reads_are_owner_only(ctx):
    api, owner, member, _ = ctx
    org_id, owner = _login_owner(ctx, name="隔离演练组")
    invite = _post(owner, "/api/access/invitation", org_id=org_id).json()["data"]["invitation"]
    _register(member, "warehouse-review", invite)
    doc_id = _upload(owner, org_id, content=b"secret").json()["data"]["doc_id"]
    # 同组织的另一个成员：行在库里但不是他的——拿不到字节（EH-05 口径）
    leak = _get(member, "/api/docs/file", doc_id=doc_id)
    assert leak.json() == {"ok": False, "reason_code": "doc_not_authorized", "data": None}
    assert _get(owner, "/api/docs/file", doc_id=doc_id).content == b"secret"
    with api._session() as db:
        pass
