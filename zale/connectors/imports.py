import base64
import json

from zale.channels import documents
from zale.ids import sha256_json
from zale.ports import ConnectorError

from .connections import validate_read
from .models import ExternalImport
from .source_reader import ComposioSourceReader


def normalize(data):
    attachments = []
    if isinstance(data, list) and data and all(isinstance(item, dict) for item in data):
        # GitHub issue lists and Discord messages have different text fields.
        sections = []
        for item in data:
            title = item.get("title")
            body = item.get("body") or item.get("content")
            if not isinstance(title, str) and not isinstance(body, str):
                break
            sections.append(
                ("# " + title + "\n" if isinstance(title, str) else "")
                + (body if isinstance(body, str) else "")
            )
        else:
            if any(section.strip() for section in sections):
                return "\n\n".join(sections), attachments, "text/markdown"
    if isinstance(data, dict):
        parts = data.get("attachments")
        if isinstance(parts, list):
            for item in parts:
                if isinstance(item, dict) and isinstance(item.get("name"), str):
                    size = item.get("size")
                    attachments.append(
                        {
                            "name": item["name"],
                            "size": size if type(size) is int else 0,
                            "content_type": str(item.get("content_type", "")),
                            "sha256": str(item.get("sha256", "")),
                        }
                    )
        body = data.get("body") or data.get("text") or data.get("markdown")
        if isinstance(body, dict):
            body = body.get("content")
        if isinstance(body, str) and body.strip():
            return body, attachments, "text/markdown"
        if isinstance(data.get("payload"), dict) and data["payload"].get(
            "mimeType"
        ) in ("text/plain", "text/html"):
            try:
                value = data["payload"]["body"]["data"]
                text = base64.urlsafe_b64decode(value + "==").decode()
                if text.strip():
                    return text, attachments, "text/plain"
            except (KeyError, ValueError, TypeError):
                pass
        if parts is not None:
            data = {**data, "attachments": attachments}
    if isinstance(data, str):
        return data or "(empty)", attachments, "application/octet-stream"
    return (
        json.dumps(data, ensure_ascii=False, sort_keys=True),
        attachments,
        "application/json",
    )


def import_external(db, transport, row, resource, params):
    decision = validate_read(db, row, resource, params)
    doc_id = (
        f"composio:{row.provider}:"
        + sha256_json([row.connection_id, resource, params])[:32]
    )
    old = db.get(documents.ChannelDocument, doc_id)
    receipt = db.get(ExternalImport, decision.decision_id)
    if receipt:
        if receipt.import_state != "imported" or not old or old.state == "revoked":
            raise ConnectorError("import_reconciliation_required")
        return {
            "action": "unchanged",
            "doc_id": doc_id,
            "revision": old.revision,
            "source_ref": receipt.source_ref,
            "degraded": old.degraded,
            "injection_flags": json.loads(old.injection_flags_json),
        }
    receipt = ExternalImport(
        decision_id=decision.decision_id,
        connection_id=row.connection_id,
        payload_hash=decision.payload_hash,
        import_state="pending",
    )
    db.add(receipt)
    db.flush()
    try:
        reader = ComposioSourceReader(db, transport, row.subject)
        data = reader.read_resource(
            connection_id=row.connection_id, resource=resource, params=params
        )["data"]
    except ConnectorError as exc:
        if exc.kind == "unknown":
            receipt.import_state = "unknown"
        else:
            db.delete(receipt)
        raise
    validate_read(db, row, resource, params)
    content, attachments, kind = normalize(data)
    fields = {
        "org_id": row.org_id,
        "doc_id": doc_id,
        "title": resource,
        "version": old.revision + 1 if old else 1,
        "content": content,
        "attachments": attachments,
        "content_type": kind,
    }
    documents.approve_document_import(db, row.subject, **fields)
    result = documents.import_document(
        db, space_id=row.connection_id, authorized_scopes=[row.subject], **fields
    )
    receipt.import_state, receipt.source_ref = "imported", result["source_ref"]
    return result
