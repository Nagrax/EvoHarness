import pytest
from zale.channels.github import GithubChannel, GithubEvent, GithubReader


def test_explicit_thread_only():
    translate = GithubChannel().translate

    def event(kind, **raw):
        return GithubEvent(kind, "Org/Repo", 7, raw={"id": 4, **raw})

    assert translate(event("issue_comment")).thread_key == "github:org/repo:issue:7"
    assert translate(event("pr_comment")).thread_key == "github:org/repo:pr:7"
    assert translate(event("pr_review_comment", in_reply_to_id=3)).thread_key.endswith(":review:3")
    assert translate(event("workflow_run", status="in_progress")) is None
    assert translate(GithubEvent("pr", "a/b", 0, body="PR #1")) is None
    assert translate(GithubEvent("pr", "a/b", 3, thread_key="github:a/b:pr:4", raw={"id": 3})) is None
    with pytest.raises(ValueError):
        translate(GithubEvent("pr", "a/../b", 3))


def test_poll_filters_other_heads_and_old_comments():
    sha = "1" * 40

    def api(path, *, many=False, key=None):
        if not many:
            return dict(head={"sha": sha}, state="open", number=7, id=3, updated_at="2026-10-01")
        if key == "check_runs":
            return [dict(id=i, head_sha=h, status="completed", conclusion="success",
                         completed_at="2026-12-01") for i, h in enumerate(["other", sha])]
        return []

    reader = GithubReader(api, ["github:a/b:pr:7"])
    event, = reader.list_events(repo="a/b", since="2026-11-01")
    assert GithubChannel().translate(event).kind == "ci_finished"
