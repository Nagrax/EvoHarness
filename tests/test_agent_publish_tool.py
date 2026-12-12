from zale.work.agent_adapter import ToolExecutor
from zale.work.executor import CODING_TOOLS
from zale.workflows.code_fix import RemoteCredentialsMissing


def test_tool_requires_an_independent_grant(tmp_path):
    assert "publish_pr" not in CODING_TOOLS
    tool = ToolExecutor(tmp_path, CODING_TOOLS, None, None, pre_check=lambda: None)
    assert not tool.run("publish_pr", {}).ok
    tool = ToolExecutor(tmp_path, {"publish_pr"}, None, None, pre_check=lambda: None)
    assert not tool.run("publish_pr", {}).ok
    tool.publish_pr = lambda: {"number": 3}
    assert not tool.run("publish_pr", {"target": "other/repo"}).ok
    assert tool.run("publish_pr", {}).ok
    tool.run_trigger = "event"
    assert not tool.run("publish_pr", {}).ok
    tool.run_trigger = "human"

    def missing():
        raise RemoteCredentialsMissing()

    tool.publish_pr = missing
    assert tool.run("publish_pr", {}).detail == "blocked_credentials_missing"


def test_executor_waits_for_authorization_on_missing_credentials(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from zale.governance.authorization import approve
    from zale.models import Base, Task
    from zale.work import execution, executor
    from zale.work.github_delivery import GithubDelivery, workspace_payload
    from zale.work.models import ExecutionRun
    from zale.workflows.github_publish import delivery_digest

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    delivery = GithubDelivery("a/b", "1" * 40)

    def valid(*args):
        return True

    with factory.begin() as session:
        task = Task(tenant="t", org_id="o", space_id="s", owner="a", title="test", task_key="k",
                    chat_id="c", goal="review", action="inspect", workflow_kind="delegated_delivery",
                    acceptance_json='["verify"]', status="queued")
        session.add(task)
        session.flush()
        run = execution.request_run(session, task_id=task.id, context={"trigger": "human"},
                                    actor_id="worker", output_root=tmp_path, idempotency_key="once",
                                    validate_context=valid)
        work = tmp_path / ("run-" + run.id[:12])
        work.mkdir()
        (work / "delivery.patch").write_bytes(b"diff")
        (work / "delivery.md").write_bytes(b"report")
        approve(session, "owner", target_type="github_delivery", target_id=str(task.id),
                org_id="o", actions={"publish_pr"}, target_revision=task.revision,
                payload_hash=delivery_digest(workspace_payload(work, "a/b"), delivery.base), grantee_id="worker")

    class Adapter:
        github_delivery = delivery

        def execute(self, root, context, tools, guard):
            assert "publish_pr" in tools
            return executor.AdapterResult(ok=False, error="blocked_credentials_missing")

    with factory() as session:
        result = executor.execute_run(session, run.id, adapter=Adapter(), worker="test", heartbeat=False,
                                      session_factory=factory, validate_context=valid)
        assert result["run_state"] == "waiting_authorization"
    with factory() as session:
        assert session.get(Task, task.id).waiting_reason == "blocked_credentials_missing"
        assert session.get(ExecutionRun, run.id).state == "waiting_authorization"
