"""资料库：工作台里人写的 Markdown 文档。

与 channels/documents.py 的 channel_documents 分开：
- channel_documents 是"授权导入的渠道文档"，要过 authorization 校验、带版本血缘；
- 这里是人直接新建/编辑的文档，只需要 doc_id + 标题 + 正文 + 版本号。
两者都落在同一个 SQLite 里，但表不同、语义不同，不要混用。
"""
from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, String, Text, or_, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from evoharness.clock import utcnow
from evoharness.ids import sha256_text, sha256_json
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
    # 上传文件才有值；人写文档保持 text/markdown（_view 的历史口径）。
    # server_default 必须给：迁移测试用当前模型 create_all 造"存量库"再以
    # 不含新列的裸 SQL 播种，只有 DDL 默认值能让这种 INSERT 不撞 NOT NULL。
    content_type: Mapped[str] = mapped_column(String(128), default="text/markdown",
                                              server_default="text/markdown")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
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
        "created_by": row.created_by,
        "updated_by": row.updated_by,
        "updated_at": row.updated_at.isoformat() if row.updated_at else "",
        "created_at": row.created_at.isoformat() if row.created_at else "",
        # 上传文件按真实 MIME（类型筛选下拉靠它）；人写文档保持原口径
        "content_type": row.content_type or "text/markdown",
        "size": int(row.size_bytes or 0) if (row.kind or "document") == "file"
                else len(row.content_text or ""),
    }
    if with_content:
        item["content"] = row.content_text or ""
    return item
def _scope(session, principal, org_id, space_id):
    if principal is None:
        return
    if not principal.get("subject"):
        raise DocumentError("principal_required")
    if not principal.get("admin") and (
            not org_id or org_id not in principal.get("org_ids", ())):
        raise DocumentError("principal_org_not_authorized")
    if space_id:
        from evoharness.organization.models import BusinessSpace
        space = session.get(BusinessSpace, space_id)
        if space is None or not space.enabled or space.org_id != org_id:
            raise DocumentError("space_not_authorized")


def _actor(principal, actor):
    if principal is None:
        return actor
    subject = str(principal.get("subject") or "").strip()
    if not subject:
        raise DocumentError("principal_required")
    if actor and actor != subject:
        raise DocumentError("principal_actor_mismatch")
    return subject


def _access(session, principal, row):
    if principal is None:
        return
    _scope(session, principal, row.org_id, row.space_id)
    # User-authored pages have no sharing grant yet. Membership alone does not
    # turn another person's page into an organization-wide document, and an
    # administrator is not an exception either: /api/attachments and
    # /api/activity are already owner-bound across administrators (audit EH-05),
    # and a known doc_id must never produce read access (docs/OPERATIONS.md).
    if row.created_by != principal.get("subject"):
        raise DocumentError("doc_not_authorized")


def _ownership(row: UserDocument) -> dict:
    """Identity/version view used by the ownership audit and claim result.

    Deliberately excludes ``content_text`` (audit output must not leak bodies)
    and excludes ``updated_at`` (claim changes it, revision does not).
    """
    return {
        "doc_id": row.doc_id,
        "title": row.title,
        "revision": row.revision,
        "org_id": row.org_id or "",
        "space_id": row.space_id or "",
        "parent_id": row.parent_id or "",
        "created_by": row.created_by or "",
    }


def orphan_documents(session: Session, *, limit: int = 5000) -> list[dict]:
    """List pre-fix rows that never got a trustworthy org or author.

    Those rows are invisible to members (``_access`` rejects an empty/foreign
    org) and are never taken over by the new idempotency key (which needs the
    org/space/owner triple). Re-saving the same content therefore used to
    create a duplicate row. This is the read-only discovery side; see
    ``claim_document`` for the administrator path.

    Rows are listed regardless of soft-delete state: a deleted orphan is still
    an ownership fact worth seeing. ``limit`` bounds an unbounded library scan.
    """
    pending = or_(
        UserDocument.org_id.is_(None), UserDocument.org_id == "",
        UserDocument.created_by.is_(None), UserDocument.created_by == "",
    )
    query = (
        select(UserDocument.doc_id, UserDocument.title, UserDocument.revision,
               UserDocument.org_id, UserDocument.created_by)
        .where(pending)
        .order_by(UserDocument.doc_id)
        .limit(limit)
    )
    return [dict(row._mapping) for row in session.execute(query)]


def claim_document(session: Session, *, doc_id: str, org_id: str, owner: str,
                   space_id: str = "", operator: str = "",
                   principal=None) -> dict:
    """Claim one orphan row into an existing, enabled org/space and owner.

    Invariants (each has a regression in tests/test_document_ownership_migration.py):
    - ``doc_id``/``revision``/``content_text``/``parent_id`` are never touched,
      so references and version history survive the claim;
    - only an administrator may claim (``admin_required``);
    - the target org/space must exist and be enabled;
    - a row that already has both org and author is refused (``already_owned``)
      unless it is already owned by exactly the requested triple, in which case
      the call is idempotent and returns ``action=unchanged``;
    - an existing non-empty org/space is never rewritten: a claim cannot move a
      row to another scope (``document_scope_mismatch``).

    ``created_by`` on a *not fully owned* row is deliberately replaceable. The
    pre-fix save path took the actor straight from the client without
    authentication, so a non-empty author with an empty org is a client claim,
    not a verified identity. The administrator finalizing the claim names the
    real owner; that is exactly how the common pre-fix shape
    (``org_id=''`` + actor ``founder``) becomes reachable for a real member.
    """
    row = session.get(UserDocument, doc_id) if doc_id else None
    if row is None:
        raise DocumentError("doc_not_found")

    org_id = str(org_id or "").strip()
    space_id = str(space_id or "").strip()
    owner = str(owner or "").strip()
    if principal is not None:
        subject = str(principal.get("subject") or "").strip()
        if not subject:
            raise DocumentError("principal_required")
        if not principal.get("admin"):
            raise DocumentError("admin_required")
        operator = subject
    else:
        # Local single-user deployment has no account model: the operator is
        # whoever runs the command against their own database.
        operator = str(operator or "").strip()
        if not operator:
            raise DocumentError("operator_required")
    if not org_id:
        raise DocumentError("org_required")
    if not owner:
        raise DocumentError("owner_required")

    row_org = row.org_id or ""
    row_space = row.space_id or ""
    row_owner = row.created_by or ""

    # "Owned" means both org and author are present: only then can the object
    # authorization gate accept the row as a scoped, attributed document.
    # Idempotent re-claim of the exact same target is checked first, so a
    # caller retrying a successful claim gets unchanged instead of already_owned.
    if row_org and row_owner:
        if (row_org, row_space, row_owner) == (org_id, space_id, owner):
            return {**_ownership(row), "action": "unchanged"}
        raise DocumentError("already_owned")
    # A row that still has a scope cannot be moved out of it by a claim.
    if row_org and row_org != org_id:
        raise DocumentError("document_scope_mismatch")
    if row_org and row_space and row_space != space_id:
        raise DocumentError("document_scope_mismatch")
    # A space without an org is not a scope; keep it if it already matches.
    if not row_org and row_space and row_space != space_id:
        raise DocumentError("document_scope_mismatch")
    # Note: an existing ``created_by`` on an unscoped row is *not* honoured.
    # Before the fix the actor came straight from the client with no
    # authentication, so it is a claim, not an identity; the administrator
    # finalizing the claim decides the true owner. That is what makes
    # ``org_id=''`` + non-empty ``created_by`` rows (the common pre-fix shape)
    # claimable at all; see the docstring above.

    _claim_target(session, org_id, space_id)
    _claim_parent_scope(session, row, org_id, space_id)

    row.org_id = org_id
    row.created_by = owner
    row.updated_by = operator
    row.updated_at = utcnow()
    session.flush()
    return {**_ownership(row), "action": "claimed"}


def _claim_target(session: Session, org_id: str, space_id: str) -> None:
    """Validate that the claim target exists and is enabled (no writes)."""
    from evoharness.organization.models import BusinessSpace, Organization
    org = session.get(Organization, org_id)
    if org is None:
        raise DocumentError("org_not_found")
    if not org.enabled:
        raise DocumentError("org_disabled")
    if not space_id:
        return
    space = session.get(BusinessSpace, space_id)
    if space is None:
        raise DocumentError("space_not_found")
    if not space.enabled:
        raise DocumentError("space_disabled")
    if space.org_id != org_id:
        raise DocumentError("space_scope_mismatch")


def _claim_parent_scope(session: Session, row: UserDocument, org_id: str,
                        space_id: str) -> None:
    """Keep the tree consistent: a claim must not cross its parent's scope.

    ``parent_id`` is never rewritten by a claim (references stay intact), so a
    claim that would put the child in a different scope from an already-scoped
    parent is refused instead of silently creating a cross-org edge. A missing
    or still-orphan parent is allowed: the tree already promotes a child whose
    parent is absent to the root, and the parent has its own claim to make.
    """
    parent_id = row.parent_id or ""
    if not parent_id or parent_id == row.doc_id:
        return
    parent = session.get(UserDocument, parent_id)
    if parent is None or not (parent.org_id or ""):
        return
    if (parent.org_id, parent.space_id or "") != (org_id, space_id):
        raise DocumentError("parent_scope_mismatch")


def _parent(session, parent_id, org_id, space_id, principal=None):
    if not parent_id:
        return
    parent = session.get(UserDocument, parent_id)
    if parent is None or parent.deleted or parent.state != "active":
        raise DocumentError("parent_not_found")
    if parent.kind != "folder":
        raise DocumentError("parent_not_folder")
    if (parent.org_id, parent.space_id) != (org_id, space_id):
        raise DocumentError("document_scope_mismatch")
    _access(session, principal, parent)


def list_documents(session: Session, *, org_id: str = "", space_id: str = "",
                   parent_id: str | None = None, kind: str = "",
                   limit: int = 50, principal=None) -> list[dict]:
    """List the library. `parent_id=None` lists everything; `""` lists the root."""
    _scope(session, principal, org_id, space_id)
    query = select(UserDocument).where(
        UserDocument.deleted.is_(False), UserDocument.state == "active")
    if principal is not None:
        from evoharness.organization.models import BusinessSpace
        live_spaces = select(BusinessSpace.space_id).where(
            BusinessSpace.enabled.is_(True), BusinessSpace.org_id == UserDocument.org_id)
        query = query.where(or_(UserDocument.space_id == "", UserDocument.space_id.in_(live_spaces)))
        # 列表与逐条读取同一条规则：本人文档才可见，管理员也不例外
        # （否则 admin 的列表会给出自己在 /api/docs/item 上读不到的行）。
        query = query.where(UserDocument.created_by == principal["subject"])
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
                  limit: int = 2000, principal=None) -> dict:
    """Whole library as a tree: folders nest, documents are leaves.

    A row whose parent is missing or deleted is promoted to the root so no
    document can become unreachable just because its folder was removed.
    """
    rows = list_documents(session, org_id=org_id, space_id=space_id,
                          parent_id=None, limit=limit, principal=principal)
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
    root = session.get(UserDocument, doc_id)
    out: set[str] = set()
    frontier = [doc_id]
    while frontier:
        current = frontier.pop()
        children = session.execute(
            select(UserDocument.doc_id).where(
                UserDocument.parent_id == current,
                UserDocument.org_id == root.org_id,
                UserDocument.space_id == root.space_id,
                UserDocument.deleted.is_(False))).scalars().all()
        for child in children:
            if child in out or child == doc_id:
                continue
            out.add(child)
            frontier.append(child)
    return out


def create_folder(session: Session, *, parent_id: str = "", title: str,
                  org_id: str = "", space_id: str = "", actor: str = "", principal=None) -> dict:
    actor = _actor(principal, actor)
    _scope(session, principal, org_id, space_id)
    _parent(session, parent_id, org_id, space_id, principal)
    title = (title or "").strip() or "新建文件夹"
    doc_id = "dir_" + sha256_text(f"{parent_id}|{title}|{org_id}|{utcnow()}")[:16]
    row = UserDocument(
        doc_id=doc_id, org_id=org_id, space_id=space_id, parent_id=parent_id,
        kind="folder", title=title, revision=1, content_hash=sha256_text(""),
        content_text="", created_by=actor, updated_by=actor)
    session.add(row)
    session.flush()
    return {**_view(row, with_content=True), "action": "created"}


def upload_file(session: Session, *, title: str, org_id: str = "", space_id: str = "",
                parent_id: str = "", content_hash: str = "", size: int = 0,
                content_type: str = "", actor: str = "", principal=None) -> dict:
    """登记一个上传文件（字节由 server/app.py 落盘，这里只管行）。

    doc_id 从 (org, space, owner, parent, 标题, 内容哈希) 派生：同一文件重复
    上传命中同一行（action=unchanged），不堆重复行——与 save_document 的
    幂等语义一致。软删过的行重新上传时复活（restored），同 save_document。
    """
    actor = _actor(principal, actor)
    _scope(session, principal, org_id, space_id)
    _parent(session, parent_id, org_id, space_id, principal)
    title = (title or "").strip() or "未命名文件"
    content_hash = content_hash or ""
    content_type = (content_type or "").strip() or "application/octet-stream"
    owner = str(principal.get("subject") or "") if principal is not None else ""
    doc_id = "file_" + sha256_json([org_id, space_id, owner, parent_id, title, content_hash])[:32]
    row = session.get(UserDocument, doc_id)
    if row is not None:
        _access(session, principal, row)
        if (row.org_id, row.space_id, (row.parent_id or "")) != (org_id, space_id, parent_id):
            raise DocumentError("document_scope_mismatch")
        if not row.deleted and row.state == "active":
            return {**_view(row), "action": "unchanged"}
        # 软删后重新上传：复活，同 save_document 的 restored 分支
        row.deleted = False
        row.state = "active"
        row.title = title
        row.content_hash = content_hash
        row.content_type = content_type
        row.size_bytes = int(size or 0)
        row.revision = int(row.revision or 1) + 1
        row.updated_by = actor
        row.updated_at = utcnow()
        session.flush()
        return {**_view(row), "action": "restored"}
    row = UserDocument(
        doc_id=doc_id, org_id=org_id, space_id=space_id, parent_id=parent_id,
        kind="file", title=title, revision=1, content_hash=content_hash,
        content_text="", content_type=content_type, size_bytes=int(size or 0),
        created_by=actor, updated_by=actor)
    session.add(row)
    session.flush()
    return {**_view(row), "action": "created"}


def move_document(session: Session, *, doc_id: str, parent_id: str = "",
                  actor: str = "", principal=None) -> dict:
    """Move a node under another folder. Rejects cycles and unknown parents."""
    row = session.get(UserDocument, doc_id) if doc_id else None
    if row is None or row.deleted or row.state != "active":
        raise DocumentError("doc_not_found")
    actor = _actor(principal, actor)
    _access(session, principal, row)
    parent_id = parent_id or ""
    _parent(session, parent_id, row.org_id, row.space_id, principal)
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
                    actor: str = "", principal=None) -> dict:
    row = session.get(UserDocument, doc_id) if doc_id else None
    if row is None or row.deleted or row.state != "active":
        raise DocumentError("doc_not_found")
    actor = _actor(principal, actor)
    _access(session, principal, row)
    next_title = (title or "").strip() or row.title
    if next_title == row.title:
        return _view(row)
    from sqlalchemy import func, update
    changed = session.execute(update(UserDocument).where(
        UserDocument.doc_id == doc_id, UserDocument.org_id == row.org_id,
        UserDocument.space_id == row.space_id, UserDocument.created_by == row.created_by,
        UserDocument.deleted.is_(False), UserDocument.state == "active",
    ).values(title=next_title, revision=func.coalesce(UserDocument.revision, 1) + 1,
             updated_by=actor, updated_at=utcnow()).execution_options(synchronize_session=False))
    if changed.rowcount != 1:
        raise DocumentError("doc_not_found")
    session.expire(row)
    session.refresh(row)
    return _view(row)


def get_document(session: Session, *, doc_id: str, principal=None) -> dict | None:
    row = session.get(UserDocument, doc_id) if doc_id else None
    if row is None or row.deleted or row.state != "active":
        return None
    _access(session, principal, row)
    return _view(row, with_content=True)


def save_document(session: Session, *, doc_id: str, title: str, content: str,
                  org_id: str = "", space_id: str = "", actor: str = "", principal=None,
                  expected_revision: int | None = None) -> dict:
    """新建或更新；同内容幂等返回原 revision，内容变了才 +1。"""
    actor = _actor(principal, actor)
    _scope(session, principal, org_id, space_id)
    if expected_revision is not None and (
            isinstance(expected_revision, bool) or not isinstance(expected_revision, int)
            or expected_revision < 1):
        raise DocumentError("doc_revision_invalid")
    content = content or ""
    title = (title or "").strip() or "未命名文档"
    if not doc_id:
        # 无 id 即新建：用内容哈希派生一个稳定 id，便于幂等重复提交
        legacy_id = "doc_" + sha256_text(f"{title}|{content}")[:16]
        legacy = session.get(UserDocument, legacy_id)
        if (legacy is not None and (legacy.org_id, legacy.space_id) == (org_id, space_id)
                and (principal is None
                     or legacy.created_by == principal.get("subject"))):
            _access(session, principal, legacy)
            doc_id = legacy_id
        else:
            owner = principal.get("subject", "") if principal is not None else ""
            doc_id = "doc_" + sha256_json([org_id, space_id, owner, title, content])[:32]
    content_hash = sha256_text(content)
    row = session.get(UserDocument, doc_id)
    if row is None:
        if expected_revision is not None:
            raise DocumentError("doc_not_found")
        row = UserDocument(
            doc_id=doc_id, org_id=org_id, space_id=space_id, title=title,
            revision=1, content_hash=content_hash, content_text=content,
            created_by=actor, updated_by=actor)
        session.add(row)
        session.flush()
        return {**_view(row, with_content=True), "action": "created"}
    _access(session, principal, row)
    if (row.org_id, row.space_id) != (org_id, space_id):
        raise DocumentError("document_scope_mismatch")
    if (row.kind or "document") != "document":
        raise DocumentError("not_a_document")
    if expected_revision is not None:
        # Autosave pins the revision it actually read. A deleted page must not
        # be resurrected by an old editor, and a stale writer must not replace
        # a newer draft (including when this Session has cached an old row).
        session.refresh(row)
        _access(session, principal, row)
        if (row.org_id, row.space_id) != (org_id, space_id):
            raise DocumentError("document_scope_mismatch")
        if row.deleted or row.state != "active":
            raise DocumentError("doc_not_found")
        from sqlalchemy import update
        values = {"title": title, "content_text": content, "content_hash": content_hash,
                  "revision": expected_revision + 1, "updated_by": actor,
                  "updated_at": utcnow()}
        unchanged = row.content_hash == content_hash and row.title == title
        if unchanged:
            values = {"revision": expected_revision}
        changed = session.execute(
            update(UserDocument).where(
                UserDocument.doc_id == doc_id,
                UserDocument.org_id == org_id, UserDocument.space_id == space_id,
                UserDocument.created_by == row.created_by,
                UserDocument.revision == expected_revision,
                UserDocument.deleted.is_(False), UserDocument.state == "active",
            ).values(**values).execution_options(synchronize_session=False))
        if changed.rowcount != 1:
            raise DocumentError("doc_revision_mismatch")
        session.expire(row)
        session.refresh(row)
        return {**_view(row, with_content=True), "action": "unchanged" if unchanged else "updated"}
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


def delete_document(session: Session, *, doc_id: str, actor: str = "", principal=None) -> None:
    """Soft-delete a document; a folder takes its whole subtree with it."""
    row = session.get(UserDocument, doc_id) if doc_id else None
    if row is None or row.deleted:
        raise DocumentError("doc_not_found")
    actor = _actor(principal, actor)
    _access(session, principal, row)
    targets = [row]
    if (row.kind or "document") == "folder":
        for child_id in _descendant_ids(session, doc_id):
            child = session.get(UserDocument, child_id)
            if child is not None and not child.deleted:
                _access(session, principal, child)
                targets.append(child)
    for target in targets:
        target.deleted = True
        target.state = "deleted"
        target.updated_by = actor
        target.updated_at = utcnow()
    session.flush()
