"""EH-10 regressions: structured references are read under authority and version-bound."""
from __future__ import annotations

import hashlib
import json

import pytest

from evoharness.api import open_api
from evoharness.work import user_docs as docs
from evoharness.work.reference_context import (
    build_reference_prompt, consumption_report, resolve_attachment_reference,
    resolve_document_reference,
)


class _IdPattern:
    """Stand-in for the server's 32-hex attachment id regex."""
    import re
    pattern = re.compile(r"^[a-f0-9]{32}$")

    @classmethod
    def match(cls, value):
        return cls.pattern.match(value)


@pytest.fixture
def api(tmp_path):
    instance = open_api('sqlite:///' + (tmp_path / 'ref.db').as_posix(),
                        artifacts_dir=tmp_path / 'artifacts')
    yield instance
    instance._app.engine.dispose()


def _save_doc(session, *, org="org-a", subject="alice", title="facts", content="unique fact 42"):
    return docs.save_document(session, doc_id="", title=title, content=content, org_id=org,
                              space_id="", actor=subject,
                              principal={"subject": subject, "org_ids": [org], "admin": False})


def test_document_reference_is_consumed_with_revision(api):
    with api._session() as session:
        doc = _save_doc(session)
        principal = {"subject": "alice", "org_ids": ["org-a"], "admin": False}
        resolved = resolve_document_reference(
            session, doc_id=doc["doc_id"], principal=principal,
            revision=doc["revision"], name="facts")
        assert resolved["status"] == "consumed"
        assert "unique fact 42" in resolved["content"]
        assert resolved["version"] == "1"
        report = consumption_report([resolved])
        assert report[0]["status"] == "consumed"
        assert "content" not in report[0]  # report never leaks bodies


def test_document_reference_rejects_foreign_scope_and_deleted(api):
    with api._session() as session:
        doc = _save_doc(session)
        # 外组织主体：直接被组织范围拒绝。
        assert resolve_document_reference(
            session, doc_id=doc["doc_id"],
            principal={"subject": "bob", "org_ids": ["org-b"], "admin": False}
        )["reason_code"] == "principal_org_not_authorized"
        # 同组织但不是作者：成员关系不等于可以读别人的私人页面。
        assert resolve_document_reference(
            session, doc_id=doc["doc_id"],
            principal={"subject": "bob", "org_ids": ["org-a"], "admin": False}
        )["reason_code"] == "doc_not_authorized"
        # principal=None 是 local 单用户模式（无 Principal 语义，hosted 由 _work_gate
        # 保证 principal 必存在），此路径按设计可见；这里显式钉住这个边界。
        assert resolve_document_reference(
            session, doc_id=doc["doc_id"], principal=None)["status"] == "consumed"
        docs.delete_document(session, doc_id=doc["doc_id"],
                             actor="alice", principal={"subject": "alice", "org_ids": ["org-a"], "admin": False})
        assert resolve_document_reference(
            session, doc_id=doc["doc_id"],
            principal={"subject": "alice", "org_ids": ["org-a"], "admin": False}
        )["reason_code"] == "doc_unavailable"


def test_document_reference_version_pin_mismatch_fails(api):
    with api._session() as session:
        doc = _save_doc(session)
        resolved = resolve_document_reference(
            session, doc_id=doc["doc_id"], revision=99,
            principal={"subject": "alice", "org_ids": ["org-a"], "admin": False})
        assert resolved["status"] == "failed"
        assert resolved["reason_code"] == "doc_revision_mismatch"


def test_document_reference_invalid_id_is_reported(api):
    with api._session() as session:
        resolved = resolve_document_reference(session, doc_id="", principal=None)
        assert resolved["reason_code"] == "doc_ref_id_required"


def test_attachment_reference_consumes_text_and_binds_hash(tmp_path):
    root = tmp_path / "attachments"
    att_id = "a" * 32
    folder = root / att_id
    folder.mkdir(parents=True)
    payload = b"attachment secret fact 7\n"
    (folder / "note.txt").write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    (folder / ".meta.json").write_text(json.dumps({
        "name": "note.txt", "size": len(payload), "owner": "alice", "sha256": digest,
    }, ensure_ascii=False), encoding="utf-8")

    ok = resolve_attachment_reference(
        root, attachment_id=att_id, id_pattern=_IdPattern,
        principal={"subject": "alice"}, sha256=digest)
    assert ok["status"] == "consumed"
    assert "secret fact 7" in ok["content"]
    assert ok["sha256"] == digest

    # wrong owner → fail, no content
    denied = resolve_attachment_reference(
        root, attachment_id=att_id, id_pattern=_IdPattern,
        principal={"subject": "bob"}, sha256=digest)
    assert denied["status"] == "failed"
    assert denied["reason_code"] == "attachment_owner_mismatch"
    assert denied["content"] == ""

    # stale hash → fail
    stale = resolve_attachment_reference(
        root, attachment_id=att_id, id_pattern=_IdPattern,
        principal={"subject": "alice"}, sha256="0" * 64)
    assert stale["reason_code"] == "attachment_hash_mismatch"

    # traversal / bad id → fail, never touches disk
    bad = resolve_attachment_reference(
        root, attachment_id="../server/app.py", id_pattern=_IdPattern)
    assert bad["reason_code"] == "attachment_ref_id_invalid"


def test_binary_attachment_reports_metadata_only(tmp_path):
    root = tmp_path / "attachments"
    att_id = "b" * 32
    folder = root / att_id
    folder.mkdir(parents=True)
    payload = b"\x00\x01\x02binary"
    (folder / "blob.bin").write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    (folder / ".meta.json").write_text(json.dumps({
        "name": "blob.bin", "size": len(payload), "owner": "", "sha256": digest,
    }, ensure_ascii=False), encoding="utf-8")
    resolved = resolve_attachment_reference(
        root, attachment_id=att_id, id_pattern=_IdPattern, principal=None)
    assert resolved["status"] == "consumed"
    assert resolved["content"] == ""  # binary: no body injected
    assert resolved["size"] == len(payload)


def test_prompt_marks_references_and_excludes_failures():
    consumed = {"kind": "document", "name": "facts", "version": "2",
                "status": "consumed", "content": "the answer is 42"}
    failed = {"kind": "attachment", "name": "gone", "status": "failed",
              "reason_code": "attachment_unavailable", "content": ""}
    prompt = build_reference_prompt([consumed, failed], "summarize")
    assert "引用资料" in prompt
    assert "the answer is 42" in prompt
    assert "v2" in prompt
    assert "gone" not in prompt  # failed reference never injected into the model
    assert prompt.rstrip().endswith("summarize")
