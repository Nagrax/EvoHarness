"""资料库：工作台里人写的 Markdown 文档。

与 channels/documents.py 的 channel_documents 分开：
- channel_documents 是"授权导入的渠道文档"，要过 authorization 校验、带版本血缘；
- 这里是人直接新建/编辑的文档，只需要 doc_id + 标题 + 正文 + 版本号。
两者都落在同一个 SQLite 里，但表不同、语义不同，不要混用。
"""
from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, String, Text, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from evoharness.clock import utcnow
from evoharness.ids import sha256_text
from evoharness.models import Base


class DocumentError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class UserDocument(Base):
    """人在工作台里写的文档；state=active 才出现在资料库列表。"""

    __tablename__ = "user_documents"

    doc_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    space_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    # Empty parent_id means the library root. Documents and folders share this
    # table; `kind` tells them apart so one tree can hold both.
    parent_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    kind: Mapped[str] = mapped_column(String(16), default="document", index=True)
    title: Mapped[str] = mapped_column(String(255), default="")
    revision: Mapped[int] = mapped_column(Integer, default=1)
    content_hash: Mapped[str] = mapped_column(String(64), default="")
    content_text: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(64), default="")
    updated_by: Mapped[str] = mapped_column(String(64), default="")
    state: Mapped[str] = mapped_column(String(16), default="active", index=True)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


def _view(row: UserDocument, *, with_content: bool = False) -> dict:
    item = {
        "doc_id": row.doc_id,
        "title": row.title,
        "org_id": row.org_id,
        "space_id": row.space_id,
        "parent_id": row.parent_id or "",
        "kind": row.kind or "document",
        "revision": row.revision,
        "updated_by": row.updated_by,
        "updated_at": row.updated_at.isoformat() if row.updated_at else "",
        "created_at": row.created_at.isoformat() if row.created_at else "",
        "content_type": "text/markdown",
        "size": len(row.content_text or ""),
    }
    if with_content:
        item["content"] = row.content_text or ""
    return item


def list_documents(session: Session, *, org_id: str = "", space_id: str = "",
                   parent_id: str | None = None, kind: str = "",
                   limit: int = 50) -> list[dict]:
    """List the library. `parent_id=None` lists everything; `""` lists the root."""
    query = select(UserDocument).where(
        UserDocument.deleted.is_(False), UserDocument.state == "active")
    if org_id:
        query = query.where(UserDocument.org_id == org_id)
    if space_id:
        query = query.where(UserDocument.space_id == space_id)
    if parent_id is not None:
        query = query.where(UserDocument.parent_id == parent_id)
    if kind:
        query = query.where(UserDocument.kind == kind)
    query = query.order_by(UserDocument.updated_at.desc()).limit(limit)
    return [_view(row) for row in session.execute(query).scalars()]


def document_tree(session: Session, *, org_id: str = "", space_id: str = "",
                  limit: int = 2000) -> dict:
    """Whole library as a tree: folders nest, documents are leaves.

    A row whose parent is missing or deleted is promoted to the root so no
    document can become unreachable just because its folder was removed.
    """
    rows = list_documents(session, org_id=org_id, space_id=space_id,
                          parent_id=None, limit=limit)
    by_id = {row["doc_id"]: {**row, "children": []} for row in rows}
    roots: list[dict] = []
    for row in rows:
        node = by_id[row["doc_id"]]
        parent = by_id.get(row.get("parent_id") or "")
        if parent is not None and parent is not node:
            parent["children"].append(node)
        else:
            roots.append(node)

    def sort(nodes: list[dict]) -> None:
        # Folders first, then by newest update: the same order Linger's library uses.
        nodes.sort(key=lambda n: (n.get("kind") != "folder",
                                  str(n.get("updated_at") or "")))
        nodes.reverse()
        for node in nodes:
            sort(node["children"])

    sort(roots)
    return {"items": roots, "total": len(rows)}


def _descendant_ids(session: Session, doc_id: str) -> set[str]:
    """Collect every descendant id (cycle-safe: each id is visited once)."""
    out: set[str] = set()
    frontier = [doc_id]
    while frontier:
        current = frontier.pop()
        children = session.execute(
            select(UserDocument.doc_id).where(
                UserDocument.parent_id == current,
                UserDocument.deleted.is_(False))).scalars().all()
        for child in children:
            if child in out or child == doc_id:
                continue
            out.add(child)
            frontier.append(child)
    return out


def create_folder(session: Session, *, parent_id: str = "", title: str,
                  org_id: str = "", space_id: str = "", actor: str = "") -> dict:
    title = (title or "").strip() or "新建文件夹"
    doc_id = "dir_" + sha256_text(f"{parent_id}|{title}|{org_id}|{utcnow()}")[:16]
    if parent_id and session.get(UserDocument, parent_id) is None:
        raise DocumentError("parent_not_found")
    row = UserDocument(
        doc_id=doc_id, org_id=org_id, space_id=space_id, parent_id=parent_id,
        kind="folder", title=title, revision=1, content_hash=sha256_text(""),
        content_text="", created_by=actor, updated_by=actor)
    session.add(row)
    session.flush()
    return {**_view(row, with_content=True), "action": "created"}


def move_document(session: Session, *, doc_id: str, parent_id: str = "",
                  actor: str = "") -> dict:
    """Move a node under another folder. Rejects cycles and unknown parents."""
    row = session.get(UserDocument, doc_id) if doc_id else None
    if row is None or row.deleted or row.state != "active":
        raise DocumentError("doc_not_found")
    parent_id = parent_id or ""
    if parent_id:
        if parent_id == doc_id:
            raise DocumentError("cycle_rejected")
        parent = session.get(UserDocument, parent_id)
        if parent is None or parent.deleted or parent.state != "active":
            raise DocumentError("parent_not_found")
        if parent.kind != "folder":
            raise DocumentError("parent_not_folder")
        # Moving a folder into its own descendant would detach the whole subtree.
        if parent_id in _descendant_ids(session, doc_id):
            raise DocumentError("cycle_rejected")
    row.parent_id = parent_id
    row.updated_by = actor
    row.updated_at = utcnow()
    session.flush()
    return _view(row, with_content=True)


def rename_document(session: Session, *, doc_id: str, title: str,
                    actor: str = "") -> dict:
    row = session.get(UserDocument, doc_id) if doc_id else None
    if row is None or row.deleted or row.state != "active":
        raise DocumentError("doc_not_found")
    row.title = (title or "").strip() or row.title
    row.updated_by = actor
    row.updated_at = utcnow()
    session.flush()
    return _view(row)


def get_document(session: Session, *, doc_id: str) -> dict | None:
    row = session.get(UserDocument, doc_id) if doc_id else None
    if row is None or row.deleted or row.state != "active":
        return None
    return _view(row, with_content=True)


def save_document(session: Session, *, doc_id: str, title: str, content: str,
                  org_id: str = "", space_id: str = "", actor: str = "") -> dict:
    """新建或更新；同内容幂等返回原 revision，内容变了才 +1。"""
    content = content or ""
    title = (title or "").strip() or "未命名文档"
    if not doc_id:
        # 无 id 即新建：用内容哈希派生一个稳定 id，便于幂等重复提交
        doc_id = "doc_" + sha256_text(f"{title}|{content}")[:16]
    content_hash = sha256_text(content)
    row = session.get(UserDocument, doc_id)
    if row is None:
        row = UserDocument(
            doc_id=doc_id, org_id=org_id, space_id=space_id, title=title,
            revision=1, content_hash=content_hash, content_text=content,
            created_by=actor, updated_by=actor)
        session.add(row)
        session.flush()
        return {**_view(row, with_content=True), "action": "created"}
    if row.deleted or row.state != "active":
        # 已删除的文档允许用同一内容重新创建：软删只是从列表里隐藏，
        # 不该让同一个 doc_id 永久不可写（否则删过一次就再也建不出来）。
        row.deleted = False
        row.state = "active"
        row.title = title
        row.content_text = content
        row.content_hash = content_hash
        row.revision = int(row.revision or 1) + 1
        row.updated_by = actor
        row.updated_at = utcnow()
        session.flush()
        return {**_view(row, with_content=True), "action": "restored"}
    if row.content_hash == content_hash and row.title == title:
        return {**_view(row, with_content=True), "action": "unchanged"}
    row.title = title
    row.content_text = content
    row.content_hash = content_hash
    row.revision = int(row.revision or 1) + 1
    row.updated_by = actor
    row.updated_at = utcnow()
    session.flush()
    return {**_view(row, with_content=True), "action": "updated"}


def delete_document(session: Session, *, doc_id: str, actor: str = "") -> None:
    """Soft-delete a document; a folder takes its whole subtree with it."""
    row = session.get(UserDocument, doc_id) if doc_id else None
    if row is None or row.deleted:
        raise DocumentError("doc_not_found")
    targets = [row]
    if (row.kind or "document") == "folder":
        for child_id in _descendant_ids(session, doc_id):
            child = session.get(UserDocument, child_id)
            if child is not None and not child.deleted:
                targets.append(child)
    for target in targets:
        target.deleted = True
        target.state = "deleted"
        target.updated_by = actor
        target.updated_at = utcnow()
    session.flush()
