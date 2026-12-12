import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from zale.models import Base, Message, Task
from zale.work.intake_binding import WorkBindingError, resolve_work_binding
from zale.work.models import TaskThread
from zale.work.service import extract_and_upsert


def test_subscription_priority_and_scope(monkeypatch):
    monkeypatch.setenv("ZALE_WORK_SUBSCRIPTION_ENABLED", "1")
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    scope = SimpleNamespace(tenant="t", org_ref="o", space_ref="s", owner="a")
    with Session(engine) as session:
        msg = Message(tenant="t", chat_id="c", thread_key="c:m", message_id="m")
        task, = extract_and_upsert(session, msg, payload={"tasks": [{"action": "test"}]}, default_owner="a")
        assert session.scalar(select(TaskThread)).thread_key == "c:m"
        task.org_id, task.space_id, task.acceptance_json = "o", "s", '["review"]'
        other = Task(tenant="t", chat_id="c", owner="a", task_key="other", title="other",
                     action="other", org_id="o", space_id="s", acceptance_json='["review"]',
                     source_message_ids=json.dumps(["m"]))
        session.add(other)
        session.flush()
        query = {"message_id": "next", "thread_key": "c:m"}
        assert resolve_work_binding(session, query, scope)["task_id"] == task.id
        session.add(TaskThread(task_id=other.id, tenant="t", thread_key="c:m", role="context"))
        assert resolve_work_binding(session, query, scope)["context_task_ids"] == [other.id]
        other.space_id = "other"
        assert not resolve_work_binding(session, query, scope)["context_task_ids"]
        monkeypatch.setenv("ZALE_WORK_SUBSCRIPTION_ENABLED", "0")
        assert resolve_work_binding(session, {"message_id": "m"}, scope)["task_id"] == task.id
        other.space_id = "s"
        with pytest.raises(WorkBindingError, match="ambiguous"):
            resolve_work_binding(session, {"message_id": "m"}, scope)


def test_completion_is_not_broadcast_to_other_group_topics(monkeypatch):
    from zale.work.service import apply_completion_signal
    monkeypatch.setenv("ZALE_WORK_SUBSCRIPTION_ENABLED", "1")
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        tasks = []
        for key in ("c:one", "c:two"):
            msg = Message(tenant="t", chat_id="c", thread_key=key, message_id=key)
            tasks += extract_and_upsert(session, msg, payload={"tasks": [{"action": "act"}]}, default_owner="a")
        reply = Message(tenant="t", chat_id="c", thread_key="c:one", message_id="reply", content_text="已完成")
        assert apply_completion_signal(session, reply) == [tasks[0]]
        assert tasks[1].status != "done"


def test_upgrade_from_19_keeps_native_thread_ids():
    from sqlalchemy import inspect, text
    from zale.migrations import MigrationContext, migrate

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Message(tenant="t", chat_id="c", message_id="legacy", thread_id="native",
                            create_time=1, sender_id="owner"))
        session.commit()
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE messages DROP COLUMN thread_key"))
        conn.execute(text("DROP TABLE task_threads"))
        conn.execute(text("INSERT INTO system_state (key, value, updated_at) VALUES ('schema_version', '19', CURRENT_TIMESTAMP)"))
    report = migrate(engine, context=MigrationContext())
    assert report["ok"] and report["fromVersion"] == 19 and report["toVersion"] >= 20
    assert {"thread_id", "thread_key"} <= {c["name"] for c in inspect(engine).get_columns("messages")}
    assert inspect(engine).has_table("task_threads")
    with Session(engine) as session:
        legacy = session.scalars(select(Message)).one()
        assert legacy.thread_id == "native" and legacy.thread_key == ""
