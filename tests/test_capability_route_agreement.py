"""EH-08 backend half: a declared capability must match what the route really does.

The audit found the same frontend showing library/connectors/Wiki entries inside a
managed workspace whose backend returned 404 for exactly those routes.  A
capability projection that merely *describes* intent would repeat that bug in a
nicer shape.  These tests pin the projection to observed behaviour: for each mode
we start the real app in an **isolated subprocess** and require the advertised
flags to agree with what the routes actually answer.

Configuration flags are read at import time, so each mode must be booted in a
fresh process; reloading `server.app` inside pytest leaks module state into other
test files. Frontend visibility is a separate, user-gated change (audit §7.7) and
is intentionally not asserted here.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from server.capabilities import runtime_capabilities

REPO = Path(__file__).resolve().parents[1]

# Probe run in a child interpreter: boots the app under one deployment mode and
# reports (capability flags, real HTTP status per route).
PROBE = r'''
import json, sys
from fastapi.testclient import TestClient
import server.app as web
from server.capabilities import runtime_capabilities

mode = sys.argv[1]
principal = json.loads(sys.argv[2])
flags = runtime_capabilities(
    hosted=(mode != "local"), managed=(mode == "managed"),
    demo=(mode == "public-demo"), principal=principal)
web._ATTACHMENTS_DIR = __import__("pathlib").Path(sys.argv[3]) / "attachments"

out = {"mode": flags["mode"], "flags": flags, "routes": {}}
with TestClient(web.app) as client:
    for path in ("/api/docs", "/api/connectors", "/api/work/schema"):
        r = client.get(path)
        out["routes"][path] = {"status": r.status_code}
        try:
            out["routes"][path]["reason_code"] = r.json().get("reason_code", "")
        except Exception:
            out["routes"][path]["reason_code"] = ""
print(json.dumps(out))
'''


def _boot(tmp_path, mode, principal=None, token="fake-cap-admin"):
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["EVOHARNESS_DATABASE_URL"] = "sqlite:///" + (tmp_path / f"{mode}.db").as_posix()
    env["EVOHARNESS_PUBLIC_DEMO"] = "1" if mode == "public-demo" else "0"
    if mode == "managed":
        env["EVOHARNESS_HOST"] = "0.0.0.0"
        env["EVOHARNESS_WORKSPACE_ORIGIN"] = "https://workspace.example"
    else:
        env["EVOHARNESS_HOST"] = "0.0.0.0" if mode != "local" else "127.0.0.1"
        env.pop("EVOHARNESS_WORKSPACE_ORIGIN", None)
    if token:
        env["EVOHARNESS_HOSTED_TOKEN"] = token
    else:
        env.pop("EVOHARNESS_HOSTED_TOKEN", None)
    proc = subprocess.run(
        [sys.executable, "-c", PROBE, mode, json.dumps(principal or {}), str(tmp_path)],
        cwd=str(REPO), capture_output=True, text=True, env=env, timeout=180)
    assert proc.returncode == 0, proc.stderr[-2000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_local_advertises_and_serves_the_shared_runtime(tmp_path):
    out = _boot(tmp_path, "local")
    assert out["mode"] == "local"
    assert out["flags"]["local_skill_tools"] is True
    assert out["flags"]["connectors"] is True
    assert out["routes"]["/api/connectors"]["status"] == 200


def test_hosted_member_does_not_get_the_shared_host_runtime(tmp_path):
    principal = {"subject": "cap-member", "org_ids": ["a"], "admin": False}
    out = _boot(tmp_path, "hosted-member", principal)
    assert out["flags"]["local_skill_tools"] is False
    assert out["flags"]["connectors"] is False
    # Declared unavailable and really refused (admin gate), not silently served.
    assert out["routes"]["/api/connectors"]["status"] in (401, 403)


def test_managed_serves_library_routes_behind_login(tmp_path):
    out = _boot(tmp_path, "managed", {"subject": "m", "org_ids": ["a"]})
    assert out["mode"] == "managed"
    # 资料库按部署方决定对邀请制工作区开放（LIBRARY_API 白名单）：声明与
    # 路由必须一致——成员可用，匿名访问 401 要登录，而不是 404 消失。
    # owner-only / 组织空间校验由 user_docs._scope/_access 逐行把守。
    assert out["flags"]["documents"]["read"] is True
    assert out["flags"]["documents"]["write"] is True
    assert out["flags"]["attachments"] is False
    assert out["flags"]["personal_chat"] is True
    assert all(out["flags"][name] is False for name in
               ("shared_chat", "local_skill_tools", "activity", "connectors"))
    # The route exists for members; an anonymous probe must be told to log in
    # (the deployment admin token is no exception — it is also anonymous here).
    assert out["routes"]["/api/docs"]["status"] == 401
    assert out["routes"]["/api/docs"]["reason_code"] == "workspace_login_required"


def test_demo_never_advertises_writes_or_identity():
    caps = runtime_capabilities(hosted=True, managed=False, demo=True,
                                principal={"subject": "root", "admin": True})
    assert caps["mode"] == "public-demo"
    assert caps["work"]["write"] is False
    assert caps["documents"]["write"] is False
    assert caps["identity"] is None
    assert caps["work"]["read"] is True


def test_capability_flags_are_exactly_the_known_set():
    """A new flag must be reviewed here — the frontend keys off these names."""
    caps = runtime_capabilities(hosted=False, managed=False, demo=False)
    assert set(caps) == {
        "version", "mode", "work", "documents", "shared_chat", "personal_chat", "attachments",
        "activity", "connectors", "local_skill_tools", "scoped_skills", "identity",
    }
    assert set(caps["work"]) == {"read", "write"}
    assert set(caps["documents"]) == {"read", "write", "scope"}
    assert caps["personal_chat"] is False
