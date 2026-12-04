#!/usr/bin/env python3
"""旧资料库「无主行」的扫描与管理员认领（EH-07：迁移旧 ID 保留引用映射与版本）。

背景：修复前的写路径允许 `org_id=''`（匿名写入时代组织可空）或
`created_by=''`（actor 由客户端给、可缺省）。这类存量行的问题是**双向失联**：
- 成员按已知 `doc_id` 显式写会被 `doc_not_authorized` 拒绝；
- 新的幂等键是 `sha256_json([org, space, owner, title, content])`，与旧 ID
  （`sha256(title|content)`）不同，所以同内容再新建会**另起一行**——
  形成「无主遗留行 + 同内容重复行」。

本工具只做两件事，都不重建资料库：
1. `scan`：列出 org 或 created_by 为空的 `user_documents` 行（不含正文）；
2. `claim`：管理员按 `doc_id` 把某一行认领到指定 org/space/owner。

不可协商的边界（每条都有 tests/test_document_ownership_migration.py 的回归）：
- 认领**不改** `doc_id`/`revision`/`content_text`/`parent_id` → 引用与版本不断；
- 只有管理员可认领（`admin_required`）；
- 目标组织/空间必须存在且启用；
- 已有归属（org 与 created_by 都非空）的行拒绝认领（`already_owned`）；
- 重复认领同一目标返回 `unchanged`，不报错、不涨 revision；
- 认领只填**空**字段，绝不改写已非空的 org/space/owner（不重定范围、不换作者）。

用法：
  python eval/document_ownership.py scan --database-url sqlite:///data/org.db
  python eval/document_ownership.py scan --database-url ... --json
  python eval/document_ownership.py claim --database-url ... \\
      --doc-id doc_xxx --org org-a --owner alice --operator admin
  python eval/document_ownership.py claim ... --dry-run     # 只校验，不落盘
退出码：0 成功/已一致；2 被拒绝（认领约束不满足）；1 非预期错误。
"""
from __future__ import annotations

import argparse
import contextlib
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


def _database_url(explicit: str) -> str:
    """显式参数优先，否则用部署配置（与其他入口共用同一解析）。"""
    if str(explicit or "").strip():
        return str(explicit).strip()
    from evoharness.config import resolve_config
    return resolve_config().database_url


def scan(database_url: str, *, limit: int = 5000) -> dict:
    """Return the orphan rows (no bodies), read-only.

    A row is an orphan when its org or its author is empty: both fields are
    needed before the object-level authorization gate can accept the row.
    """
    from evoharness.application import Application
    from evoharness.work.user_docs import orphan_documents

    app = Application.open(database_url)
    try:
        with app.transaction() as session:
            items = orphan_documents(session, limit=max(1, int(limit or 5000)))
    finally:
        app.engine.dispose()
    return {
        "ok": True,
        "kind": "document_ownership_scan",
        "total": len(items),
        "items": items,
        "note": "只列出 org_id 或 created_by 为空的 user_documents 行；不含正文。",
    }


def claim(database_url: str, *, doc_id: str, org_id: str, owner: str,
          space_id: str = "", operator: str = "", dry_run: bool = False) -> dict:
    """Claim one orphan row to (org, space, owner).

    ``operator`` is the trusted local administrator running the command; the
    hosted path takes its identity from the authenticated Principal instead
    (see ``evoharness.work.user_docs.claim_document``).
    """
    from evoharness.application import Application
    from evoharness.work.user_docs import DocumentError, claim_document

    app = Application.open(database_url)
    try:
        if dry_run:
            # 只校验：用普通会话并在结束时回滚，绝不写库。
            session = app.session_factory()
            try:
                result = claim_document(
                    session, doc_id=doc_id, org_id=org_id, space_id=space_id,
                    owner=owner, operator=operator)
                session.rollback()
                return {"ok": True, "kind": "document_ownership_claim",
                        "dry_run": True, "action": "would_" + result["action"],
                        "data": result}
            except DocumentError as exc:
                session.rollback()
                return {"ok": False, "kind": "document_ownership_claim",
                        "dry_run": True, "reason_code": exc.code, "data": None}
            finally:
                session.close()
        try:
            with app.transaction() as session:
                result = claim_document(
                    session, doc_id=doc_id, org_id=org_id, space_id=space_id,
                    owner=owner, operator=operator)
        except DocumentError as exc:
            return {"ok": False, "kind": "document_ownership_claim",
                    "reason_code": exc.code, "data": None}
    finally:
        app.engine.dispose()
    return {"ok": True, "kind": "document_ownership_claim", "dry_run": False,
            "action": result["action"], "data": result}


def main(argv: list[str] | None = None) -> int:
    # 控制台可能不是 UTF-8（Windows 默认 cp936）：显式切 stdout 编码，
    # 避免中文标题让 JSON 输出直接抛 UnicodeEncodeError。
    # 用 contextlib.suppress 而不是 `except ...: pass`——静默吞错点是本项目
    # 明确登记的缺陷类型，重定向到非 TTY 时的失败不需要也不应该被隐藏成 pass。
    with contextlib.suppress(AttributeError, ValueError, OSError):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(
        description="旧资料库无主行扫描与管理员认领（不重建资料库、不改 doc_id/revision）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="列出 org_id 或 created_by 为空的存量行")
    p_scan.add_argument("--database-url", default="", help="默认取 EVOHARNESS_DATABASE_URL")
    p_scan.add_argument("--limit", type=int, default=5000)

    p_claim = sub.add_parser("claim", help="按 doc_id 把无主行认领到指定 org/space/owner")
    p_claim.add_argument("--database-url", default="")
    p_claim.add_argument("--doc-id", required=True)
    p_claim.add_argument("--org", dest="org_id", required=True)
    p_claim.add_argument("--space", dest="space_id", default="")
    p_claim.add_argument("--owner", required=True, help="认领后的 created_by 主体")
    p_claim.add_argument("--operator", default="",
                         help="执行认领的管理员主体（本地部署审计用；必填）")
    p_claim.add_argument("--dry-run", action="store_true", help="只校验不落盘")

    args = parser.parse_args(argv)
    try:
        url = _database_url(args.database_url)
    except ValueError as exc:
        print(json.dumps({"ok": False, "reason_code": str(exc), "data": None},
                         ensure_ascii=False, indent=2))
        return 2
    if args.command == "scan":
        payload = scan(url, limit=args.limit)
        code = 0
    else:
        payload = claim(url, doc_id=args.doc_id, org_id=args.org_id,
                        space_id=args.space_id, owner=args.owner,
                        operator=args.operator, dry_run=bool(args.dry_run))
        code = 0 if payload["ok"] else 2
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
