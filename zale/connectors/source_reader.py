"""Only named GET resources, never arbitrary URLs, headers or request bodies."""

import re
from typing import Protocol

from zale.ports import ConnectorError, ConnectorScopeError

from .connections import bound, refresh_status, validate_read

# Provider-specific, side-effect free document endpoints. One page per grant.
RESOURCES = {
    "github": (r"/repos/[\w-]+/[\w.-]+/issues(?:/[1-9]\d*)?", {"page", "per_page"}),
    "gmail": (r"/gmail/v1/users/me/messages/[\w-]+", set()),
    "outlook": (r"/v1\.0/me/messages/[\w=-]+", set()),
    "notion": (r"/v1/blocks/[a-fA-F0-9-]+/children", {"page_size"}),
    "slack": (r"/api/conversations\.history", {"channel", "limit"}),
    "discord": (r"/channels/\d+/messages", {"limit"}),
    "google_calendar": (r"/calendar/v3/calendars/primary/events", {"maxResults"}),
    "outlook_calendar": (r"/v1\.0/me/events", set()),
    "calendly": (r"/users/me", set()),
    "google_meet": (r"/v2/conferenceRecords/[\w-]+", set()),
    "figma": (r"/v1/files/[\w-]+/comments", set()),
    "canva": (r"/rest/v1/designs/[\w-]+", set()),
}


RESOURCE_EXAMPLES = {
    "github": "/repos/OWNER/REPO/issues?per_page=10",
    "gmail": "/gmail/v1/users/me/messages/MESSAGE_ID",
    "outlook": "/v1.0/me/messages/MESSAGE_ID",
    "notion": "/v1/blocks/BLOCK_ID/children",
    "slack": "/api/conversations.history?channel=CHANNEL_ID",
    "discord": "/channels/CHANNEL_ID/messages",
    "google_calendar": "/calendar/v3/calendars/primary/events",
    "outlook_calendar": "/v1.0/me/events",
    "calendly": "/users/me",
    "google_meet": "/v2/conferenceRecords/RECORD_ID",
    "figma": "/v1/files/FILE_KEY/comments",
    "canva": "/rest/v1/designs/DESIGN_ID",
}


def check_resource(provider, resource, params, method="GET", body=None):
    if method != "GET" or body is not None:
        raise ConnectorError("write_path_not_enabled")
    if provider not in RESOURCES:
        raise ConnectorScopeError("resource_not_allowed")
    pattern, keys = RESOURCES[provider]
    if (
        not isinstance(resource, str)
        or len(resource) > 512
        or ".." in resource
        or not re.fullmatch(pattern, resource, re.ASCII)
        or not isinstance(params, dict)
        or params.keys() - keys
    ):
        raise ConnectorScopeError("resource_not_allowed")
    if provider == "slack" and "channel" not in params:
        raise ConnectorScopeError("channel_required")
    for key, value in params.items():
        if (
            key == "channel"
            and isinstance(value, str)
            and re.fullmatch(r"[A-Z0-9]{1,32}", value)
        ):
            continue
        if key == "channel" or type(value) is not int or not 1 <= value <= 100:
            raise ConnectorScopeError("invalid_query_parameter")


class SourceReader(Protocol):
    def list_resources(self, *, connection_id: str) -> list[dict]: ...
    def read_resource(
        self, *, connection_id: str, resource: str, params: dict
    ) -> dict: ...


class ComposioSourceReader:
    def __init__(self, db, transport, subject):
        self.db, self.transport, self.subject = db, transport, subject

    def _get(self, connection_id):
        return bound(self.db, self.transport, self.subject, connection_id, active=True)

    def list_resources(self, *, connection_id):
        provider = self._get(connection_id).provider
        if provider not in RESOURCES:
            return []
        pattern, keys = RESOURCES[provider]
        return [{"pattern": pattern, "query": sorted(keys)}]

    def read_resource(self, *, connection_id, resource, params):
        row = self._get(connection_id)
        check_resource(row.provider, resource, params)
        validate_read(self.db, row, resource, params)
        refresh_status(self.db, self.transport, row)
        row = self._get(connection_id)
        validate_read(self.db, row, resource, params)
        result = self.transport.call(
            "proxy",
            connected_account_id=row.upstream_connection_id,
            user_id=row.user_id,
            endpoint=resource,
            method="GET",
            parameters=[
                {"name": k, "value": str(v), "type": "query"}
                for k, v in sorted(params.items())
            ],
        )
        if (
            result.connected_account_id
            and result.connected_account_id != row.upstream_connection_id
        ):
            raise ConnectorScopeError("connection_identity_mismatch")
        return {"data": result.data}
