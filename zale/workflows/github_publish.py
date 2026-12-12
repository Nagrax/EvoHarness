"""Publish immutable, independently approved patches with an isolated GitHub identity."""
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from zale.channels.github import repo_name
from zale.config import github_agent
from zale.ids import sha256_json, sha256_text
from zale.workflows.code_fix import RemoteCredentialsMissing, RemotePayload


def delivery_digest(payload: RemotePayload, base: str) -> str:
    return sha256_json({"repo": repo_name(payload.target), "base": base,
                        "diff": payload.diff_sha256, "report": payload.report_sha256})


class AgentCLI:
    def __init__(self):
        config, self.name, self.email = github_agent()
        if (not config.is_dir() or not (config / "hosts.yml").is_file()
                or config == (Path.home() / ".config/gh").resolve()
                or not self.name or not self.email):
            raise RemoteCredentialsMissing("blocked_credentials_missing")
        self.env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "WINDIR")
                    if k in os.environ}
        self.env.update(GH_CONFIG_DIR=str(config), GH_HOST="github.com",
                        GH_PROMPT_DISABLED="1", GIT_TERMINAL_PROMPT="0",
                        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_AUTHOR_NAME=self.name, GIT_COMMITTER_NAME=self.name,
                        GIT_AUTHOR_EMAIL=self.email, GIT_COMMITTER_EMAIL=self.email)
        try:
            login = self.run("gh", "api", "user", "--jq", ".login")
        except (OSError, subprocess.SubprocessError) as exc:
            raise RemoteCredentialsMissing("blocked_credentials_missing") from exc
        if login.casefold() != self.name.casefold():
            raise RemoteCredentialsMissing("github_agent_identity_mismatch")

    def run(self, *args, cwd=None, text=None):
        return subprocess.run(args, cwd=cwd, env=self.env, input=text.encode() if text is not None else None,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
                              timeout=120).stdout.decode("utf-8").strip()

    def api(self, endpoint, *, many=False, key=None):
        if not endpoint.startswith("repos/"):
            raise ValueError("invalid_github_endpoint")
        if not many:
            return json.loads(self.run("gh", "api", endpoint))
        pages = json.loads(self.run("gh", "api", endpoint, "--paginate", "--slurp"))
        return [item for page in pages for item in (page[key] if key else page)]


class GithubPublishPort:
    kind = "github"

    def __init__(self, *, base, task_key, cli=None, recheck=None):
        if not re.fullmatch("[a-f0-9]{40}", base):
            raise ValueError("invalid_base_commit")
        self.base = base
        self.task_key = task_key
        self.cli = cli
        self.recheck = recheck

    def publish(self, payload: RemotePayload) -> dict:
        if (not payload.diff_text.strip() or sha256_text(payload.diff_text) != payload.diff_sha256
                or sha256_text(payload.report_text) != payload.report_sha256):
            raise ValueError("blocked_approval_not_bound_to_result")
        repo = repo_name(payload.target)
        digest = delivery_digest(payload, self.base)
        branch = "agent/" + sha256_text(self.task_key)[:12] + "-" + digest[:20]
        cli = self.cli or AgentCLI()

        def existing():
            prs = json.loads(cli.run("gh", "pr", "list", "--repo", repo, "--state", "all",
                                     "--head", branch, "--json", "number,url,headRefOid,author"))
            if not prs:
                return None
            pr = prs[0]
            if (len(prs) != 1 or pr["author"]["login"].casefold() != cli.name.casefold()
                    or pr["url"].lower() != f"https://github.com/{repo}/pull/{int(pr['number'])}"):
                raise ValueError("ambiguous_remote_delivery")
            return pr

        remote = f"https://github.com/{repo}.git"
        with TemporaryDirectory(prefix="zale-publish-") as scratch:
            def git(*args, text=None):
                return cli.run("git", "-c", "credential.helper=", "-c",
                               "credential.helper=!gh auth git-credential", "-c",
                               "core.hooksPath=" + os.devnull, *args, cwd=scratch, text=text)

            # A fresh repository prevents operator remotes, hooks and dirty files from entering the PR.
            git("init", "--quiet")
            git("fetch", "--depth=1", remote, self.base)
            git("checkout", "--detach", self.base)
            git("apply", "--index", "-", text=payload.diff_text)
            tree = git("write-tree")
            pr = existing()
            if not pr:
                ref = "refs/heads/" + branch
                if not git("ls-remote", "--heads", remote, ref):
                    git("commit", "-m", "Zale delivery " + digest)
                    if self.recheck:
                        self.recheck()
                    git("push", remote, "HEAD:" + ref)
                # Recover a push whose response was lost. Never force-push.
                git("fetch", "--depth=2", remote, ref)
                if git("rev-parse", "FETCH_HEAD^{tree}") != tree or git("rev-parse", "FETCH_HEAD^") != self.base:
                    raise ValueError("remote_delivery_changed")
                if self.recheck:
                    self.recheck()
                cli.run("gh", "pr", "create", "--draft", "--repo", repo, "--head", branch,
                        "--title", "Zale delivery " + digest[:12], "--body-file", "-", text=payload.report_text)
                pr = existing()
            if not pr:
                raise RuntimeError("delivery_unknown")
            commit = cli.api(f"repos/{repo}/commits/{pr['headRefOid']}")
            if commit["commit"]["tree"]["sha"] != tree or [p["sha"] for p in commit["parents"]] != [self.base]:
                raise ValueError("remote_delivery_changed")
            return {"kind": self.kind, "number": pr["number"], "url": pr["url"],
                    "head": pr["headRefOid"], "digest": digest}
