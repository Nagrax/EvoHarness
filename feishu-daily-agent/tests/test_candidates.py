import pytest
from sqlalchemy import select

from app.core.database import session_scope
from app.domain import admission, candidates
from app.handlers.events import persist_event, replay_recent_questions
from app.llm import prompts
from app.models import ReplyDecision, ReplyDraft, Task, InboxEvent
from app.services import reply_engine
from tests.helpers import incoming


def facts(text):
    return dict(relevant=True, action=True, clear=True, evidence=text[:5])


@pytest.mark.parametrize("key", ["relevant", "action", "clear"])
def test_independent_facts(key):
    text = "请讲讲本课程第四课？"
    result = candidates.assess(text, "explicit", evaluate=facts)
    assert result.decision == "accept" and result.evidence in text
    result = candidates.assess(text, "inferred", evaluate=lambda t: {**facts(t), key: False})
    assert result.decision == "ignore" and result.rule_id == key
    if key == "relevant":
        assert "日常寒暄" in result.reason


@pytest.mark.parametrize("invalid", [{"action": "true"}, {"evidence": "invented"}, {"clear": 1}])
def test_invalid_facts_stop(invalid):
    assert candidates.assess("请求", "explicit", evaluate=lambda t: {**facts(t), **invalid}).unavailable


@pytest.mark.parametrize("mode,failed", [("observe", False), ("auto", True), ("auto", False)])
def test_realtime_and_replay(source, approval_mode, monkeypatch, mode, failed):
    monkeypatch.setattr(approval_mode, "assessment_enabled", True)
    monkeypatch.setattr(approval_mode, "assessment_mode", mode)
    msg = incoming("请讲讲本课程第四课？", "request", chat_type="group")
    calls = []

    def model(purpose, prompt):
        if purpose == "assessment":
            calls.append(purpose)
            if failed:
                raise RuntimeError("offline")
            return facts(msg.text)
        return None

    monkeypatch.setattr(candidates.service, "_call_model", model)
    assert persist_event(msg, event_id="ev")[2]
    assert not calls
    with session_scope() as session:
        assert admission.admit(session, msg).strength == "inferred"
        msg.mention_ids = ["ou_bot"]
        assert admission.admit(session, msg).strength == "explicit"
        msg.mention_ids = []
        reply_engine.process_incoming(session, msg)
        reply_engine.process_incoming(session, msg)
        decision = session.scalar(select(ReplyDecision))
        if failed or mode == "observe":
            assert decision.decision == ("assessment_stop" if failed else "assessment_accept")
            assert not session.scalar(select(ReplyDraft))
            assert not session.scalar(select(Task))
            assert not session.scalar(select(InboxEvent).where(InboxEvent.task_id > 0))
        else:
            assert session.scalar(select(ReplyDraft))
    replay_recent_questions()
    assert calls == ["assessment"]


def test_version_follows_template(monkeypatch):
    old = prompts.prompt_version("classify")
    assert prompts.prompt_version("classify") == old
    monkeypatch.setattr(prompts, "CLASSIFY_TEMPLATE", prompts.CLASSIFY_TEMPLATE + "新")
    assert prompts.prompt_version("classify") != old


def test_read_only_observation_requires_a_complete_labelled_week(tmp_path):
    from datetime import datetime, timedelta
    import sqlite3
    from scripts.probe_assessment import audit

    db = tmp_path / "audit.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE sources (tenant, id, chat_id, source_type);
        INSERT INTO sources VALUES ('tenant', 1, 'chat', 'group');
        CREATE TABLE messages (tenant, source_id, chat_id, message_id);
        CREATE TABLE reply_decisions (id INTEGER PRIMARY KEY, tenant, message_id, created_at, decision, shadow,
                                      prompt_version, model_version, policy_version, reason_codes);
    """)
    for i in range(10):
        conn.execute("INSERT INTO messages VALUES ('tenant',1,'chat',?)", (str(i),))
        conn.execute("""INSERT INTO reply_decisions VALUES (NULL,'tenant',?,'2026-01-03','assessment_accept',
                        1,'p','m','v','[1,2,3,"observe"]')""", (str(i),))
    conn.commit()
    conn.close()
    start = datetime(2026, 1, 1)
    labels = {str(i): i > 0 for i in range(10)}

    def score(days=7):
        return audit(db, "tenant", "chat", labels, start, start + timedelta(days=days))

    assert not score(6)["passed"]
    assert score()["passed"] and score()["false_accept_rate"] == 0.1
    labels["1"] = False
    assert not score()["passed"]
    del labels["0"]
    assert score()["false_accept_rate"] is None
