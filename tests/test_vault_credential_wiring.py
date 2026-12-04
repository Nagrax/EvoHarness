"""EH-12: the vault is the preferred credential source, and failures degrade safely.

The point of wiring the store into the Feishu reader is not "we call a vault" — it
is that a vault-backed credential wins over plaintext, and that a broken/absent
vault makes the feature report "credentials missing" instead of authenticating
with an empty or wrong secret.
"""
from __future__ import annotations

import pytest


@pytest.fixture
def web(monkeypatch, tmp_path):
    import importlib
    monkeypatch.setenv("EVOHARNESS_HOST", "127.0.0.1")
    monkeypatch.setenv("EVOHARNESS_DATABASE_URL",
                       "sqlite:///" + (tmp_path / "app.db").as_posix())
    # Isolate every credential source: no real .env, no inherited provider keys.
    for name in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_REDIRECT_URI"):
        monkeypatch.delenv(name, raising=False)
    import server.app as app
    app = importlib.reload(app)
    # Never read the repository's real feishu .env in a test.
    monkeypatch.setattr(app, "_FEISHU_ENV", tmp_path / "absent-feishu.env", raising=False)
    yield app
    importlib.reload(app)


def test_vault_value_wins_over_environment(web, monkeypatch, tmp_path):
    from evoharness.credentials import SecretStore
    monkeypatch.setenv("EVOHARNESS_SECRET_ROOT", str(tmp_path / "vault"))
    store = SecretStore(tmp_path / "vault")
    store.put(value="vault-app-id", subject="deploy", provider="feishu",
              secret_id="feishu_app_id", allowed_actions=["feishu.auth"])
    store.put(value="vault-app-secret", subject="deploy", provider="feishu",
              secret_id="feishu_app_secret", allowed_actions=["feishu.auth"])
    monkeypatch.setenv("FEISHU_APP_ID", "env-app-id")
    monkeypatch.setenv("FEISHU_APP_SECRET", "env-app-secret")

    cfg = web._feishu_config()
    assert cfg["app_id"] == "vault-app-id"
    assert cfg["app_secret"] == "vault-app-secret"


def test_environment_is_used_when_no_vault_entry_exists(web, monkeypatch, tmp_path):
    monkeypatch.setenv("EVOHARNESS_SECRET_ROOT", str(tmp_path / "empty-vault"))
    monkeypatch.setenv("FEISHU_APP_ID", "env-only-id")
    monkeypatch.setenv("FEISHU_APP_SECRET", "env-only-secret")
    cfg = web._feishu_config()
    assert cfg["app_id"] == "env-only-id"
    assert cfg["app_secret"] == "env-only-secret"


def test_broken_vault_reports_missing_credentials_not_a_wrong_value(web, monkeypatch, tmp_path):
    """A corrupt vault must not silently produce a half-configured integration."""
    root = tmp_path / "bad-vault"
    (root / "secrets").mkdir(parents=True)
    # A record that cannot be unsealed (wrong shape / tampered ciphertext).
    import json
    (root / "secrets" / "feishu_app_id.json").write_text(json.dumps({
        "schema_version": 1, "secret_id": "feishu_app_id", "org_id": "", "subject": "deploy",
        "provider": "feishu", "purpose": "", "allowed_actions": [], "allowed_targets": [],
        "revision": 1, "created_at": "", "updated_at": "", "revoked": False,
        "expires_at": "", "sealed": "bm90LWEtdmFsaWQtYmxvYg==",
    }), encoding="utf-8")
    monkeypatch.setenv("EVOHARNESS_SECRET_ROOT", str(root))
    monkeypatch.delenv("FEISHU_APP_ID", raising=False)
    monkeypatch.delenv("FEISHU_APP_SECRET", raising=False)

    cfg = web._feishu_config()
    # Falls back to environment (empty here) rather than raising or inventing.
    assert cfg["app_id"] == ""
    assert cfg["app_secret"] == ""


def test_revoked_vault_credential_is_not_returned(web, monkeypatch, tmp_path):
    from evoharness.credentials import SecretStore
    monkeypatch.setenv("EVOHARNESS_SECRET_ROOT", str(tmp_path / "revoked-vault"))
    store = SecretStore(tmp_path / "revoked-vault")
    store.put(value="to-be-revoked", subject="deploy", provider="feishu",
              secret_id="feishu_app_id", allowed_actions=["feishu.auth"])
    store.revoke("feishu_app_id", subject="deploy")
    monkeypatch.delenv("FEISHU_APP_ID", raising=False)
    assert web._vault_credential("feishu_app_id") == ""


def test_vault_credential_never_raises_on_a_hostile_store(web, monkeypatch, tmp_path):
    """A store path that is a file, not a directory, must degrade, not crash."""
    bad_root = tmp_path / "not-a-dir"
    bad_root.write_text("x", encoding="utf-8")
    monkeypatch.setenv("EVOHARNESS_SECRET_ROOT", str(bad_root))
    assert web._vault_credential("feishu_app_id") == ""
