import json
import pytest
from sqlalchemy import select, create_engine
from sqlalchemy.orm import Session

from zale.channels.github import GithubEvent
from zale.models import Base, Task, TaskEvent, InboxEvent
from zale.work.models import TaskThread
from zale.work.event_sources import github_event, validate_message_event


@pytest.mark.parametrize("conclusion", ["success", "failure"])
def test_subscription_close_and_replay(conclusion, monkeypatch):
    monkeypatch.setenv("ZALE_WORK_SUBSCRIPTION_ENABLED", "1")
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        def send(kind, **raw):
            return github_event(session, GithubEvent(kind, "a/b", 2, raw=dict(id=1, **raw)),
                                tenant="t", org="o", space="s")

        task = Task(tenant="t", org_id="o", space_id="s", task_key="key", title="test", action="inspect",
                    chat_id="chat", status="running")
        session.add(task)
        session.flush()
        assert send("pr_comment") is None
        assert session.scalar(select(InboxEvent)).event_type == "github_unbound"
        sub = TaskThread(tenant="t", task_id=task.id, thread_key="github:a/b:pr:2")
        session.add(sub)
        event = send("check_run", status="completed", conclusion=conclusion)
        assert event.event_type == "ci_finished" and event.task_id == task.id
        assert send("check_run", status="completed", conclusion=conclusion).id == event.id
        payload = json.loads(event.payload_json)["payload"]
        assert payload["conclusion"] == conclusion
        assert not validate_message_event(session, task, event.source_key, payload)
        send("pr_closed", merged=True)
        send("pr_closed", merged=True)
        assert task.status == "running"
        assert session.scalars(select(TaskEvent)).one().event_type == "delivery_closed"
        session.delete(sub)
        assert validate_message_event(session, task, event.source_key, payload) == "inbox_source_revoked"
