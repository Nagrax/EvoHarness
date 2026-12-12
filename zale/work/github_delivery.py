"""Trusted worker boundary for a previously approved draft PR."""
from dataclasses import dataclass
import json
import os
from pathlib import Path

from sqlalchemy import select

from zale.channels.github import repo_name
from zale.clock import utcnow
from zale.config import work_subscription_enabled
from zale.governance.authorization import AuthorizationError, validate
from zale.ids import sha256_text
from zale.models import Task
from zale.work.acceptance import register_artifact
from zale.work.event_sources import record_thread_event
from zale.work.models import ExecutionRun, TaskThread
from zale.workflows.code_fix import RemotePayload
from zale.workflows.github_publish import GithubPublishPort, delivery_digest


def workspace_payload(workdir, repo):
    root = Path(workdir).resolve()

    def read(name):
        path = (root / name).resolve()
        if path.parent != root or not path.is_file():
            raise ValueError("missing_delivery_file")
        return path.read_bytes().decode("utf-8")

    patch, report = read("delivery.patch"), read("delivery.md")
    return RemotePayload(patch, report, sha256_text(patch), sha256_text(report), repo_name(repo))


@dataclass(frozen=True)
class GithubDelivery:
    repo: str
    base: str

    @classmethod
    def configured(cls):
        repo, base = os.getenv("ZALE_GITHUB_REPO"), os.getenv("ZALE_GITHUB_BASE_SHA")
        return cls(repo_name(repo), base) if repo and base and work_subscription_enabled() else None

    def check(self, session, run, task, workdir):
        if (not run or not task or not task.org_id or not task.space_id
                or run.tenant != task.tenant or run.task_id != task.id
                or run.task_revision != task.revision or run.state != "running"
                or task.status != "running" or not run.lease_until or run.lease_until <= utcnow()
                or not run.actor_id or task.workflow_kind != "delegated_delivery"):
            raise AuthorizationError("inactive_delivery")
        payload = workspace_payload(workdir, self.repo)
        decision = validate(session, target_type="github_delivery", target_id=str(task.id),
                            target_revision=task.revision, action="publish_pr", org_id=task.org_id,
                            grantee_id=run.actor_id, payload_hash=delivery_digest(payload, self.base))
        if decision.grantee_id != run.actor_id or decision.org_id != task.org_id:
            raise AuthorizationError("delivery_grantee_required")
        return payload

    def allowed(self, session, run, task, workdir):
        try:
            self.check(session, run, task, workdir)
            return True
        except (OSError, ValueError):
            return False

    def publish(self, factory, scope, workdir, generation, pre_check, *, cli=None):
        def approved():
            pre_check()
            with factory.begin() as session:
                run = session.get(ExecutionRun, scope["run_id"])
                task = session.get(Task, scope["work_item_id"])
                payload = self.check(session, run, task, workdir)
                if run.generation != generation:
                    raise AuthorizationError("stale_run_lease")
                return payload, f"{task.tenant}:{task.id}:{task.task_key}"

        payload, key = approved()

        def recheck():
            if approved() != (payload, key):
                raise AuthorizationError("delivery_changed")

        port = GithubPublishPort(base=self.base, task_key=key, cli=cli, recheck=recheck)
        receipt = port.publish(payload)
        thread = f"github:{self.repo}:pr:{receipt['number']}"
        receipt["large_diff"] = sum(line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
                                    for line in payload.diff_text.splitlines()) >= 200
        with factory.begin() as session:
            run = session.get(ExecutionRun, scope["run_id"])
            if run.generation != generation or run.task_id != scope["work_item_id"]:
                raise AuthorizationError("stale_run_lease")
            path = Path(run.output_root).resolve() / f"pr-{receipt['digest']}.json"
            if path.is_symlink():
                raise ValueError("invalid_receipt_path")
            detail = json.dumps(receipt, sort_keys=True)
            if not path.exists():
                with path.open("x", encoding="utf-8") as stream:
                    stream.write(detail)
            elif path.read_text(encoding="utf-8") != detail:
                raise ValueError("receipt_conflict")
            register_artifact(session, run, kind="pull_request", path=str(path))
            record_thread_event(session, run.task_id, "delivery_published", key=thread,
                                actor=run.actor_id, detail=detail)
            if not session.scalar(select(TaskThread.id).where(TaskThread.tenant == run.tenant,
                    TaskThread.thread_key == thread, TaskThread.task_id == run.task_id, TaskThread.role == "own")):
                session.add(TaskThread(task_id=run.task_id, tenant=run.tenant, thread_key=thread, role="own"))
        return receipt
