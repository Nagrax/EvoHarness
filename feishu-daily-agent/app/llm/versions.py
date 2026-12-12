"""Stable prompt identifiers, independent of message text."""
import hashlib


def content_version(revision: str, purpose: str, template: str) -> str:
    digest = hashlib.sha256(template.encode("utf-8")).hexdigest()[:12]
    return f"{revision}:{purpose}:{digest}"
