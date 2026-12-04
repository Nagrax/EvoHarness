"""用户旅程证据台账（W2 收窄版）：追加式 JSONL + 两条 fail-closed 不变量。

背景（审核 EH-13 / §7 codex-agent-tester 的"证据追加式存储"机制）：
产品库已有追加式与幂等（``evoharness/work/intake_journal.py`` 的
UniqueConstraint + 重复跳过），但对"证据"还缺两条语义：

1. 同一记录 ID 携带**不同内容**时，旧行为是静默 ``skipped``
   （``intake_journal.py:206-208``）。对证据台账而言，这等于后来的内容被
   悄悄丢弃，无法区分"重复提交"与"内容冲突"。本模块对冲突**拒收并抛
   ``record_id_conflict``**；只有同 ID 同内容才按幂等 ``unchanged`` 返回。
2. 副作用没有统一的 fail-closed 策略：声明了白名单（``ALLOWED_EFFECTS``）
   之外的副作用类型时，整条记录判 ``status=failed`` / ``error=unknown_effect``，
   而不是忽略未识别的项。

设计边界：
- 纯 JSONL + 校验函数，**不新建任务真值数据库**；任务/组织真值仍在产品库，
  这里只记录"旅程某一步发生了什么、证据在哪、哈希是多少"。
- 追加式：已有记录永不改写；冲突/证据缺失等异常一律不落盘。
- 证据哈希在写入时由本模块重算（不信任调用方传入的 ``evidence_sha256``），
  ``verify`` 逐条重算，篡改即违规并列出记录 ID。

CLI::

    python eval/journey_ledger.py append --ledger L.jsonl --record rec.json
    python eval/journey_ledger.py verify --ledger L.jsonl
    python eval/journey_ledger.py report --ledger L.jsonl [--output report.json]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 1

#: 证据台账允许的副作用类型。白名单之外一律 fail-closed（整条判失败）。
ALLOWED_EFFECTS = frozenset({
    "document.create",
    "document.read",
    "document.delete",
    "reference.read",
    "attachment.upload",
    "attachment.read",
    "activity.read",
})

ALLOWED_STATUSES = frozenset({"ok", "failed"})

_APPEND_LOCK = threading.Lock()


class JourneyLedgerError(ValueError):
    """台账拒收（fail-closed）：错误码可被调用方/CLI 稳定识别。"""

    def __init__(self, code: str, detail: str = ""):
        self.code = str(code)
        self.detail = str(detail)
        super().__init__(f"{self.code}: {self.detail}" if self.detail else self.code)


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def canonical_json(value) -> str:
    """稳定序列化：同一语义内容总是得到同一字符串（排序键、紧凑分隔符）。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def payload_digest(payload) -> str:
    return _sha256_bytes(canonical_json(payload if payload is not None else {}).encode("utf-8"))


def file_digest(path) -> str:
    return _sha256_bytes(Path(path).read_bytes())


def resolve_evidence(ledger_path, evidence_path: str) -> Path:
    """相对证据路径按**台账所在目录**解析，便于台账+证据整体搬迁。"""
    raw = Path(str(evidence_path))
    if raw.is_absolute():
        return raw
    base = Path(str(ledger_path)).expanduser()
    parent = base.parent if str(base.parent) else Path(".")
    return (parent / raw).resolve()


# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------


#: 读台账/记录文件时用 ``utf-8-sig``：Windows PowerShell 5.1 的
#: ``Set-Content -Encoding utf8`` 会写 BOM，按纯 utf-8 读会把 BOM 带进首个
#: JSON 值导致误判"记录非法"。BOM 只在文件头，剔除不影响其余字节。
_TEXT_ENCODING = "utf-8-sig"


def read_records(ledger_path) -> list[dict]:
    """严格读取（写路径用）：任何不可解析的行都视为台账损坏并拒写。"""
    path = Path(str(ledger_path)).expanduser()
    if not path.is_file():
        return []
    records: list[dict] = []
    for lineno, raw in enumerate(
            path.read_text(encoding=_TEXT_ENCODING).splitlines(), 1):
        text = raw.strip()
        if not text:
            continue
        try:
            item = json.loads(text)
        except ValueError:
            raise JourneyLedgerError("ledger_corrupt", f"line {lineno}") from None
        if not isinstance(item, dict):
            raise JourneyLedgerError("ledger_corrupt", f"line {lineno}")
        records.append(item)
    return records


def _scan(ledger_path) -> tuple[list[dict], list[dict]]:
    """宽松读取（校验路径用）：坏行作为违规返回，其余照常参与校验。"""
    path = Path(str(ledger_path)).expanduser()
    if not path.is_file():
        return [], [{"id": "", "reason_code": "ledger_missing", "line": 0}]
    records: list[dict] = []
    errors: list[dict] = []
    for lineno, raw in enumerate(
            path.read_text(encoding=_TEXT_ENCODING).splitlines(), 1):
        text = raw.strip()
        if not text:
            continue
        try:
            item = json.loads(text)
        except ValueError:
            errors.append({"id": "", "reason_code": "ledger_line_unparsable", "line": lineno})
            continue
        if not isinstance(item, dict):
            errors.append({"id": "", "reason_code": "ledger_line_unparsable", "line": lineno})
            continue
        records.append(item)
    return records, errors


# ---------------------------------------------------------------------------
# 写入（追加式 + 同 ID 异内容拒收 + 未知副作用 fail-closed）
# ---------------------------------------------------------------------------


def _normalise_effects(record: dict) -> list[str]:
    effects = record.get("effects", [])
    if effects is None:
        effects = []
    if not isinstance(effects, list) or any(not isinstance(e, str) for e in effects):
        raise JourneyLedgerError("effects_invalid")
    return [e.strip() for e in effects]


def default_ledger() -> Path:
    """未指定台账路径时的默认位置（eval/runs 已 gitignore，属运行产物）。"""
    env = (os.environ.get("EVOHARNESS_JOURNEY_LEDGER") or "").strip()
    if env:
        return Path(env).expanduser()
    return Path(__file__).resolve().parent / "runs" / "journey-ledger.jsonl"


def append(record, ledger_path=None) -> dict:
    """追加一条旅程记录。

    返回 ``{"ok", "status": "appended"|"unchanged"|"failed", ...}``；
    同 ID 异内容/异副作用列表抛 ``JourneyLedgerError("record_id_conflict")``，
    且在抛错前不写任何字节。
    """
    path = Path(str(ledger_path or default_ledger())).expanduser()
    if not isinstance(record, dict):
        raise JourneyLedgerError("record_invalid", "record must be an object")
    record = dict(record)

    record_id = str(record.get("id") or "").strip()
    if not record_id:
        raise JourneyLedgerError("record_id_required")
    journey_id = str(record.get("journey_id") or "").strip()
    if not journey_id:
        raise JourneyLedgerError("journey_id_required")
    try:
        step = int(record.get("step"))
    except (TypeError, ValueError):
        raise JourneyLedgerError("step_invalid") from None
    if step < 1:
        raise JourneyLedgerError("step_invalid", str(step))

    effects = _normalise_effects(record)

    payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
    payload_hash = payload_digest(payload)

    evidence_raw = str(record.get("evidence_path") or "").strip()
    if not evidence_raw:
        raise JourneyLedgerError("evidence_path_required")
    evidence_file = resolve_evidence(path, evidence_raw)
    if not evidence_file.is_file():
        raise JourneyLedgerError("evidence_missing", evidence_raw)
    try:
        evidence_hash = file_digest(evidence_file)
    except OSError:
        raise JourneyLedgerError("evidence_unreadable", evidence_raw) from None

    status = str(record.get("status") or "ok").strip() or "ok"
    if status not in ALLOWED_STATUSES:
        raise JourneyLedgerError("status_invalid", status)
    error = str(record.get("error") or "")

    # fail-closed：白名单之外的副作用让整条记录判失败，而不是被忽略。
    unknown = sorted({e for e in effects if e not in ALLOWED_EFFECTS})
    if unknown:
        status = "failed"
        error = "unknown_effect"

    # 冲突判定与追加必须在同一把锁里：并发写同一 ID 时，"先查后写"中间插入
    # 会同时放过两条互相矛盾的内容，静默覆盖正是本模块要禁止的。
    with _APPEND_LOCK:
        prior = None
        for item in read_records(path):
            if str(item.get("id") or "") == record_id:
                prior = item
                break
        if prior is not None:
            prior_effects = [str(e) for e in (prior.get("effects") or [])]
            if (str(prior.get("payload_sha256") or "") != payload_hash
                    or prior_effects != effects):
                # 静默 skipped 会造成证据被悄悄替换/丢弃，这里必须拒收并报错。
                raise JourneyLedgerError("record_id_conflict", record_id)
            return {
                "ok": True,
                "status": "unchanged",
                "written": False,
                "id": record_id,
                "record": prior,
                "ledger": str(path),
                "evidence_changed": str(prior.get("evidence_sha256") or "") != evidence_hash,
            }

        record_out = {
            "schema_version": SCHEMA_VERSION,
            "id": record_id,
            "journey_id": journey_id,
            "step": step,
            "status": status,
            "error": error,
            "evidence_path": evidence_raw,
            "evidence_sha256": evidence_hash,
            "timestamp": str(record.get("timestamp") or now_iso()),
            "payload_sha256": payload_hash,
            "effects": effects,
            "payload": payload,
        }
        line = json.dumps(record_out, ensure_ascii=False, sort_keys=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(line + "\n")
            handle.flush()
    return {
        "ok": status != "failed",
        "status": "appended" if status == "ok" else "failed",
        "written": True,
        "id": record_id,
        "record": record_out,
        "ledger": str(path),
        "unknown_effects": unknown,
    }


# ---------------------------------------------------------------------------
# 校验与汇总
# ---------------------------------------------------------------------------


def verify(ledger_path) -> dict:
    """逐条重算证据哈希与 payload 哈希；不符即违规并列出记录 ID。"""
    path = Path(str(ledger_path)).expanduser()
    records, violations = _scan(path)
    seen: dict[str, dict] = {}

    for item in records:
        record_id = str(item.get("id") or "").strip()
        if not record_id:
            violations.append({"id": "", "reason_code": "record_id_missing"})
            continue
        if record_id in seen:
            previous = seen[record_id]
            same = (str(previous.get("payload_sha256") or "")
                    == str(item.get("payload_sha256") or "")
                    and [str(e) for e in (previous.get("effects") or [])]
                    == [str(e) for e in (item.get("effects") or [])])
            violations.append({
                "id": record_id,
                "reason_code": "duplicate_record" if same else "record_id_conflict",
            })
            continue
        seen[record_id] = item

        stored_payload_hash = str(item.get("payload_sha256") or "")
        actual_payload_hash = payload_digest(
            item.get("payload") if isinstance(item.get("payload"), dict) else {})
        if stored_payload_hash != actual_payload_hash:
            violations.append({"id": record_id, "reason_code": "payload_sha256_mismatch"})

        effects = [str(e) for e in (item.get("effects") or [])]
        if str(item.get("status") or "") != "failed":
            unknown = sorted({e for e in effects if e not in ALLOWED_EFFECTS})
            if unknown:
                violations.append({"id": record_id, "reason_code": "unknown_effect",
                                   "detail": ",".join(unknown)})

        evidence_raw = str(item.get("evidence_path") or "").strip()
        if not evidence_raw:
            violations.append({"id": record_id, "reason_code": "evidence_path_missing"})
            continue
        evidence_file = resolve_evidence(path, evidence_raw)
        if not evidence_file.is_file():
            violations.append({"id": record_id, "reason_code": "evidence_missing",
                               "evidence_path": evidence_raw})
            continue
        try:
            actual = file_digest(evidence_file)
        except OSError:
            violations.append({"id": record_id, "reason_code": "evidence_unreadable",
                               "evidence_path": evidence_raw})
            continue
        expected = str(item.get("evidence_sha256") or "")
        if actual != expected:
            violations.append({
                "id": record_id,
                "reason_code": "evidence_sha256_mismatch",
                "evidence_path": evidence_raw,
                "expected": expected,
                "actual": actual,
            })

    return {
        "ok": not violations,
        "ledger": str(path),
        "checked": len(records),
        "violations": violations,
    }


def report(ledger_path) -> dict:
    """结构化汇总：记录数、步骤顺序、状态/副作用分布、校验结论。"""
    path = Path(str(ledger_path)).expanduser()
    records, parse_errors = _scan(path)
    verification = verify(path)

    status_counts: dict[str, int] = {}
    effect_counts: dict[str, int] = {}
    journeys: dict[str, dict] = {}
    record_ids: list[str] = []

    for item in records:
        record_id = str(item.get("id") or "")
        journey_id = str(item.get("journey_id") or "")
        status = str(item.get("status") or "")
        record_ids.append(record_id)
        status_counts[status] = status_counts.get(status, 0) + 1
        for effect in (item.get("effects") or []):
            key = str(effect)
            effect_counts[key] = effect_counts.get(key, 0) + 1
        entry = journeys.setdefault(journey_id, {
            "journey_id": journey_id,
            "records": 0,
            "steps": [],
            "status_counts": {},
            "record_ids": [],
            "first_timestamp": "",
            "last_timestamp": "",
        })
        entry["records"] += 1
        entry["record_ids"].append(record_id)
        entry["status_counts"][status] = entry["status_counts"].get(status, 0) + 1
        entry["steps"].append({
            "step": int(item.get("step") or 0),
            "id": record_id,
            "status": status,
            "error": str(item.get("error") or ""),
            "effects": [str(e) for e in (item.get("effects") or [])],
            "evidence_sha256": str(item.get("evidence_sha256") or ""),
        })
        timestamp = str(item.get("timestamp") or "")
        if timestamp:
            if not entry["first_timestamp"] or timestamp < entry["first_timestamp"]:
                entry["first_timestamp"] = timestamp
            if not entry["last_timestamp"] or timestamp > entry["last_timestamp"]:
                entry["last_timestamp"] = timestamp

    for entry in journeys.values():
        entry["steps"].sort(key=lambda step: (step["step"], step["id"]))

    duplicate_ids = sorted({rid for rid in record_ids if record_ids.count(rid) > 1})
    unknown_effect_records = sorted({
        str(item.get("id") or "") for item in records
        if str(item.get("error") or "") == "unknown_effect"})

    return {
        "schema_version": SCHEMA_VERSION,
        "ok": bool(verification["ok"]) and not parse_errors,
        "ledger": str(path),
        "generated_at": now_iso(),
        "totals": {
            "records": len(records),
            "journeys": len(journeys),
            "ok": status_counts.get("ok", 0),
            "failed": status_counts.get("failed", 0),
            "unknown_effect": len(unknown_effect_records),
            "unparsable_lines": len(parse_errors),
        },
        "status_counts": status_counts,
        "effect_counts": effect_counts,
        "journeys": [journeys[key] for key in sorted(journeys)],
        "record_ids": record_ids,
        "duplicate_ids": duplicate_ids,
        "unknown_effect_records": unknown_effect_records,
        "parse_errors": parse_errors,
        "verification": verification,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _load_record(args) -> dict:
    if args.record_json:
        raw = args.record_json
    else:
        try:
            raw = Path(args.record).read_text(encoding=_TEXT_ENCODING)
        except OSError:
            raise JourneyLedgerError("record_unreadable", args.record) from None
    try:
        data = json.loads(raw.lstrip("\ufeff"))
    except ValueError:
        raise JourneyLedgerError("record_invalid", "record is not valid JSON") from None
    if not isinstance(data, dict):
        raise JourneyLedgerError("record_invalid", "record must be an object")
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="用户旅程证据台账：追加式 JSONL + 同 ID 异内容拒收 + 副作用 fail-closed")
    sub = parser.add_subparsers(dest="command", required=True)

    append_parser = sub.add_parser("append", help="追加一条旅程记录")
    append_parser.add_argument("--ledger", required=True, help="JSONL 台账路径")
    source = append_parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--record", help="记录 JSON 文件")
    source.add_argument("--record-json", help="记录 JSON 文本")

    verify_parser = sub.add_parser("verify", help="逐条重算证据哈希并报告违规")
    verify_parser.add_argument("--ledger", required=True, help="JSONL 台账路径")

    report_parser = sub.add_parser("report", help="输出结构化 JSON 汇总")
    report_parser.add_argument("--ledger", required=True, help="JSONL 台账路径")
    report_parser.add_argument("--output", help="把汇总写到该 JSON 文件（并打印）")

    args = parser.parse_args(argv)
    try:
        if args.command == "append":
            result = append(_load_record(args), args.ledger)
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0 if result["status"] in {"appended", "unchanged"} else 2
        if args.command == "verify":
            result = verify(args.ledger)
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0 if result["ok"] else 1
        result = report(args.ledger)
        text = json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2)
        if args.output:
            Path(args.output).parent.mkdir(parents=True, exist_ok=True)
            Path(args.output).write_text(text + "\n", encoding="utf-8")
        print(text)
        return 0 if result["ok"] else 1
    except JourneyLedgerError as error:
        print(json.dumps({"ok": False, "error": error.code, "detail": error.detail},
                         ensure_ascii=False, sort_keys=True))
        return 1


if __name__ == "__main__":  # pragma: no cover - CLI 入口
    sys.exit(main())
