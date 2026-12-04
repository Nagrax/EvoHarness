"""EH-12 exposure regressions: a BYOK key must never reach a readable projection.

The audit's remaining credential gap (no vault, plaintext browser storage) cannot
be closed without an external credential service. What *can* be pinned now is the
negative: the key never appears in the health/capability/identity projections, in
activity records, in SSE error text, or inside a child-process environment.

These tests use a synthetic canary string and never touch real credentials.
"""
from __future__ import annotations

import json
import os

from starlette.requests import Request

import server.app as web


CANARY = "sk-CANARY-0123456789abcdef"


def _request(server=("127.0.0.1", 8800)):
    return Request({"type": "http", "server": server})


def test_runtime_facts_report_presence_never_the_value(monkeypatch):
    monkeypatch.setattr(web, "API_KEY", CANARY)
    monkeypatch.setattr(web, "ALLOW_SERVER_KEY", True)
    facts = web._runtime_facts(_request())
    serialised = json.dumps(facts, ensure_ascii=False)
    assert CANARY not in serialised
    assert "sk-" not in serialised
    assert isinstance(facts["model_configured"], bool)
    # "有配置" and "默认会用" stay separate facts.
    assert facts["model_configured"] is True
    assert facts["allow_server_key"] is True


def test_health_reports_booleans_not_the_credential(monkeypatch):
    """The health dict is what a monitoring probe would scrape."""
    import asyncio
    monkeypatch.setattr(web, "API_KEY", CANARY)
    monkeypatch.setattr(web, "ALLOW_SERVER_KEY", False)
    body = asyncio.run(web.health())
    serialised = json.dumps(body, ensure_ascii=False)
    assert CANARY not in serialised
    assert body["server_configured"] is True
    assert body["server_key_default"] is False


def test_child_process_environment_excludes_the_canary(monkeypatch):
    """A shell/MCP child must not inherit the host credential by default."""
    from agents.process_env import child_environment
    monkeypatch.setenv("AUDIT_CANARY_SECRET", CANARY)
    env = child_environment()
    assert CANARY not in json.dumps(env)
    assert "AUDIT_CANARY_SECRET" not in env
    # Runtime-essential entries survive so tools still work.
    assert "PATH" in env or os.name != "nt"
    # An explicit deployment-provided value is honoured (deployment authorization).
    explicit = child_environment({"AUDIT_EXPLICIT": "configured"})
    assert explicit["AUDIT_EXPLICIT"] == "configured"
    assert CANARY not in json.dumps(explicit)


def test_activity_record_keeps_only_the_message_text(monkeypatch, tmp_path):
    """Activity storage must not grow a credential field."""
    monkeypatch.setattr(web, "ACTIVITY_DIR", tmp_path)
    monkeypatch.setattr(web, "API_KEY", CANARY)
    web._activity_append("canary-session", "turn-1", {"type": "user", "text": "hello"})
    stored = [p for p in tmp_path.glob("*.json") if p.is_file()]
    assert stored, "activity record was not written"
    blob = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in stored)
    assert CANARY not in blob
    assert "hello" in blob
