"""EH-09: connector state must distinguish absent / revoked / unverified.

The audit's finding was that "已连接" and "可操作" were not the same fact, and that
a stored history was being read as connectivity. With credentials now stored as
references (EH-12) we can report one more real distinction: a credential that was
explicitly revoked must never be presented as merely "not configured" — those are
different failures and call for different user action.
"""
from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("EVOHARNESS_HOST", "127.0.0.1")
    monkeypatch.setenv("EVOHARNESS_DATABASE_URL",
                       "sqlite:///" + (tmp_path / "conn.db").as_posix())
    monkeypatch.setenv("EVOHARNESS_SECRET_ROOT", str(tmp_path / "vault"))
    for name in ("FEISHU_APP_ID", "FEISHU_APP_SECRET"):
        monkeypatch.delenv(name, raising=False)
    import server.app as web
    web = importlib.reload(web)
    # Never read the repository's real feishu .env.
    monkeypatch.setattr(web, "_FEISHU_ENV", tmp_path / "absent.env", raising=False)
    monkeypatch.setattr(web, "_FEISHU_DAILY_DB", tmp_path / "absent-channel.db", raising=False)
    with TestClient(web.app) as client:
        yield web, client, tmp_path
    importlib.reload(web)


def _state(client):
    body = client.get("/api/connectors").json()
    channel = body["data"]["channels"][0]
    catalog = next(c for c in body["data"]["catalog"] if c["id"] == "feishu")
    return body["data"], channel, catalog


def test_absent_credential_is_not_configured(app):
    web, client, tmp_path = app
    assert web._feishu_credential_state() == "absent"
    data, channel, catalog = _state(client)
    assert channel["state"] == "not_configured"
    assert catalog["state"] == "not_configured"
    assert channel["connected"] is False
    assert data["connected_count"] == 0


def test_stored_unverified_credential_is_never_reported_connected(app):
    web, client, tmp_path = app
    from evoharness.credentials import SecretStore
    store = SecretStore(tmp_path / "vault")
    store.put(value="synthetic-app-id", subject="local-owner", provider="feishu",
              secret_id="feishu_app_id", allowed_actions=["feishu.auth"])
    store.put(value="synthetic-app-secret", subject="local-owner", provider="feishu",
              secret_id="feishu_app_secret", allowed_actions=["feishu.auth"])

    assert web._feishu_credential_state() == "stored"
    data, channel, catalog = _state(client)
    # Present but never verified against the provider: still not "connected".
    assert channel["state"] == "configured_unverified"
    assert catalog["state"] == "configured_unverified"
    assert channel["connected"] is False
    assert channel["available_actions"] == []
    assert data["connected_count"] == 0


def test_revoked_credential_state_is_distinct_from_absent(app):
    web, client, tmp_path = app
    from evoharness.credentials import SecretStore
    store = SecretStore(tmp_path / "vault")
    store.put(value="synthetic-app-id", subject="local-owner", provider="feishu",
              secret_id="feishu_app_id", allowed_actions=["feishu.auth"])
    store.put(value="synthetic-app-secret", subject="local-owner", provider="feishu",
              secret_id="feishu_app_secret", allowed_actions=["feishu.auth"])
    store.revoke("feishu_app_secret", subject="local-owner")

    assert web._feishu_credential_state() == "revoked"
    data, channel, catalog = _state(client)
    # A revoked credential is an actionable state, not "never set up".
    assert channel["state"] == "revoked"
    assert catalog["state"] == "revoked"
    assert channel["connected"] is False
    # And it must not silently resolve to a value anywhere.
    assert web._vault_credential("feishu_app_secret") == ""


def test_history_alone_never_implies_connectivity(app):
    """Stored messages are evidence of the past, not of a live grant."""
    web, client, tmp_path = app
    import sqlite3
    db = tmp_path / "channel.db"
    with sqlite3.connect(db) as con:
        con.execute("create table chats(id text)")
        con.execute("insert into chats values ('historical')")
    web._FEISHU_DAILY_DB = db

    data, channel, catalog = _state(client)
    assert channel["historical_data"] is True
    assert channel["connected"] is False
    assert channel["state"] == "not_configured"
    assert data["connected_count"] == 0
    assert catalog["connected"] is False


def test_unreadable_vault_is_reported_not_swallowed(app, tmp_path):
    web, client, tmp_path = app
    root = tmp_path / "vault"
    (root / "secrets").mkdir(parents=True, exist_ok=True)
    import json
    (root / "secrets" / "feishu_app_id.json").write_text(json.dumps({
        "schema_version": 999, "secret_id": "feishu_app_id"}),
        encoding="utf-8")
    assert web._feishu_credential_state() == "stored_unreadable"
    _data, channel, _catalog = _state(client)
    assert channel["state"] == "credential_unreadable"
    assert channel["connected"] is False
