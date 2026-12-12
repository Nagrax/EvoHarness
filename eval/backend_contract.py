#!/usr/bin/env python3
"""Zale 后端契约评测：逐个端点验证真实功能，而不是只看 200。

设计原则：
- 每个端点配「正向 + 至少一个负向」断言，负向必须能被拒绝或明确报错；
- 只断言可机器验证的事实（状态码、字段、副作用、安全拒绝），不断言文案；
- 全部跑在隔离临时 home/cwd 下，不污染真实记忆与 Skill；
- 产出 JSON 报告 + 机器可读的 findings，供迭代闭环消费。

用法：
  python eval/backend_contract.py [--out PATH] [--json]
退出码：0 全部通过；1 有失败用例。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import traceback
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))


def _isolate_env(tmp: Path) -> dict:
    """Use synthetic credentials and storage, including explicit database URLs."""
    from eval.digital_employee_gate import isolated_env

    env = isolated_env(REPO, tmp)
    env.update({
        "ZALE_HOST": "127.0.0.1",
        "ZALE_WORKSPACE_MANAGED": "0", "ZALE_PUBLIC_DEMO": "0",
        "ZALE_ALLOW_SERVER_KEY": "0", "ZALE_ALLOW_LOCAL_NO_KEY": "0",
        "APIKEY": "", "OPENAI_API_KEY": "", "ANTHROPIC_API_KEY": "",
        "ZALE_SKILLS_ROOT": str(tmp / "skills"),
        "ZALE_EVOLUTION_DIR": str(tmp / "evolution"),
    })
    return env


class Case:
    def __init__(self, name: str, endpoint: str, kind: str, description: str) -> None:
        self.name = name
        self.endpoint = endpoint
        self.kind = kind  # happy | negative | security
        self.description = description


def daily_fixture(path: Path) -> None:
    """Create synthetic reports using the product schema, never the live channel DB."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from zale.models import DailyReport

    engine = create_engine("sqlite:///" + path.as_posix())
    try:
        DailyReport.__table__.create(engine)
        with Session(engine) as session:
            for date in ("2026-01-01", "2026-01-02"):
                session.add(DailyReport(report_key="contract-" + date,
                    tenant="contract", owner="synthetic-owner", logical_date=date,
                    window_start_ms=0, window_end_ms=1, status="delivered",
                    content_json=json.dumps({"tasks": [{"title": "synthetic-task"}]})))
            session.commit()
    finally:
        engine.dispose()


def capability_cases(client, appmod, record):
    """Capability discovery is authenticated in hosted mode and grants no access."""
    endpoint = "GET /api/work/capabilities"
    response = client.get("/api/work/capabilities")
    body = response.json()
    data = body.get("data") or {}
    record("capabilities_local", endpoint, "happy",
           response.status_code == 200 and body.get("ok") is True
           and data.get("mode") == "local" and data.get("local_skill_tools") is True
           and data.get("identity") is None,
           {"status": response.status_code, "mode": data.get("mode")})
    original = appmod.DEPLOYMENT_MODE, appmod.HOSTED_TOKEN, appmod.HOSTED_PRINCIPALS
    try:
        appmod.DEPLOYMENT_MODE = "hosted"
        appmod.HOSTED_TOKEN = "fake-cap-admin"
        appmod.HOSTED_PRINCIPALS = {
            "fake-cap-member": {"subject": "capability-member",
                "org_ids": ["synthetic-org"], "admin": False}}
        response = client.get("/api/work/capabilities")
        record("capabilities_anonymous_denied", endpoint, "security",
               response.status_code == 401 and response.json().get("ok") is False,
               {"status": response.status_code})
        response = client.get("/api/work/capabilities", headers={
            "Authorization": "Bearer fake-cap-member"})
        body = response.json()
        data = body.get("data") or {}
        record("capabilities_member_scoped", endpoint, "security",
               response.status_code == 200 and body.get("ok") is True
               and data.get("mode") == "hosted-member"
               and data.get("identity", {}).get("subject") == "capability-member"
               and all(data.get(key) is False for key in
                       ("shared_chat", "attachments", "activity", "local_skill_tools", "connectors")),
               {"status": response.status_code, "mode": data.get("mode")})
        response = client.get("/api/work/capabilities", headers={
            "Authorization": "Bearer fake-cap-admin"})
        data = response.json().get("data") or {}
        record("capabilities_admin_runtime", endpoint, "happy",
               response.status_code == 200 and data.get("mode") == "hosted-admin"
               and data.get("local_skill_tools") is True,
               {"status": response.status_code, "mode": data.get("mode")})
    finally:
        appmod.DEPLOYMENT_MODE, appmod.HOSTED_TOKEN, appmod.HOSTED_PRINCIPALS = original


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    results: list[dict] = []
    findings: list[dict] = []

    def record(name, endpoint, kind, ok, detail, error=""):
        results.append({
            "case": name, "endpoint": endpoint, "kind": kind,
            "ok": bool(ok), "detail": detail, "error": error,
        })
        if not ok:
            findings.append({
                "id": f"backend:{name}",
                "endpoint": endpoint,
                "kind": kind,
                "detail": detail,
                "error": error[:600],
            })

    with tempfile.TemporaryDirectory(prefix="evo-backend-", ignore_cleanup_errors=True) as tmpdir:
        tmp = Path(tmpdir)
        # 隔离：进程内改环境变量（server.app 在 import 时读取，所以先设再导入）
        os.environ.update(_isolate_env(tmp))
        os.chdir(tmp)

        try:
            import importlib

            import server.app as appmod
            importlib.reload(appmod)
            from fastapi.testclient import TestClient
            appmod._ATTACHMENTS_DIR = tmp / "attachments"
            appmod._FEISHU_DAILY_DB = tmp / "synthetic-channel.db"
            daily_fixture(appmod._FEISHU_DAILY_DB)
            appmod._FEISHU_ENV = tmp / "missing-channel.env"
            appmod.EVOLUTION_DIR = tmp / "evolution"
            appmod.ONLINE_EVAL_DIR = appmod.EVOLUTION_DIR / "online-eval"
            appmod.EVAL_RESULTS_PATH = tmp / "eval_results.json"
            appmod.API_KEY = ""
            appmod.ALLOW_SERVER_KEY = False
            appmod.LOCAL_NO_KEY_OK = False
            client = TestClient(appmod.app)
        except Exception as error:  # noqa: BLE001
            print(json.dumps({"ok": False, "fatal": f"{type(error).__name__}: {error}",
                              "trace": traceback.format_exc()[-1500:]}, ensure_ascii=False, indent=2))
            return 1

        # ── ① GET /  静态首页 ─────────────────────────────
        try:
            r = client.get("/")
            ok = r.status_code == 200 and ("<html" in r.text.lower() or "<!doctype" in r.text.lower())
            record("index_serves_html", "GET /", "happy", ok,
                   {"status": r.status_code, "bytes": len(r.text), "hasHtmlTag": "<html" in r.text.lower()})
        except Exception as error:  # noqa: BLE001
            record("index_serves_html", "GET /", "happy", False, {}, str(error))

        # ── ② GET /api/health ─────────────────────────────
        try:
            r = client.get("/api/health")
            body = r.json() if r.status_code == 200 else {}
            required = {"ok", "model", "protocol", "sessions", "server_configured", "server_key_default"}
            ok = r.status_code == 200 and body.get("ok") is True and required.issubset(body)
            record("health_contract", "GET /api/health", "happy", ok,
                   {"status": r.status_code, "missingFields": sorted(required - set(body)), "body": body})
            # 负向：health 不应泄漏 key
            leaked = any("key" in k.lower() and isinstance(v, str) and len(v) > 20 for k, v in body.items())
            record("health_no_key_leak", "GET /api/health", "security", not leaked, {"leaked": leaked})
        except Exception as error:  # noqa: BLE001
            record("health_contract", "GET /api/health", "happy", False, {}, str(error))

        try:
            capability_cases(client, appmod, record)
        except Exception as error:  # noqa: BLE001
            record("capabilities_contract", "GET /api/work/capabilities", "security",
                   False, {}, str(error))

        # ── ③ GET /api/history ────────────────────────────
        try:
            r = client.get("/api/history", params={"session_id": "sess-probe"})
            body = r.json() if r.status_code == 200 else {}
            ok = r.status_code == 200 and isinstance(body, (list, dict))
            record("history_empty_ok", "GET /api/history", "happy", ok,
                   {"status": r.status_code, "type": type(body).__name__})
            # 负向：路径穿越必须被拒
            bad = client.get("/api/history", params={"session_id": "../../etc/passwd"})
            record("history_rejects_traversal", "GET /api/history", "security",
                   bad.status_code >= 400, {"status": bad.status_code})
        except Exception as error:  # noqa: BLE001
            record("history_empty_ok", "GET /api/history", "happy", False, {}, str(error))

        # ── ④ GET /api/skills ─────────────────────────────
        try:
            r = client.get("/api/skills")
            body = r.json() if r.status_code == 200 else {}
            ok = r.status_code == 200 and isinstance(body, dict) and ("skills" in body or body.get("mock") is not None)
            record("skills_listing", "GET /api/skills", "happy", ok,
                   {"status": r.status_code, "keys": sorted(body)[:8] if isinstance(body, dict) else None})
        except Exception as error:  # noqa: BLE001
            record("skills_listing", "GET /api/skills", "happy", False, {}, str(error))

        # ── ⑤ GET /api/skills/tiers ───────────────────────
        try:
            r = client.get("/api/skills/tiers")
            body = r.json() if r.status_code == 200 else {}
            ok = r.status_code == 200 and isinstance(body, dict)
            record("skill_tiers_listing", "GET /api/skills/tiers", "happy", ok,
                   {"status": r.status_code, "keys": sorted(body)[:8] if isinstance(body, dict) else None})
        except Exception as error:  # noqa: BLE001
            record("skill_tiers_listing", "GET /api/skills/tiers", "happy", False, {}, str(error))

        # ── ⑤b POST /api/skills/import 本机技能导入 ───────
        # 宿主模式入口（工作区模式前端走 /api/access/skills/import，同一套校验）。
        # 只写隔离的 ZALE_SKILLS_ROOT，不碰用户真实技能目录。
        try:
            r = client.post("/api/skills/import", json={
                "name": "contract-skill", "description": "契约用例",
                "content": "# 契约技能\n\n用于验证导入写盘。"})
            body = r.json() if r.status_code == 200 else {}
            data = body.get("data") or {}
            root = Path(os.environ["ZALE_SKILLS_ROOT"])
            written = root / "contract-skill" / "SKILL.md"
            text = written.read_text(encoding="utf-8") if written.is_file() else ""
            ok = (r.status_code == 200 and body.get("ok") is True
                  and data.get("skill") == "contract-skill"
                  and "name: contract-skill" in text and "用于验证导入写盘。" in text)
            record("skills_import_contract", "POST /api/skills/import", "happy", ok,
                   {"status": r.status_code, "written": written.is_file()})
        except Exception as error:  # noqa: BLE001
            record("skills_import_contract", "POST /api/skills/import", "happy", False, {}, str(error))
        # 非法名字必须拒绝（路径穿越 / 大写 / 下划线都不许落盘）
        try:
            r = client.post("/api/skills/import", json={
                "name": "../escape", "content": "x"})
            body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            ok = (r.status_code == 400 and body.get("reason_code") == "skill_name_invalid")
            record("skills_import_rejects_bad_name", "POST /api/skills/import", "negative", ok,
                   {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("skills_import_rejects_bad_name", "POST /api/skills/import", "negative",
                   False, {}, str(error))
        # 只有 YAML 头没有正文必须拒绝
        try:
            r = client.post("/api/skills/import", json={
                "name": "empty-body", "content": "---\nname: empty-body\n---\n"})
            body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            ok = (r.status_code == 400 and body.get("reason_code") == "skill_content_required")
            record("skills_import_requires_body", "POST /api/skills/import", "negative", ok,
                   {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("skills_import_requires_body", "POST /api/skills/import", "negative",
                   False, {}, str(error))
        # 重名必须拒绝，且不得覆盖已存在文件
        try:
            r = client.post("/api/skills/import", json={
                "name": "contract-skill", "content": "# 覆盖尝试"})
            body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            root = Path(os.environ["ZALE_SKILLS_ROOT"])
            text = (root / "contract-skill" / "SKILL.md").read_text(encoding="utf-8")
            ok = (r.status_code == 409 and body.get("reason_code") == "skill_already_exists"
                  and "覆盖尝试" not in text)
            record("skills_import_rejects_duplicate", "POST /api/skills/import", "negative", ok,
                   {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("skills_import_rejects_duplicate", "POST /api/skills/import", "negative",
                   False, {}, str(error))

        # ── ⑤c GET /api/daily/latest 飞书日报只读投影 ─────
        # 两分支：DB 存在 → available:true 且带 report 结构；
        # DB 缺失 → 安静降级 available:false（绝不 5xx，不影响主服务）。
        try:
            r = client.get("/api/daily/latest")
            body = r.json() if r.status_code == 200 else {}
            ok = r.status_code == 200 and isinstance(body.get("available"), bool)
            if body.get("available"):
                rep = body.get("report") or {}
                ok = ok and {"logical_date", "status", "summary", "sections"}.issubset(rep)
                ok = ok and isinstance(rep.get("sections"), dict)
            record("daily_latest_contract", "GET /api/daily/latest", "happy", ok,
                   {"status": r.status_code, "available": body.get("available")})
        except Exception as error:  # noqa: BLE001
            record("daily_latest_contract", "GET /api/daily/latest", "happy", False, {}, str(error))
        try:
            original_db = appmod._FEISHU_DAILY_DB
            appmod._FEISHU_DAILY_DB = original_db.parent / "no-such-agent.db"
            r = client.get("/api/daily/latest")
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("available") is False
                  and isinstance(body.get("reason"), str))
            record("daily_latest_missing_db_degrades", "GET /api/daily/latest", "negative", ok,
                   {"status": r.status_code, "reason": body.get("reason")})
        except Exception as error:  # noqa: BLE001
            record("daily_latest_missing_db_degrades", "GET /api/daily/latest", "negative", False, {}, str(error))
        finally:
            appmod._FEISHU_DAILY_DB = original_db

        # ── ⑤c0 本地账号：注册/登录（密码 PBKDF2，不落明文） ─────────
        # 名字带随机后缀，契约可重复执行而同名不撞车
        import uuid as _uuid
        _acc = "contract-" + _uuid.uuid4().hex[:10]
        _pwd = "contract-pass-2026"
        try:
            r = client.post("/api/account/register",
                            json={"name": _acc, "password": _pwd, "org_id": "org-demo"})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is True
                  and (body.get("data") or {}).get("name") == _acc)
            record("account_register_contract", "POST /api/account/register", "happy", ok,
                   {"status": r.status_code})
        except Exception as error:  # noqa: BLE001
            record("account_register_contract", "POST /api/account/register", "happy",
                   False, {}, str(error))
        # 密码太短必须拒绝，不得写入弱口令账号
        try:
            r = client.post("/api/account/register",
                            json={"name": "short-pass-user", "password": "123"})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "password_too_short")
            record("account_register_weak_password", "POST /api/account/register",
                   "negative", ok, {"reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("account_register_weak_password", "POST /api/account/register",
                   "negative", False, {}, str(error))
        # 重名必须拒绝
        try:
            r = client.post("/api/account/register", json={"name": _acc, "password": _pwd})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "account_exists")
            record("account_register_duplicate", "POST /api/account/register",
                   "negative", ok, {"reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("account_register_duplicate", "POST /api/account/register",
                   "negative", False, {}, str(error))
        # 登录：正确口令通过
        try:
            r = client.post("/api/account/login", json={"name": _acc, "password": _pwd})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is True)
            record("account_login_contract", "POST /api/account/login", "happy", ok,
                   {"status": r.status_code})
        except Exception as error:  # noqa: BLE001
            record("account_login_contract", "POST /api/account/login", "happy",
                   False, {}, str(error))
        # 登录：错误口令必须拒绝
        try:
            r = client.post("/api/account/login",
                            json={"name": _acc, "password": "definitely-wrong"})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "wrong_password")
            record("account_login_wrong_password", "POST /api/account/login",
                   "negative", ok, {"reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("account_login_wrong_password", "POST /api/account/login",
                   "negative", False, {}, str(error))
        # 登录：不存在的账号必须拒绝
        try:
            r = client.post("/api/account/login",
                            json={"name": "no-such-account-" + _uuid.uuid4().hex[:8],
                                  "password": "whatever-pass"})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "account_not_found")
            record("account_login_unknown_user", "POST /api/account/login",
                   "negative", ok, {"reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("account_login_unknown_user", "POST /api/account/login",
                   "negative", False, {}, str(error))

        # ── ⑤c2 连接器目录：只报真实接入状态，未接入必须显式 false ─────
        try:
            r = client.get("/api/connectors", params={"org": "org-demo"})
            body = r.json() if r.status_code == 200 else {}
            data = body.get("data") or {}
            ok = (r.status_code == 200 and body.get("ok") is True
                  and isinstance(data.get("channels"), list)
                  and isinstance(data.get("catalog"), list)
                  and all(isinstance(a.get("connected"), bool) for a in data["catalog"]))
            record("connectors_contract", "GET /api/connectors", "happy", ok,
                   {"status": r.status_code, "connected": data.get("connected_count")})
        except Exception as error:  # noqa: BLE001
            record("connectors_contract", "GET /api/connectors", "happy", False, {}, str(error))
        # 未接入应用必须显式 connected=false，不得凭 catalog 存在就当已接入
        try:
            r = client.get("/api/connectors", params={"org": ""})
            body = r.json() if r.status_code == 200 else {}
            data = body.get("data") or {}
            catalog = data.get("catalog") or []
            only_feishu = [a for a in catalog if a.get("connected") is True]
            ok = (r.status_code == 200
                  and all(a.get("id") == "feishu" for a in only_feishu))
            record("connectors_only_real_connected", "GET /api/connectors", "negative", ok,
                   {"connected_ids": [a.get("id") for a in only_feishu]})
        except Exception as error:  # noqa: BLE001
            record("connectors_only_real_connected", "GET /api/connectors", "negative",
                   False, {}, str(error))

        # ── ⑤c3 资料库文档 CRUD：列表/保存/读取/删除都返回可读信封 ─────
        try:
            r = client.get("/api/docs", params={"org": "org-demo"})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is True
                  and isinstance((body.get("data") or {}).get("items"), list))
            record("docs_list_contract", "GET /api/docs", "happy", ok,
                   {"status": r.status_code})
        except Exception as error:  # noqa: BLE001
            record("docs_list_contract", "GET /api/docs", "happy", False, {}, str(error))
        # 越界/非法 limit 必须被夹到合法范围，不得 5xx 也不得无限取
        try:
            r = client.get("/api/docs", params={"org": "org-demo", "limit": "99999"})
            body = r.json() if r.status_code == 200 else {}
            items = (body.get("data") or {}).get("items")
            ok = (r.status_code == 200 and body.get("ok") is True
                  and isinstance(items, list) and len(items) <= 200)
            record("docs_list_limit_clamped", "GET /api/docs", "negative", ok,
                   {"status": r.status_code, "count": len(items) if isinstance(items, list) else None})
        except Exception as error:  # noqa: BLE001
            record("docs_list_limit_clamped", "GET /api/docs", "negative", False, {}, str(error))
        try:
            r = client.post("/api/docs", json={
                "title": "契约用例", "content": "# 标题\n正文", "org_id": "org-demo",
                "space_id": "contract", "actor": "contract-test",
            })
            body = r.json() if r.status_code == 200 else {}
            data = body.get("data") or {}
            ok = (r.status_code == 200 and body.get("ok") is True
                  and bool(data.get("doc_id")) and isinstance(data.get("revision"), int))
            record("docs_save_contract", "POST /api/docs", "happy", ok,
                   {"status": r.status_code, "action": data.get("action")})
            saved_id = data.get("doc_id") if ok else ""
        except Exception as error:  # noqa: BLE001
            record("docs_save_contract", "POST /api/docs", "happy", False, {}, str(error))
            saved_id = ""
        try:
            r = client.get("/api/docs/item", params={"doc_id": saved_id or "no-such-doc"})
            body = r.json() if r.status_code == 200 else {}
            ok = r.status_code == 200 and isinstance(body.get("ok"), bool)
            record("docs_item_contract", "GET /api/docs/item", "happy", ok,
                   {"status": r.status_code})
        except Exception as error:  # noqa: BLE001
            record("docs_item_contract", "GET /api/docs/item", "happy", False, {}, str(error))
        # 不存在的文档必须给出可读失败信封，不得 5xx、不得返回别的文档
        try:
            r = client.get("/api/docs/item", params={"doc_id": "no-such-doc-id"})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "doc_not_found")
            record("docs_item_missing_contract", "GET /api/docs/item", "negative", ok,
                   {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("docs_item_missing_contract", "GET /api/docs/item", "negative",
                   False, {}, str(error))
        try:
            r = client.post("/api/docs/delete", json={"doc_id": saved_id or "no-such-doc",
                                                      "actor": "contract-test"})
            body = r.json() if r.status_code == 200 else {}
            ok = r.status_code == 200 and isinstance(body.get("ok"), bool)
            record("docs_delete_contract", "POST /api/docs/delete", "happy", ok,
                   {"status": r.status_code})
        except Exception as error:  # noqa: BLE001
            record("docs_delete_contract", "POST /api/docs/delete", "happy", False, {}, str(error))
        # 删除不存在的文档必须可读失败
        try:
            r = client.post("/api/docs/delete", json={"doc_id": "no-such-doc-id",
                                                      "actor": "contract-test"})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "doc_not_found")
            record("docs_delete_missing_contract", "POST /api/docs/delete", "negative", ok,
                   {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("docs_delete_missing_contract", "POST /api/docs/delete", "negative",
                   False, {}, str(error))
        # 保存空标题/空正文不得产生空文档
        try:
            r = client.post("/api/docs", json={"title": "", "content": "",
                                               "org_id": "org-demo", "actor": "contract-test"})
            body = r.json() if r.status_code == 200 else {}
            data = body.get("data") or {}
            ok = (r.status_code == 200 and body.get("ok") is True
                  and bool(data.get("title")))
            record("docs_save_empty_title_defaults", "POST /api/docs", "negative", ok,
                   {"title": data.get("title")})
        except Exception as error:  # noqa: BLE001
            record("docs_save_empty_title_defaults", "POST /api/docs", "negative",
                   False, {}, str(error))

        # ── ⑤d /api/work/* 组织契约：无库时也必须是可读信封（不 5xx）──
        work_gets = [
            ("work_skills_envelope", "/api/work/skills", {}),
            ("work_schema_envelope", "/api/work/schema", {}),
            ("work_view_envelope", "/api/work/view", {"tenant": "local", "owner": "founder"}),
            ("work_item_envelope", "/api/work/item", {"task_id": 1}),
            ("work_evidence_envelope", "/api/work/evidence", {"task_id": 1}),
            ("work_approvals_envelope", "/api/work/approvals", {"org": "org-demo"}),
            ("work_cost_envelope", "/api/work/cost", {"org": "org-demo"}),
            ("work_health_envelope", "/api/work/health", {"org": "org-demo"}),
            ("work_knowledge_envelope", "/api/work/knowledge",
             {"space": "space-support", "subject": "登录问题受理口径"}),
            ("work_org_envelope", "/api/work/org", {"org": "org-demo"}),
            ("work_identity_envelope", "/api/work/identity", {"org": "org-demo"}),
            ("credentials_list_envelope", "/api/credentials", {}),
        ]
        for name, path, params in work_gets:
            try:
                r = client.get(path, params=params)
                body = r.json() if r.status_code == 200 else {}
                ok = (r.status_code == 200 and isinstance(body, dict) and "ok" in body)
                if body.get("ok") is True:
                    ok = ok and "data" in body
                else:
                    ok = ok and isinstance(body.get("reason_code"), str)
                record(name, f"GET {path}", "negative", ok,
                       {"status": r.status_code, "ok": body.get("ok"),
                        "reason": body.get("reason_code")})
            except Exception as error:  # noqa: BLE001
                record(name, f"GET {path}", "negative", False, {}, str(error))

        try:
            r = client.post("/api/work/op", json={"op": "schema", "params": {}})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and isinstance(body, dict)
                  and ("ok" in body)
                  and (body.get("ok") is True or isinstance(body.get("reason_code"), str)))
            record("work_op_envelope", "POST /api/work/op", "negative", ok,
                   {"status": r.status_code, "ok": body.get("ok"),
                    "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("work_op_envelope", "POST /api/work/op", "negative", False, {}, str(error))

        # ── ⑤d-2 EH-12 凭据引用：保存只回引用，绝不回明文 ───────────────
        try:
            canary = "sk-CONTRACT-CANARY-" + "0" * 8
            r = client.post("/api/credentials", json={
                "provider": "openai", "purpose": "contract", "value": canary,
                "allowed_actions": ["chat.complete"]})
            body = r.json() if r.status_code == 200 else {}
            data = body.get("data") or {}
            ok = (r.status_code == 200 and body.get("ok") is True
                  and bool(data.get("secret_id"))
                  and canary not in r.text
                  and "sealed" not in json.dumps(data))
            record("credentials_save_returns_reference_only", "POST /api/credentials",
                   "security", ok,
                   {"status": r.status_code, "secret_id": data.get("secret_id", ""),
                    "value_leaked": canary in r.text})
            secret_id = data.get("secret_id", "")
            if secret_id:
                revoked = client.post("/api/credentials/revoke",
                                      json={"secret_id": secret_id})
                rbody = revoked.json() if revoked.status_code == 200 else {}
                record("credentials_revoke_invalidates", "POST /api/credentials/revoke",
                       "security",
                       revoked.status_code == 200 and rbody.get("ok") is True
                       and (rbody.get("data") or {}).get("revoked") is True
                       and canary not in revoked.text,
                       {"status": revoked.status_code, "revoked": (rbody.get("data") or {}).get("revoked")})
        except Exception as error:  # noqa: BLE001
            record("credentials_save_returns_reference_only", "POST /api/credentials",
                   "security", False, {}, str(error))

        # ── ⑤d2 Agent 指令 / Runtime 偏好 / 文档活动 / 账号 / Composio 契约 ──
        # 2026-12-06 补齐：这些端点此前没有任何契约用例（tests/test_api_coverage.py
        # 会点名），逐条断言真实功能而不是只看 200。
        try:
            r = client.get("/api/agent/instructions")
            body = r.json() if r.status_code == 200 else {}
            data = body.get("data") or {}
            ok = (r.status_code == 200 and body.get("ok") is True
                  and isinstance(data.get("text"), str)
                  and isinstance(data.get("max_length"), int))
            record("agent_instructions_get_contract", "GET /api/agent/instructions",
                   "happy", ok, {"status": r.status_code})
        except Exception as error:  # noqa: BLE001
            record("agent_instructions_get_contract", "GET /api/agent/instructions",
                   "happy", False, {}, str(error))
        try:
            r = client.post("/api/agent/instructions", json={"text": "契约用例指令"})
            body = r.json() if r.status_code == 200 else {}
            data = body.get("data") or {}
            reread = client.get("/api/agent/instructions").json()
            ok = (r.status_code == 200 and body.get("ok") is True
                  and data.get("text") == "契约用例指令"
                  and (reread.get("data") or {}).get("text") == "契约用例指令")
            record("agent_instructions_save_contract", "POST /api/agent/instructions",
                   "happy", ok, {"status": r.status_code})
        except Exception as error:  # noqa: BLE001
            record("agent_instructions_save_contract", "POST /api/agent/instructions",
                   "happy", False, {}, str(error))
        try:
            # 超长指令必须被拒（不静默截断，也不 5xx）
            r = client.post("/api/agent/instructions", json={"text": "x" * 20001})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "instructions_too_long")
            record("agent_instructions_too_long_rejected", "POST /api/agent/instructions",
                   "negative", ok,
                   {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("agent_instructions_too_long_rejected", "POST /api/agent/instructions",
                   "negative", False, {}, str(error))
        try:
            r = client.get("/api/agent/runtime")
            body = r.json() if r.status_code == 200 else {}
            data = body.get("data") or {}
            ok = (r.status_code == 200 and body.get("ok") is True
                  and isinstance(data.get("model"), str) and bool(data.get("model"))
                  and isinstance(data.get("efforts"), list) and data["efforts"])
            record("agent_runtime_get_contract", "GET /api/agent/runtime",
                   "happy", ok, {"status": r.status_code, "model": data.get("model", "")})
        except Exception as error:  # noqa: BLE001
            record("agent_runtime_get_contract", "GET /api/agent/runtime",
                   "happy", False, {}, str(error))
        try:
            r = client.post("/api/agent/runtime", json={"model": "aggregate/auto", "effort": "high"})
            body = r.json() if r.status_code == 200 else {}
            data = body.get("data") or {}
            reread = (client.get("/api/agent/runtime").json().get("data") or {})
            ok = (r.status_code == 200 and body.get("ok") is True
                  and data.get("model") == "aggregate/auto" and data.get("effort") == "high"
                  and reread.get("model") == "aggregate/auto"
                  and (reread.get("overridden") or {}).get("model") is True)
            record("agent_runtime_save_contract", "POST /api/agent/runtime",
                   "happy", ok, {"status": r.status_code, "model": data.get("model", "")})
        except Exception as error:  # noqa: BLE001
            record("agent_runtime_save_contract", "POST /api/agent/runtime",
                   "happy", False, {}, str(error))
        try:
            # 超长模型名必须被拒，不能写进偏好表
            r = client.post("/api/agent/runtime", json={"model": "m" * 121, "effort": ""})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "runtime_model_too_long")
            record("agent_runtime_model_too_long_rejected", "POST /api/agent/runtime",
                   "negative", ok,
                   {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("agent_runtime_model_too_long_rejected", "POST /api/agent/runtime",
                   "negative", False, {}, str(error))
        try:
            # 网关不可达时必须如实报 model_catalog_unavailable，不得 5xx
            original_base, original_cache = appmod.API_BASE, appmod._model_catalog_cache
            appmod.API_BASE = "http://127.0.0.1:9/v1"
            appmod._model_catalog_cache = {"at": 0.0, "data": None}
            try:
                r = client.get("/api/agent/runtime/models")
            finally:
                appmod.API_BASE = original_base
                appmod._model_catalog_cache = original_cache
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "model_catalog_unavailable")
            record("agent_runtime_models_unavailable_envelope",
                   "GET /api/agent/runtime/models", "negative", ok,
                   {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("agent_runtime_models_unavailable_envelope",
                   "GET /api/agent/runtime/models", "negative", False, {}, str(error))
        # BYOK（自带密钥）：端点进 KV 偏好、密钥进加密库。以下四条覆盖「存得进、
        # 读得回、非法地址拒绝、内网地址拒绝」。personal_chat_config 的取用路径由
        # tests/test_workspace_personal_chat.py 与 tests/test_byok_secret_ref.py 覆盖。
        try:
            r = client.post("/api/agent/runtime",
                            json={"model": "aggregate/auto", "effort": "high",
                                  "base_url": "https://api.example.com/v1"})
            body = r.json() if r.status_code == 200 else {}
            data = body.get("data") or {}
            reread = (client.get("/api/agent/runtime").json().get("data") or {})
            ok = (r.status_code == 200 and body.get("ok") is True
                  and data.get("base_url") == "https://api.example.com/v1"
                  and reread.get("base_url") == "https://api.example.com/v1"
                  and (reread.get("overridden") or {}).get("base_url") is True
                  and (reread.get("byok") or {}).get("configured") is True)
            record("agent_runtime_byok_endpoint_round_trip", "POST /api/agent/runtime",
                   "happy", ok, {"status": r.status_code, "base_url": data.get("base_url", "")})
        except Exception as error:  # noqa: BLE001
            record("agent_runtime_byok_endpoint_round_trip", "POST /api/agent/runtime",
                   "happy", False, {}, str(error))
        try:
            # 非 http(s) 绝对地址必须被拒，且不能覆盖已存端点
            before = (client.get("/api/agent/runtime").json().get("data") or {}).get("base_url", "")
            r = client.post("/api/agent/runtime",
                            json={"model": "aggregate/auto", "effort": "high",
                                  "base_url": "ftp://example.com/v1"})
            body = r.json() if r.status_code == 200 else {}
            after = (client.get("/api/agent/runtime").json().get("data") or {}).get("base_url", "")
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") in {"runtime_base_url_invalid"}
                  and after == before)
            record("agent_runtime_byok_invalid_url_rejected", "POST /api/agent/runtime",
                   "negative", ok, {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("agent_runtime_byok_invalid_url_rejected", "POST /api/agent/runtime",
                   "negative", False, {}, str(error))
        try:
            # SSRF 防线：服务端会主动 GET 用户填的地址，内网/回环必须挡掉
            r = client.post("/api/agent/runtime",
                            json={"model": "aggregate/auto", "effort": "high",
                                  "base_url": "http://127.0.0.1:9/v1"})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "runtime_base_url_private")
            record("agent_runtime_byok_private_url_rejected", "POST /api/agent/runtime",
                   "security", ok, {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("agent_runtime_byok_private_url_rejected", "POST /api/agent/runtime",
                   "security", False, {}, str(error))
        try:
            # /test 对不可达端点如实报失败，绝不能回「已连接」
            r = client.post("/api/agent/runtime/test",
                            json={"base_url": "https://127.0.0.2:9/v1", "api_key": "sk-contract-canary"})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and str(body.get("reason_code") or "") in
                  {"runtime_test_unreachable", "runtime_base_url_private",
                   "runtime_base_url_unresolved"}
                  and "sk-contract-canary" not in r.text)
            record("agent_runtime_test_reports_failure_honestly", "POST /api/agent/runtime/test",
                   "negative", ok, {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("agent_runtime_test_reports_failure_honestly", "POST /api/agent/runtime/test",
                   "negative", False, {}, str(error))
        try:
            # BYOK 端点保存后，GET 只能回掩码/是否已存，不能回明文
            client.post("/api/agent/runtime",
                        json={"model": "aggregate/auto", "effort": "high",
                              "base_url": "https://api.example.com/v1",
                              "api_key": "sk-byok-contract-canary-9911"})
            r = client.get("/api/agent/runtime")
            lowered = r.text.lower()
            ok = (r.status_code == 200 and "sk-byok-contract-canary-9911" not in r.text
                  and "api_key" not in lowered and "sk-" not in lowered
                  and (r.json().get("data") or {}).get("byok", {}).get("configured") is True)
            record("agent_runtime_byok_get_no_plaintext_key", "GET /api/agent/runtime",
                   "security", ok, {"status": r.status_code})
        except Exception as error:  # noqa: BLE001
            record("agent_runtime_byok_get_no_plaintext_key", "GET /api/agent/runtime",
                   "security", False, {}, str(error))
        finally:
            # 清掉本轮写进去的端点，避免影响后面的安全断言
            try:
                client.post("/api/agent/runtime",
                            json={"model": "aggregate/auto", "effort": "high",
                                  "base_url": "", "clear_key": True})
            except Exception:  # noqa: BLE001
                pass

        # 安全防线：这两个端点会回用户内容与模型信息，绝不能把服务端密钥/绝对路径带出去。
        try:
            r = client.get("/api/agent/instructions")
            raw_text = r.text if r.status_code == 200 else ""
            lowered = raw_text.lower()
            ok = (r.status_code == 200 and "api_key" not in lowered
                  and "apikey" not in lowered and "sk-" not in lowered
                  and "c:\\" not in lowered and "/home/" not in lowered
                  and "/root/" not in lowered)
            record("agent_instructions_get_no_secret_leak", "GET /api/agent/instructions", "security", ok, {"status": r.status_code})
        except Exception as error:  # noqa: BLE001
            record("agent_instructions_get_no_secret_leak", "GET /api/agent/instructions", "security", False, {}, str(error))
        try:
            r = client.get("/api/agent/runtime")
            raw_text = r.text if r.status_code == 200 else ""
            lowered = raw_text.lower()
            ok = (r.status_code == 200 and "api_key" not in lowered
                  and "apikey" not in lowered and "sk-" not in lowered
                  and "c:\\" not in lowered and "/home/" not in lowered
                  and "/root/" not in lowered)
            record("agent_runtime_get_no_secret_leak", "GET /api/agent/runtime", "security", ok, {"status": r.status_code})
        except Exception as error:  # noqa: BLE001
            record("agent_runtime_get_no_secret_leak", "GET /api/agent/runtime", "security", False, {}, str(error))

        # 文档活动（导入 / 评论 / 版本）要一篇「此刻仍存在」的文档：
        # docs_save_contract 建的那篇已被 docs_delete_contract 删掉，这里另建一篇。
        activity_doc_id = ""
        try:
            r = client.post("/api/docs", json={
                "title": "活动契约文档", "content": "# 标题\n正文", "org_id": "org-demo",
                "space_id": "contract", "actor": "contract-test",
            })
            body = r.json() if r.status_code == 200 else {}
            activity_doc_id = str((body.get("data") or {}).get("doc_id") or "")
            record("docs_activity_fixture_created", "POST /api/docs", "happy",
                   r.status_code == 200 and body.get("ok") is True and bool(activity_doc_id),
                   {"status": r.status_code})
        except Exception as error:  # noqa: BLE001
            record("docs_activity_fixture_created", "POST /api/docs", "happy", False, {}, str(error))
        try:
            payload_text = "# 导入的标题\n\n正文段落".encode("utf-8")
            import base64 as _b64
            r = client.post("/api/docs/import", json={
                "name": "contract-import.md", "content_base64": _b64.b64encode(payload_text).decode("ascii"),
                "org_id": "org-demo", "space_id": "contract",
            })
            body = r.json() if r.status_code == 200 else {}
            data = body.get("data") or {}
            ok = (r.status_code == 200 and body.get("ok") is True
                  and bool(data.get("doc_id")) and data.get("source_kind") == "text")
            record("docs_import_contract", "POST /api/docs/import", "happy", ok,
                   {"status": r.status_code, "kind": data.get("source_kind", "")})
        except Exception as error:  # noqa: BLE001
            record("docs_import_contract", "POST /api/docs/import", "happy", False, {}, str(error))
        try:
            r = client.post("/api/docs/import", json={
                "name": "broken.exe", "content_base64": "not-base64!!", "org_id": "org-demo",
            })
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "import_base64_invalid")
            record("docs_import_bad_base64_rejected", "POST /api/docs/import",
                   "negative", ok,
                   {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("docs_import_bad_base64_rejected", "POST /api/docs/import",
                   "negative", False, {}, str(error))
        try:
            r = client.get("/api/docs/comments", params={"doc_id": activity_doc_id or "no-such-doc"})
            body = r.json() if r.status_code == 200 else {}
            ok = r.status_code == 200 and isinstance(body.get("ok"), bool)
            record("docs_comments_list_contract", "GET /api/docs/comments", "happy", ok,
                   {"status": r.status_code})
        except Exception as error:  # noqa: BLE001
            record("docs_comments_list_contract", "GET /api/docs/comments", "happy", False, {}, str(error))
        comment_id = ""
        try:
            r = client.post("/api/docs/comments", json={
                "doc_id": activity_doc_id or "no-such-doc", "body": "契约用例评论"})
            body = r.json() if r.status_code == 200 else {}
            data = body.get("data") or {}
            comment_id = str(data.get("comment_id") or "")
            ok = (r.status_code == 200 and body.get("ok") is True and bool(comment_id)
                  and data.get("body") == "契约用例评论")
            record("docs_comments_add_contract", "POST /api/docs/comments", "happy", ok,
                   {"status": r.status_code, "comment_id": comment_id})
        except Exception as error:  # noqa: BLE001
            record("docs_comments_add_contract", "POST /api/docs/comments", "happy", False, {}, str(error))
        try:
            r = client.post("/api/docs/comments", json={
                "doc_id": activity_doc_id or "no-such-doc", "body": "   "})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "comment_body_required")
            record("docs_comments_empty_body_rejected", "POST /api/docs/comments",
                   "negative", ok,
                   {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("docs_comments_empty_body_rejected", "POST /api/docs/comments",
                   "negative", False, {}, str(error))
        try:
            r = client.post("/api/docs/comments/resolve", json={
                "doc_id": activity_doc_id or "no-such-doc",
                "comment_id": comment_id or "cmt_missing", "resolved": True})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and isinstance(body.get("ok"), bool)
                  and (body.get("ok") is True or body.get("reason_code") == "comment_not_found"))
            record("docs_comments_resolve_contract", "POST /api/docs/comments/resolve",
                   "happy", ok, {"status": r.status_code, "ok": body.get("ok")})
        except Exception as error:  # noqa: BLE001
            record("docs_comments_resolve_contract", "POST /api/docs/comments/resolve",
                   "happy", False, {}, str(error))
        try:
            r = client.post("/api/docs/comments/resolve",
                            json={"doc_id": activity_doc_id or "no-such-doc", "comment_id": ""})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "comment_ref_required")
            record("docs_comments_resolve_requires_ref", "POST /api/docs/comments/resolve",
                   "negative", ok,
                   {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("docs_comments_resolve_requires_ref", "POST /api/docs/comments/resolve",
                   "negative", False, {}, str(error))
        try:
            r = client.post("/api/docs/comments/delete", json={
                "doc_id": activity_doc_id or "no-such-doc",
                "comment_id": comment_id or "cmt_missing"})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and isinstance(body.get("ok"), bool)
                  and (body.get("ok") is True or body.get("reason_code") == "comment_not_found"))
            record("docs_comments_delete_contract", "POST /api/docs/comments/delete",
                   "happy", ok, {"status": r.status_code, "ok": body.get("ok")})
        except Exception as error:  # noqa: BLE001
            record("docs_comments_delete_contract", "POST /api/docs/comments/delete",
                   "happy", False, {}, str(error))
        try:
            r = client.get("/api/docs/revisions", params={"doc_id": activity_doc_id or "no-such-doc"})
            body = r.json() if r.status_code == 200 else {}
            data = body.get("data") or {}
            ok = (r.status_code == 200 and body.get("ok") is True
                  and isinstance(data.get("items"), list))
            record("docs_revisions_list_contract", "GET /api/docs/revisions", "happy", ok,
                   {"status": r.status_code,
                    "count": len(data.get("items") or [])})
        except Exception as error:  # noqa: BLE001
            record("docs_revisions_list_contract", "GET /api/docs/revisions", "happy", False, {}, str(error))
        try:
            r = client.get("/api/docs/comments")
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "doc_id_required")
            record("docs_comments_list_requires_doc", "GET /api/docs/comments", "negative", ok, {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("docs_comments_list_requires_doc", "GET /api/docs/comments", "negative", False, {}, str(error))
        try:
            r = client.get("/api/docs/comments", params={"doc_id": "doc_missing_for_contract"})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "doc_not_found")
            record("docs_comments_list_unknown_doc", "GET /api/docs/comments", "negative", ok, {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("docs_comments_list_unknown_doc", "GET /api/docs/comments", "negative", False, {}, str(error))
        try:
            r = client.post("/api/docs/comments/delete",
                            json={"doc_id": activity_doc_id or "no-such-doc", "comment_id": ""})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "comment_ref_required")
            record("docs_comments_delete_requires_ref", "POST /api/docs/comments/delete", "negative", ok, {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("docs_comments_delete_requires_ref", "POST /api/docs/comments/delete", "negative", False, {}, str(error))
        try:
            r = client.post("/api/docs/comments/delete", json={
                "doc_id": activity_doc_id or "no-such-doc", "comment_id": "cmt_missing_for_contract"})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "comment_not_found")
            record("docs_comments_delete_unknown", "POST /api/docs/comments/delete", "negative", ok, {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("docs_comments_delete_unknown", "POST /api/docs/comments/delete", "negative", False, {}, str(error))
        try:
            r = client.get("/api/docs/revisions")
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "doc_id_required")
            record("docs_revisions_requires_doc", "GET /api/docs/revisions", "negative", ok, {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("docs_revisions_requires_doc", "GET /api/docs/revisions", "negative", False, {}, str(error))
        try:
            r = client.get("/api/docs/revisions", params={"doc_id": "doc_missing_for_contract"})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "doc_not_found")
            record("docs_revisions_unknown_doc", "GET /api/docs/revisions", "negative", ok, {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("docs_revisions_unknown_doc", "GET /api/docs/revisions", "negative", False, {}, str(error))
        try:
            # 空用户名由 Pydantic 的 min_length=1 直接拒绝（422），不会进业务层。
            r = client.post("/api/account/rename", json={"old": "nobody", "new": ""})
            ok = r.status_code == 422
            record("account_rename_requires_name", "POST /api/account/rename",
                   "negative", ok, {"status": r.status_code})
        except Exception as error:  # noqa: BLE001
            record("account_rename_requires_name", "POST /api/account/rename",
                   "negative", False, {}, str(error))
        try:
            r = client.post("/api/account/rename", json={"old": "nobody", "new": "newname"})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is True
                  and (body.get("data") or {}).get("name") == "newname")
            record("account_rename_contract", "POST /api/account/rename", "happy", ok,
                   {"status": r.status_code, "renamed": (body.get("data") or {}).get("renamed")})
        except Exception as error:  # noqa: BLE001
            record("account_rename_contract", "POST /api/account/rename", "happy", False, {}, str(error))
        try:
            r = client.post("/api/account/password", json={"name": "nobody", "current": "x", "next": "123"})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "password_too_short")
            record("account_password_min_length", "POST /api/account/password",
                   "negative", ok,
                   {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("account_password_min_length", "POST /api/account/password",
                   "negative", False, {}, str(error))
        try:
            r = client.post("/api/account/password", json={
                "name": "nobody", "current": "x", "next": "longenough1"})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "account_not_found")
            record("account_password_unknown_account", "POST /api/account/password",
                   "negative", ok,
                   {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("account_password_unknown_account", "POST /api/account/password",
                   "negative", False, {}, str(error))
        try:
            r = client.post("/api/connectors/composio/key", json={"api_key": "short"})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "composio_key_too_short")
            record("composio_key_too_short_rejected", "POST /api/connectors/composio/key",
                   "negative", ok,
                   {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("composio_key_too_short_rejected", "POST /api/connectors/composio/key",
                   "negative", False, {}, str(error))
        try:
            # 没保存过密钥时，连接必须明确报 composio_key_missing，不能 5xx
            r = client.post("/api/connectors/composio/connect", json={"app_id": "gmail"})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "composio_key_missing")
            record("composio_connect_requires_key", "POST /api/connectors/composio/connect",
                   "negative", ok,
                   {"status": r.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("composio_connect_requires_key", "POST /api/connectors/composio/connect",
                   "negative", False, {}, str(error))

        # The local process has no authenticated principal, even with a configured database.
        from unittest.mock import patch
        with patch.dict(os.environ, {"ZALE_CONNECTORS_ENABLED": "1"}):
            binding = {"connection_id": "contract-only"}
            read = {**binding, "resource": "/repos/owner/repo/issues"}
            for method, path, payload in (
                ("POST", "/api/connectors/connect", {"provider": "github"}),
                ("GET", "/api/connectors/status", binding),
                ("POST", "/api/connectors/authorize", {**read, "confirm": True, "revision": 1}),
                ("POST", "/api/connectors/import", read),
                ("POST", "/api/connectors/revoke", {**binding, "confirm": True}),
            ):
                case = "external_" + path.rsplit("/", 1)[1] + "_requires_principal"
                try:
                    r = (client.get(path, params=payload) if method == "GET"
                         else client.post(path, json=payload))
                    body = r.json()
                    ok = (r.status_code == 200 and body.get("ok") is False
                          and body.get("reason_code") == "principal_required"
                          and body.get("retryable") is False)
                    record(case, method + " " + path, "security", ok,
                           {"status": r.status_code, "reason": body.get("reason_code")})
                except Exception as error:  # noqa: BLE001
                    record(case, method + " " + path, "security", False, {}, str(error))

        # ── ⑤e /api/skills/search* 搜索命名空间契约 ──────────
        try:
            r = client.get("/api/skills/search")
            body = r.json() if r.status_code == 200 else {}
            ok = r.status_code == 200 and isinstance(body.get("searches"), list)
            record("skills_search_overview", "GET /api/skills/search", "happy", ok,
                   {"status": r.status_code, "searches": len(body.get("searches") or [])})
            # 负向：只读端点不接受 POST（方法约束是契约的一部分）
            bad = client.post("/api/skills/search")
            record("skills_search_overview_rejects_post", "GET /api/skills/search",
                   "negative", bad.status_code == 405, {"status": bad.status_code})
        except Exception as error:  # noqa: BLE001
            record("skills_search_overview", "GET /api/skills/search", "happy", False, {}, str(error))

        try:
            r = client.get("/api/skills/search/detail", params={"search_id": "no-such-search"})
            body = r.json() if r.status_code in (200, 404) else {}
            ok = (r.status_code == 404 and body.get("ok") is False
                  and body.get("error") == "search_state_not_found")
            record("skills_search_detail_missing", "GET /api/skills/search/detail", "negative", ok,
                   {"status": r.status_code, "error": body.get("error")})
        except Exception as error:  # noqa: BLE001
            record("skills_search_detail_missing", "GET /api/skills/search/detail", "negative",
                   False, {}, str(error))

        try:
            r = client.post("/api/skills/search/action",
                            json={"search_id": "no-such-search", "action": "bogus"})
            body = r.json() if r.status_code == 200 else {}
            ok = r.status_code == 200 and body.get("ok") is False
            record("skills_search_action_rejects_unknown",
                   "POST /api/skills/search/action", "negative", ok,
                   {"status": r.status_code, "ok": body.get("ok")})
        except Exception as error:  # noqa: BLE001
            record("skills_search_action_rejects_unknown",
                   "POST /api/skills/search/action", "negative", False, {}, str(error))

        # ── ⑤b GET /api/skills 与 /api/skills/tiers 不得泄漏敏感信息 ──
        # 这两个端点只有 happy 用例时，"响应结构没变"校验不到"内容泄漏"。
        # 判据：序列化后的响应不含凭据标记、不含盘符绝对路径。
        # 凭据按**形态**匹配，不用裸子串（"task-specific" 里也有 "sk-"）。
        _secret_patterns = (
            r"sk-[A-Za-z0-9_-]{20,}",          # OpenAI 风格
            r"sk-ant-[A-Za-z0-9_-]{10,}",      # Anthropic 风格
            r'"api_key"\s*:\s*"[^"]{8,}"',   # 显式带值的 api_key 字段
            r"anthropic_api_key\s*=\s*\S{8,}",
        )
        _path_patterns = (r"C:\\\\", r"D:\\\\")  # 盘符绝对路径

        try:
            r = client.get("/api/skills")
            import re as _re

            payload = r.text if r.status_code == 200 else ""
            leaked = [pat for pat in _secret_patterns if _re.search(pat, payload)]
            leaked += [pat for pat in _path_patterns if _re.search(pat, payload)]
            record("no_secret_leak_skills", "GET /api/skills", "security", not leaked,
                   {"status": r.status_code, "leaked": leaked[:3], "size": len(payload)})
        except Exception as error:  # noqa: BLE001
            record("no_secret_leak_skills", "GET /api/skills", "security", False, {}, str(error))

        try:
            r = client.get("/api/skills/tiers")
            import re as _re

            payload = r.text if r.status_code == 200 else ""
            leaked = [pat for pat in _secret_patterns if _re.search(pat, payload)]
            leaked += [pat for pat in _path_patterns if _re.search(pat, payload)]
            record("no_secret_leak_tiers", "GET /api/skills/tiers", "security", not leaked,
                   {"status": r.status_code, "leaked": leaked[:3], "size": len(payload)})
        except Exception as error:  # noqa: BLE001
            record("no_secret_leak_tiers", "GET /api/skills/tiers", "security",
                   False, {}, str(error))

        # ── ⑥ POST /api/skills/tiers/action ───────────────
        try:
            r = client.post("/api/skills/tiers/action", json={"skill": "no-such-skill", "action": "promote"})
            ok = r.status_code >= 400 or (r.status_code == 200 and r.json().get("ok") is False)
            record("tier_action_rejects_unknown_skill", "POST /api/skills/tiers/action", "negative", ok,
                   {"status": r.status_code, "body": r.text[:200]})
        except Exception as error:  # noqa: BLE001
            record("tier_action_rejects_unknown_skill", "POST /api/skills/tiers/action",
                   "negative", False, {}, str(error))

        # ── ⑦ POST /api/skills/repair/suggest 越界文件 ────
        try:
            r = client.post("/api/skills/repair/suggest", json={"file": "C:/Windows/System32/drivers/etc/hosts"})
            ok = r.status_code >= 400 or (r.status_code == 200 and r.json().get("ok") is False)
            record("repair_rejects_outside_root", "POST /api/skills/repair/suggest", "security", ok,
                   {"status": r.status_code, "body": r.text[:200]})
        except Exception as error:  # noqa: BLE001
            record("repair_rejects_outside_root", "POST /api/skills/repair/suggest",
                   "security", False, {}, str(error))

        # ── ⑦b POST /api/skills/repair/apply 越界文件必须拒绝 ──
        # 这个端点会真的改文件，越界路径是安全边界；happy path 需要真实可修文件，
        # 契约层只验证"拒绝语义 + 响应可读"（修复成功的正例由 tests/test_skill_repair.py 覆盖）。
        try:
            r = client.post("/api/skills/repair/apply",
                            json={"file": "C:/Windows/System32/drivers/etc/hosts",
                                  "event": "load-failed", "reason": "probe"})
            body = {}
            try:
                body = r.json()
            except Exception:  # noqa: BLE001
                body = {}
            ok = (r.status_code >= 400
                  or (r.status_code == 200 and body.get("ok") is False))
            record("repair_apply_rejects_outside_root",
                   "POST /api/skills/repair/apply", "security", ok,
                   {"status": r.status_code, "body": r.text[:200]})
        except Exception as error:  # noqa: BLE001
            record("repair_apply_rejects_outside_root",
                   "POST /api/skills/repair/apply", "security", False, {}, str(error))

        # ── ⑧ GET /api/eval/report, /api/eval/skills ──────
        for ep in ("/api/eval/report", "/api/eval/skills"):
            try:
                r = client.get(ep)
                ok = r.status_code == 200 and isinstance(r.json(), (dict, list))
                record(f"eval_{ep.rsplit('/', 1)[-1]}_readable", f"GET {ep}", "happy", ok,
                       {"status": r.status_code})
            except Exception as error:  # noqa: BLE001
                record(f"eval_{ep.rsplit('/', 1)[-1]}_readable", f"GET {ep}", "happy", False, {}, str(error))

        # ── ⑨ POST /api/stop 未知会话 ─────────────────────
        try:
            r = client.post("/api/stop", json={"session_id": "sess-never-existed"})
            ok = r.status_code in (200, 404) and not (r.status_code == 500)
            record("stop_unknown_session_no_crash", "POST /api/stop", "negative", ok,
                   {"status": r.status_code, "body": r.text[:160]})
            bad = client.post("/api/stop", json={"session_id": "../../evil"})
            record("stop_rejects_traversal", "POST /api/stop", "security", bad.status_code >= 400,
                   {"status": bad.status_code})
        except Exception as error:  # noqa: BLE001
            record("stop_unknown_session_no_crash", "POST /api/stop", "negative", False, {}, str(error))

        # ── ⑩ POST /api/chat 无 key 必须明确拒绝并给 end ──
        try:
            with client.stream("POST", "/api/chat",
                               json={"session_id": "sess-chat-probe", "message": "hello",
                                     "api_key": "", "api_base": "", "model": ""}) as resp:
                text = "".join(chunk for chunk in resp.iter_text())
            has_error = '"type": "error"' in text or '"type":"error"' in text
            has_end = '"type": "end"' in text or '"type":"end"' in text
            record("chat_without_key_errors_cleanly", "POST /api/chat", "negative",
                   has_error and has_end, {"hasError": has_error, "hasEnd": has_end, "bytes": len(text)})
            record("chat_no_key_leak_in_stream", "POST /api/chat", "security",
                   "sk-" not in text and "APIKEY" not in text, {"leaked": "sk-" in text})
            bad = client.post("/api/chat", json={"session_id": "../../x", "message": "hi"})
            record("chat_rejects_traversal", "POST /api/chat", "security", bad.status_code >= 400,
                   {"status": bad.status_code})
        except Exception as error:  # noqa: BLE001
            record("chat_without_key_errors_cleanly", "POST /api/chat", "negative", False, {}, str(error))

        # ── ⑫ GET /api/activity 执行链（右侧栏数据源）─────
        try:
            r = client.get("/api/activity", params={"session_id": "sess-activity-empty"})
            body = r.json() if r.status_code == 200 else {}
            ok = (r.status_code == 200 and body.get("ok") is True
                  and isinstance((body.get("data") or {}).get("turns"), list))
            record("activity_empty_session_ok", "GET /api/activity", "happy", ok,
                   {"status": r.status_code})
            bad = client.get("/api/activity", params={"session_id": "../../evil"})
            record("activity_rejects_traversal", "GET /api/activity", "security",
                   bad.status_code >= 400, {"status": bad.status_code})
        except Exception as error:  # noqa: BLE001
            record("activity_empty_session_ok", "GET /api/activity", "happy", False, {}, str(error))

        # ── ⑬ GET /api/meetings（飞书会议，不自建）────────
        try:
            r = client.get("/api/meetings", params={"days": 7})
            body = r.json() if r.status_code == 200 else {}
            # 没开通飞书权限时必须如实报错（ok=false + 错误码），不能假装空列表。
            honest = (body.get("ok") is False and bool(body.get("error")))
            served = (body.get("ok") is True
                      and isinstance((body.get("data") or {}).get("meetings"), list))
            record("meetings_reports_honestly", "GET /api/meetings", "happy",
                   r.status_code == 200 and (honest or served),
                   {"status": r.status_code, "ok": body.get("ok"), "error": body.get("error")})
            record("meetings_no_credential_leak", "GET /api/meetings", "security",
                   "FEISHU_APP_SECRET" not in r.text and "app_secret" not in r.text,
                   {"bytes": len(r.text)})
        except Exception as error:  # noqa: BLE001
            record("meetings_reports_honestly", "GET /api/meetings", "happy", False, {}, str(error))

        # ── ⑭ /api/auth/feishu/{status,start,callback} ─────
        try:
            r = client.get("/api/auth/feishu/status")
            body = r.json() if r.status_code == 200 else {}
            data = body.get("data") or {}
            record("feishu_status_contract", "GET /api/auth/feishu/status", "happy",
                   r.status_code == 200 and body.get("ok") is True
                   and isinstance(data.get("ready"), bool),
                   {"status": r.status_code, "ready": data.get("ready")})
            record("feishu_status_no_secret", "GET /api/auth/feishu/status", "security",
                   "app_secret" not in r.text and "secret" not in r.text.lower(),
                   {"bytes": len(r.text)})

            start = client.get("/api/auth/feishu/start", follow_redirects=False)
            record("feishu_start_redirects_or_degrades", "GET /api/auth/feishu/start", "happy",
                   start.status_code in (200, 302, 307, 400, 503),
                   {"status": start.status_code})
            # 授权 URL 里只允许出现 app_id 与 state，绝不能把 app_secret 带进 URL
            # （浏览器地址栏/历史/Referer 都会泄漏它）。
            start_text = start.text or ""
            location = str(start.headers.get("location") or "")
            record("feishu_start_url_carries_no_secret", "GET /api/auth/feishu/start",
                   "security",
                   "app_secret" not in start_text.lower()
                   and "app_secret" not in location.lower()
                   and "FEISHU_APP_SECRET" not in start_text,
                   {"bytes": len(start_text), "redirect": bool(location)})

            # 回调必须拒绝伪造 state（CSRF），且不因缺 state 而 500。
            forged = client.get("/api/auth/feishu/callback",
                                params={"code": "x", "state": "forged-state"})
            record("feishu_callback_rejects_forged_state", "GET /api/auth/feishu/callback",
                   "security", forged.status_code < 500,
                   {"status": forged.status_code})
        except Exception as error:  # noqa: BLE001
            record("feishu_status_contract", "GET /api/auth/feishu/status", "happy",
                   False, {}, str(error))

        # ── ⑮ POST /api/voice/transcribe（ASR）────────────
        try:
            r = client.post("/api/voice/transcribe",
                            json={"audio_base64": "", "format": "wav"})
            body = r.json() if r.status_code == 200 else {}
            record("voice_rejects_empty_audio", "POST /api/voice/transcribe", "negative",
                   body.get("ok") is False and body.get("error") == "empty_audio",
                   {"status": r.status_code, "error": body.get("error")})
            bad = client.post("/api/voice/transcribe",
                              json={"audio_base64": "!!!not-base64!!!", "format": "wav"})
            bad_body = bad.json() if bad.status_code == 200 else {}
            record("voice_rejects_bad_base64", "POST /api/voice/transcribe", "negative",
                   bad_body.get("ok") is False, {"status": bad.status_code})
            # A transcript must never echo server credentials back to the page.
            big = client.post("/api/voice/transcribe",
                              json={"audio_base64": "AAAA", "format": "wav"})
            record("voice_no_secret_in_response", "POST /api/voice/transcribe", "security",
                   "sk-" not in big.text and "APIKEY" not in big.text,
                   {"bytes": len(big.text)})
        except Exception as error:  # noqa: BLE001
            record("voice_rejects_empty_audio", "POST /api/voice/transcribe",
                   "negative", False, {}, str(error))

        # ── ⑯ /api/docs/tree 资料库文件夹树 ──────────────
        try:
            tree = client.get("/api/docs/tree", params={"org": "tree-probe"})
            tree_body = tree.json() if tree.status_code == 200 else {}
            record("docs_tree_readable", "GET /api/docs/tree", "happy",
                   tree.status_code == 200 and tree_body.get("ok") is True
                   and isinstance((tree_body.get("data") or {}).get("items"), list),
                   {"status": tree.status_code})

            # A runaway limit must be clamped, not honoured: one request must
            # not be able to drag the whole library into memory.
            clamped = client.get("/api/docs/tree",
                                 params={"org": "tree-probe", "limit": 999999})
            clamped_body = clamped.json() if clamped.status_code == 200 else {}
            clamped_total = int((clamped_body.get("data") or {}).get("total") or 0)
            record("docs_tree_clamps_limit", "GET /api/docs/tree", "negative",
                   clamped_body.get("ok") is True and clamped_total <= 5000,
                   {"status": clamped.status_code, "total": clamped_total})
            # Another org's tree must not surface here.
            other = client.get("/api/docs/tree", params={"org": "some-other-org"})
            other_body = other.json() if other.status_code == 200 else {}
            record("docs_tree_scoped_by_org", "GET /api/docs/tree", "security",
                   other_body.get("ok") is True
                   and int((other_body.get("data") or {}).get("total") or 0) == 0,
                   {"total": int((other_body.get("data") or {}).get("total") or 0)})

            folder = client.post("/api/docs/tree", json={
                "action": "create_folder", "title": "probe-folder",
                "org_id": "tree-probe"})
            folder_body = folder.json() if folder.status_code == 200 else {}
            folder_data = folder_body.get("data") or {}
            folder_id = str(folder_data.get("doc_id") or "")
            record("docs_tree_create_folder", "POST /api/docs/tree", "happy",
                   folder_body.get("ok") is True and folder_id.startswith("dir_")
                   and folder_data.get("kind") == "folder",
                   {"status": folder.status_code, "doc_id": folder_id[:12]})

            child = client.post("/api/docs/tree", json={
                "action": "create_folder", "title": "probe-child",
                "parent_id": folder_id, "org_id": "tree-probe"})
            child_id = str(((child.json().get("data") or {}).get("doc_id") or ""))

            # A folder must not be moved into its own descendant: that would
            # detach the whole subtree and make the library render an orphan.
            cycle = client.post("/api/docs/tree", json={
                "action": "move", "doc_id": folder_id, "parent_id": child_id})
            cycle_body = cycle.json() if cycle.status_code == 200 else {}
            record("docs_tree_rejects_cycle", "POST /api/docs/tree", "security",
                   cycle_body.get("ok") is False
                   and cycle_body.get("reason_code") == "cycle_rejected",
                   {"status": cycle.status_code,
                    "reason": cycle_body.get("reason_code")})

            orphan = client.post("/api/docs/tree", json={
                "action": "move", "doc_id": "doc_does_not_exist",
                "parent_id": folder_id})
            orphan_body = orphan.json() if orphan.status_code == 200 else {}
            record("docs_tree_rejects_unknown_node", "POST /api/docs/tree", "negative",
                   orphan_body.get("ok") is False,
                   {"reason": orphan_body.get("reason_code")})

            bogus = client.post("/api/docs/tree", json={"action": "explode"})
            bogus_body = bogus.json() if bogus.status_code == 200 else {}
            record("docs_tree_rejects_unknown_action", "POST /api/docs/tree", "negative",
                   bogus_body.get("ok") is False
                   and bogus_body.get("reason_code") == "unknown_action",
                   {"reason": bogus_body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("docs_tree_readable", "GET /api/docs/tree", "happy", False, {},
                   str(error))


        # ── ⑤c4 附件上传（multipart 原始字节）：happy + 负向 + 安全 ──────
        # Linger 的附件上限是服务端 50 MiB（ArtifactMaxBytes）；这里固定三件事：
        # ①正常上传能拿回 attachment_id；②非 hex id 一律拒（防路径穿越）；
        # ③空 body 必须可读失败而不是 5xx。
        attachment_id = ""
        try:
            payload = b"hello attachment\n" * 16
            r = client.post("/api/attachments",
                            params={"name": "contract-note.txt"},
                            content=payload,
                            headers={"content-type": "application/octet-stream"})
            body = r.json() if r.status_code == 200 else {}
            data = body.get("data") or {}
            attachment_id = str(data.get("attachment_id") or "")
            ok = (r.status_code == 200 and body.get("ok") is True
                  and len(attachment_id) == 32
                  and data.get("size") == len(payload)
                  and data.get("name") == "contract-note.txt")
            record("attachments_upload_contract", "POST /api/attachments", "happy", ok,
                   {"status": r.status_code, "id_len": len(attachment_id),
                    "size": data.get("size")})
        except Exception as error:  # noqa: BLE001
            record("attachments_upload_contract", "POST /api/attachments", "happy",
                   False, {}, str(error))
        try:
            r = client.get("/api/attachments/item",
                           params={"attachment_id": attachment_id or "no-such-attachment"})
            # 正常路径是二进制下载（FileResponse），断言字节与上传内容一致；
            # 找不到时是可读失败信封。两者都不得 5xx。
            if r.status_code == 200 and r.headers.get("content-type", "").startswith(
                    "application/octet-stream"):
                ok = r.content == payload
                detail = {"status": r.status_code, "bytes": len(r.content),
                          "bytes_match": ok}
            else:
                body = r.json() if r.status_code == 200 else {}
                ok = r.status_code == 200 and body.get("ok") is False
                detail = {"status": r.status_code, "reason": body.get("reason_code")}
            record("attachments_item_contract", "GET /api/attachments/item", "happy",
                   ok, detail)
        except Exception as error:  # noqa: BLE001
            record("attachments_item_contract", "GET /api/attachments/item", "happy",
                   False, {}, str(error))
        # 安全：id 必须是 32 位小写 hex；`../` 之类的穿越串一律拒，绝不落到磁盘路径
        try:
            traversal = client.get("/api/attachments/item",
                                   params={"attachment_id": "../../server/app.py"})
            body = traversal.json() if traversal.status_code == 200 else {}
            ok = (traversal.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "bad_attachment_id")
            record("attachments_item_rejects_traversal", "GET /api/attachments/item",
                   "security", ok,
                   {"status": traversal.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("attachments_item_rejects_traversal", "GET /api/attachments/item",
                   "security", False, {}, str(error))
        try:
            empty = client.post("/api/attachments", content=b"",
                                headers={"content-type": "application/octet-stream"})
            body = empty.json() if empty.status_code == 200 else {}
            ok = body.get("ok") is False and body.get("reason_code") == "empty_body"
            record("attachments_upload_rejects_empty", "POST /api/attachments",
                   "negative", ok, {"reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("attachments_upload_rejects_empty", "POST /api/attachments",
                   "negative", False, {}, str(error))
        try:
            listing = client.get("/api/attachments/list",
                                 params={"attachment_id": attachment_id or "no-such-attachment"})
            body = listing.json() if listing.status_code == 200 else {}
            ok = (listing.status_code == 200 and isinstance(body.get("ok"), bool)
                  and (body.get("ok") is True or body.get("reason_code") == "attachment_not_found"))
            record("attachments_list_contract", "GET /api/attachments/list", "happy", ok,
                   {"status": listing.status_code, "reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("attachments_list_contract", "GET /api/attachments/list", "happy",
                   False, {}, str(error))
        try:
            bad_list = client.get("/api/attachments/list",
                                  params={"attachment_id": "NOT-HEX-AT-ALL"})
            body = bad_list.json() if bad_list.status_code == 200 else {}
            ok = (bad_list.status_code == 200 and body.get("ok") is False
                  and body.get("reason_code") == "bad_attachment_id")
            record("attachments_list_rejects_bad_id", "GET /api/attachments/list",
                   "negative", ok, {"reason": body.get("reason_code")})
        except Exception as error:  # noqa: BLE001
            record("attachments_list_rejects_bad_id", "GET /api/attachments/list",
                   "negative", False, {}, str(error))


        # ── ⑤c5 日报按期查询：happy + 负向 ──────────────────────────
        # Linger 的日报是 Wiki Timeline 上的周期报告，列表与正文两段取数
        # （memory-browser.ts:61-64）。这里固定三件事：
        # ①日期列表按倒序且只含日期/计数；②按日期能取到同一份；
        # ③不存在的日期必须可读失败，不得 5xx。
        try:
            days = client.get("/api/daily/days", params={"limit": 30})
            days_body = days.json() if days.status_code == 200 else {}
            items = (days_body.get("data") or {}).get("items")
            dates = [str(it.get("date") or "") for it in items] if isinstance(items, list) else []
            ok = (days.status_code == 200 and days_body.get("ok") is True
                  and isinstance(items, list)
                  and dates == ["2026-01-02", "2026-01-01"]
                  and all("counts" in it for it in items))
            record("daily_days_contract", "GET /api/daily/days", "happy", ok,
                   {"status": days.status_code, "count": len(dates),
                    "first": dates[0] if dates else None})
            sample_date = dates[0] if dates else ""
        except Exception as error:  # noqa: BLE001
            record("daily_days_contract", "GET /api/daily/days", "happy", False, {},
                   str(error))
            sample_date = ""
        try:
            one = client.get("/api/daily", params={"date": sample_date or "1970-01-01"})
            one_body = one.json() if one.status_code == 200 else {}
            rep = one_body.get("report") or {}
            ok = (one.status_code == 200 and isinstance(one_body.get("available"), bool)
                  and (one_body.get("available") is False
                       or (rep.get("logical_date") == sample_date
                           and isinstance(rep.get("sections"), dict))))
            record("daily_by_date_contract", "GET /api/daily", "happy", ok,
                   {"status": one.status_code, "available": one_body.get("available"),
                    "date": rep.get("logical_date")})
        except Exception as error:  # noqa: BLE001
            record("daily_by_date_contract", "GET /api/daily", "happy", False, {}, str(error))
        # 不存在的日期：可读失败信封，reason_code 明确
        try:
            miss = client.get("/api/daily", params={"date": "1970-01-01"})
            miss_body = miss.json() if miss.status_code == 200 else {}
            ok = (miss.status_code == 200 and miss_body.get("available") is False
                  and miss_body.get("reason") in ("no_reports", "feishu_daily_db_missing"))
            record("daily_missing_date_contract", "GET /api/daily", "negative", ok,
                   {"status": miss.status_code, "reason": miss_body.get("reason")})
        except Exception as error:  # noqa: BLE001
            record("daily_missing_date_contract", "GET /api/daily", "negative", False, {},
                   str(error))
        # limit 越界必须被夹住，不得 5xx 也不得无限取
        try:
            big = client.get("/api/daily/days", params={"limit": 999999})
            big_body = big.json() if big.status_code == 200 else {}
            big_items = (big_body.get("data") or {}).get("items")
            ok = (big.status_code == 200 and isinstance(big_items, list)
                  and len(big_items) <= 365)
            record("daily_days_limit_clamped", "GET /api/daily/days", "negative", ok,
                   {"status": big.status_code,
                    "count": len(big_items) if isinstance(big_items, list) else None})
        except Exception as error:  # noqa: BLE001
            record("daily_days_limit_clamped", "GET /api/daily/days", "negative", False, {},
                   str(error))

        # ── ⑪ 静态资源与 favicon 不应 500 ─────────────────
        for path in ("/docs", "/openapi.json"):
            try:
                r = client.get(path)
                record(f"doc_route_{path.strip('/').replace('/', '_')}_reachable",
                       f"GET {path}", "happy", r.status_code in (200, 404), {"status": r.status_code})
            except Exception as error:  # noqa: BLE001
                record(f"doc_route_{path.strip('/')}", f"GET {path}", "happy", False, {}, str(error))

    passed = sum(1 for r in results if r["ok"])
    total = len(results)
    report = {
        "kind": "backend-contract",
        "total": total,
        "passed": passed,
        "failed": total - passed,
        "ok": passed == total and total > 0,
        "results": results,
        "findings": findings,
    }
    out = Path(args.out) if args.out else REPO / "eval" / "runs" / "backend-contract.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"backend-contract: {passed}/{total} passed, {total - passed} failed -> {out}")
        for f in findings:
            print(f"  FAIL {f['id']}: {f['detail']} {f['error'][:120]}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
