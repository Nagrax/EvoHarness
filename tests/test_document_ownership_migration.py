"""EH-07 旧文档归属迁移回归：无主存量行的扫描、管理员认领与不重键。

背景（审核报告 EH-07 + verify-auth.md:78-83 实测）：修复前的写路径允许
``org_id=''``（匿名写入时代组织可空）或 ``created_by=''``（actor 由客户端给、
可缺省）。这类行的失联是双向的：
- 成员按已知 ``doc_id`` 显式写被 ``doc_not_authorized`` 拒绝；
- 新的幂等键 ``sha256_json([org, space, owner, title, content])`` 与旧 ID
  ``sha256(title|content)`` 不同，同内容再新建会**另起一行** →
  「无主遗留行 + 同内容重复行」。

本文件把交付口径固定成可指认的断言：
A. ``eval/document_ownership.py scan`` 列出 org 为空 / created_by 为空的存量行，
   且不输出正文；
B. 认领后 ``doc_id``/``revision``/正文 ``parent_id`` 全部不变（引用与版本不断）；
C. 认领后成员可见，且再 scan 为空（不再是「无主」）；
D. 非管理员认领被拒；目标 org/space 必须存在且启用；跨范围认领被拒；
E. 已有归属的行拒绝认领（``already_owned``）；重复认领同目标返回 ``unchanged``；
F. 认领本身不产生/不删除任何行（行数不变），迁移不删行、不清库、不重键。

全部离线：临时 SQLite，零网络、零模型。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import eval.document_ownership as ownership  # noqa: E402
from evoharness.api import open_api  # noqa: E402
from evoharness.ids import sha256_text  # noqa: E402
from evoharness.migrations import SCHEMA_VERSION, migrate  # noqa: E402
from evoharness.organization.models import BusinessSpace, Organization  # noqa: E402
from evoharness.work import user_docs as docs  # noqa: E402
from evoharness.work.user_docs import DocumentError  # noqa: E402

ADMIN = {"subject": "admin-1", "org_ids": ["org-a", "org-b"], "admin": True}
ALICE = {"subject": "alice", "org_ids": ["org-a"], "admin": False}
BOB = {"subject": "bob", "org_ids": ["org-a"], "admin": False}


@pytest.fixture
def api(tmp_path):
    """隔离库 + 两个真实启用的组织（org-a/org-b）与一个空间。"""
    instance = open_api("sqlite:///" + (tmp_path / "ownership.db").as_posix(),
                        artifacts_dir=tmp_path / "artifacts")
    with instance._session() as db:
        for org in ("org-a", "org-b"):
            db.add(Organization(org_id=org, title=org, owner_principal_id="admin-1"))
        db.flush()
        db.add(BusinessSpace(space_id="space-a", org_id="org-a", title="A"))
        db.add(BusinessSpace(space_id="space-b", org_id="org-b", title="B"))
    yield instance
    instance._app.engine.dispose()


def _legacy_row(db, *, doc_id: str, org_id: str = "", created_by: str = "",
                title: str = "存量标题", content: str = "存量正文", revision: int = 3,
                parent_id: str = "", space_id: str = "") -> docs.UserDocument:
    """构造一条修复前形态的存量行（org 可空、actor 可缺省）。"""
    row = docs.UserDocument(
        doc_id=doc_id, org_id=org_id, space_id=space_id, parent_id=parent_id,
        title=title, revision=revision, content_hash=sha256_text(content),
        content_text=content, created_by=created_by)
    db.add(row)
    db.flush()
    return row


def _legacy_id(title: str, content: str) -> str:
    """修复前的 ID 派生：只由 title|content 决定（保留原 id 是硬要求）。"""
    return "doc_" + sha256_text(f"{title}|{content}")[:16]


def _snapshot(db, doc_id: str) -> dict:
    row = db.get(docs.UserDocument, doc_id)
    return {"doc_id": row.doc_id, "revision": row.revision,
            "content": row.content_text, "parent_id": row.parent_id,
            "title": row.title, "org_id": row.org_id, "created_by": row.created_by}


# ── A. 扫描：识别无主行、不输出正文 ────────────────────────────────────────

def test_scan_lists_org_and_author_orphans_without_bodies(api):
    with api._session() as db:
        org_empty = _legacy_id("存量标题", "存量正文")
        author_empty = _legacy_id("另一标题", "另一正文")
        owned = _legacy_id("正常标题", "正常正文")
        _legacy_row(db, doc_id=org_empty, org_id="", created_by="founder")
        _legacy_row(db, doc_id=author_empty, org_id="org-a", created_by="",
                    title="另一标题", content="另一正文")
        _legacy_row(db, doc_id=owned, org_id="org-a", created_by="alice",
                    title="正常标题", content="正常正文")

        items = docs.orphan_documents(db)

    found = {item["doc_id"] for item in items}
    assert found == {org_empty, author_empty}, "只应列出 org 或 created_by 为空的存量行"
    for item in items:
        # 输出字段是固定的五项，且绝不包含正文（scan 会进日志/工单）。
        assert set(item) == {"doc_id", "title", "revision", "org_id", "created_by"}
        assert "存量正文" not in json.dumps(item, ensure_ascii=False)
        assert "另一正文" not in json.dumps(item, ensure_ascii=False)
    by_id = {item["doc_id"]: item for item in items}
    assert by_id[org_empty]["org_id"] == "" and by_id[org_empty]["revision"] == 3
    assert by_id[author_empty]["created_by"] == ""


def test_scan_returns_empty_after_every_orphan_is_claimed(api):
    with api._session() as db:
        first = _legacy_id("存量标题", "存量正文")
        _legacy_row(db, doc_id=first, org_id="", created_by="founder")
        assert [i["doc_id"] for i in docs.orphan_documents(db)] == [first]
        docs.claim_document(db, doc_id=first, org_id="org-a", owner="alice",
                            principal=ADMIN)
        assert docs.orphan_documents(db) == [], "认领后该行不再是「无主」"


# ── B. 认领不重键：doc_id/revision/正文/parent_id 全部不变 ─────────────────

@pytest.mark.parametrize("org_empty", [True, False], ids=["org-empty", "author-empty"])
def test_claim_preserves_identity_revision_and_parent(api, org_empty):
    folder_id = "dir_" + sha256_text("parent|folder")[:16]
    with api._session() as db:
        db.add(docs.UserDocument(
            doc_id=folder_id, org_id="org-a", space_id="", parent_id="",
            kind="folder", title="父文件夹", revision=1,
            content_hash=sha256_text(""), content_text="", created_by="alice"))
        db.flush()
        doc_id = _legacy_id("存量标题", "存量正文")
        row = (_legacy_row(db, doc_id=doc_id, org_id="", created_by="founder",
                           revision=7, parent_id=folder_id)
               if org_empty else
               _legacy_row(db, doc_id=doc_id, org_id="org-a", created_by="",
                           revision=7, parent_id=folder_id))
        before = _snapshot(db, doc_id)
        claimed = docs.claim_document(db, doc_id=doc_id, org_id="org-a",
                                      owner="alice", principal=ADMIN)
        after = _snapshot(db, doc_id)
        rows = db.query(docs.UserDocument).count()

    assert claimed["action"] == "claimed"
    # 引用不断：主键、版本、正文、父节点一律不动。
    assert after["doc_id"] == before["doc_id"] == doc_id
    assert after["revision"] == before["revision"] == row.revision == 7
    assert after["content"] == before["content"] == "存量正文"
    assert after["parent_id"] == before["parent_id"] == folder_id
    # 只填归属，不改标题。
    assert after["title"] == before["title"] == "存量标题"
    assert (after["org_id"], after["created_by"]) == ("org-a", "alice")
    assert claimed["revision"] == 7
    # 认领不新增/删除任何行（新增行才是「重复行」的来源）。
    assert rows == 2, "认领前后行数不变：文件夹 + 被认领的文档"


def test_claim_keeps_legacy_id_hits_so_member_rewrite_is_idempotent(api):
    """认领的真正收益：成员用同内容重写会命中旧 ID，**不再另起一行**。"""
    with api._session() as db:
        doc_id = _legacy_id("存量标题", "存量正文")
        _legacy_row(db, doc_id=doc_id, org_id="", created_by="founder", revision=5)
        docs.claim_document(db, doc_id=doc_id, org_id="org-a", owner="alice",
                            principal=ADMIN)
        rows_before = db.query(docs.UserDocument).count()
        saved = docs.save_document(db, doc_id="", title="存量标题",
                                   content="存量正文", org_id="org-a", space_id="",
                                   actor="alice", principal=ALICE)
        rows_after = db.query(docs.UserDocument).count()

    assert saved["doc_id"] == doc_id, "必须接管旧 ID，而不是按新键另建一行"
    assert saved["action"] == "unchanged"
    assert saved["revision"] == 5, "内容没变就不该涨 revision"
    assert rows_after == rows_before == 1, "认领前后都不得出现同内容重复行"


def test_claimed_document_becomes_visible_to_the_member(api):
    with api._session() as db:
        doc_id = _legacy_id("存量标题", "存量正文")
        _legacy_row(db, doc_id=doc_id, org_id="", created_by="founder")
        # 认领前：成员连已知 ID 都读不到（这正是失联的证据）。
        with pytest.raises(DocumentError):
            docs.get_document(db, doc_id=doc_id, principal=ALICE)
        docs.claim_document(db, doc_id=doc_id, org_id="org-a", owner="alice",
                            principal=ADMIN)
        item = docs.get_document(db, doc_id=doc_id, principal=ALICE)
        listed = docs.list_documents(db, org_id="org-a", principal=ALICE)

    assert item["content"] == "存量正文" and item["revision"] == 3
    assert [row["doc_id"] for row in listed] == [doc_id]


# ── C. 只有管理员可认领 ───────────────────────────────────────────────────

@pytest.mark.parametrize("principal", [ALICE, BOB], ids=["member", "other-member"])
def test_member_cannot_claim(api, principal):
    with api._session() as db:
        doc_id = _legacy_id("存量标题", "存量正文")
        row = _legacy_row(db, doc_id=doc_id, org_id="", created_by="founder")
        with pytest.raises(DocumentError, match="admin_required"):
            docs.claim_document(db, doc_id=doc_id, org_id="org-a", owner="alice",
                                principal=principal)
        # 被拒绝必须是**无副作用**的：行仍是无主、版本未动。
        db.refresh(row)
        assert (row.org_id, row.created_by, row.revision) == ("", "founder", 3)


def test_anonymous_principal_cannot_claim(api):
    with api._session() as db:
        doc_id = _legacy_id("存量标题", "存量正文")
        _legacy_row(db, doc_id=doc_id, org_id="", created_by="founder")
        with pytest.raises(DocumentError, match="principal_required"):
            docs.claim_document(db, doc_id=doc_id, org_id="org-a", owner="alice",
                                principal={"subject": "", "org_ids": [], "admin": True})


def test_local_operator_must_be_named(api):
    """本地单用户路径没有账号体系，但操作者必须具名（审计可追溯）。"""
    with api._session() as db:
        doc_id = _legacy_id("存量标题", "存量正文")
        _legacy_row(db, doc_id=doc_id, org_id="", created_by="founder")
        with pytest.raises(DocumentError, match="operator_required"):
            docs.claim_document(db, doc_id=doc_id, org_id="org-a", owner="alice")
        claimed = docs.claim_document(db, doc_id=doc_id, org_id="org-a",
                                      owner="alice", operator="admin-1")
        assert claimed["action"] == "claimed"
        assert db.get(docs.UserDocument, doc_id).updated_by == "admin-1"


# ── D. 目标 org/space 必须真实存在且启用；跨范围被拒 ───────────────────────

def test_claim_rejects_unknown_or_disabled_targets(api):
    with api._session() as db:
        doc_id = _legacy_id("存量标题", "存量正文")
        _legacy_row(db, doc_id=doc_id, org_id="", created_by="founder")
        cases = [
            ({"org_id": "org-missing", "owner": "alice"}, "org_not_found"),
            ({"org_id": "org-a", "owner": "alice", "space_id": "space-missing"},
             "space_not_found"),
            ({"org_id": "org-a", "owner": "alice", "space_id": "space-b"},
             "space_scope_mismatch"),
            ({"org_id": "org-a", "owner": ""}, "owner_required"),
            ({"org_id": "", "owner": "alice"}, "org_required"),
        ]
        for kwargs, code in cases:
            with pytest.raises(DocumentError, match=code):
                docs.claim_document(db, doc_id=doc_id, principal=ADMIN, **kwargs)
        db.get(Organization, "org-b").enabled = False
        db.get(BusinessSpace, "space-a").enabled = False
        db.flush()
        with pytest.raises(DocumentError, match="org_disabled"):
            docs.claim_document(db, doc_id=doc_id, org_id="org-b", owner="alice",
                                principal=ADMIN)
        with pytest.raises(DocumentError, match="space_disabled"):
            docs.claim_document(db, doc_id=doc_id, org_id="org-a", owner="alice",
                                space_id="space-a", principal=ADMIN)
        row = db.get(docs.UserDocument, doc_id)
        assert (row.org_id, row.created_by) == ("", "founder")


@pytest.mark.parametrize("field", ["org", "space"])
def test_partially_owned_row_cannot_be_rescoped(api, field):
    """已有非空 org/space 的行不能被认领改到别的范围。

    注意 ``created_by`` 不在本用例内：修复前 actor 由客户端给、未经认证，
    所以「org 空 + 有作者」的行恰恰是常见形态，管理员认领时按真实归属改名
    （见 ``claim_document`` 的 docstring 与下面的 ``test_claim_overrides_
    unauthenticated_legacy_author``）。
    """
    with api._session() as db:
        doc_id = _legacy_id("存量标题", "存量正文")
        kwargs = {"org_id": "org-a", "space_id": "", "created_by": ""}
        if field == "org":
            # org 已归属，认领到另一个 org = 跨范围。
            claim = {"org_id": "org-b", "owner": "alice"}
        else:
            kwargs["space_id"] = "space-a"
            claim = {"org_id": "org-a", "space_id": "", "owner": "alice"}
        _legacy_row(db, doc_id=doc_id, **kwargs)
        with pytest.raises(DocumentError, match="document_scope_mismatch"):
            docs.claim_document(db, doc_id=doc_id, principal=ADMIN, **claim)
        row = db.get(docs.UserDocument, doc_id)
        assert (row.org_id, row.space_id, row.created_by) == (
            kwargs["org_id"], kwargs["space_id"], kwargs["created_by"])


def test_claim_overrides_unauthenticated_legacy_author(api):
    """修复前 ``created_by`` 是客户端声明的字符串，不是可信身份。

    「org 空 + 有作者」是 verify-auth.md 实测到的存量形态；若把该字符串当身份，
    这些行永远无人可认领。管理员认领必须能把它改成真实成员。
    """
    with api._session() as db:
        doc_id = _legacy_id("存量标题", "存量正文")
        _legacy_row(db, doc_id=doc_id, org_id="", created_by="forged-actor")
        claimed = docs.claim_document(db, doc_id=doc_id, org_id="org-a",
                                      owner="alice", principal=ADMIN)
        # 认领后成员真的能读到（这就是失联被修复的直接证据）。
        item = docs.get_document(db, doc_id=doc_id, principal=ALICE)
    assert claimed["action"] == "claimed"
    assert claimed["created_by"] == "alice"
    assert item["revision"] == 3 and item["content"] == "存量正文"


def test_claim_rejects_cross_scope_parent(api):
    """parent_id 不被认领改写，所以跨范围挂靠必须在认领时被拒。"""
    folder_id = "dir_" + sha256_text("org-b|folder")[:16]
    with api._session() as db:
        db.add(docs.UserDocument(
            doc_id=folder_id, org_id="org-b", space_id="", parent_id="",
            kind="folder", title="别处文件夹", revision=1,
            content_hash=sha256_text(""), content_text="", created_by="admin-1"))
        db.flush()
        doc_id = _legacy_id("存量标题", "存量正文")
        _legacy_row(db, doc_id=doc_id, org_id="", created_by="", parent_id=folder_id)
        with pytest.raises(DocumentError, match="parent_scope_mismatch"):
            docs.claim_document(db, doc_id=doc_id, org_id="org-a", owner="alice",
                                principal=ADMIN)
        assert db.get(docs.UserDocument, doc_id).org_id == ""


def test_unknown_document_is_not_found(api):
    with api._session() as db:
        with pytest.raises(DocumentError, match="doc_not_found"):
            docs.claim_document(db, doc_id="doc_missing", org_id="org-a",
                                owner="alice", principal=ADMIN)


# ── E. already_owned 与幂等重认领 ─────────────────────────────────────────

def test_owned_row_is_refused_with_already_owned(api):
    with api._session() as db:
        doc_id = _legacy_id("正常标题", "正常正文")
        _legacy_row(db, doc_id=doc_id, org_id="org-b", created_by="bob",
                    title="正常标题", content="正常正文")
        with pytest.raises(DocumentError, match="already_owned"):
            docs.claim_document(db, doc_id=doc_id, org_id="org-a", owner="alice",
                                principal=ADMIN)
        row = db.get(docs.UserDocument, doc_id)
        assert (row.org_id, row.created_by) == ("org-b", "bob")


def test_repeated_claim_of_same_target_is_unchanged(api):
    with api._session() as db:
        doc_id = _legacy_id("存量标题", "存量正文")
        _legacy_row(db, doc_id=doc_id, org_id="", created_by="founder", revision=4)
        first = docs.claim_document(db, doc_id=doc_id, org_id="org-a",
                                    owner="alice", principal=ADMIN)
        second = docs.claim_document(db, doc_id=doc_id, org_id="org-a",
                                     owner="alice", principal=ADMIN)
        third = docs.claim_document(db, doc_id=doc_id, org_id="org-a",
                                    owner="alice", operator="admin-1")
        row = db.get(docs.UserDocument, doc_id)

    assert first["action"] == "claimed"
    assert second["action"] == third["action"] == "unchanged"
    assert second["revision"] == third["revision"] == 4
    assert (row.org_id, row.created_by, row.revision) == ("org-a", "alice", 4)


# ── F. 迁移：不删行、不清库、不重键，且可重跑 ─────────────────────────────

def _stock_version_17_database(path: Path) -> None:
    """造一个「修复前」的 v17 库：表在、schema_version=17、含一条无主行。"""
    from evoharness.models import Base

    engine = create_engine("sqlite:///" + path.as_posix(), future=True)
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT OR REPLACE INTO system_state (key, value, updated_at) "
            "VALUES ('schema_version', '17', '2026-01-01 00:00:00')"))
        conn.execute(text(
            "INSERT INTO user_documents (doc_id, org_id, space_id, parent_id, kind,"
            " title, revision, content_hash, content_text, created_by, updated_by,"
            " state, deleted, created_at, updated_at) VALUES"
            " ('doc_legacy', '', '', '', 'document', '存量标题', 6, 'h',"
            " '存量正文', '', '', 'active', 0, '2026-01-01 00:00:00',"
            " '2026-01-01 00:00:00')"))
        conn.execute(text(
            "INSERT INTO user_documents (doc_id, org_id, space_id, parent_id, kind,"
            " title, revision, content_hash, content_text, created_by, updated_by,"
            " state, deleted, created_at, updated_at) VALUES"
            " ('doc_owned', 'org-a', '', '', 'document', '正常标题', 2, 'h2',"
            " '正常正文', 'alice', 'alice', 'active', 0, '2026-01-01 00:00:00',"
            " '2026-01-01 00:00:00')"))
    engine.dispose()


def test_migration_never_deletes_rekeys_or_backfills_ownership(tmp_path):
    db = tmp_path / "stock17.db"
    _stock_version_17_database(db)
    engine = create_engine("sqlite:///" + db.as_posix(), future=True)
    report = migrate(engine)
    assert report["ok"] and report["toVersion"] == SCHEMA_VERSION
    with engine.begin() as conn:
        rows = conn.execute(text(
            "SELECT doc_id, org_id, created_by, revision, content_text, parent_id"
            " FROM user_documents ORDER BY doc_id")).fetchall()
        version = conn.execute(text(
            "SELECT value FROM system_state WHERE key='schema_version'")).scalar()
        indexes = {row[0] for row in conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='index'"
            " AND tbl_name='user_documents'")).fetchall()}
    engine.dispose()

    assert [tuple(row) for row in rows] == [
        ("doc_legacy", "", "", 6, "存量正文", ""),
        ("doc_owned", "org-a", "alice", 2, "正常正文", ""),
    ], "迁移不得删行、不得重键、不得猜测式回填归属（猜测=伪造归属）"
    assert version == str(SCHEMA_VERSION)
    assert "ix_user_documents_ownership" in indexes, "scan 依赖的无主行索引必须建好"


def test_migration_stays_idempotent_and_keeps_scan_working(tmp_path):
    db = tmp_path / "stock17b.db"
    _stock_version_17_database(db)
    engine = create_engine("sqlite:///" + db.as_posix(), future=True)
    first = migrate(engine)
    second = migrate(engine)
    assert first["ok"] and second["ok"]
    assert second["changes"] == ["already-current"]
    with engine.begin() as conn:
        count = conn.execute(text("SELECT COUNT(*) FROM user_documents")).scalar()
        indexes = {row[0] for row in conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='index'"
            " AND tbl_name='user_documents'")).fetchall()}
    engine.dispose()
    assert count == 2, "重跑迁移不得改变行数"
    assert "ix_user_documents_ownership" in indexes, "已当前版本的库也要补到索引"


def test_migration_keeps_legacy_id_derivation_usable(tmp_path):
    """迁移不重键：旧 ID 仍可被 save_document 的 legacy 分支接管（引用不断）。"""
    from evoharness.application import Application

    db = tmp_path / "legacy-hit.db"
    legacy = _legacy_id("存量标题", "存量正文")
    app = Application.open("sqlite:///" + db.as_posix())
    try:
        with app.transaction() as session:
            session.add(Organization(org_id="org-a", title="A",
                                     owner_principal_id="admin-1"))
            session.add(docs.UserDocument(
                doc_id=legacy, org_id="", space_id="", title="存量标题",
                revision=3, content_hash=sha256_text("存量正文"),
                content_text="存量正文", created_by="founder"))
        with app.transaction() as session:
            docs.claim_document(session, doc_id=legacy, org_id="org-a",
                                owner="alice", principal=ADMIN)
        with app.transaction() as session:
            saved = docs.save_document(session, doc_id="", title="存量标题",
                                       content="存量正文", org_id="org-a",
                                       space_id="", actor="alice", principal=ALICE)
            count = session.query(docs.UserDocument).count()
    finally:
        app.engine.dispose()
    assert saved["doc_id"] == legacy and saved["action"] == "unchanged"
    assert count == 1


# ── CLI：scan/claim 的退出码与 dry-run 语义 ───────────────────────────────

def _cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "eval/document_ownership.py", *args],
                          cwd=str(REPO), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=180)


def _cli_database(tmp_path: Path) -> tuple[Path, str]:
    from evoharness.application import Application

    db = tmp_path / "cli.db"
    app = Application.open("sqlite:///" + db.as_posix())
    doc_id = _legacy_id("CLI 存量", "CLI 正文")
    try:
        with app.transaction() as session:
            session.add(Organization(org_id="org-a", title="A",
                                     owner_principal_id="admin-1"))
            session.add(docs.UserDocument(
                doc_id=doc_id, org_id="", space_id="", title="CLI 存量",
                revision=2, content_hash=sha256_text("CLI 正文"),
                content_text="CLI 正文", created_by="founder"))
    finally:
        app.engine.dispose()
    return db, doc_id


def test_cli_scan_reports_orphans_without_bodies(tmp_path):
    db, doc_id = _cli_database(tmp_path)
    proc = _cli("scan", "--database-url", "sqlite:///" + db.as_posix())
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True and payload["total"] == 1
    assert payload["items"][0]["doc_id"] == doc_id
    assert payload["items"][0]["revision"] == 2
    assert "CLI 正文" not in proc.stdout, "scan 输出不得包含正文"


def test_cli_claim_is_gated_and_dry_run_writes_nothing(tmp_path):
    db, doc_id = _cli_database(tmp_path)
    url = "sqlite:///" + db.as_posix()
    # 未给操作者：本地路径也要求具名（否则无法审计是谁认领的）。
    denied = _cli("claim", "--database-url", url, "--doc-id", doc_id,
                  "--org", "org-a", "--owner", "alice")
    assert denied.returncode != 0
    assert json.loads(denied.stdout)["reason_code"] == "operator_required"
    # dry-run：校验通过但不落盘。
    dry = _cli("claim", "--database-url", url, "--doc-id", doc_id,
               "--org", "org-a", "--owner", "alice", "--operator", "admin-1",
               "--dry-run")
    assert dry.returncode == 0, dry.stderr
    assert json.loads(dry.stdout)["action"] == "would_claimed"
    scanned = json.loads(_cli("scan", "--database-url", url).stdout)
    assert scanned["total"] == 1, "dry-run 不得写库"
    # 真正认领 → scan 清空；重复认领 unchanged 且退出码 0。
    claimed = _cli("claim", "--database-url", url, "--doc-id", doc_id,
                   "--org", "org-a", "--owner", "alice", "--operator", "admin-1")
    assert claimed.returncode == 0, claimed.stdout
    assert json.loads(claimed.stdout)["action"] == "claimed"
    again = _cli("claim", "--database-url", url, "--doc-id", doc_id,
                 "--org", "org-a", "--owner", "alice", "--operator", "admin-1")
    assert again.returncode == 0, "重复认领同目标必须幂等成功"
    assert json.loads(again.stdout)["action"] == "unchanged"
    assert json.loads(_cli("scan", "--database-url", url).stdout)["total"] == 0


def test_cli_claim_refuses_owned_row_with_exit_code(tmp_path):
    """已归属行换个目标认领 → already_owned 且退出码 2（调用方可判定失败）。"""
    from evoharness.application import Application

    db = tmp_path / "cli2.db"
    app = Application.open("sqlite:///" + db.as_posix())
    try:
        with app.transaction() as session:
            for org in ("org-a", "org-b"):
                session.add(Organization(org_id=org, title=org,
                                         owner_principal_id="admin-1"))
            session.add(docs.UserDocument(
                doc_id="doc_owned", org_id="org-a", space_id="", title="正常",
                revision=1, content_hash=sha256_text("x"), content_text="x",
                created_by="alice"))
    finally:
        app.engine.dispose()
    proc = _cli("claim", "--database-url", "sqlite:///" + db.as_posix(),
                "--doc-id", "doc_owned", "--org", "org-b", "--owner", "bob",
                "--operator", "admin-1")
    assert proc.returncode == 2
    assert json.loads(proc.stdout)["reason_code"] == "already_owned"
    # 同目标重认领是幂等成功（与 already_owned 是两条不同契约）。
    same = _cli("claim", "--database-url", "sqlite:///" + db.as_posix(),
                "--doc-id", "doc_owned", "--org", "org-a", "--owner", "alice",
                "--operator", "admin-1")
    assert same.returncode == 0
    assert json.loads(same.stdout)["action"] == "unchanged"


# ── 边界：随机库扫描不写盘、不抛出 ────────────────────────────────────────

def test_scan_is_read_only(api, tmp_path):
    with api._session() as db:
        _legacy_row(db, doc_id=_legacy_id("存量标题", "存量正文"), org_id="")
    url = "sqlite:///" + (tmp_path / "ownership.db").as_posix()
    before = Path(tmp_path / "ownership.db").stat().st_mtime_ns
    report = ownership.scan(url)
    after = Path(tmp_path / "ownership.db").stat().st_mtime_ns
    assert report["total"] == 1
    assert before == after, "scan 必须是只读的（不写库、不改 mtime）"
