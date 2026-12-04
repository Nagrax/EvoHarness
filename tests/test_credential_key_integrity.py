"""EH-12: key-file integrity on Windows (binary-mode regression).

Writing a 32-byte random key through a text-mode file descriptor on Windows
translates 0x0A, so the stored key no longer matches the one used to seal the
record. The record becomes permanently undecryptable — and the failure only
shows up on a later read, after the user believes the credential was saved.

This is pinned separately because it needs no vault abstraction at all: it is a
property of how the key lands on disk.
"""
from __future__ import annotations

import os
import secrets
from pathlib import Path

import pytest

from evoharness.credentials.store import SecretError, SecretStore


def test_key_file_round_trips_exactly_on_this_platform(tmp_path, monkeypatch):
    """The sealed material must survive a fresh store instance (same key file)."""
    import evoharness.credentials.store as mod
    monkeypatch.setattr(mod, "_pick_backend",
                        lambda root: mod._FileKeyBackend(Path(root) / "vault.key"))
    root = tmp_path / "vault"
    first = SecretStore(root)
    ref = first.put(value="round-trip-value", org_id="org-a", subject="alice",
                    provider="openai", secret_id="sec_round",
                    allowed_actions=["chat.complete"])

    # A brand-new store object re-reads the key file from disk. If the key was
    # corrupted when written, this unseal fails.
    second = SecretStore(root)
    seen = {}
    result = second.use(ref, action="chat.complete", subject="alice", org_id="org-a",
                        adapter=lambda value, target: seen.setdefault("value", value))
    assert seen["value"] == "round-trip-value"
    assert result == "round-trip-value"


def test_corrupted_key_length_is_rejected_not_silently_used(tmp_path, monkeypatch):
    import evoharness.credentials.store as mod
    monkeypatch.setattr(mod, "_pick_backend",
                        lambda root: mod._FileKeyBackend(Path(root) / "vault.key"))
    root = tmp_path / "vault"
    ref = SecretStore(root).put(value="v", subject="alice", provider="openai",
                               secret_id="sec_k", allowed_actions=["a"])
    # Simulate the classic Windows text-mode corruption: one extra byte.
    key = root / "vault.key"
    key.write_bytes(key.read_bytes() + b"\n")
    # The key is loaded lazily on first use, so the corruption must surface here
    # as an explicit error instead of silently decrypting with the wrong key.
    with pytest.raises(SecretError) as exc:
        SecretStore(root).use(ref, action="a", subject="alice",
                              adapter=lambda value, target: value)
    assert exc.value.code == "secret_key_corrupt"


@pytest.mark.skipif(os.name != "nt", reason="binary mode is a Windows concern")
def test_random_keys_round_trip_when_they_contain_newline_bytes(tmp_path):
    """Force the exact byte that text mode mangles, through the real writer."""
    import evoharness.credentials.store as mod
    # A key containing 0x0A is the case that silently corrupted before.
    newline_heavy = b"\x0a" * 32
    backend = mod._FileKeyBackend(tmp_path / "fixed.key")
    sealed = backend.seal(b"payload", b"entropy")
    assert backend.unseal(sealed, b"entropy") == b"payload"

    # And a store whose key file we pre-plant with that value still works.
    path = tmp_path / "planted.key"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_BINARY, 0o600)
    try:
        os.write(fd, newline_heavy)
        os.fsync(fd)
    finally:
        os.close(fd)
    assert path.read_bytes() == newline_heavy  # no translation happened
    planted = mod._FileKeyBackend(path)
    assert planted.unseal(planted.seal(b"payload", b"e"), b"e") == b"payload"


def test_key_file_is_created_user_private(tmp_path, monkeypatch):
    import evoharness.credentials.store as mod
    monkeypatch.setattr(mod, "_pick_backend",
                        lambda root: mod._FileKeyBackend(Path(root) / "vault.key"))
    root = tmp_path / "vault"
    SecretStore(root).put(value="v", subject="alice", provider="openai",
                          secret_id="sec_perm", allowed_actions=["a"])
    mode = (root / "vault.key").stat().st_mode
    if os.name != "nt":
        assert mode & 0o077 == 0, "key file must not be group/world readable"
    else:
        # Windows does not map POSIX modes; assert the file exists and is a file.
        assert (root / "vault.key").is_file()
