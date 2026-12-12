"""Real commits and a local git remote. No external account or network."""
from datetime import timedelta
import json
import os
import subprocess

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from zale.clock import utcnow
from zale.governance import authorization
from zale.models import Base, Task, TaskEvent
from zale.work.github_delivery import GithubDelivery, workspace_payload
from zale.work.models import Artifact, ExecutionRun, TaskThread
from zale.workflows.code_fix import RemoteCredentialsMissing
from zale.workflows.github_publish import AgentCLI, GithubPublishPort, delivery_digest


class LocalGithub:
    name = "agent"

    def __init__(self, root):
        self.repo = root / "remote"
        self.repo.mkdir()
        self.prs = []
        self.run("git", "init", "--quiet")
        (self.repo / "a.txt").write_bytes(b"old\n")
        self.run("git", "add", "a.txt")
        self.run("git", "commit", "-m", "base")
        self.base = self.run("git", "rev-parse", "HEAD")
        (root / "delivery.patch").write_bytes(b"--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-old\n+new\n")
        (root / "delivery.md").write_bytes(b"Approved report")

    def run(self, cmd, *args, cwd=None, text=None):
        if cmd == "git":
            args = [str(self.repo) if arg == "https://github.com/a/b.git" else arg for arg in args]
            return subprocess.run(["git", "-c", "user.name=agent", "-c", "user.email=a@example.com",
                                   "-c", "core.autocrlf=false", *args], cwd=cwd or self.repo,
                                  env=dict({k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "TEMP", "TMP") if k in os.environ},
                                           GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                                           GIT_ALLOW_PROTOCOL="file"),
                                  input=text.encode() if text else None, check=True, capture_output=True).stdout.decode().strip()
        assert cmd == "gh"
        if args[:2] == ("pr", "list"):
            return json.dumps(self.prs)
        assert args[:2] == ("pr", "create") and "--draft" in args
        assert text == "Approved report"
        head = self.run("git", "rev-parse", args[args.index("--head") + 1])
        self.prs.append(dict(number=3, url="https://github.com/a/b/pull/3", headRefOid=head,
                             author=dict(login=self.name)))

    def api(self, endpoint):
        sha = endpoint.split("/")[-1]
        assert self.run("git", "show", sha + ":a.txt") == "new"
        return {"commit": {"tree": {"sha": self.run("git", "rev-parse", sha + "^{tree}")}},
                "parents": [{"sha": self.base}]}


def test_missing_credentials_and_tampering(monkeypatch, tmp_path):
    cli = LocalGithub(tmp_path)
    monkeypatch.setenv("GH_AGENT_CONFIG_DIR", str(tmp_path / "absent"))
    monkeypatch.setenv("GH_TOKEN", "must-not-inherit")
    payload = workspace_payload(tmp_path, "a/b")
    port = GithubPublishPort(base=cli.base, task_key="test")
    with pytest.raises(RemoteCredentialsMissing, match="blocked_credentials_missing"):
        port.publish(payload)
    payload.diff_text += "changed"
    with pytest.raises(ValueError, match="approval_not_bound"):
        port.publish(payload)


def test_approved_draft_retry_receipt_and_revocation(tmp_path):
    cli = LocalGithub(tmp_path)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    delivery = GithubDelivery("a/b", cli.base)
    with factory.begin() as session:
        task = Task(tenant="t", org_id="o", space_id="s", title="test", task_key="k", chat_id="c",
                    action="inspect", workflow_kind="delegated_delivery", status="running")
        session.add(task)
        session.flush()
        run = ExecutionRun(id="run", task_id=task.id, tenant="t", actor_id="worker", task_revision=task.revision,
                           idempotency_key="once", context_json="{}", context_hash="hash", generation=1,
                           output_root=str(tmp_path), state="running", lease_until=utcnow()+timedelta(minutes=5))
        session.add(run)
        scope = dict(run_id="run", work_item_id=task.id)
        assert not delivery.allowed(session, run, task, tmp_path)
        digest = delivery_digest(workspace_payload(tmp_path, "a/b"), cli.base)
        authorization.approve(session, "owner", target_type="github_delivery", target_id=str(task.id),
                              org_id="o", actions={"publish_pr"}, target_revision=task.revision,
                              payload_hash=digest, grantee_id="worker")
        assert delivery.allowed(session, run, task, tmp_path)

    def publish():
        return delivery.publish(factory, scope, tmp_path, 1, lambda: None, cli=cli)

    assert publish() == publish()
    assert len(cli.prs) == 1
    with factory.begin() as session:
        assert session.scalars(select(Artifact)).one().kind == "pull_request"
        assert session.scalars(select(TaskThread)).one().thread_key == "github:a/b:pr:3"
        assert session.scalars(select(TaskEvent)).one().event_type == "delivery_published"
        authorization.revoke(session, "owner", target_type="github_delivery", target_id=str(scope["work_item_id"]), org_id="o")
    with pytest.raises(authorization.AuthorizationError):
        publish()


def test_cli_uses_agent_profile_and_rejects_wrong_login(monkeypatch, tmp_path):
    config = tmp_path / "profile"
    config.mkdir()
    (config / "hosts.yml").write_text("github.com: {}")
    monkeypatch.setenv("GH_AGENT_CONFIG_DIR", str(config))
    monkeypatch.setenv("GH_AGENT_NAME", "agent")
    monkeypatch.setenv("GH_AGENT_EMAIL", "agent@example.com")
    monkeypatch.setenv("GH_TOKEN", "inherited")
    monkeypatch.setenv("GITHUB_TOKEN", "inherited")

    def run(self, *args):
        assert self.env["GH_CONFIG_DIR"] == str(config)
        assert not {"GH_TOKEN", "GITHUB_TOKEN"} & self.env.keys()
        return "operator"

    monkeypatch.setattr(AgentCLI, "run", run)
    with pytest.raises(RemoteCredentialsMissing, match="identity_mismatch"):
        AgentCLI()
