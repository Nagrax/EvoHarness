"""用户旅程证据台账回归（W2 收窄版）。

覆盖两条例外不变量与两条可跑旅程：

a) 同一记录 ID 携带不同内容 → 拒收（``record_id_conflict``），原记录未被覆盖；
b) 同一记录 ID 同内容 → 幂等 ``unchanged``，不重复落盘；
c) 未知副作用 → 整条 fail-closed（``status=failed`` / ``error=unknown_effect``）；
d) 篡改证据文件后 ``verify`` 失败并列出记录 ID；
e) 两条旅程真实走 API 跑通，并留下可追溯记录（记录数 + step 顺序）。

e) 用的是与 ``tests/test_library_authorization.py`` 同一套隔离写法：隔离
HOME/USERPROFILE、临时 SQLite、reload ``server.app``，宿主真实路由与真实
文档/权限实现都在链路上；模型调用被 stub 掉（本回归钉的是证据链，不是推理）。
"""
from __future__ import annotations

import importlib
import json
import os
from pathlib import Path

import pytest

from eval import journey_ledger
from eval.journey_ledger import JourneyLedgerError

REPO = Path(__file__).resolve().parents[1]
JOURNEYS = REPO / "eval" / "journeys"


# ---------------------------------------------------------------------------
# 台账单元回归（a–d）
# ---------------------------------------------------------------------------


def _write_evidence(tmp_path, name="evidence.json", payload=None):
    path = tmp_path / name
    path.write_text(json.dumps(payload if payload is not None else {"fact": "synthetic"},
                               ensure_ascii=False, sort_keys=True), encoding="utf-8")
    return path


def _record(record_id, *, step=1, payload=None, effects=None, evidence_path="evidence.json"):
    return {
        "id": record_id,
        "journey_id": "unit-journey",
        "step": step,
        "status": "ok",
        "effects": ["document.read"] if effects is None else effects,
        "evidence_path": evidence_path,
        "payload": payload if payload is not None else {"n": 1},
    }


def test_same_id_different_content_is_rejected_and_original_kept(tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    _write_evidence(tmp_path)
    first = journey_ledger.append(_record("r1", payload={"n": 1}), ledger)
    assert first["status"] == "appended"
    original_lines = ledger.read_text(encoding="utf-8").splitlines()
    assert len(original_lines) == 1

    with pytest.raises(JourneyLedgerError) as caught:
        journey_ledger.append(_record("r1", payload={"n": 2}), ledger)
    assert caught.value.code == "record_id_conflict"
    # 拒收不能是静默 skipped：既没写新行，也没覆盖旧内容。
    lines = ledger.read_text(encoding="utf-8").splitlines()
    assert lines == original_lines
    stored = json.loads(lines[0])
    assert stored["payload"] == {"n": 1}
    assert stored["payload_sha256"] == first["record"]["payload_sha256"]


def test_same_id_same_content_is_idempotent_unchanged(tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    _write_evidence(tmp_path)
    first = journey_ledger.append(_record("r1"), ledger)
    again = journey_ledger.append(_record("r1"), ledger)
    assert first["status"] == "appended"
    assert again["status"] == "unchanged"
    assert again["written"] is False
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 1


def test_unknown_effect_fails_closed(tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    _write_evidence(tmp_path)
    result = journey_ledger.append(
        _record("r-unknown", effects=["document.read", "shell.exec"]), ledger)
    assert result["ok"] is False
    assert result["status"] == "failed"
    assert result["record"]["status"] == "failed"
    assert result["record"]["error"] == "unknown_effect"
    assert result["unknown_effects"] == ["shell.exec"]
    # fail-closed 不等于"忽略"：记录仍落盘且如实标失败，report 能定位。
    summary = journey_ledger.report(ledger)
    assert summary["unknown_effect_records"] == ["r-unknown"]
    assert summary["totals"]["failed"] == 1
    assert summary["ok"] is True  # 证据完整 + 失败已如实记录，台账本身可信


def test_verify_detects_tampered_evidence(tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    evidence = _write_evidence(tmp_path)
    journey_ledger.append(_record("r1"), ledger)
    assert journey_ledger.verify(ledger)["ok"] is True

    evidence.write_text('{"fact": "tampered"}', encoding="utf-8")
    result = journey_ledger.verify(ledger)
    assert result["ok"] is False
    assert [item["id"] for item in result["violations"]] == ["r1"]
    assert result["violations"][0]["reason_code"] == "evidence_sha256_mismatch"

    summary = journey_ledger.report(ledger)
    assert summary["ok"] is False
    assert summary["verification"]["violations"][0]["id"] == "r1"


def test_missing_evidence_is_refused_not_recorded(tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    with pytest.raises(JourneyLedgerError) as caught:
        journey_ledger.append(_record("r1", evidence_path="absent.json"), ledger)
    assert caught.value.code == "evidence_missing"
    assert not ledger.exists()


def test_cli_append_verify_report(tmp_path, capsys):
    ledger = tmp_path / "ledger.jsonl"
    _write_evidence(tmp_path)
    record_path = tmp_path / "record.json"
    record_path.write_text(json.dumps(_record("r1")), encoding="utf-8")

    assert journey_ledger.main(
        ["append", "--ledger", str(ledger), "--record", str(record_path)]) == 0
    assert journey_ledger.main(["verify", "--ledger", str(ledger)]) == 0
    out = tmp_path / "report.json"
    assert journey_ledger.main(
        ["report", "--ledger", str(ledger), "--output", str(out)]) == 0
    summary = json.loads(out.read_text(encoding="utf-8"))
    assert summary["totals"]["records"] == 1
    assert summary["journeys"][0]["steps"][0]["id"] == "r1"
    capsys.readouterr()


# ---------------------------------------------------------------------------
# 旅程文件与执行器
# ---------------------------------------------------------------------------


def _load_journey(name: str) -> dict:
    data = json.loads((JOURNEYS / f"{name}.json").read_text(encoding="utf-8"))
    assert data["journey_id"] == name
    assert data["steps"], "旅程必须至少一步"
    steps = [int(step["step"]) for step in data["steps"]]
    assert steps == list(range(1, len(steps) + 1)), "step 必须从 1 连续递增"
    for step in data["steps"]:
        assert step["id"].startswith(name + "/")
        assert isinstance(step.get("effects"), list)
    return data


def _substitute(value, doc_id: str):
    if isinstance(value, str):
        return value.replace("{{doc_id}}", doc_id or "")
    if isinstance(value, list):
        return [_substitute(item, doc_id) for item in value]
    if isinstance(value, dict):
        return {key: _substitute(item, doc_id) for key, item in value.items()}
    return value


def _dig(payload, dotted: str):
    current = payload
    for part in dotted.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _parse_sse(text: str) -> list[dict]:
    events = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        try:
            events.append(json.loads(line[len("data:"):].strip()))
        except ValueError:
            continue
    return events


class _FakeAgent:
    """只做 prompt 捕获：本回归钉证据链，不发真实模型请求。"""

    current_turns = 1

    def __init__(self, sink: list[str]):
        self._sink = sink

    def get_token_usage(self) -> dict:
        return {}

    async def chat(self, message: str) -> None:
        self._sink.append(message)

    def abort(self) -> None:
        return None


def _check_step(step: dict, response, chat_prompts: list[str], doc_id: str) -> None:
    expect = step.get("expect") or {}
    assert response.status_code == expect.get("http_status", 200), (
        f"{step['id']} 状态码不符：{response.status_code} {response.text[:400]}")
    text = response.text
    for forbidden in expect.get("body_excludes") or []:
        assert forbidden not in text, f"{step['id']} 响应泄漏了受保护正文"

    sse = expect.get("sse")
    if sse:
        events = _parse_sse(text)
        refs = next((event.get("data") for event in events
                     if event.get("type") == sse.get("event")), None)
        assert refs is not None, f"{step['id']} 缺少 SSE {sse.get('event')} 回执：{events}"
        for wanted in sse.get("refs") or []:
            matched = [
                ref for ref in refs
                if ref.get("ref_id") == wanted.get("ref_id")
                and ref.get("status") == wanted.get("status")
                and (not wanted.get("kind") or ref.get("kind") == wanted.get("kind"))
            ]
            assert matched, f"{step['id']} 引用回执不符合预期：{refs}"
        prompt = chat_prompts[-1] if chat_prompts else ""
        for needle in sse.get("prompt_contains") or []:
            assert needle in prompt, f"{step['id']} 模型 prompt 里没有 {needle!r}"
        return

    if "ok" in expect:
        body = response.json()
        assert body.get("ok") is expect["ok"], f"{step['id']} ok 不符：{body}"
        if "reason_code" in expect:
            assert body.get("reason_code") == expect["reason_code"], (
                f"{step['id']} reason_code 不符：{body}")
        for dotted, wanted in (expect.get("json") or {}).items():
            assert _dig(body, dotted) == _substitute(wanted, doc_id), (
                f"{step['id']} {dotted} 不符：{_dig(body, dotted)!r}")


def _run_journey(*, journey: dict, client, ledger_path: Path, evidence_dir: Path,
                 auth_headers: dict, chat_prompts: list[str]) -> dict:
    doc_id = ""
    appended = []
    for step in journey["steps"]:
        request = _substitute(step.get("request") or {}, doc_id)
        headers = auth_headers.get(step.get("auth") or "", {})
        method = str(request.get("method") or "GET").upper()
        path = str(request["path"])
        params = request.get("params") or {}
        body = request.get("json")
        if method == "GET":
            response = client.get(path, params=params, headers=headers)
        else:
            response = client.post(path, params=params, json=body, headers=headers)

        _check_step(step, response, chat_prompts, doc_id)

        capture = step.get("capture") or {}
        if "doc_id" in capture:
            doc_id = str(_dig(response.json(), capture["doc_id"]) or "")

        evidence_dir.mkdir(parents=True, exist_ok=True)
        evidence_path = evidence_dir / (step["id"].replace("/", "-") + ".json")
        evidence_path.write_text(json.dumps({
            "journey_id": journey["journey_id"],
            "step": step["step"],
            "id": step["id"],
            "request": {"method": method, "path": path, "params": params,
                        "json": body},
            "http_status": response.status_code,
            "response_text": response.text[:8000],
            "expect": step.get("expect") or {},
        }, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")

        relative = os.path.relpath(evidence_path, ledger_path.parent).replace("\\", "/")
        result = journey_ledger.append({
            "id": step["id"],
            "journey_id": journey["journey_id"],
            "step": step["step"],
            "status": str(step.get("status") or "ok"),
            "effects": step.get("effects") or [],
            "evidence_path": relative,
            "payload": {
                "request_path": path,
                "http_status": response.status_code,
                "doc_id": doc_id,
            },
        }, ledger_path)
        appended.append(result)
    return {"doc_id": doc_id, "records": appended}


def _assert_journey_trace(journey: dict, ledger_path: Path) -> dict:
    summary = journey_ledger.report(ledger_path)
    assert summary["ok"] is True, summary["verification"]
    assert summary["totals"]["journeys"] == 1
    assert summary["totals"]["records"] == len(journey["steps"])
    entry = summary["journeys"][0]
    assert entry["journey_id"] == journey["journey_id"]
    assert [item["step"] for item in entry["steps"]] == [
        int(step["step"]) for step in journey["steps"]]
    assert [item["id"] for item in entry["steps"]] == [step["id"] for step in journey["steps"]]
    assert entry["status_counts"] == {"ok": len(journey["steps"])}
    return summary


# ---------------------------------------------------------------------------
# 隔离装配：本地单用户 / hosted 成员
# ---------------------------------------------------------------------------


def _install_api(web, tmp_path):
    from evoharness.api import open_api
    api = open_api('sqlite:///' + (tmp_path / 'journey.db').as_posix(),
                   artifacts_dir=tmp_path / 'artifacts')
    web._WORK_API = api
    return api


@pytest.fixture
def local_client(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("EVOHARNESS_HOST", "127.0.0.1")
    monkeypatch.setenv("EVOHARNESS_DATABASE_URL",
                       'sqlite:///' + (tmp_path / "deploy.db").as_posix())
    monkeypatch.setenv("EVOHARNESS_WORKSPACE_MANAGED", "0")
    monkeypatch.setenv("EVOHARNESS_PUBLIC_DEMO", "0")
    monkeypatch.setenv("EVOHARNESS_ALLOW_LOCAL_NO_KEY", "0")
    import server.app as web
    web = importlib.reload(web)
    web.AGENTS.clear()
    web.ACTIVITY_DIR = tmp_path / "activity"
    api = _install_api(web, tmp_path)
    web._ATTACHMENTS_DIR = tmp_path / "attachments"
    monkeypatch.setattr(web, "API_KEY", "stub-key")
    monkeypatch.setattr(web, "ALLOW_SERVER_KEY", True)
    from fastapi.testclient import TestClient
    with TestClient(web.app) as client:
        yield web, client, api, tmp_path
    web.AGENTS.clear()
    api._app.engine.dispose()
    web._WORK_API = None
    importlib.reload(web)


@pytest.fixture
def hosted_client(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("EVOHARNESS_HOST", "0.0.0.0")
    monkeypatch.setenv("EVOHARNESS_HOSTED_TOKEN", "fake-admin")
    monkeypatch.setenv("EVOHARNESS_DATABASE_URL",
                       'sqlite:///' + (tmp_path / "deploy.db").as_posix())
    monkeypatch.setenv("EVOHARNESS_WORKSPACE_MANAGED", "0")
    monkeypatch.setenv("EVOHARNESS_PUBLIC_DEMO", "0")
    import server.app as web
    web = importlib.reload(web)
    web.AGENTS.clear()
    web.ACTIVITY_DIR = tmp_path / "activity"
    api = _install_api(web, tmp_path)
    web._ATTACHMENTS_DIR = tmp_path / "attachments"
    web.HOSTED_PRINCIPALS = {
        'alice': {'subject': 'alice', 'org_ids': ['a'], 'admin': False},
        'bob': {'subject': 'bob', 'org_ids': ['a'], 'admin': False},
        'outsider': {'subject': 'outside', 'org_ids': ['b'], 'admin': False},
    }
    from fastapi.testclient import TestClient
    with TestClient(web.app) as client:
        yield web, client, api, tmp_path
    web.AGENTS.clear()
    api._app.engine.dispose()
    web._WORK_API = None
    importlib.reload(web)


def _auth(who: str) -> dict[str, str]:
    return {"Authorization": "Bearer " + who}


# ---------------------------------------------------------------------------
# 旅程回归（e）
# ---------------------------------------------------------------------------


def test_local_doc_reference_journey_runs_and_leaves_traceable_records(
        local_client, monkeypatch):
    web, client, _, tmp_path = local_client
    journey = _load_journey("local-doc-reference")
    prompts: list[str] = []
    monkeypatch.setattr(web, "_get_agent", lambda *a, **k: _FakeAgent(prompts))

    ledger = tmp_path / "ledger.jsonl"
    outcome = _run_journey(
        journey=journey, client=client, ledger_path=ledger,
        evidence_dir=tmp_path / "evidence", auth_headers={}, chat_prompts=prompts)

    assert outcome["doc_id"].startswith("doc_")
    assert [item["id"] for item in outcome["records"]] == [
        step["id"] for step in journey["steps"]]
    assert all(item["status"] == "appended" for item in outcome["records"])
    # 引用步骤必须真的把正文注入 prompt（不是只在请求里带了 ID）。
    assert prompts and "LOCAL-JOURNEY-FACT-0042" in prompts[-1]

    summary = _assert_journey_trace(journey, ledger)
    assert summary["effect_counts"] == {"document.create": 1, "reference.read": 1,
                                        "document.delete": 1}
    # 删除后同一 id 读不到：旅程最后一步是真的删掉了它。
    response = client.get("/api/docs/item", params={"doc_id": outcome["doc_id"]})
    assert response.json()["ok"] is False


def test_hosted_member_boundary_journey_runs_and_leaves_traceable_records(
        hosted_client):
    _, client, _, tmp_path = hosted_client
    journey = _load_journey("hosted-member-boundary")

    ledger = tmp_path / "ledger.jsonl"
    outcome = _run_journey(
        journey=journey, client=client, ledger_path=ledger,
        evidence_dir=tmp_path / "evidence",
        auth_headers={"alice": _auth("alice"), "outsider": _auth("outsider")},
        chat_prompts=[])

    assert outcome["doc_id"].startswith("doc_")
    assert len(outcome["records"]) == 4
    summary = _assert_journey_trace(journey, ledger)
    # 两个被拒步骤声明零副作用——被拒绝的请求没有读过任何东西。
    assert summary["effect_counts"] == {"document.create": 1, "document.read": 1}
    assert summary["totals"]["failed"] == 0
    assert summary["unknown_effect_records"] == []


def test_journey_files_declare_expected_status_and_effects():
    for name in ("local-doc-reference", "hosted-member-boundary"):
        journey = _load_journey(name)
        for step in journey["steps"]:
            assert step.get("status") in journey_ledger.ALLOWED_STATUSES
            for effect in step["effects"]:
                assert effect in journey_ledger.ALLOWED_EFFECTS, (
                    f"{step['id']} 声明了白名单外副作用 {effect}")
            assert "expect" in step
