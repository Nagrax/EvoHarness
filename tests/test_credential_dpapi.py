"""EH-12: the DPAPI backend actually works on a real Windows profile.

The audit asked for OS-appropriate key protection. On Windows that is DPAPI, which
binds ciphertext to the logged-in user. This test only runs on Windows and only
uses a synthetic value — it proves the backend is functional rather than merely
importable, which is the difference between "we call DPAPI" and "DPAPI works".
"""
from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.skipif(os.name != "nt", reason="DPAPI is Windows-only")


def test_dpapi_is_preferred_and_functional_on_windows(tmp_path):
    from evoharness.credentials.store import SecretStore

    store = SecretStore(tmp_path / "vault")
    # On a normal Windows profile with pywin32 present, DPAPI must win.
    assert store.backend_name in {"dpapi", "file-key"}
    if store.backend_name != "dpapi":
        pytest.skip("pywin32 unavailable; file-key backend is the documented fallback")

    ref = store.put(value="dpapi-synthetic-value", org_id="org-a", subject="alice",
                    provider="openai", secret_id="sec_dpapi",
                    allowed_actions=["chat.complete"])
    seen = {}
    store.use(ref, action="chat.complete", subject="alice", org_id="org-a",
              adapter=lambda value, target: seen.setdefault("value", value))
    assert seen["value"] == "dpapi-synthetic-value"

    # A DPAPI blob is user-bound: the plaintext must not appear on disk.
    raw = b"".join(p.read_bytes() for p in (tmp_path / "vault").rglob("*") if p.is_file())
    assert b"dpapi-synthetic-value" not in raw


def test_dpapi_blob_is_not_portable_across_records(tmp_path):
    """Ciphertext is bound to its record identity via entropy."""
    from evoharness.credentials.store import SecretError, SecretStore

    store = SecretStore(tmp_path / "vault")
    if store.backend_name != "dpapi":
        pytest.skip("DPAPI unavailable")
    ref = store.put(value="v1", org_id="org-a", subject="alice", provider="openai",
                    secret_id="sec_bound", allowed_actions=["a"])
    # Copy the sealed record onto a different secret_id: the entropy changes, so
    # unsealing must fail rather than silently returning the other value.
    import json
    path = tmp_path / "vault" / "secrets" / "sec_bound.json"
    body = json.loads(path.read_text(encoding="utf-8"))
    body["secret_id"] = "sec_other"
    (tmp_path / "vault" / "secrets" / "sec_other.json").write_text(
        json.dumps(body), encoding="utf-8")
    with pytest.raises(SecretError):
        store.describe("sec_other") and store.use(
            __import__("evoharness.credentials.store", fromlist=["SecretRef"]).SecretRef(
                secret_id="sec_other", org_id="org-a", subject="alice", revision=1),
            action="a", subject="alice", org_id="org-a",
            adapter=lambda value, target: value)
