"""Cookie workspace integration must never expose shared administrator chat."""
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import inspect

from evoharness.api import open_api
from evoharness.organization import access
from server import app as web, workspace
from server.personal_chat import PersonalChatConfig, PersonalChatReply

ORIGIN = "https://workspace.test"


class Provider:
    async def complete(self, config, messages):
        return PersonalChatReply("account reply", 7)


def test_cookie_login_routes_history_isolation_and_account_switch(tmp_path, monkeypatch):
    api = open_api(f"sqlite:///{tmp_path / 'fresh.db'}", artifacts_dir=tmp_path / "artifacts")
    tables = set(inspect(api._app.engine).get_table_names())
    assert {"personal_chat_sessions", "personal_chat_budget_policies"} <= tables
    monkeypatch.setattr(workspace, "ORIGIN", ORIGIN)
    monkeypatch.setattr(workspace, "personal_chat_config", lambda principal: PersonalChatConfig(
        api_base="https://model.invalid/v1", api_key="test-only", model="test",
        timeout_seconds=600, default_token_limit=100000, provider=Provider()))
    app = FastAPI()
    @app.get("/")
    def frontend():
        return {"frontend": True}
    workspace.install(app, lambda: api, web.ROOT / "frontend")
    first, second = TestClient(app, base_url=ORIGIN), TestClient(app, base_url=ORIGIN)
    assert first.get("/api/access/chat/sessions").status_code == 401
    with api._session() as db:
        invitations = [access.issue_invitation(db), access.issue_invitation(db)]
    def signup(client, name, invite):
        response = client.post("/api/access/register", json={"username": name,
            "password": "integration-test-password", "invitation": invite}, headers={"Origin": ORIGIN})
        assert response.status_code == 200, response.text
        cookie = response.cookies.get(access.COOKIE)
        headers = {"Origin": ORIGIN, "Cookie": f"{access.COOKIE}={cookie}"}
        principal = client.get("/api/access/me", headers=headers).json()["data"]
        headers["X-Workspace-Subject"] = principal["subject"]
        assert principal["organizations"] == []
        assert client.get("/", headers=headers).status_code == 200
        return headers
    one = signup(first, "first-account", invitations[0])
    two = signup(second, "second-account", invitations[1])
    response = first.post("/api/access/chat", json={"session_id": "same", "message": "private one"}, headers=one)
    assert response.status_code == 200 and 'account reply' in response.text
    assert response.headers["cache-control"] == "no-store"
    assert len(first.get("/api/access/chat/history?session_id=same", headers=one).json()["messages"]) == 2
    assert second.get("/api/access/chat/history?session_id=same", headers=two).json() == {"messages": []}
    assert second.get("/api/access/chat/sessions", headers=two).json()["data"]["sessions"] == []
    changed = {**one, "Cookie": two["Cookie"]}
    stale = second.post("/api/access/chat", json={"session_id": "same", "message": "wrong account"}, headers=changed)
    assert stale.status_code == 409 and stale.headers["X-Workspace-Reload"] == "1"
    assert stale.json()["reason_code"] == "workspace_identity_changed"
    assert first.post("/api/access/chat", json={"session_id": "same", "message": "csrf"}, headers={"Cookie": one["Cookie"]}).status_code == 403
    for path in ("/api/chat", "/api/history", "/api/stop", "/api/credentials"):
        assert first.get(path, headers=one).status_code == 404
    assert first.post("/api/access/logout", json={}, headers=one).status_code == 200
    assert first.get("/api/access/chat/sessions", headers=one).status_code == 401
    api._app.engine.dispose()


def test_operator_profile_is_opt_in_and_never_uses_client_settings(monkeypatch):
    monkeypatch.delenv("EVOHARNESS_PERSONAL_CHAT_ENABLED", raising=False)
    assert workspace.personal_chat_config({}) is None
    monkeypatch.setenv("EVOHARNESS_PERSONAL_CHAT_ENABLED", "1")
    monkeypatch.setattr(web, "USE_OPENAI", True)
    monkeypatch.setattr(web, "API_BASE", "https://operator.invalid/v1")
    monkeypatch.setattr(web, "API_KEY", "server-secret-test")
    monkeypatch.setattr(web, "MODEL", "configured-model")
    monkeypatch.setenv("EVOHARNESS_PERSONAL_CHAT_TOKEN_LIMIT", "100000")
    config = workspace.personal_chat_config({"api_key": "untrusted", "api_base": "https://other.invalid"})
    assert (config.api_base, config.api_key, config.model) == (web.API_BASE, web.API_KEY, web.MODEL)
    assert config.timeout_seconds == 600 and config.default_token_limit == 100000
    assert "server-secret-test" not in repr(config)
    monkeypatch.setattr(web, "USE_OPENAI", False)
    assert workspace.personal_chat_config({}) is None


def test_personal_chat_capability_does_not_grant_shared_host_tools():
    """工作区账号只拿到「本人范围」的资料库与只读连接器目录。

    2026-12-05 更正（U-03 / U-06 / U-10）：Linger 的资料库与连接器两个板块对
    每个已登录账号都开放，只是数据范围限定在本人/本组织。因此 connectors 不再
    属于「宿主共享能力」清单；宿主共享对话、附件、本机工具、活动仍然不开放。
    """
    from server.capabilities import runtime_capabilities
    authenticated = runtime_capabilities(hosted=True, managed=True, demo=False,
        principal={"subject": "account", "tenant": "workspace"})
    assert authenticated["personal_chat"] is True
    assert authenticated["connectors"] is True
    assert all(authenticated[name] is False for name in
        ("shared_chat", "attachments", "local_skill_tools", "activity"))
    anonymous = runtime_capabilities(hosted=True, managed=True, demo=False)
    assert anonymous["personal_chat"] is False
    assert anonymous["connectors"] is False
