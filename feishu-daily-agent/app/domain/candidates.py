"""Assess untrusted message text before classification or work extraction."""
from dataclasses import dataclass
import json
from typing import Literal

from app.core.config import get_settings
from app.llm import service
from app.llm.prompts import ASSESS_TEMPLATE, prompt_version
from app.models import ReplyDecision


@dataclass(frozen=True)
class Assessment:
    decision: Literal["accept", "stop", "ignore"]
    strength: str
    rule_id: str
    reason: str
    evidence: str
    unavailable: bool = False


def enabled() -> bool:
    settings = get_settings()
    return settings.assessment_enabled and settings.assessment_mode != "off"


def assess(text: str, strength: str, *, evaluate=None) -> Assessment:
    """The model supplies facts. Only the local policy decides what they permit."""
    if strength not in {"explicit", "inferred"}:
        return Assessment("ignore", strength, "gate", "未准入", "")
    try:
        result = (evaluate(text) if evaluate else service._call_model(
            "assessment", ASSESS_TEMPLATE.replace("{text}", json.dumps(text, ensure_ascii=False))
        ))
        facts = {"relevant": "与本项目或知识库无关，可能是日常寒暄",
                 "action": "没有明确行动诉求", "clear": "方向待确认"}
        quote = result["evidence"]
        if (not isinstance(quote, str) or not quote.strip() or quote not in text
                or any(type(result[key]) is not bool for key in facts)):
            raise ValueError("invalid assessment")
    except Exception:
        return Assessment("stop", strength, "assessment_unavailable", "无法验证研判结果", "", True)
    for key, reason in facts.items():
        if not result[key]:
            return Assessment("ignore", strength, key, f"{reason}「{quote}」", quote)
    return Assessment("accept", strength, "all_facts", f"项目诉求明确「{quote}」", quote)


def record(session, message, result: Assessment) -> None:
    settings = get_settings()
    session.add(ReplyDecision(
        tenant=message.tenant, message_id=message.message_id, shadow=True,
        decision="assessment_" + result.decision,
        reason_codes=json.dumps([result.rule_id, result.strength, result.reason,
                                 settings.assessment_mode], ensure_ascii=False),
        policy_version=settings.policy_version,
        model_version=settings.assessment_model or settings.llm_model,
        prompt_version=prompt_version("assessment"),
    ))
    message.handled = True
    session.flush()
