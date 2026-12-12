"""GitHub supplies facts, never commands or an implicit task assignment."""
from dataclasses import dataclass, field
import re
from typing import Protocol

_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*")
CI = {"check_run", "workflow_run"}


def repo_name(value: str) -> str:
    if not _REPO.fullmatch(value):
        raise ValueError("invalid_github_repository")
    return value.lower()


@dataclass(frozen=True)
class GithubEvent:
    kind: str
    repo: str
    number: int
    thread_key: str = ""
    actor: str = ""
    body: str = ""
    url: str = ""
    raw: dict = field(default_factory=dict)


class GithubReaderPort(Protocol):
    def list_events(self, *, repo: str, since: str) -> list[GithubEvent]: ...
    def read_thread(self, *, repo: str, thread_key: str) -> list[dict]: ...


@dataclass(frozen=True)
class Trigger:
    thread_key: str
    source_key: str
    kind: str


class GithubChannel:
    def translate(self, event: GithubEvent) -> Trigger | None:
        data, kind = event.raw, event.kind
        repo = repo_name(event.repo)
        if type(event.number) is not int or event.number <= 0:
            return None
        if kind in CI and (data.get("status") != "completed" or not data.get("conclusion")):
            return None
        if kind in {"issue", "issue_comment"}:
            topic = "pr" if data.get("pull_request") else "issue"
        elif kind in CI | {"pr", "pr_closed", "pr_review", "pr_review_comment", "pr_comment"}:
            topic = "pr"
        else:
            return None
        key = f"github:{repo}:{topic}:{event.number}"
        if kind == "pr_review_comment":
            root = data.get("in_reply_to_id") or data.get("id")
            if type(root) is not int or root <= 0:
                return None
            key += f":review:{root}"
        if event.thread_key and event.thread_key != key:
            return None
        ident = data.get("id") or event.url
        if not ident:
            return None
        revision = data.get("updated_at") or data.get("completed_at") or ""
        return Trigger(key, f"{key}:{kind}:{ident}:{revision}",
                       "ci_finished" if kind in CI else "new_reply")


class GithubReader:
    """Read only explicitly tracked issues and pull requests through gh api."""

    def __init__(self, api, threads):
        self.api = api
        self.threads = tuple(threads)

    def read_thread(self, *, repo, thread_key):
        repo = repo_name(repo)
        match = re.fullmatch(rf"github:{re.escape(repo)}:(issue|pr):([1-9]\d*)(?::review:([1-9]\d*))?", thread_key)
        if not match:
            raise ValueError("invalid_github_thread")
        topic, number, root = match.groups()
        base = f"repos/{repo}"
        if root:
            return [item for item in self.api(f"{base}/pulls/{number}/comments", many=True)
                    if str(item.get("in_reply_to_id") or item["id"]) == root]
        path = "issues" if topic == "issue" else "pulls"
        return [self.api(f"{base}/{path}/{number}"),
                *self.api(f"{base}/issues/{number}/comments", many=True)]

    def list_events(self, *, repo, since):
        repo = repo_name(repo)
        events = []
        for thread in self.threads:
            items = self.read_thread(repo=repo, thread_key=thread)
            topic, number = thread.split(":")[2:4]
            n = int(number)
            if ":review:" in thread:
                sources = [("pr_review_comment", items)]
            else:
                head, comments = items[0], items[1:]
                if head["number"] != n or (topic == "issue" and "pull_request" in head):
                    raise ValueError("github_topic_mismatch")
                closed = topic == "pr" and head["state"] == "closed"
                sources = [("pr_closed" if closed else topic, [head]), (topic + "_comment", comments)]
                if topic == "pr":
                    base = f"repos/{repo}"
                    sha = head["head"]["sha"]
                    if not re.fullmatch("[0-9a-f]{40}", sha):
                        raise ValueError("invalid_head")
                    sources.extend([
                        ("pr_review", self.api(f"{base}/pulls/{n}/reviews", many=True)),
                        ("pr_review_comment", self.api(f"{base}/pulls/{n}/comments", many=True)),
                        ("check_run", self.api(f"{base}/commits/{sha}/check-runs", many=True, key="check_runs")),
                        ("workflow_run", self.api(f"{base}/actions/runs?head_sha={sha}", many=True, key="workflow_runs")),
                    ])
            for kind, rows in sources:
                for row in rows:
                    timestamp = (row.get("updated_at") or row.get("completed_at")
                                 or row.get("submitted_at") or row.get("created_at") or "")
                    if since and timestamp < since:
                        continue
                    if kind in CI and row.get("head_sha") != sha:
                        continue
                    actor = row.get("user") or row.get("actor") or row.get("app") or {}
                    events.append(GithubEvent(kind, repo, n, actor=actor.get("login") or actor.get("slug", ""),
                        body=row.get("body") or "", url=row.get("html_url") or "", raw=row))
        return events


def main():
    """Poll registered threads in one host-authorized scope, then commit the inbox."""
    import argparse
    from sqlalchemy import select
    from zale.application import Application
    from zale.config import resolve_config, work_subscription_enabled
    from zale.models import Task
    from zale.work.event_sources import poll_github
    from zale.work.models import TaskThread
    from zale.workflows.github_publish import AgentCLI

    parser = argparse.ArgumentParser(description=main.__doc__)
    for name in ("tenant", "org", "space", "repo", "since"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    if not work_subscription_enabled():
        parser.error("subscriptions_disabled")
    repo = repo_name(args.repo)
    scope = dict(tenant=args.tenant, org=args.org, space=args.space)
    app = Application.open(resolve_config().database_url)
    with app.transaction() as session:
        keys = list(session.scalars(select(TaskThread.thread_key).join(Task, Task.id == TaskThread.task_id)
            .where(TaskThread.tenant == args.tenant, Task.tenant == args.tenant,
                   Task.org_id == args.org, Task.space_id == args.space,
                   Task.status.not_in(("done", "cancelled")),
                   TaskThread.thread_key.startswith(f"github:{repo}:", autoescape=True)).distinct()))
    if not keys:
        print("0")
        return
    reader = GithubReader(AgentCLI().api, keys)
    with app.transaction() as session:
        print(poll_github(session, reader, repo=repo, since=args.since, **scope))


if __name__ == "__main__":
    main()
