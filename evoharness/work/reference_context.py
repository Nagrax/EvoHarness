"""EH-10: trusted consumption of document and attachment references.

The chat UI historically pasted ``[引用的文档]`` / ``[附件]`` blocks into the
message text.  That only proves the client *showed* a chip; it never proved the
server read the referenced bytes under the caller's authority.  This module is
the server-side resolution step: given trusted references, it reads the actual
content under the caller's principal, records the exact revision/hash it used,
and returns an explicit result for every reference (including failures).

Design boundaries:
- Authorization stays in the domain readers (``get_document`` enforces
  org/space/owner scope; attachment metadata carries an owner binding).  This
  module never widens access and never trusts a client-supplied body/owner.
- Version binding: a document reference may pin ``revision``; an attachment
  reference may pin ``sha256``.  A mismatch is a failure, never a silent
  substitute.
- Content is bounded and clearly delimited so injected material cannot be
  mistaken for the user's own instruction.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from evoharness.work.user_docs import DocumentError, get_document

MAX_DOC_CHARS = 32_000
MAX_ATTACHMENT_CHARS = 64_000
_TEXT_SUFFIXES = frozenset({
    ".txt", ".md", ".markdown", ".csv", ".json", ".log", ".py", ".js",
    ".ts", ".tsx", ".html", ".css", ".xml", ".yaml", ".yml", ".ini", ".sql",
})


def _fail(kind: str, ref_id: str, name: str, reason_code: str) -> dict:
    return {"kind": kind, "ref_id": ref_id, "name": name, "version": "",
            "status": "failed", "reason_code": reason_code, "content": ""}


def resolve_document_reference(session, *, doc_id: str, principal=None,
                               revision=None, name: str = "", ref_id: str = "") -> dict:
    """Read a document through the same authorization gate as /api/docs/item."""
    doc_id = str(doc_id or "").strip()
    if not doc_id:
        return _fail("document", ref_id, name, "doc_ref_id_required")
    try:
        item = get_document(session, doc_id=doc_id, principal=principal)
    except DocumentError as exc:
        return _fail("document", ref_id or doc_id, name, exc.code)
    except ValueError:
        return _fail("document", ref_id or doc_id, name, "doc_ref_id_invalid")
    if item is None:
        return _fail("document", ref_id or doc_id, name, "doc_unavailable")
    if revision is not None:
        try:
            pinned = int(revision)
        except (TypeError, ValueError):
            return _fail("document", ref_id or doc_id, name, "doc_revision_invalid")
        if pinned != int(item.get("revision") or 0):
            return _fail("document", ref_id or doc_id, name, "doc_revision_mismatch")
    original = str(item.get("content") or "")
    content = original[:MAX_DOC_CHARS]
    truncated = len(content) < len(original)
    return {
        "kind": "document",
        "ref_id": ref_id or doc_id,
        "name": name or str(item.get("title") or doc_id),
        "version": str(item.get("revision") or 0),
        "status": "consumed",
        "reason_code": "reference_content_truncated" if truncated else "",
        "content": content,
        "truncated": truncated,
        "source_chars": len(original),
        "consumed_chars": len(content),
        "doc_id": doc_id,
    }


def _safe_attachment_name(name: str) -> str:
    base = str(name or "").replace("\x00", "")
    for sep in ("\\", "/"):
        base = base.split(sep)[-1]
    keep = "._- ()[]"
    cleaned = "".join(ch if (ch.isalnum() or ch in keep) else "_" for ch in base).strip(" .")
    return cleaned[:120] or "attachment"


def resolve_attachment_reference(root: Path, *, attachment_id: str,
                                 id_pattern, principal=None, sha256: str = "",
                                 name: str = "", ref_id: str = "") -> dict:
    """Read an uploaded attachment under its recorded owner binding.

    Text-like files are decoded and injected; other files contribute verified
    metadata only (the model cannot 'read' arbitrary binary bytes here).  In
    both cases the content hash is computed from the real bytes so the caller
    can verify what was consumed.
    """
    token = str(attachment_id or "").strip()
    if not id_pattern.match(token):
        return _fail("attachment", ref_id, name, "attachment_ref_id_invalid")
    folder = Path(root) / token
    meta_path = folder / ".meta.json"
    if not meta_path.is_file():
        return _fail("attachment", ref_id or token, name, "attachment_unavailable")
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _fail("attachment", ref_id or token, name, "attachment_meta_unreadable")
    subject = str((principal or {}).get("subject") or "")
    owner = str(meta.get("owner") or "")
    if subject and owner and owner != subject:
        return _fail("attachment", ref_id or token, name, "attachment_owner_mismatch")
    safe_name = _safe_attachment_name(str(meta.get("name") or name or "attachment"))
    path = folder / safe_name
    if not path.is_file():
        return _fail("attachment", ref_id or token, name, "attachment_unavailable")
    try:
        raw = path.read_bytes()
    except OSError:
        return _fail("attachment", ref_id or token, name, "attachment_unreadable")
    digest = hashlib.sha256(raw).hexdigest()
    if sha256 and str(sha256).strip().lower() != digest:
        return _fail("attachment", ref_id or token, name, "attachment_hash_mismatch")
    original = ""
    if safe_name.lower().endswith(tuple(_TEXT_SUFFIXES)):
        original = raw.decode("utf-8", errors="replace")
    content = original[:MAX_ATTACHMENT_CHARS]
    truncated = len(content) < len(original)
    return {
        "kind": "attachment",
        "ref_id": ref_id or token,
        "name": name or safe_name,
        "version": digest[:16],
        "status": "consumed",
        "reason_code": "reference_content_truncated" if truncated else "",
        "content": content,
        "truncated": truncated,
        "source_chars": len(original),
        "consumed_chars": len(content),
        "attachment_id": token,
        "size": len(raw),
        "sha256": digest,
    }


def build_reference_prompt(resolved: list[dict], message: str) -> str:
    """Compose the final prompt from consumed references plus the user text.

    Every block is explicitly marked as a reference so the model treats it as
    material to use rather than as a new instruction from the user.
    """
    parts: list[str] = []
    for item in resolved:
        if item.get("status") != "consumed":
            continue
        label = item.get("name") or item.get("ref_id") or "reference"
        version = item.get("version") or ""
        header = f"[引用资料 · {item['kind']} · {label}" + (f" · v{version}" if version else "") + "]"
        if item.get("truncated"):
            header += (f" [reference_content_truncated: "
                       f"{item['consumed_chars']}/{item['source_chars']} chars]")
        body = str(item.get("content") or "")
        parts.append(header + "\n" + body if body else header + "\n(二进制附件，仅校验元数据)")
    parts.append(message)
    return "\n\n".join(parts)


def consumption_report(resolved: list[dict]) -> list[dict]:
    """Compact, user-visible-safe consumption result (no file bodies)."""
    return [{
        "kind": item.get("kind", ""),
        "ref_id": item.get("ref_id", ""),
        "name": item.get("name", ""),
        "status": item.get("status", ""),
        "reason_code": item.get("reason_code", ""),
        "version": item.get("version", ""),
        **{key: item[key] for key in
           ("source_index", "truncated", "source_chars", "consumed_chars")
           if key in item},
    } for item in resolved]
