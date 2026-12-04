"""FE-R3-02 数据链路回归：/api/health 必须上报 reasoning_effort。

背景：前端模型胶囊（`frontend/index.html:9536-9537`）读
`j.reasoning_effort` 写入 `window._serverReasoningEffort`，但服务端从未返回该字段，
所以强度段永远为空、胶囊永远单段（`verify-front` 记录的 R5 实测）。

本步只补服务端响应契约：
- 键**恒存在**（前端已在读，缺键会静默落空）；
- 值 ∈ {none, low, medium, high, xhigh, max, ultra} 或空串；
- 无配置项时为空串（如实上报，不硬造显示值）；
- 不新增接口、不改前端。

注意与既有健康检查契约（`eval/backend_contract.py:180`）的关系：那组
`required` 字段是「必须存在」的子集断言，增加一个键不破坏它。
"""

from __future__ import annotations

import importlib

import pytest

LEVELS = {"none", "low", "medium", "high", "xhigh", "max", "ultra"}
BASE_KEYS = {"ok", "model", "protocol", "sessions", "public_demo",
             "server_configured", "server_key_default"}


def _local_web(monkeypatch):
    monkeypatch.setenv("EVOHARNESS_HOST", "127.0.0.1")
    monkeypatch.delenv("EVOHARNESS_HOSTED_TOKEN", raising=False)
    import server.app as web

    web = importlib.reload(web)
    web.DEPLOYMENT_MODE = "local-single-user"
    return web


@pytest.fixture()
def local_client(monkeypatch):
    web = _local_web(monkeypatch)
    from fastapi.testclient import TestClient

    with TestClient(web.app, base_url="http://127.0.0.1") as client:
        yield web, client
    importlib.reload(web)


# ── ① 键存在 + 值合法 ───────────────────────────────────────────────────


def test_health_has_reasoning_effort_key(local_client):
    _, client = local_client
    response = client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert "reasoning_effort" in body, "前端在读该字段，缺键会让强度段永远为空"
    assert isinstance(body["reasoning_effort"], str)


def test_health_reasoning_effort_is_level_or_empty(local_client):
    _, client = local_client
    value = client.get("/api/health").json()["reasoning_effort"]
    assert value in LEVELS or value == "", f"非法档位值：{value!r}"


def test_health_keeps_existing_fields(local_client):
    """补字段不得挤掉既有字段（监控探针与既有测试都依赖这些键）。"""
    _, client = local_client
    body = client.get("/api/health").json()
    assert BASE_KEYS <= set(body)
    assert body["ok"] is True
    assert isinstance(body["server_key_default"], bool)


# ── ② 无配置项时为空串（如实上报，不硬造值） ─────────────────────────────


def test_no_configured_level_reports_empty_string(local_client):
    """服务端没有 reasoning_effort 档位配置项 → 必须如实上报空串。

    这一条刻意钉住「不读 env、不猜值」：报一个模型并不执行的档位属于硬造显示值，
    比空值更误导（前端 FE-R3-02 验收 ⑤ 要求数据链路待接时如实标注）。
    """
    web, client = local_client
    assert web._server_reasoning_effort() == ""
    assert client.get("/api/health").json()["reasoning_effort"] == ""


def test_unknown_env_does_not_inject_a_level(local_client, monkeypatch):
    """没有配置项时，同名 env 也不得让 health 报出档位（防止假接线）。"""
    web, client = local_client
    monkeypatch.setenv("EVOHARNESS_REASONING_EFFORT", "high")
    try:
        assert web._server_reasoning_effort() == ""
        assert client.get("/api/health").json()["reasoning_effort"] == ""
    finally:
        monkeypatch.delenv("EVOHARNESS_REASONING_EFFORT", raising=False)


# ── ③ 档位集合与前端映射一致（服务端只负责保守取值） ─────────────────────


def test_levels_set_matches_frontend_mapping():
    """档位集合必须与前端 REASONING_EFFORT_TEXT 的键一致（否则前端认不出值）。"""
    from pathlib import Path

    html = (Path(__file__).resolve().parents[1]
            / "frontend/index.html").read_text(encoding="utf-8")
    marker = "const REASONING_EFFORT_TEXT={"
    assert marker in html, "前端档位表缺失（本测试只读，不修改前端）"
    table = html.split(marker, 1)[1].split("}", 1)[0]
    frontend_levels = {part.split(":", 1)[0].strip().strip("'\"")
                       for part in table.split(",") if ":" in part}
    assert frontend_levels == LEVELS


def test_reported_value_is_always_within_levels():
    """无论部署怎么配，上报值恒在档位集合或空串内（接口契约本身）。"""
    value = __import__("server.app", fromlist=["_server_reasoning_effort"]) \
        ._server_reasoning_effort()
    assert isinstance(value, str) and (value in LEVELS or value == "")


# ── ④ 健康探针不泄露凭据（补字段不得夹带 key） ────────────────────────────


def test_reasoning_effort_does_not_leak_credentials(local_client, monkeypatch):
    web, client = local_client
    monkeypatch.setenv("EVOHARNESS_REASONING_EFFORT", "sk-canary-0123456789abcdef")
    monkeypatch.setattr(web, "API_KEY", "sk-canary-0123456789abcdef")
    try:
        body = client.get("/api/health").json()
        assert body["reasoning_effort"] == "", "非法档位不得把值原样回显"
        assert "sk-" not in str(body.get("reasoning_effort"))
        assert "sk-canary" not in str(body)
    finally:
        monkeypatch.delenv("EVOHARNESS_REASONING_EFFORT", raising=False)
