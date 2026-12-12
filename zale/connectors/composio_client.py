"""Bounded Composio transport. No business state."""

import json
import math
import re
import time
from urllib.parse import urlsplit

import httpx

from zale.ports import (
    ConnectionLink,
    ConnectionStatus,
    ConnectorError,
    ProviderResponse,
)

BASE_URL = "https://backend.composio.dev/api/v3.1"


class RateLimitError(ConnectorError):
    def __init__(self, delay):
        super().__init__("composio_rate_limited", "retryable", 429)
        self.retry_after = delay


def _check(status, headers):
    if status == 429:
        try:
            delay = float(headers.get("retry-after", "1"))
        except (ValueError, TypeError):
            delay = 1
        raise RateLimitError(delay)
    if not 200 <= status < 300:
        reason = (
            "composio_unauthorized" if status in (401, 403) else "composio_http_error"
        )
        raise ConnectorError(
            reason, "retryable" if status >= 500 else "permanent", status
        )


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[\w-]{1,160}", value):
        raise ConnectorError("composio_invalid_id")
    return value


class ComposioClient:
    def __init__(
        self,
        *,
        api_key_provider,
        base_url=BASE_URL,
        http_client=None,
        retry_limit=2,
        max_body_bytes=256 * 1024,
        max_retry_after=10,
        timeout=20,
    ):
        self.key = api_key_provider
        self.url = base_url.rstrip("/")
        self.http = http_client
        self.limit = max_body_bytes
        self.retries = max(0, min(2, retry_limit))
        self.delay = min(10, max_retry_after)
        self.timeout = timeout

    def _once(self, client, verb, path, body, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ConnectorError("composio_timeout", "unknown")
        headers = {"x-api-key": self.key(), "Accept-Encoding": "identity"}
        with client.stream(
            verb,
            self.url + path,
            headers=headers,
            json=body,
            timeout=min(self.timeout, remaining),
            follow_redirects=False,
        ) as response:
            _check(response.status_code, response.headers)
            if response.headers.get("content-encoding", "identity") != "identity":
                raise ConnectorError("unsupported_encoding")
            buf = bytearray()
            for chunk in response.iter_bytes(chunk_size=16384):
                if time.monotonic() >= deadline:
                    raise ConnectorError("composio_timeout", "unknown")
                if len(buf) + len(chunk) > self.limit:
                    raise ConnectorError("response_too_large")
                buf.extend(chunk)
        if not buf and verb == "DELETE":
            return {}
        value = json.loads(buf)
        if not isinstance(value, dict):
            raise ConnectorError("composio_invalid_response")
        if path == "/tools/execute/proxy":
            if type(value.get("status")) is not int:
                raise ConnectorError("composio_invalid_response")
            _check(value["status"], {})
        return value

    def _request(self, verb, path, body=None):
        deadline = time.monotonic() + 30
        client = self.http or httpx.Client()
        try:
            for attempt in range(self.retries + 1):
                try:
                    return self._once(client, verb, path, body, deadline)
                except httpx.ConnectError:
                    error = ConnectorError("composio_unreachable", "retryable")
                except httpx.ConnectTimeout:
                    error = ConnectorError("composio_timeout", "retryable")
                except httpx.HTTPError:
                    raise ConnectorError(
                        "composio_transport_unknown", "unknown"
                    ) from None
                except ConnectorError as exc:
                    error = exc
                except (ValueError, RecursionError):
                    raise ConnectorError("composio_invalid_response") from None
                delay = getattr(error, "retry_after", 0.25 * 2**attempt)
                # Creation is not idempotent. A server fault can follow a successful write.
                if (
                    path in {"/auth_configs", "/connected_accounts/link"}
                    and error.status >= 500
                ):
                    raise ConnectorError(
                        "composio_creation_unknown", "unknown", error.status
                    )
                if (
                    not error.retryable
                    or attempt == self.retries
                    or not math.isfinite(delay)
                    or not 0 <= delay <= self.delay
                    or time.monotonic() + delay >= deadline
                ):
                    raise error
                time.sleep(delay)
        finally:
            if self.http is None:
                client.close()

    def ensure_auth_config(self, *, toolkit_slug):
        slug = identifier(toolkit_slug)
        data = self._request("GET", "/auth_configs?limit=50&toolkit_slug=" + slug)
        items = data.get("items")
        if not isinstance(items, list):
            raise ConnectorError("composio_invalid_response")
        for item in items:
            if (
                isinstance(item, dict)
                and isinstance(item.get("toolkit"), dict)
                and item["toolkit"].get("slug") == slug
                and item.get("status", "ENABLED") == "ENABLED"
                and item.get("is_composio_managed") is True
                and not item.get("is_disabled")
            ):
                return identifier(item.get("id"))
        created = self._request("POST", "/auth_configs", {"toolkit": {"slug": slug}})
        if (
            not isinstance(created.get("toolkit"), dict)
            or created["toolkit"].get("slug") != slug
        ):
            raise ConnectorError("composio_invalid_response")
        config = created.get("auth_config")
        return identifier(
            created.get("id")
            or (config.get("id") if isinstance(config, dict) else None)
        )

    def create_connection_link(self, *, auth_config_id, user_id, callback_url=""):
        body = {"auth_config_id": identifier(auth_config_id), "user_id": user_id}
        if callback_url:
            body["callback_url"] = callback_url
        row = self._request("POST", "/connected_accounts/link", body)
        url = row.get("redirect_url", "")
        if not isinstance(url, str):
            raise ConnectorError("composio_link_missing")
        try:
            parsed = urlsplit(url)
        except ValueError:
            raise ConnectorError("composio_link_missing") from None
        if parsed.scheme != "https" or not (parsed.hostname or "").endswith(
            ".composio.dev"
        ):
            raise ConnectorError("composio_link_missing")
        if parsed.username or parsed.password:
            raise ConnectorError("composio_link_missing")
        return ConnectionLink(
            url,
            identifier(row.get("connected_account_id") or row.get("id")),
            row.get("expires_at", ""),
        )

    def get_connection_status(self, *, user_id, toolkit_slug, connected_account_id):
        row = self._request(
            "GET", "/connected_accounts/" + identifier(connected_account_id)
        )
        toolkit, auth = row.get("toolkit"), row.get("auth_config")
        if not isinstance(toolkit, dict) or not isinstance(auth, dict):
            raise ConnectorError("composio_invalid_response")
        disabled = row.get("is_disabled") or auth.get("is_disabled")
        return ConnectionStatus(
            row.get("id"),
            row.get("user_id"),
            toolkit.get("slug"),
            "disabled" if disabled else str(row.get("status")).lower(),
            auth.get("id"),
        )

    def revoke_connection(self, *, connected_account_id):
        result = self._request(
            "DELETE", "/connected_accounts/" + identifier(connected_account_id)
        )
        if result.get("success") is False:
            raise ConnectorError("composio_revoke_failed")

    def proxy(
        self,
        *,
        connected_account_id,
        user_id,
        endpoint,
        method="GET",
        parameters=None,
        body=None,
    ):
        if method != "GET" or body is not None:
            raise ConnectorError("write_path_not_enabled")
        row = self._request(
            "POST",
            "/tools/execute/proxy",
            {
                "connected_account_id": identifier(connected_account_id),
                "user_id": user_id,
                "endpoint": endpoint,
                "method": "GET",
                "parameters": parameters or [],
            },
        )
        data = row.get("data")
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except (ValueError, RecursionError):
                pass
        if data is None:
            raise ConnectorError("composio_invalid_response")
        if (
            "connected_account_id" in row
            and row["connected_account_id"] != connected_account_id
        ):
            raise ConnectorError("connection_identity_mismatch")
        return ProviderResponse(
            data, row["status"], row.get("connected_account_id", "")
        )
