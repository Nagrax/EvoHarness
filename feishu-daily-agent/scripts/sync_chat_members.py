"""Refresh one authorized Feishu group. --dry-run never changes the snapshot."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.feishu.members import sync_members


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chat-id", required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--fixture", type=Path, help="Offline member records, only with --dry-run")
    args = parser.parse_args()
    if args.fixture:
        if not args.dry_run:
            parser.error("fixtures require --dry-run")
        from types import SimpleNamespace
        from app.feishu.members import list_chat_members
        records = json.loads(args.fixture.read_text(encoding="utf-8"))
        page = SimpleNamespace(items=[SimpleNamespace(**item) for item in records], has_more=False)
        rows = list_chat_members(args.chat_id, fetch=lambda *_: page)
        print(json.dumps({args.chat_id: [vars(row) for row in rows]}, ensure_ascii=False))
        return
    print(json.dumps({args.chat_id: sync_members(args.chat_id, dry_run=args.dry_run)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
