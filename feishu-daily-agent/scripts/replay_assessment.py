"""用留存的历史消息回放研判，并对照人工批准记录。只读数据库，不写任何业务表。

启用自动模式前先在这里核对：人工批准过的问题应全部被接受，寒暄与无关内容应被忽略。
回放的是线上会被研判的那部分消息：群聊里没有 @ 机器人、也不是指令的文本。
研判沿用服务自己的模型配置（FEISHU_ALLOW_LIVE_MODEL=1，FEISHU_ASSESSMENT_MODEL 为空时用 LLM_MODEL）。

用法：
  python scripts/replay_assessment.py --db data/agent.db --out ../assessment-replay.json
退出码：人工批准过的消息全部被接受且没有研判不可用为 0，否则为 1。
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.handlers.commands import is_command  # noqa: E402

DECISIONS = ("accept", "ignore", "stop")


def load(database: Path) -> list[dict]:
    """群聊里会被研判的消息，连同“人工批准过”“出过草稿”两个历史标签。"""
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        approved = {row[0] for row in db.execute(
            "SELECT DISTINCT d.message_id FROM review_logs r JOIN reply_drafts d ON d.id=r.draft_id "
            "WHERE r.action='approve' AND r.target_type='draft'")}
        drafted = {row[0] for row in db.execute("SELECT DISTINCT message_id FROM reply_drafts")}
        rows = db.execute(
            "SELECT m.message_id, m.content_text FROM messages m "
            "JOIN sources s ON s.tenant=m.tenant AND s.id=m.source_id "
            "WHERE s.source_type='group' AND m.msg_type='text' AND m.is_from_bot=0 AND m.is_mention=0 "
            "AND m.content_text<>'' ORDER BY m.id").fetchall()
    return [dict(message_id=mid, text=text, approved=mid in approved, drafted=mid in drafted)
            for mid, text in rows if not is_command(text)]


def replay(rows: list[dict], *, workers: int = 8) -> list[dict]:
    from app.domain import candidates

    def one(row):
        result = candidates.assess(row["text"], "inferred")
        return {**row, "decision": result.decision, "rule": result.rule_id, "reason": result.reason}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, rows))


def summarize(results: list[dict]) -> dict:
    def count(items):
        counted = Counter(item["decision"] for item in items)
        return {decision: counted[decision] for decision in DECISIONS} | {"total": len(items)}

    ignored = [item for item in results if item["decision"] != "accept"]
    return {
        "all": count(results),
        "approved": count([item for item in results if item["approved"]]),
        "with_draft": count([item for item in results if item["drafted"]]),
        "not_accepted": [{"message_id": item["message_id"], "text": item["text"], "decision": item["decision"],
                          "rule": item["rule"], "reason": item["reason"], "approved": item["approved"]}
                         for item in ignored],
        "passed": all(item["decision"] == "accept" for item in results if item["approved"])
        and not any(item["decision"] == "stop" for item in results),
    }


def preflight() -> str:
    """Make one real call first, so a broken model setup is reported as such and not as rows of unavailable."""
    from app.core.config import get_settings
    from app.llm.client import get_llm_client
    from app.llm.prompts import assessment_prompt

    settings = get_settings()
    try:
        get_llm_client().chat.completions.create(
            model=settings.assessment_model or settings.llm_model, temperature=settings.llm_temperature,
            messages=[{"role": "user", "content": assessment_prompt("请问年假怎么申请？")}])
    except Exception as error:  # noqa: BLE001 — 只给出错误类别与状态码，响应正文可能回显凭据
        return f"模型调用失败：{type(error).__name__}，状态 {getattr(error, 'status_code', '-')}"
    return ""


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, required=True, help="留存的 SQLite 库，只读打开")
    parser.add_argument("--out", type=Path, help="把逐条结果与汇总写成 JSON")
    parser.add_argument("--workers", type=int, default=8, help="并发请求数，默认 8")
    parser.add_argument("--limit", type=int, help="只回放前 N 条，用于快速抽查")
    args = parser.parse_args()

    from app.core.config import get_settings

    settings = get_settings()
    if not settings.allow_live_model or settings.deployment_mode == "offline":
        parser.error("回放需要真实模型：请设置 FEISHU_ALLOW_LIVE_MODEL=1，且 FEISHU_DEPLOYMENT_MODE 不是 offline")
    failure = preflight()
    if failure:
        parser.error(failure)
    rows = load(args.db)
    if args.limit:
        rows = rows[:args.limit]
    if not rows:
        parser.error("库里没有群聊里未 @ 机器人的文本消息")
    results = replay(rows, workers=args.workers)
    report = summarize(results)
    if args.out:
        args.out.write_text(json.dumps({"report": report, "results": results}, ensure_ascii=False, indent=1),
                            encoding="utf-8")
    for name in ("all", "approved", "with_draft"):
        print(name, json.dumps(report[name], ensure_ascii=False))
    for item in report["not_accepted"][:20]:
        print(item["decision"], item["rule"], "|", "已批准 " if item["approved"] else "", item["text"][:60])
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
