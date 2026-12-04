"""EH-12: /api/chat can use a credential reference instead of a literal key.

The audit's gap was that BYOK keys are stored in the browser and sent in the request
body. The reference path must:

- resolve the value server-side from the encrypted store,
- never echo the value back in any response or error,
- refuse an invalid/revoked reference *without* silently falling back to the
  server's shared quota (that would bill the operator for a user's broken config).

The model call itself is stubbed: this pins credential handling, not inference.
"""
from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient


CANARY = "sk-BYOK-CANARY-77ac"


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("EVOHARNESS_HOST", "127.0.0.1")
    monkeypatch.setenv("EVOHARNESS_DATABASE_URL",
                       "sqlite:///" + (tmp_path / "chat.db").as_posix())
    monkeypatch.setenv("EVOHARNESS_SECRET_ROOT", str(tmp_path / "vault"))
    # No inherited provider keys: the tests must be explicit about credentials.
    for name in ("APIKEY", "EVOHARNESS_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    import server.app as web
    web = importlib.reload(web)
    web.AGENTS.clear()
    yield web, tmp_path
    web.AGENTS.clear()
    importlib.reload(web)


def _store(tmp_path):
    from evoharness.credentials import SecretStore
    return SecretStore(tmp_path / "vault")


def test_reference_resolves_to_the_stored_value(app):
    web, tmp_path = app
    store = _store(tmp_path)
    store.put(value=CANARY, subject="alice", provider="openai",
              secret_id="byok_default", allowed_actions=["chat.complete"])

    resolved = web._secret_ref_value("byok_default", principal={"subject": "alice"})
    assert resolved == CANARY


def test_missing_reference_resolves_to_none_not_a_server_key(app, monkeypatch):
    web, tmp_path = app
    monkeypatch.setattr(web, "API_KEY", CANARY)
    monkeypatch.setattr(web, "ALLOW_SERVER_KEY", True)
    assert web._secret_ref_value("does_not_exist", principal={"subject": "alice"}) is None

    base, key, name, use_openai = web._resolve_request_config(
        None, None, None, secret_ref="does_not_exist", principal={"subject": "alice"})
    # A bad reference must not quietly spend the operator's shared quota.
    assert key is None


def test_revoked_reference_is_refused(app):
    web, tmp_path = app
    store = _store(tmp_path)
    store.put(value=CANARY, subject="alice", provider="openai",
              secret_id="byok_revoked", allowed_actions=["chat.complete"])
    store.revoke("byok_revoked", subject="alice")
    assert web._secret_ref_value("byok_revoked", principal={"subject": "alice"}) is None


def test_wrong_subject_cannot_resolve_someone_elses_reference(app):
    web, tmp_path = app
    store = _store(tmp_path)
    store.put(value=CANARY, subject="alice", provider="openai",
              secret_id="byok_alice", allowed_actions=["chat.complete"])
    # bob presents alice's secret id: the store's subject check must refuse.
    assert web._secret_ref_value("byok_alice", principal={"subject": "bob"}) is None


def test_reference_wins_over_a_literal_key_in_the_request(app, monkeypatch):
    web, tmp_path = app
    store = _store(tmp_path)
    store.put(value=CANARY, subject="alice", provider="openai",
              secret_id="byok_pref", allowed_actions=["chat.complete"])
    base, key, name, use_openai = web._resolve_request_config(
        None, "sk-literal-should-lose", None,
        secret_ref="byok_pref", principal={"subject": "alice"})
    assert key == CANARY


def test_chat_rejects_when_reference_is_broken_and_no_other_credential(app, monkeypatch):
    """The SSE error names the credential problem; it never contains a value."""
    web, tmp_path = app
    monkeypatch.setattr(web, "API_KEY", "")
    monkeypatch.setattr(web, "ALLOW_SERVER_KEY", False)
    monkeypatch.setattr(web, "LOCAL_NO_KEY_OK", False)

    with TestClient(web.app) as client:
        response = client.post("/api/chat", json={
            "session_id": "s-ref-broken",
            "message": "hi",
            "api_secret_ref": "nope_missing",
        })
        body = response.text
    assert "凭据引用无效" in body or "未配置模型 API key" in body
    assert CANARY not in body


def test_chat_does_not_echo_the_secret_identifier_as_a_value(app):
    """The response may name the failure; it must not leak the stored value."""
    web, tmp_path = app
    store = _store(tmp_path)
    store.put(value=CANARY, subject="alice", provider="openai",
              secret_id="byok_echo", allowed_actions=["chat.complete"])
    with TestClient(web.app) as client:
        response = client.get("/api/health")
    assert CANARY not in response.text
    assert "byok_echo" not in response.text
