"""Composio 连接器：存密钥、建授权链接、读连接状态。

Linger 的连接器页是 Composio 应用清单，连接按钮的流程是「先存一次
Composio API 密钥，之后每次连接弹 OAuth」。EvoHarness 没有 composio SDK，
这里直接用它的 HTTP API（v3.1），三条请求：
  GET  /api/v3.1/auth_configs?toolkit_slug=...
  POST /api/v3.1/auth_configs                （没有托管配置时建一个）
  POST /api/v3.1/connected_accounts/link     （拿 redirect_url）
密钥永远只存在加密的 SecretStore 里，不落日志、不进响应。
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://backend.composio.dev/api/v3.1"
TIMEOUT = 12

# 连接器页的应用 id → Composio toolkit slug。EvoHarness 目录用的是自己的
# id（google_calendar/outlook_calendar），Composio 用紧凑写法，这里显式映射，
# 不靠猜（猜错会连到别的工具上去）。
TOOLKIT_SLUGS = {
    "gmail": "gmail",
    "outlook": "outlook",
    "google_calendar": "googlecalendar",
    "outlook_calendar": "outlook_calendar",
    "calendly": "calendly",
    "google_meet": "googlemeet",
    "notion": "notion",
    "github": "github",
    "linear": "linear",
    "slack": "slack",
    "discord": "discord",
    "figma": "figma",
    "canva": "canva",
}


class ComposioError(ValueError):
    def __init__(self, code: str, detail: str = "", status: int = 0):
        super().__init__(code)
        self.code = code
        self.detail = detail
        self.status = status


def _request(method: str, path: str, api_key: str, body: dict | None = None) -> dict:
    url = BASE + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("x-api-key", api_key)
    req.add_header("accept", "application/json")
    if data is not None:
        req.add_header("content-type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            raw = ""
        code = "composio_http_error"
        slug = ""
        message = ""
        try:
            payload = json.loads(raw) if raw else {}
            err = payload.get("error") or {}
            slug = str(err.get("slug") or "")
            message = str(err.get("message") or "")
        except Exception:  # noqa: BLE001
            pass
        if exc.code == 401 or slug in {"APIKey_InvalidAPIKey", "Auth_Unauthorized"}:
            code = "composio_key_invalid"
        elif exc.code == 404:
            code = "composio_not_found"
        elif exc.code == 429:
            code = "composio_rate_limited"
        raise ComposioError(code, message or slug or raw[:300], exc.code) from exc
    except urllib.error.URLError as exc:
        raise ComposioError("composio_unreachable", str(exc.reason)[:200]) from exc
    except TimeoutError as exc:  # noqa: PERF203
        raise ComposioError("composio_timeout", "") from exc
    try:
        return json.loads(raw) if raw else {}
    except json.JSONDecodeError as exc:
        raise ComposioError("composio_bad_response", raw[:200]) from exc


def slug_for(app_id: str) -> str:
    slug = TOOLKIT_SLUGS.get((app_id or "").strip().lower(), "")
    if not slug:
        raise ComposioError("composio_app_unknown", app_id)
    return slug


def verify_key(api_key: str) -> dict:
    """用最轻的读接口验密钥；返回 {ok, total}。密钥非法抛 ComposioError。"""
    payload = _request("GET", "/auth_configs?limit=1", api_key)
    return {"ok": True, "total": int(payload.get("total_items") or 0)}


def _find_auth_config(api_key: str, slug: str) -> dict | None:
    payload = _request(
        "GET", f"/auth_configs?limit=50&toolkit_slug={urllib.parse.quote(slug)}", api_key)
    items = payload.get("items") or []
    for item in items:
        toolkit = item.get("toolkit") or {}
        if toolkit.get("slug") == slug and (item.get("status") or "ENABLED") == "ENABLED":
            return item
    return None


def _create_auth_config(api_key: str, slug: str) -> dict:
    payload = _request("POST", "/auth_configs", api_key,
                       {"toolkit": {"slug": slug}})
    return payload


def ensure_auth_config(api_key: str, slug: str) -> dict:
    existing = _find_auth_config(api_key, slug)
    if existing:
        return existing
    created = _create_auth_config(api_key, slug)
    auth_config_id = str(created.get("id") or (created.get("auth_config") or {}).get("id") or "")
    if not auth_config_id:
        raise ComposioError("composio_auth_config_missing", json.dumps(created)[:300])
    return {"id": auth_config_id}


def create_link(api_key: str, *, slug: str, user_id: str, callback_url: str = "") -> dict:
    """建一个授权链接会话，返回 {redirect_url, connected_account_id, auth_config_id}。"""
    auth = ensure_auth_config(api_key, slug)
    body = {"auth_config_id": str(auth.get("id") or ""), "user_id": user_id}
    if callback_url:
        body["callback_url"] = callback_url
    payload = _request("POST", "/connected_accounts/link", api_key, body)
    redirect = str(payload.get("redirect_url") or payload.get("redirectUrl") or "")
    if not redirect:
        raise ComposioError("composio_link_missing", json.dumps(payload)[:300])
    return {
        "redirect_url": redirect,
        "connected_account_id": str(payload.get("id") or payload.get("connected_account_id") or ""),
        "auth_config_id": str(auth.get("id") or ""),
        "expires_at": payload.get("expires_at") or "",
        "created_at": time.time(),
    }


def list_connections(api_key: str, *, user_id: str = "") -> list[dict]:
    """读已连接账号；用于「连接」后刷新卡片状态。"""
    path = "/connected_accounts?limit=100"
    if user_id:
        path += "&user_ids=" + urllib.parse.quote(user_id)
    payload = _request("GET", path, api_key)
    out = []
    for item in payload.get("items") or []:
        toolkit = item.get("toolkit") or {}
        out.append({
            "id": str(item.get("id") or ""),
            "toolkit": str(toolkit.get("slug") or ""),
            "status": str(item.get("status") or ""),
            "created_at": str(item.get("created_at") or ""),
        })
    return out
