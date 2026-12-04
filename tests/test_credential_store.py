"""EH-12 regressions: the credential store is a boundary, not a rename.

The audit's complaint was that moving plaintext to another location is not a
security boundary. These tests assert the properties that make this one real:
no plaintext at rest, no read-plaintext API, scope/action/target enforcement,
immediate revocation, and rotation invalidating stale references.

Everything here runs against a temporary directory with synthetic values.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from evoharness.credentials import SecretError, SecretRef, SecretStore

CANARY = "sk-live-CANARY-9f3a2b"


@pytest.fixture
def store(tmp_path, monkeypatch):
    # Force the file-key backend so the test exercises AES-GCM deterministically
    # (DPAPI is also covered, but only opportunistically on Windows).
    monkeypatch.setenv("EVOHARNESS_SECRET_ROOT", str(tmp_path / "vault"))
    import evoharness.credentials.store as mod
    saved = mod._pick_backend
    monkeypatch.setattr(mod, "_pick_backend",
                        lambda root: mod._FileKeyBackend(Path(root) / "vault.key"))
    try:
        yield SecretStore(tmp_path / "vault")
    finally:
        mod._pick_backend = saved


def test_value_never_appears_on_disk_or_in_metadata(store, tmp_path):
    ref = store.put(value=CANARY, org_id="org-a", subject="alice",
                    provider="openai", purpose="chat", allowed_actions=["chat.complete"])
    # Nothing under the vault root contains the plaintext.
    raw = b"".join(p.read_bytes() for p in (tmp_path / "vault").rglob("*") if p.is_file())
    assert CANARY.encode() not in raw
    # Metadata projection is safe to log or return to a client.
    public = store.describe(ref.secret_id)
    assert CANARY not in json.dumps(public, ensure_ascii=False)
    assert public["provider"] == "openai"
    assert public["subject"] == "alice"
    assert public["revision"] == 1


def test_store_has_no_read_plaintext_method():
    """The absence of a reveal API is the boundary; guard it against regressions."""
    surface = [name for name in dir(SecretStore) if not name.startswith("_")]
    for forbidden in ("get", "reveal", "decrypt", "value", "read", "secret"):
        assert forbidden not in surface, f"{forbidden}() would hand back the credential"


def test_adapter_receives_value_but_caller_only_gets_the_result(store):
    store.put(value=CANARY, org_id="org-a", subject="alice", provider="openai",
              secret_id="sec_chat", allowed_actions=["chat.complete"],
              allowed_targets=["api.openai.com"])
    ref = SecretRef(secret_id="sec_chat", org_id="org-a", subject="alice",
                    revision=1, allowed_actions=("chat.complete",),
                    allowed_targets=("api.openai.com",))
    seen = {}

    def adapter(value, target):
        seen["value"] = value
        seen["target"] = target
        return {"ok": True, "chars": len(value)}

    result = store.use(ref, action="chat.complete", target="api.openai.com",
                       adapter=adapter, subject="alice", org_id="org-a")
    assert seen["value"] == CANARY          # the trusted adapter got the value
    assert CANARY not in json.dumps(result)  # the caller did not
    assert result == {"ok": True, "chars": len(CANARY)}


def test_action_and_target_are_enforced(store):
    store.put(value=CANARY, org_id="org-a", subject="alice", provider="github",
              secret_id="sec_gh", allowed_actions=["issue.create"],
              allowed_targets=["api.github.com"])
    ref = SecretRef(secret_id="sec_gh", org_id="org-a", subject="alice", revision=1)

    def adapter(value, target):  # pragma: no cover - must never run
        raise AssertionError("adapter must not be called for a denied action")

    with pytest.raises(SecretError) as denied_action:
        store.use(ref, action="repo.delete", target="api.github.com", adapter=adapter)
    assert denied_action.value.code == "secret_action_not_allowed"

    with pytest.raises(SecretError) as denied_target:
        store.use(ref, action="issue.create", target="evil.example.com", adapter=adapter)
    assert denied_target.value.code == "secret_target_not_allowed"


def test_wrong_subject_or_org_cannot_use_a_reference(store):
    store.put(value=CANARY, org_id="org-a", subject="alice", provider="openai",
              secret_id="sec_scope", allowed_actions=["chat.complete"])
    ref = SecretRef(secret_id="sec_scope", org_id="org-a", subject="alice", revision=1)

    def adapter(value, target):  # pragma: no cover
        raise AssertionError("must not run")

    with pytest.raises(SecretError) as other_subject:
        store.use(ref, action="chat.complete", adapter=adapter, subject="bob")
    assert other_subject.value.code == "secret_subject_mismatch"

    with pytest.raises(SecretError) as other_org:
        store.use(ref, action="chat.complete", adapter=adapter,
                  subject="alice", org_id="org-b")
    assert other_org.value.code == "secret_org_mismatch"


def test_revocation_is_immediate_and_drops_the_material(store, tmp_path):
    ref = store.put(value=CANARY, org_id="org-a", subject="alice", provider="openai",
                    secret_id="sec_rev", allowed_actions=["chat.complete"])
    store.revoke("sec_rev", subject="alice", org_id="org-a")

    def adapter(value, target):  # pragma: no cover
        raise AssertionError("must not run after revocation")

    with pytest.raises(SecretError) as revoked:
        store.use(ref, action="chat.complete", adapter=adapter, subject="alice",
                  org_id="org-a")
    # The reference is now stale *and* revoked; either code fails closed.
    assert revoked.value.code in {"secret_revoked", "secret_revision_stale"}
    # The sealed bytes are gone, so even a record dump cannot be unsealed later.
    raw = b"".join(p.read_bytes() for p in (tmp_path / "vault").rglob("*") if p.is_file())
    assert CANARY.encode() not in raw
    record = store.describe("sec_rev")
    assert record["revoked"] is True


def test_rotation_invalidates_an_older_reference(store):
    first = store.put(value="old-value", org_id="org-a", subject="alice",
                      provider="openai", secret_id="sec_rot",
                      allowed_actions=["chat.complete"])
    second = store.put(value="new-value", org_id="org-a", subject="alice",
                       provider="openai", secret_id="sec_rot",
                       allowed_actions=["chat.complete"])
    assert second.revision == first.revision + 1

    def adapter(value, target):
        return value

    with pytest.raises(SecretError) as stale:
        store.use(first, action="chat.complete", adapter=adapter, subject="alice",
                  org_id="org-a")
    assert stale.value.code == "secret_revision_stale"
    # The current revision still works and yields the rotated value.
    assert store.use(second, action="chat.complete", adapter=adapter,
                     subject="alice", org_id="org-a") == "new-value"


def test_expired_secret_fails_closed(store):
    past = datetime.now(timezone.utc) - timedelta(minutes=1)
    store.put(value=CANARY, org_id="", subject="alice", provider="openai",
              secret_id="sec_exp", allowed_actions=["chat.complete"], expires_at=past)
    ref = SecretRef(secret_id="sec_exp", subject="alice", revision=1)

    def adapter(value, target):  # pragma: no cover
        raise AssertionError("must not run when expired")

    with pytest.raises(SecretError) as expired:
        store.use(ref, action="chat.complete", adapter=adapter, subject="alice")
    assert expired.value.code == "secret_expired"


def test_list_and_describe_never_leak_values_across_scopes(store):
    store.put(value="a-value", org_id="org-a", subject="alice", provider="openai",
              secret_id="sec_a", allowed_actions=["chat.complete"])
    store.put(value="b-value", org_id="org-b", subject="bob", provider="openai",
              secret_id="sec_b", allowed_actions=["chat.complete"])
    only_a = store.list(org_id="org-a")
    assert [row["secret_id"] for row in only_a] == ["sec_a"]
    assert "a-value" not in json.dumps(only_a)
    assert store.list(org_id="org-c") == []


def test_tampering_with_the_ciphertext_is_detected(store, tmp_path):
    store.put(value=CANARY, org_id="org-a", subject="alice", provider="openai",
              secret_id="sec_tamper", allowed_actions=["chat.complete"])
    path = next((tmp_path / "vault" / "secrets").glob("sec_tamper.json"))
    body = json.loads(path.read_text(encoding="utf-8"))
    body["sealed"] = "AAAA" + body["sealed"][4:]
    path.write_text(json.dumps(body), encoding="utf-8")
    ref = SecretRef(secret_id="sec_tamper", org_id="org-a", subject="alice", revision=1)

    def adapter(value, target):  # pragma: no cover
        raise AssertionError("must not run on corrupt ciphertext")

    with pytest.raises(SecretError) as broken:
        store.use(ref, action="chat.complete", adapter=adapter, subject="alice",
                  org_id="org-a")
    assert broken.value.code in {"secret_unseal_failed", "secret_blob_corrupt"}


def test_invalid_ids_cannot_escape_the_vault_directory(store):
    for bad in ("../escape", "a/b", "", "  ", "sec id"):
        with pytest.raises(SecretError):
            store.describe(bad)


def test_credential_requires_an_owner(store):
    """A secret with no subject can never be revoked for anyone — refuse it."""
    with pytest.raises(SecretError) as exc:
        store.put(value=CANARY, org_id="org-a", subject="", provider="openai")
    assert exc.value.code == "secret_subject_required"


def test_empty_value_is_refused(store):
    with pytest.raises(SecretError) as exc:
        store.put(value="", subject="alice", provider="openai")
    assert exc.value.code == "secret_value_required"
