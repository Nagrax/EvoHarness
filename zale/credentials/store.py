"""SecretRef storage for organization credentials (EH-12, audit §5.3 第一步).

The audit's finding was structural, not cosmetic: BYOK keys live in plaintext in
the browser's ``localStorage`` and the server reads them straight from the
process environment. Moving the same plaintext to a different file would not be a
security boundary.

This module provides the boundary the audit asked for:

- **Secrets never travel through the agent.** A caller holds a ``SecretRef``
  (an opaque id plus scope metadata), never the value. There is deliberately no
  "read plaintext" operation on the public surface.
- **Encryption at rest** with an OS-appropriate key: Windows DPAPI when
  available (per-user, per-machine), otherwise a local key file with 0600
  permissions.  Values are sealed with AES-GCM so tampering is detected.
- **Metadata is auditable without exposing the value**: subject, org, provider,
  allowed actions, targets, revision, timestamps.  No field value, no request
  header, no personal title.
- **Rotation/revocation is immediate**: revoking bumps the revision and makes
  every outstanding reference fail closed.

Boundaries this module does NOT claim (and the docs say so): it is not a
multi-tenant vault service, it does not isolate a hostile same-user process, and
it cannot stop a caller that is legitimately granted a value from abusing it.
"""
from __future__ import annotations

from zale.compat import env_get, state_root

import base64
import hashlib
import json
import os
import secrets
import stat
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 1
SEAL_MAGIC = b"EVOSEC1"

# Which environment names are credentials at all. Anything matching is refused
# when a caller tries to persist a provider config as a plain setting.
_SECRET_ENV_HINTS = ("KEY", "SECRET", "TOKEN", "PASSWORD", "PASSWD", "CREDENTIAL")


class SecretError(ValueError):
    """Stable error codes; the message never contains secret material."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def looks_secret_name(name: str) -> bool:
    """True when a *name* suggests it carries secret material (not a value check)."""
    upper = str(name or "").upper()
    return any(hint in upper for hint in _SECRET_ENV_HINTS)


@dataclass(frozen=True)
class SecretRef:
    """What a caller is allowed to hold instead of a credential value.

    A reference is inert without the store: it names a record and pins the
    revision it was issued against. If the record is rotated or revoked, using
    the reference fails closed instead of silently succeeding with old material.
    """

    secret_id: str
    org_id: str = ""
    subject: str = ""
    provider: str = ""
    revision: int = 0
    allowed_actions: tuple[str, ...] = ()
    allowed_targets: tuple[str, ...] = ()
    expires_at: datetime | None = None

    def to_public(self) -> dict:
        """Serialisable form. Never includes any secret material."""
        return {
            "secret_id": self.secret_id,
            "org_id": self.org_id,
            "subject": self.subject,
            "provider": self.provider,
            "revision": self.revision,
            "allowed_actions": list(self.allowed_actions),
            "allowed_targets": list(self.allowed_targets),
            "expires_at": _as_utc(self.expires_at).isoformat() if self.expires_at else "",
            "has_value": True,
        }


@dataclass
class SecretRecord:
    """Stored metadata + sealed value. ``sealed`` is never logged or returned."""

    secret_id: str
    org_id: str
    subject: str
    provider: str
    purpose: str
    allowed_actions: tuple[str, ...]
    allowed_targets: tuple[str, ...]
    revision: int
    created_at: str
    updated_at: str
    revoked: bool = False
    expires_at: str = ""
    sealed: bytes = field(default=b"", repr=False)

    def public(self) -> dict:
        return {
            "secret_id": self.secret_id,
            "org_id": self.org_id,
            "subject": self.subject,
            "provider": self.provider,
            "purpose": self.purpose,
            "allowed_actions": list(self.allowed_actions),
            "allowed_targets": list(self.allowed_targets),
            "revision": self.revision,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "revoked": self.revoked,
            "expires_at": self.expires_at,
        }


# ── sealing backends ────────────────────────────────────────────────────────


class _DpapiBackend:
    """Windows DPAPI: the key is protected by the OS for this user profile."""

    name = "dpapi"

    def available(self) -> bool:
        if os.name != "nt":
            return False
        try:
            import win32crypt  # noqa: F401
        except Exception:  # noqa: BLE001
            return False
        return True

    def seal(self, data: bytes, entropy: bytes) -> bytes:
        import win32crypt
        blob = win32crypt.CryptProtectData(data, "", entropy, None, None, 0)
        return base64.b64encode(blob)

    def unseal(self, data: bytes, entropy: bytes) -> bytes:
        import win32crypt
        return win32crypt.CryptUnprotectData(base64.b64decode(data), entropy, None, None, 0)[1]


class _FileKeyBackend:
    """Local AES-GCM with a key file that only the current user can read.

    Used when DPAPI is unavailable (POSIX, or a Windows install without
    pywin32). The key file is created 0600; this is a real at-rest boundary
    against other users and against repository leakage, not against a hostile
    process running as the same user.
    """

    name = "file-key"

    def __init__(self, key_path: Path):
        self._key_path = Path(key_path)

    def available(self) -> bool:
        try:
            import cryptography  # noqa: F401
        except Exception:  # noqa: BLE001
            return False
        return True

    def _key(self) -> bytes:
        if self._key_path.is_file():
            raw = self._key_path.read_bytes()
            if len(raw) == 32:
                return raw
            raise SecretError("secret_key_corrupt")
        self._key_path.parent.mkdir(parents=True, exist_ok=True)
        raw = secrets.token_bytes(32)
        # Binary mode is mandatory: on Windows a text-mode descriptor would
        # translate 0x0A in the random key, silently corrupting it (and making
        # every stored secret undecryptable on the next read).
        fd = os.open(self._key_path,
                     os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                     0o600)
        try:
            written = 0
            while written < len(raw):
                written += os.write(fd, raw[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.chmod(self._key_path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        # Verify what landed on disk before trusting it for encryption.
        if self._key_path.read_bytes() != raw:
            raise SecretError("secret_key_corrupt")
        return raw

    def seal(self, data: bytes, entropy: bytes) -> bytes:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        nonce = secrets.token_bytes(12)
        sealed = AESGCM(self._key()).encrypt(nonce, data, entropy)
        return SEAL_MAGIC + nonce + sealed

    def unseal(self, data: bytes, entropy: bytes) -> bytes:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        if not data.startswith(SEAL_MAGIC):
            raise SecretError("secret_blob_corrupt")
        body = data[len(SEAL_MAGIC):]
        nonce, sealed = body[:12], body[12:]
        # Load the key outside the try: a corrupt key file is a distinct,
        # actionable failure ("secret_key_corrupt"), not a generic decrypt miss.
        key = self._key()
        try:
            return AESGCM(key).decrypt(nonce, sealed, entropy)
        except Exception as exc:  # noqa: BLE001
            raise SecretError("secret_unseal_failed") from exc


def _pick_backend(root: Path):
    dpapi = _DpapiBackend()
    if dpapi.available():
        return dpapi
    file_key = _FileKeyBackend(Path(root) / "vault.key")
    if file_key.available():
        return file_key
    raise SecretError("secret_backend_unavailable")


# ── the store ───────────────────────────────────────────────────────────────


class SecretStore:
    """File-backed secret store with an explicit, narrow surface.

    Layout: ``<root>/secrets/<secret_id>.json`` (metadata + sealed value).
    There is intentionally **no** ``reveal()`` on this class. The only way to
    obtain a value is :meth:`use`, which requires the caller to present the
    ref, the action, the target and the subject, and which never returns the
    value to the caller — it hands it to a supplied adapter callable.
    """

    def __init__(self, root: Path | str):
        self._root = Path(root)
        self._dir = self._root / "secrets"
        self._backend = _pick_backend(self._root)

    @property
    def backend_name(self) -> str:
        return self._backend.name

    def _path(self, secret_id: str) -> Path:
        token = str(secret_id or "").strip()
        if not token or not all(ch.isalnum() or ch in "-_" for ch in token):
            raise SecretError("secret_id_invalid")
        return self._dir / f"{token}.json"

    def _entropy(self, secret_id: str, org_id: str) -> bytes:
        # Bind the ciphertext to its identity: a blob copied onto another record
        # will not unseal, which turns a rename/copy into a detected failure.
        return hashlib.sha256(f"{secret_id}|{org_id}".encode("utf-8")).digest()

    def _load(self, secret_id: str) -> SecretRecord:
        path = self._path(secret_id)
        if not path.is_file():
            raise SecretError("secret_not_found")
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SecretError("secret_record_unreadable") from exc
        if int(body.get("schema_version") or 0) != SCHEMA_VERSION:
            raise SecretError("secret_schema_unsupported")
        return SecretRecord(
            secret_id=body["secret_id"],
            org_id=body.get("org_id", ""),
            subject=body.get("subject", ""),
            provider=body.get("provider", ""),
            purpose=body.get("purpose", ""),
            allowed_actions=tuple(body.get("allowed_actions") or ()),
            allowed_targets=tuple(body.get("allowed_targets") or ()),
            revision=int(body.get("revision") or 0),
            created_at=body.get("created_at", ""),
            updated_at=body.get("updated_at", ""),
            revoked=bool(body.get("revoked")),
            expires_at=body.get("expires_at", ""),
            sealed=base64.b64decode(body.get("sealed") or ""),
        )

    def _save(self, record: SecretRecord) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        body = {
            "schema_version": SCHEMA_VERSION,
            **record.public(),
            "sealed": base64.b64encode(record.sealed).decode("ascii"),
        }
        path = self._path(record.secret_id)
        tmp = path.with_suffix(".tmp")
        # The metadata file holds ciphertext only; still keep it user-private.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps(body, ensure_ascii=False, indent=2).encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp, path)

    # ── public surface ──

    def put(self, *, value: str, org_id: str = "", subject: str = "",
            provider: str = "", purpose: str = "",
            allowed_actions=(), allowed_targets=(),
            secret_id: str = "", expires_at: datetime | None = None) -> SecretRef:
        """Create or rotate a credential. Returns an inert reference."""
        text = str(value or "")
        if not text:
            raise SecretError("secret_value_required")
        subject = str(subject or "").strip()
        if not subject:
            # A credential with no owner can never be revoked for anyone.
            raise SecretError("secret_subject_required")
        sid = str(secret_id or "").strip() or ("sec_" + secrets.token_hex(12))
        previous = None
        try:
            previous = self._load(sid)
        except SecretError as exc:
            if exc.code != "secret_not_found":
                raise
        now = _utcnow().isoformat()
        revision = (previous.revision + 1) if previous else 1
        if previous and previous.revoked:
            raise SecretError("secret_revoked")
        record = SecretRecord(
            secret_id=sid,
            org_id=str(org_id or "").strip(),
            subject=subject,
            provider=str(provider or "").strip(),
            purpose=str(purpose or "").strip()[:200],
            allowed_actions=tuple(str(a) for a in allowed_actions),
            allowed_targets=tuple(str(t) for t in allowed_targets),
            revision=revision,
            created_at=previous.created_at if previous else now,
            updated_at=now,
            revoked=False,
            expires_at=_as_utc(expires_at).isoformat() if expires_at else "",
            sealed=self._backend.seal(
                text.encode("utf-8"), self._entropy(sid, str(org_id or "").strip())),
        )
        self._save(record)
        return self._ref(record)

    def _ref(self, record: SecretRecord) -> SecretRef:
        return SecretRef(
            secret_id=record.secret_id,
            org_id=record.org_id,
            subject=record.subject,
            provider=record.provider,
            revision=record.revision,
            allowed_actions=record.allowed_actions,
            allowed_targets=record.allowed_targets,
            expires_at=datetime.fromisoformat(record.expires_at) if record.expires_at else None,
        )

    def describe(self, secret_id: str) -> dict:
        """Metadata only — the value never crosses this boundary."""
        return self._load(secret_id).public()

    def list(self, *, org_id: str = "", subject: str = "") -> list[dict]:
        """List metadata for one scope. Missing directory means empty, not error."""
        if not self._dir.is_dir():
            return []
        rows = []
        for path in sorted(self._dir.glob("*.json")):
            try:
                record = self._load(path.stem)
            except SecretError:
                continue
            if org_id and record.org_id != org_id:
                continue
            if subject and record.subject != subject:
                continue
            rows.append(record.public())
        return rows

    def revoke(self, secret_id: str, *, subject: str = "", org_id: str = "") -> dict:
        """Revoke immediately: every outstanding ref stops working."""
        record = self._load(secret_id)
        if subject and record.subject != subject:
            raise SecretError("secret_subject_mismatch")
        if org_id and record.org_id != org_id:
            raise SecretError("secret_org_mismatch")
        if record.revoked:
            return record.public()
        record.revoked = True
        record.revision += 1
        record.updated_at = _utcnow().isoformat()
        # Drop the material: a revoked record must not keep usable ciphertext.
        record.sealed = b""
        self._save(record)
        return record.public()

    def authorize(self, ref: SecretRef, *, action: str, target: str = "",
                  subject: str = "", org_id: str = "") -> SecretRecord:
        """Validate a reference against its live record. Fails closed."""
        record = self._load(ref.secret_id)
        if record.revoked:
            raise SecretError("secret_revoked")
        if record.revision != ref.revision:
            raise SecretError("secret_revision_stale")
        if subject and record.subject != subject:
            raise SecretError("secret_subject_mismatch")
        if org_id and record.org_id != org_id:
            raise SecretError("secret_org_mismatch")
        if record.expires_at:
            if _utcnow() >= datetime.fromisoformat(record.expires_at):
                raise SecretError("secret_expired")
        if action and action not in record.allowed_actions:
            raise SecretError("secret_action_not_allowed")
        if target and record.allowed_targets and target not in record.allowed_targets:
            raise SecretError("secret_target_not_allowed")
        return record

    def use(self, ref: SecretRef, *, action: str, adapter, target: str = "",
            subject: str = "", org_id: str = ""):
        """Hand the value to a trusted adapter; never return it to the caller.

        ``adapter`` is called as ``adapter(value, target)`` and its return value
        is passed back. This is the audit's "受信适配器" boundary: the model can
        request an action, it cannot request the credential.
        """
        record = self.authorize(ref, action=action, target=target,
                                subject=subject, org_id=org_id)
        if not record.sealed:
            raise SecretError("secret_unavailable")
        try:
            value = self._backend.unseal(
                record.sealed, self._entropy(record.secret_id, record.org_id)
            ).decode("utf-8")
        except SecretError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise SecretError("secret_unseal_failed") from exc
        return adapter(value, target)


def default_root() -> Path:
    """Store location: beside the user's harness state, never inside the repo."""
    override = env_get("ZALE_SECRET_ROOT", "").strip()
    if override:
        return Path(override)
    return state_root(Path.home()) / "vault"
