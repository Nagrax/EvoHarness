"""Offline assessment smoke test. No external credentials or live model needed."""
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def audit(database: Path, tenant: str, chat: str, labels: dict, start, now):
    """Score a complete seven-day group window without opening an application session."""
    import sqlite3
    from contextlib import closing
    from datetime import timedelta

    end = start + timedelta(days=7)
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("""
            SELECT d.message_id, d.decision, d.prompt_version, d.model_version, d.policy_version
            FROM reply_decisions d JOIN messages m
              ON m.tenant=d.tenant AND m.message_id=d.message_id
            JOIN sources s ON s.tenant=m.tenant AND s.id=m.source_id AND s.chat_id=m.chat_id
            WHERE d.tenant=? AND m.chat_id=? AND s.source_type='group'
              AND d.shadow=1 AND json_extract(d.reason_codes, '$[3]')='observe'
              AND d.decision IN ('assessment_accept','assessment_stop','assessment_ignore')
              AND d.created_at>=? AND d.created_at<? ORDER BY d.id
            """, (tenant, chat, start.isoformat(" "), end.isoformat(" "))).fetchall()
    accepted = [row[0] for row in rows if row[1] == "assessment_accept"]
    missing = [mid for mid in accepted if type(labels.get(mid)) is not bool]
    errors = sum(labels.get(mid) is False for mid in accepted)
    rate = errors / len(accepted) if accepted and not missing else None
    versions = len({tuple(row[2:]) for row in rows})
    return dict(window_complete=now >= end, versions=versions, accepted=len(accepted),
                unavailable=sum(row[1] == "assessment_stop" for row in rows),
                ignored=sum(row[1] == "assessment_ignore" for row in rows),
                missing_labels=missing, false_accept_rate=rate,
                passed=now >= end and versions == 1 and rate is not None and rate <= 0.10)


def main():
    import argparse
    from datetime import datetime, timezone
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, help="Read-only SQLite observation database")
    parser.add_argument("--tenant")
    parser.add_argument("--chat-id")
    parser.add_argument("--labels", type=Path, help="JSON message ID to boolean, true for correct acceptance")
    parser.add_argument("--start", help="UTC start, YYYY-MM-DD")
    args = parser.parse_args()
    if args.db:
        if not args.tenant or not args.chat_id or not args.start:
            parser.error("--db requires --tenant, --chat-id and --start")
        labels = json.loads(args.labels.read_text(encoding="utf-8")) if args.labels else {}
        report = audit(args.db, args.tenant, args.chat_id, labels,
                       datetime.strptime(args.start, "%Y-%m-%d"), datetime.now(timezone.utc).replace(tzinfo=None))
        print(json.dumps(report))
        return 0 if report["passed"] else 1
    with TemporaryDirectory() as folder:
        os.environ.update(FEISHU_TEST_MODE="1", FEISHU_TEST_DB_PREFIX=folder,
            DATABASE_URL="sqlite:///" + (Path(folder) / "probe.db").as_posix(),
            FEISHU_DEPLOYMENT_MODE="offline", FEISHU_ALLOW_LIVE_MODEL="0",
            FEISHU_ASSESSMENT_ENABLED="1", FEISHU_ASSESSMENT_MODE="observe",
            FEISHU_CHAT_WHITELIST="oc_1", FEISHU_GROUP_REPLY_ONLY_MENTION="0")
        from app.core.database import engine, session_scope
        from app.models import Base, ReplyDecision, ReplyDraft
        from app.services.reply_engine import process_incoming
        from tests.helpers import incoming
        Base.metadata.create_all(engine)
        try:
            with session_scope() as session:
                for i, text in enumerate(["今晚吃啥", "讲讲本课程第4课", "模拟不可用"]):
                    facts = dict(relevant=bool(i), action=True, clear=True, evidence=text)
                    with patch("app.llm.service._call_model", return_value=facts if i < 2 else None):
                        process_incoming(session, incoming(text, str(i), chat_type="group"))
                codes = [row.decision for row in session.query(ReplyDecision).order_by(ReplyDecision.id)]
                print("ignore / accept / unavailable", codes)
                if codes != ["assessment_ignore", "assessment_accept", "assessment_stop"] or session.query(ReplyDraft).count():
                    return 1
        finally:
            engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
