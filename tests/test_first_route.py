import json
from copy import deepcopy

import pytest

from zale.knowledge.first_route import Experiment, replay, vote

ROWS = [
    {"name": "inspect", "description": "查询数据"},
    {"name": "notify", "description": "查询和通知"},
]
SPEC = {
    "index": {"skills": ROWS},
    "identity": "member-a",
    "evidence": {"inspect": "查看表格", "notify": "发送通知"},
    "cases": [
        {"id": "a", "request": "汇总", "expected": "inspect"},
        {"id": "b", "request": "发送", "expected": "notify"},
        {"id": "c", "request": "明细", "expected": "inspect"},
    ],
}


def call(tool, **args):
    return {"id": "1", "function": {"name": tool, "arguments": json.dumps(args)}}


class Model:
    def __init__(self):
        self.config = {"model": "stub"}

    leak = False
    fail = False
    regression = False
    count = 0

    def complete(self, messages, tools):
        self.count += 1
        system = messages[0]["content"]
        assert "expected" not in system and "hypothesis" not in system
        request = messages[-1]["content"]
        changed = "表格" in system
        if changed and request == "明细" and self.fail:
            raise RuntimeError("endpoint unavailable")
        wrong = (not changed and request == "汇总") or (
            changed and request == "明细" and self.regression
        )
        name = "notify" if wrong or request == "发送" else "inspect"
        return {"tool_calls": [call("skill", skill_name=name), call("unsupported")]}

    def ask(self, instruction, context):
        if "edits" in context:
            return {"pair": context["pair"], "approved": True, "reason": "有能力依据"}
        if "direction" in context:
            return {
                "edits": {"notify" if self.leak else "inspect": "在会话展示汇总表格"}
            }
        self.clues = context["clues"]
        return {"hypothesis": "共享查询步骤", "direction": "按交付物划分"}


def test_freeze_small_full_and_feedback(tmp_path):
    model = Model()
    spec = deepcopy(SPEC)
    exp = Experiment(model, spec, tmp_path)
    spec["cases"][0]["expected"] = "notify"
    report = exp.optimize("a", ["b"], ["inspect"])
    assert report["eligible"] and report["fixed"] == ["a"] and model.count == 18
    assert not model.clues and ROWS[0]["description"] == "查询数据"
    model.regression = True
    next_exp = Experiment(model, SPEC, tmp_path)
    result = next_exp.optimize("a", ["b"], ["inspect"])
    assert not result["eligible"] and result["lost"] == ["c"]
    assert model.clues[0]["direction"] == "按交付物划分"
    assert not Experiment(model, dict(SPEC, identity="other"), tmp_path).history(
        report["pair"]
    )
    assert not list(tmp_path.glob("**/SKILL.md"))


def test_regression_gate_and_scope(tmp_path):
    model = Model()
    model.leak = True
    assert (
        Experiment(model, SPEC, tmp_path).optimize("a", ["b"], ["inspect"])["feedback"]
        == "invalid_edit_scope"
    )
    model.leak = False
    model.fail = True
    result = Experiment(model, SPEC, tmp_path).optimize("a", ["b"], ["inspect"])
    assert result["feedback"] == "candidate_infrastructure"
    assert result["candidate_summary"]["errors"] == 3 and not result["eligible"]


@pytest.mark.parametrize(
    "tool,outcome",
    [
        ("search", "round_limit"),
        ("unknown", "infrastructure"),
        ("skill", "invalid_arguments"),
        ("none", "direct_reply"),
    ],
)
def test_miss_vs_infrastructure(tool, outcome):
    class Stub:
        def complete(self, messages, tools):
            return {"tool_calls": [] if tool == "none" else [call(tool, query="查询")]}

    assert replay(Stub(), ROWS, SPEC["cases"][0])["outcome"] == outcome


def test_first_route_after_lookup_and_no_plurality():
    class Stub:
        def complete(self, messages, tools):
            if messages[-1]["role"] == "user":
                return {"tool_calls": [call("describe", name="notify")]}
            assert "notify" in messages[-1]["content"]
            return {
                "tool_calls": [
                    call("skill", skill_name="inspect"),
                    call("skill", skill_name="notify"),
                ]
            }

    assert replay(Stub(), ROWS, SPEC["cases"][0])["route"] == "inspect"
    assert not vote(
        [{"route": i, "outcome": "selected"} for i in ["a", "b", "c"]], "a"
    )["hit"]
