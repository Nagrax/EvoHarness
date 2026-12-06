"""资料库文档的评论与版本历史。

与 `user_docs.py` 分开：那边是文档本体（标题/正文/revision），这边是围绕一篇
文档的“活动”——评论、以及每次保存留下的历史快照。两者都以 doc_id 关联，
不复制文档归属，归属校验统一走 `user_docs.get_document`。

设计取舍：
- 版本快照只在内容真的变了（revision 递增）时写一条，空保存不写；
- 评论不参与 revision，评论不会把文档标记为已修改；
- 两张表都由 `Base.metadata.create_all` 建，不需要涨 SCHEMA_VERSION。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, String, Text, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from evoharness.clock import utcnow
from evoharness.models import Base


class DocumentComment(Base):
    """一篇文档下的一条评论。author 存主体名，便于跨账号显示。"""

    __tablename__ = "user_document_comments"

    comment_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    doc_id: Mapped[str] = mapped_column(String(64), index=True)
    org_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    space_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    author: Mapped[str] = mapped_column(String(64), default="")
    body: Mapped[str] = mapped_column(Text, default="")
    anchor: Mapped[str] = mapped_column(String(200), default="")
    resolved: Mapped[bool] = mapped_column(Boolean, default=False)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class DocumentRevision(Base):
    """一次保存留下的历史快照（保存前的内容）。"""

    __tablename__ = "user_document_revisions"

    revision_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    doc_id: Mapped[str] = mapped_column(String(64), index=True)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    title: Mapped[str] = mapped_column(String(255), default="")
    content_text: Mapped[str] = mapped_column(Text, default="")
    author: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


def _comment_view(row: DocumentComment) -> dict:
    return {
        "comment_id": row.comment_id,
        "doc_id": row.doc_id,
        "author": row.author,
        "body": row.body,
        "anchor": row.anchor or "",
        "resolved": bool(row.resolved),
        "created_at": row.created_at.isoformat() if row.created_at else "",
    }


def list_comments(session: Session, *, doc_id: str) -> list[dict]:
    rows = session.scalars(
        select(DocumentComment)
        .where(DocumentComment.doc_id == doc_id)
        .where(DocumentComment.deleted == False)  # noqa: E712 — SQL 布尔比较
        .order_by(DocumentComment.created_at)
    ).all()
    return [_comment_view(row) for row in rows]


def add_comment(session: Session, *, comment_id: str, doc_id: str, author: str,
                body: str, org_id: str = "", space_id: str = "",
                anchor: str = "") -> dict:
    row = DocumentComment(
        comment_id=comment_id, doc_id=doc_id, org_id=org_id, space_id=space_id,
        author=author, body=body, anchor=anchor[:200])
    session.add(row)
    session.flush()
    return _comment_view(row)


def delete_comment(session: Session, *, doc_id: str, comment_id: str) -> bool:
    row = session.get(DocumentComment, comment_id)
    if row is None or row.doc_id != doc_id:
        return False
    row.deleted = True
    session.flush()
    return True


def set_comment_resolved(session: Session, *, doc_id: str, comment_id: str,
                         resolved: bool) -> dict | None:
    row = session.get(DocumentComment, comment_id)
    if row is None or row.doc_id != doc_id:
        return None
    row.resolved = bool(resolved)
    session.flush()
    return _comment_view(row)


def record_revision(session: Session, *, revision_id: str, doc_id: str,
                    revision: int, title: str, content: str, author: str) -> None:
    session.add(DocumentRevision(
        revision_id=revision_id, doc_id=doc_id, revision=revision,
        title=title[:255], content_text=content, author=author))
    session.flush()


def list_revisions(session: Session, *, doc_id: str, limit: int = 30) -> list[dict]:
    rows = session.scalars(
        select(DocumentRevision)
        .where(DocumentRevision.doc_id == doc_id)
        .order_by(DocumentRevision.created_at.desc())
        .limit(max(1, min(int(limit or 30), 100)))
    ).all()
    return [{
        "revision_id": row.revision_id,
        "doc_id": row.doc_id,
        "revision": row.revision,
        "title": row.title,
        "author": row.author,
        "created_at": row.created_at.isoformat() if row.created_at else "",
    } for row in rows]


def get_revision(session: Session, *, doc_id: str, revision_id: str) -> dict | None:
    row = session.get(DocumentRevision, revision_id)
    if row is None or row.doc_id != doc_id:
        return None
    return {
        "revision_id": row.revision_id,
        "doc_id": row.doc_id,
        "revision": row.revision,
        "title": row.title,
        "author": row.author,
        "content": row.content_text or "",
        "created_at": row.created_at.isoformat() if row.created_at else "",
    }
