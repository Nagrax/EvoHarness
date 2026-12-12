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


@pytest.mark.parametrize("chat_type,mentions", [("p2p", []), ("group", ["ou_bot"])])
def test_direct_address_is_not_assessed(source, approval_mode, monkeypatch, chat_type, mentions):
    monkeypatch.setattr(approval_mode, "assessment_enabled", True)
    monkeypatch.setattr(approval_mode, "assessment_mode", "auto")

    def model(purpose, prompt):
        assert purpose != "assessment", "a direct address must not be assessed"
        return None

    monkeypatch.setattr(candidates.service, "_call_model", model)
    msg = incoming("请问年假怎么申请？", "direct", chat_type=chat_type, mentions=mentions)
    with session_scope() as session:
        assert admission.admit(session, msg).strength == "explicit"
        assert reply_engine.process_incoming(session, msg, source=source) is not None
        assert session.scalar(select(ReplyDecision).where(ReplyDecision.shadow.is_(True))) is None


def test_scope_is_part_of_the_assessment_prompt_and_its_version(monkeypatch, settings):
    version = prompts.prompt_version("assessment")
    prompt = prompts.assessment_prompt("请问年假怎么申请？")
    assert prompts.DEFAULT_ASSESSMENT_SCOPE in prompt and "{scope}" not in prompt
    monkeypatch.setattr(settings, "assessment_scope", "企业行政与人事制度答疑")
    assert "本助手的服务范围：企业行政与人事制度答疑" in prompts.assessment_prompt("请问年假怎么申请？")
    assert prompts.prompt_version("assessment") != version


@pytest.mark.parametrize("invalid", [{"action": "true"}, {"evidence": "invented"}, {"clear": 1}])
def test_invalid_facts_stop(invalid):
    assert candidates.assess("请求", "explicit", evaluate=lambda t: {**facts(t), **invalid}).unavailable


@pytest.mark.parametrize("mode", ["observe", "auto"])
def test_commands_run_before_the_assessment(source, approval_mode, monkeypatch, mode):
    import json
    from types import SimpleNamespace

    from app.handlers import events
    from app.models import Outbox

    monkeypatch.setattr(approval_mode, "assessment_enabled", True)
    monkeypatch.setattr(approval_mode, "assessment_mode", mode)
    assessed = []

    def model(purpose, prompt):
        assessed.append(purpose)
        return {"relevant": False, "action": False, "clear": False, "evidence": "今晚"}

    monkeypatch.setattr(candidates.service, "_call_model", model)
    # Run the background step inline so the assertion sees the final state.
    monkeypatch.setattr(events, "_executor", SimpleNamespace(submit=lambda fn, *args: fn(*args)))

    def event(text, mid):
        message = SimpleNamespace(message_id=mid, chat_id="oc_1", chat_type="group", message_type="text",
                                  content=json.dumps({"text": text}, ensure_ascii=False), create_time="1",
                                  mentions=[], thread_id="", root_id="")
        sender = SimpleNamespace(sender_id=SimpleNamespace(open_id="ou_owner"), sender_type="user", name="")
        return SimpleNamespace(event=SimpleNamespace(message=message, sender=sender),
                               header=SimpleNamespace(event_id=f"ev-{mid}"))

    events.handle_message_event(event("验证 #999999", "om_command"))
    assert assessed == []
    with session_scope() as session:
        notice = session.query(Outbox).filter(Outbox.kind == "notice").one()
        assert "验证失败" in json.loads(notice.payload_json)["text"]
        assert session.scalar(select(ReplyDecision).where(ReplyDecision.message_id == "om_command")) is None

    events.handle_message_event(event("今晚吃啥", "om_chat"))
    assert assessed == ["assessment"]
    with session_scope() as session:
        decision = session.scalar(select(ReplyDecision).where(ReplyDecision.message_id == "om_chat"))
        assert decision.decision == "assessment_ignore"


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


def test_history_replay_judges_only_unmentioned_group_text(tmp_path, monkeypatch):
    import sqlite3
    from types import SimpleNamespace
    from app.llm import client as llm_client
    from scripts import replay_assessment

    db = tmp_path / "history.db"
    with sqlite3.connect(db) as conn:
        conn.executescript("""
            CREATE TABLE sources (tenant, id, source_type);
            INSERT INTO sources VALUES ('default', 1, 'group'), ('default', 2, 'p2p');
            CREATE TABLE messages (id INTEGER PRIMARY KEY, tenant, source_id, message_id, content_text,
                                   msg_type, is_from_bot, is_mention);
            CREATE TABLE reply_drafts (id INTEGER PRIMARY KEY, message_id);
            CREATE TABLE review_logs (draft_id, action, target_type);
        """)
        rows = [(1, "m_question", "请问年假怎么申请？", 0, 0), (1, "m_chat", "今晚吃啥", 0, 0),
                (1, "m_command", "验证 #12", 0, 0), (1, "m_mention", "今晚吃啥", 0, 1),
                (1, "m_bot", "请问年假怎么申请？", 1, 0), (2, "m_private", "请问年假怎么申请？", 0, 0)]
        conn.executemany("INSERT INTO messages (tenant, source_id, message_id, content_text, msg_type, is_from_bot,"
                         " is_mention) VALUES ('default', ?, ?, ?, 'text', ?, ?)", rows)
        conn.execute("INSERT INTO reply_drafts VALUES (1, 'm_question')")
        conn.execute("INSERT INTO review_logs VALUES (1, 'approve', 'draft')")

    rows = replay_assessment.load(db)
    assert [row["message_id"] for row in rows] == ["m_question", "m_chat"]
    assert rows[0]["approved"] and not rows[1]["approved"]

    def model(purpose, prompt):
        asked = "请问年假怎么申请？" in prompt
        return {"relevant": asked, "action": asked, "clear": asked, "evidence": "年假" if asked else "今晚"}

    monkeypatch.setattr(candidates.service, "_call_model", model)
    report = replay_assessment.summarize(replay_assessment.replay(rows, workers=1))
    assert report["approved"] == {"accept": 1, "ignore": 0, "stop": 0, "total": 1}
    assert report["all"] == {"accept": 1, "ignore": 1, "stop": 0, "total": 2}
    assert report["passed"]

    monkeypatch.setattr(candidates.service, "_call_model", lambda purpose, prompt: None)
    report = replay_assessment.summarize(replay_assessment.replay(rows, workers=1))
    assert report["all"]["stop"] == 2 and not report["passed"]

    def refused(*args, **kwargs):
        raise ConnectionError("credential details must stay out of the report")

    monkeypatch.setattr(llm_client, "get_llm_client", lambda: SimpleNamespace(chat=SimpleNamespace(
        completions=SimpleNamespace(create=refused))))
    assert replay_assessment.preflight() == "模型调用失败：ConnectionError，状态 -"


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
