"""EH-12: the credential HTTP surface only ever carries references and metadata.

The strongest property to pin is a negative one: no response from any credential
endpoint may contain the stored value. A UI that can display a saved key is a UI
that can leak it into screenshots, logs and support threads.

The model is never invoked here — this is credential plumbing only.
"""
from __future__ import annotations

import importlib
import json

import pytest
from fastapi.testclient import TestClient

CANARY = "sk-CRED-HTTP-CANARY-51de"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("EVOHARNESS_HOST", "127.0.0.1")
    monkeypatch.setenv("EVOHARNESS_DATABASE_URL",
                       "sqlite:///" + (tmp_path / "cred.db").as_posix())
    monkeypatch.setenv("EVOHARNESS_SECRET_ROOT", str(tmp_path / "vault"))
    import server.app as web
    web = importlib.reload(web)
    with TestClient(web.app) as c:
        yield web, c
    importlib.reload(web)


def test_save_returns_a_reference_and_never_the_value(client, tmp_path):
    web, c = client
    response = c.post("/api/credentials", json={
        "provider": "openai", "purpose": "chat", "value": CANARY,
        "allowed_actions": ["chat.complete"]})
    body = response.json()
    assert response.status_code == 200 and body["ok"] is True
    assert CANARY not in json.dumps(body, ensure_ascii=False)
    ref = body["data"]
    assert ref["secret_id"].startswith("sec_")
    assert ref["provider"] == "openai"
    assert ref["revision"] == 1
    assert ref["has_value"] is True
    # On disk: ciphertext only.
    raw = b"".join(p.read_bytes() for p in (tmp_path / "vault").rglob("*") if p.is_file())
    assert CANARY.encode() not in raw


def test_list_returns_metadata_without_values(client):
    web, c = client
    c.post("/api/credentials", json={"provider": "openai", "value": CANARY,
                                     "allowed_actions": ["chat.complete"]})
    response = c.get("/api/credentials")
    body = response.json()
    assert body["ok"] is True
    assert body["data"]["total"] == 1
    assert CANARY not in json.dumps(body, ensure_ascii=False)
    row = body["data"]["items"][0]
    assert "sealed" not in row
    assert set(row) >= {"secret_id", "provider", "revision", "revoked"}


def test_rotation_bumps_revision_and_keeps_plaintext_out(client):
    web, c = client
    first = c.post("/api/credentials", json={
        "provider": "openai", "value": "first-value", "secret_id": "sec_rot",
        "allowed_actions": ["chat.complete"]}).json()["data"]
    second = c.post("/api/credentials", json={
        "provider": "openai", "value": "second-value", "secret_id": "sec_rot",
        "allowed_actions": ["chat.complete"]}).json()["data"]
    assert second["revision"] == first["revision"] + 1
    listing = c.get("/api/credentials").json()["data"]
    assert listing["total"] == 1
    blob = json.dumps(listing, ensure_ascii=False)
    assert "first-value" not in blob and "second-value" not in blob


def test_revoke_makes_the_reference_unusable_and_drops_material(client, tmp_path):
    web, c = client
    ref = c.post("/api/credentials", json={
        "provider": "openai", "value": CANARY, "secret_id": "sec_rev",
        "allowed_actions": ["chat.complete"]}).json()["data"]
    revoked = c.post("/api/credentials/revoke", json={"secret_id": "sec_rev"}).json()
    assert revoked["ok"] is True and revoked["data"]["revoked"] is True
    # The value can no longer be resolved server-side.
    assert web._secret_ref_value("sec_rev", principal={"subject": "local-owner"}) is None
    raw = b"".join(p.read_bytes() for p in (tmp_path / "vault").rglob("*") if p.is_file())
    assert CANARY.encode() not in raw


def test_unknown_reference_returns_a_stable_error_code(client):
    web, c = client
    response = c.post("/api/credentials/revoke", json={"secret_id": "sec_missing"})
    body = response.json()
    assert body["ok"] is False
    assert body["reason_code"] == "secret_not_found"


def test_empty_value_is_rejected_by_the_schema(client):
    web, c = client
    response = c.post("/api/credentials", json={"provider": "openai", "value": ""})
    assert response.status_code == 422  # pydantic min_length, not a silent save


def test_credentials_endpoints_are_admin_gated_in_hosted_mode(client, monkeypatch):
    web, c = client
    monkeypatch.setattr(web, "DEPLOYMENT_MODE", "hosted")
    monkeypatch.setattr(web, "HOSTED_TOKEN", "fake-admin-token")
    monkeypatch.setattr(web, "HOSTED_PRINCIPALS", {})
    # No credential → the work gate answers before the body is parsed.
    response = c.post("/api/credentials", json={"provider": "openai", "value": CANARY})
    assert response.status_code == 401
    assert CANARY not in response.text
