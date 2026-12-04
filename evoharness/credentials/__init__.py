"""Credential handling: store references, never values (EH-12)."""
from __future__ import annotations

from evoharness.credentials.store import (
    SCHEMA_VERSION,
    SecretError,
    SecretRecord,
    SecretRef,
    SecretStore,
    default_root,
    looks_secret_name,
)

__all__ = [
    "SCHEMA_VERSION",
    "SecretError",
    "SecretRecord",
    "SecretRef",
    "SecretStore",
    "default_root",
    "looks_secret_name",
]
