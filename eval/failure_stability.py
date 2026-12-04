#!/usr/bin/env python3
"""失败稳定性重测：同一批失败题同配置重复跑，看失败是否复现。

为什么必须先做这个：上一轮发现 W18 里 12 题全部 no-final-marker 的题，重跑竟然
3/3 都给出标记——**失败本身可能是随机的**。针对不稳定的失败沉淀"教训"，
本质是在拟合噪声。只有稳定复现的失败模式才值得反思与修复。

判定（对每道题，2026-10-28 升级为失败率连续值）：
  failRate = 无最终标记的遍数 / 总遍数
  stable      : failRate >= 0.8（容忍 1 次抖动）→ 能力缺陷，值得沉淀教训
  flaky       : 0 < failRate < 0.8            → 随机波动，不得据此改策略
  disappeared : failRate == 0.0               → 原失败未复现，原观测作废
  confidence  : repeats >= 3 才是 high——实测 2 遍判出的 stable 约 25% 在后续批次不复现

用法：python eval/failure_stability.py [--limit 5] [--repeats 3] [--out PATH]
退出码：0 完成；1 存在基础设施故障；2 无数据或参数无效。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from eval.worker_process import WorkerCleanupError, run_worker_process, valid_worker_record
MODEL = os.environ.get("EVOHARNESS_EVAL_MODEL", "raccoon/sn-deepseek-v4-1-flash-1017")
PRED = REPO / "eval" / "runs" / "gaia-w18subset" / "predictions.jsonl"
PRED_FULL = REPO / "eval" / "runs" / "gaia" / "predictions.jsonl"
GAIA_TASKS = REPO / "data" / "GAIA" / "all.json"
GAIA_FILES = REPO / "data" / "GAIA" / "files"

# 判定阈值（2026-10-28 升级，依据实测）：
# 旧版用"复现率 == 1.0 / == 0.0"的二分类，2 遍重复时把 2/2 判 stable；
# 但实测 8 道"2/2 stable"的题再跑一批后有 25% 给出标记 → 2 遍不够。
# 现在：① 用失败率连续值；② stable 容忍 1 次抖动（>=0.8）；
#       ③ 显式标注置信度，<3 遍一律 low。
STABLE_MIN_FAIL_RATE = 0.8
MIN_REPEATS_FOR_CONFIDENCE = 3


def classify_failure(fail_rate: float) -> str:
    """按失败率分类：stable（够高的持续失败）/ flaky（中间带）/ disappeared（未复现）。"""
    if fail_rate <= 0.0:
        return "disappeared"
    if fail_rate >= STABLE_MIN_FAIL_RATE:
        return "stable"
    return "flaky"


def load_candidates(limit: int, source: str = "full") -> list[dict]:
    """取失败题（转成 worker 要的原始字段）。

    source: w18subset（题少，5-7 道）| full（全量 165 题里的失败题，够 10+ 道）
    """
    from eval.run_benchmark import classify_record

    path = PRED_FULL if source == "full" else PRED
    rows = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()]
    # Prediction records omit attachment metadata; they cannot reconstruct a
    # benchmark input. Resolve the original task rather than guessing an image.
    canonical = json.loads(GAIA_TASKS.read_text(encoding="utf-8"))
    if not isinstance(canonical, list):
        raise ValueError("gaia_task_metadata_invalid")
    originals = {str(item.get("task_id")): item for item in canonical}
    picked = []
    for row in rows:
        row["dataset"] = "gaia"
        if row.get("timed_out"):
            continue
        if not row.get("has_final_marker"):
            picked.append(("no-final-marker", row))
            continue
        try:
            if classify_record(row, "gaia") != "correct":
                picked.append(("wrong-answer", row))
        except Exception:  # noqa: BLE001
            continue
    # no-final-marker 优先（反思教训针对的失败类型）
    picked.sort(key=lambda pair: 0 if pair[0] == "no-final-marker" else 1)
    out = []
    for kind, row in picked[:limit]:
        original = originals.get(str(row.get("task_id")))
        if original is None:
            raise ValueError("gaia_task_metadata_missing:" + str(row.get("task_id")))
        attachment = str(original.get("file_name") or "").strip()
        if attachment and not (GAIA_FILES / attachment).is_file():
            raise ValueError("gaia_attachment_missing:" + str(row.get("task_id")))
        item = {**row, **original}
        item["Question"] = original.get("Question") or row.get("question") or ""
        item["Final answer"] = original.get("Final answer") or row.get("gold") or ""
        item["Level"] = original.get("Level") or row.get("level") or ""
        item["_failureKind"] = kind
        out.append(item)
    return out


def run_once(item: dict, workdir: Path, tag: str) -> dict:
    home = workdir / tag / "home"
    cwd = workdir / tag / "cwd"
    home.mkdir(parents=True, exist_ok=True)
    cwd.mkdir(parents=True, exist_ok=True)
    scratch = cwd / "scratch"
    scratch.mkdir()
    item_path = workdir / f"item-{tag}.json"
    out_path = workdir / f"out-{tag}.json"
    item_path.write_text(json.dumps(item, ensure_ascii=False), encoding="utf-8")
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "PYTHONUTF8": "1",
           "MODEL": MODEL, "EVOHARNESS_MODEL": MODEL,
           "EVOHARNESS_BENCHMARK_SCRATCH": str(scratch.resolve()),
           "PYTHONPATH": str(REPO) + os.pathsep + os.environ.get("PYTHONPATH", "")}
    try:
        proc = run_worker_process(
            [sys.executable, "-m", "eval.evolution_experiment", "worker",
             "--item-json", str(item_path), "--dataset", "gaia",
             "--max-turns", "18", "--timeout", "420", "--out", str(out_path)],
            cwd=str(cwd), env=env, out_path=out_path,
            task_id=item.get("task_id") or item.get("id"), timeout=900)
    except subprocess.TimeoutExpired:
        return {"exitCode": 124, "hasFinalMarker": False, "tokens": 0,
                "error": "worker_process_timeout", "infra": True, "stderrTail": ""}
    except (OSError, WorkerCleanupError) as exc:
        return {"exitCode": 125, "hasFinalMarker": False, "tokens": 0,
                "error": "worker_cleanup_failed" if isinstance(exc, WorkerCleanupError) else "worker_launch_failed",
                "infra": True, "stderrTail": ""}
    record = None
    if out_path.is_file():
        try:
            record = json.loads(out_path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            pass
    valid = valid_worker_record(record, item.get("task_id") or item.get("id"))
    if not valid:
        record = {"error": "invalid_worker_output"}
    tokens = record.get("tokens") or {}
    token_count = (tokens.get("input", 0) or 0) + (tokens.get("output", 0) or 0)
    error = str(record.get("error") or "")[:160]
    # provider/配额类错误不是“模型没给出最终标记”的能力失败，不能计入 stable。
    committed_cleanup = bool(getattr(proc, "committed_cleanup", False))
    infra = bool(not valid or (proc.returncode != 0 and not committed_cleanup)
                 or record.get("timed_out") or error)
    return {
        "exitCode": proc.returncode,
        "committedCleanup": committed_cleanup,
        "cleanupVerified": getattr(proc, "cleanup_verified", None),
        "hasFinalMarker": bool(record.get("has_final_marker")),
        "tokens": token_count,
        "error": error,
        "infra": infra,
        "stderrTail": proc.stderr.decode("utf-8", "replace")[-200:] if proc.returncode else "",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--source", default="full",
                        choices=("full", "w18subset"))
    parser.add_argument("--out", default="")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--probe", action="store_true",
                        help="只验证输入产物可读，不调用模型、不重跑 benchmark")
    parser.add_argument("--task-id", default="",
                        help="只重跑指定 task_id（用于 provider 故障后的定点刷新）")
    args = parser.parse_args()
    if args.limit <= 0 or args.repeats <= 0:
        parser.error("--limit and --repeats must be positive")

    if args.probe:
        rows = []
        for path in (PRED_FULL, PRED):
            if path.is_file():
                rows.append({"path": str(path), "lines": len(path.read_text(encoding="utf-8").splitlines())})
        print(json.dumps({"ok": bool(rows), "inputs": rows, "note": "probe-only; no model/network"}, ensure_ascii=False))
        return 0 if rows else 2

    candidates = load_candidates(args.limit, args.source)
    if args.task_id:
        candidates = [item for item in candidates if str(item.get("task_id")) == args.task_id]
        if not candidates:
            # 指定 task 可能不在前 N 个失败题里：扩大候选后重取
            candidates = [
                item for item in load_candidates(200, args.source)
                if str(item.get("task_id")) == args.task_id
            ]
    if not candidates:
        print(json.dumps({"ok": False, "reason": "no-candidates"}, ensure_ascii=False))
        return 2

    per_task = []
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        for index, item in enumerate(candidates):
            runs = []
            for rep in range(args.repeats):
                runs.append(run_once(item, workdir, f"t{index}-r{rep}"))
            valid = [r for r in runs if not r.get("infra")]
            infra_failures = len(runs) - len(valid)
            if valid:
                no_marker = sum(1 for r in valid if not r["hasFinalMarker"])
                fail_rate = no_marker / len(valid)
                status = classify_failure(fail_rate)
            else:
                no_marker = 0
                fail_rate = 0.0
                status = "infra_blocked"
            per_task.append({
                "taskId": item.get("task_id"),
                "questionHead": str(item.get("Question"))[:60],
                "repeats": len(valid),
                "noMarkerCount": no_marker,
                "failRate": round(fail_rate, 3),
                "status": status,
                "confidence": ("high" if len(valid) >= MIN_REPEATS_FOR_CONFIDENCE else "low"),
                "tokens": sum(r["tokens"] for r in valid),
                "errors": [r["error"] for r in runs if r["error"]],
                "infraFailures": infra_failures,
                "runOutcomes": [{key: run.get(key) for key in
                                 ("exitCode", "committedCleanup", "cleanupVerified",
                                  "hasFinalMarker", "tokens", "error", "infra")}
                                for run in runs],
            })

    counts = {"stable": 0, "flaky": 0, "disappeared": 0, "infraBlocked": 0}
    for task in per_task:
        status = "infraBlocked" if task["status"] == "infra_blocked" else task["status"]
        counts[status] = counts.get(status, 0) + 1
    infrastructure_failures = sum(t["infraFailures"] for t in per_task)
    rates = sorted(t["failRate"] for t in per_task if t["repeats"])
    report = {
        "kind": "failure-stability",
        "model": MODEL,
        "source": args.source,
        "repeats": args.repeats,
        "tasks": len(per_task),
        "statusCounts": counts,
        "failRateDistribution": {
            "min": rates[0] if rates else None,
            "median": rates[len(rates) // 2] if rates else None,
            "max": rates[-1] if rates else None,
        },
        "ok": infrastructure_failures == 0,
        "infraBlocked": counts.get("infraBlocked", 0),
        "confidence": ("high" if all(t["repeats"] >= MIN_REPEATS_FOR_CONFIDENCE
                                      for t in per_task) and not infrastructure_failures else "low"),
        "thresholds": {"stableMinFailRate": STABLE_MIN_FAIL_RATE,
                       "minRepeatsForConfidence": MIN_REPEATS_FOR_CONFIDENCE},
        "tokens": sum(t["tokens"] for t in per_task),
        "conclusion": ("只有 stable 类失败值得沉淀教训；flaky 不得据此改策略；"
                       "disappeared 说明原观测作废。"
                       f"repeats<{MIN_REPEATS_FOR_CONFIDENCE} 时判定置信度为 low——"
                       "实测 2 遍判出的 stable 有约 25% 在后续批次不复现"),
        "perTask": per_task,
    }
    out = Path(args.out) if args.out else REPO / "eval" / "runs" / "failure-stability.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(json.dumps({k: report[k] for k in
                          ("model", "source", "repeats", "tasks", "statusCounts",
                           "failRateDistribution", "confidence", "tokens", "conclusion")},
                         ensure_ascii=False, indent=2))
        for task in per_task:
            print(f"  {str(task['taskId'])[:8]} {task['status']:12s} "
                  f"noMarker={task['noMarkerCount']}/{task['repeats']} "
                  f"tokens={task['tokens']} infra={task['infraFailures']}")
        print(f"-> {out}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
