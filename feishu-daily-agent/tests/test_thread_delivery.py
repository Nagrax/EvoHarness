import json

import pytest
from sqlalchemy import select

from app.core.database import session_scope
from app.domain import candidates
from app.handlers.events import persist_event
from app.models import InboxEvent, Task
from app.services.reply_engine import process_incoming
from tests.helpers import incoming
from tests.test_work_event_bridge import setup_work
from zale.models import TaskEvent
from zale.work.models import TaskThread


@pytest.mark.parametrize("role", ["own", "context"])
def test_subscription_skips_assessment_and_preserves_task(source, approval_mode, monkeypatch, role):
    monkeypatch.setenv("ZALE_WORK_SUBSCRIPTION_ENABLED", "1")
    monkeypatch.setattr(approval_mode, "assessment_enabled", True)
    monkeypatch.setattr(approval_mode, "assessment_mode", "auto")
    monkeypatch.setattr(candidates, "assess", lambda *a: pytest.fail("assessment called"))
    ident = setup_work(source, approval_mode)[0]
    with session_scope() as session:
        task = session.get(Task, ident)
        before = task.status
        session.add(TaskThread(tenant=task.tenant, task_id=ident, thread_key="oc_1:root", role=role))
    msg = incoming("补充资料", "m2", chat_type="group")
    msg.root_id = "root"
    assert persist_event(msg)[2]
    with session_scope() as session:
        assert process_incoming(session, msg) is None
        session.flush()
        assert session.get(Task, ident).status == before
        work = session.scalar(select(InboxEvent).where(InboxEvent.task_id == ident))
        if role == "own":
            assert json.loads(work.payload_json)["payload"]["bypass_assessment"]
        else:
            assert work is None
            assert session.scalar(select(TaskEvent).where(TaskEvent.event_type == "thread_context"))


def test_unavailable_records_bound_task_only(source, approval_mode, monkeypatch):
    monkeypatch.setattr(approval_mode, "assessment_enabled", True)
    ident = setup_work(source, approval_mode)[0]
    msg = incoming("项目进度？", "unavailable", chat_type="group")
    assert persist_event(msg)[2]
    with session_scope() as session:
        process_incoming(session, msg)
        audit = session.scalars(select(TaskEvent).where(TaskEvent.event_type == "assessment_unavailable")).one()
        assert audit.task_id == ident
        assert not session.scalar(select(InboxEvent).where(InboxEvent.task_id == ident))


def test_exact_origin_subscribes_and_next_reply_bypasses_model(source, approval_mode, monkeypatch):
    monkeypatch.setenv("ZALE_WORK_SUBSCRIPTION_ENABLED", "1")
    ident = setup_work(source, approval_mode)[0]
    with session_scope() as session:
        session.get(Task, ident).source_message_ids = '["root"]'
    assert persist_event(incoming("原消息", "root", chat_type="group"))[0]
    monkeypatch.setattr(approval_mode, "assessment_enabled", True)
    monkeypatch.setattr(approval_mode, "assessment_mode", "auto")
    monkeypatch.setattr(candidates, "assess", lambda *a: pytest.fail("assessment called"))
    follow = incoming("补充", "follow", chat_type="group")
    follow.root_id = "root"
    with session_scope() as session:
        process_incoming(session, follow)
        work = list(session.scalars(select(InboxEvent).where(InboxEvent.task_id == ident)))
        assert len(work) == 2
        assert json.loads(work[-1].payload_json)["payload"]["bypass_assessment"]
