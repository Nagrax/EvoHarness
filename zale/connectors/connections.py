"""Local identity is authoritative. A callback is never evidence of consent."""

import json
import uuid

from sqlalchemy import select

from zale.clock import utcnow
from zale.compat import env_get
from zale.governance import authorization
from zale.ids import sha256_json, stable_id
from zale.ports import ConnectorError, ConnectorScopeError
from zale.work.composio import TOOLKIT_SLUGS

from .models import ExternalConnection


def public(row):
    return {
        "connection_id": row.connection_id,
        "provider": row.provider,
        "org_id": row.org_id,
        "status": row.status,
        "revision": row.revision,
        "identity_label": row.identity_label,
        "last_error": row.last_error,
        "last_synced_at": row.last_synced_at,
    }


def list_connections(db, org_id, subject):
    return db.scalars(
        select(ExternalConnection)
        .filter_by(org_id=org_id, subject=subject)
        .order_by(ExternalConnection.created_at.desc())
    ).all()


def connect(
    db, transport, subject, *, provider, org_id="", toolkit_slug="", auth_config_id=""
):
    slug = TOOLKIT_SLUGS.get(provider)
    if not slug or (toolkit_slug and slug != toolkit_slug):
        raise ConnectorError("composio_app_unknown")
    if not transport.ref:
        raise ConnectorError("composio_key_missing")
    auth = auth_config_id or transport.auth_config(slug)
    # The remote ID only exists AFTER link creation. Reserve a unique local ID first.
    local = stable_id("connection", org_id, subject, provider, uuid.uuid4().hex)
    user = f"evoharness:{env_get('ZALE_ENVIRONMENT_KEY', 'default')}:account:{local}"
    link = transport.call(
        "create_connection_link",
        auth_config_id=auth,
        user_id=user,
        callback_url=env_get("ZALE_CONNECTOR_CALLBACK_URL", ""),
    )
    row = ExternalConnection(
        connection_id=local,
        org_id=org_id,
        subject=subject,
        provider=provider,
        toolkit_slug=slug,
        auth_config_id=auth,
        user_id=user,
        upstream_connection_id=link.connected_account_id,
        secret_id=transport.ref.secret_id,
        secret_revision=transport.ref.revision,
    )
    db.add(row)
    db.flush()
    return {
        "connection_id": local,
        "redirect_url": link.redirect_url,
        "expires_at": link.expires_at,
    }


def bound(db, transport, subject, connection_id, *, active=False):
    row = db.get(ExternalConnection, connection_id, populate_existing=True)
    if not row or row.subject != subject or row.status == "revoked":
        raise ConnectorScopeError("connection_unavailable")
    if active and row.status != "active":
        raise ConnectorScopeError("connection_inactive")
    if not transport.ref or (row.secret_id, row.secret_revision) != (
        transport.ref.secret_id,
        transport.ref.revision,
    ):
        raise ConnectorScopeError("connection_key_changed")
    return row


def refresh_status(db, transport, row):
    row = bound(db, transport, row.subject, row.connection_id)
    result = transport.call(
        "get_connection_status",
        user_id=row.user_id,
        toolkit_slug=row.toolkit_slug,
        connected_account_id=row.upstream_connection_id,
    )
    if (
        result.connected_account_id,
        result.user_id,
        result.toolkit_slug,
        result.auth_config_id,
    ) != (
        row.upstream_connection_id,
        row.user_id,
        row.toolkit_slug,
        row.auth_config_id,
    ):
        raise ConnectorScopeError("connection_identity_mismatch")
    status = {
        "initiated": "pending",
        "initializing": "pending",
        "inactive": "expired",
        "disabled": "expired",
    }.get(result.status, result.status)
    if status not in {"active", "pending", "expired", "failed", "revoked"}:
        raise ConnectorError("connection_status_unknown")
    if row.status != status:
        row.status = status
        row.revision += 1
        row.scopes_json = "[]"
        if status != "active":
            revoke_grants(db, row)
    row.last_synced_at, row.last_error = utcnow(), ""
    db.flush()
    return public(row)


def complete_callback(db, transport, row, upstream_connection_id):
    if upstream_connection_id != row.upstream_connection_id:
        raise ConnectorScopeError("connection_identity_mismatch")
    return refresh_status(db, transport, row)


def revoke_grants(db, row):
    authorization.revoke(
        db,
        row.subject,
        target_type="external_connection",
        target_id=row.connection_id,
        org_id=row.org_id,
    )


def revoke(db, transport, row):
    refresh_status(db, transport, row)
    if row.status != "revoked":
        row = bound(db, transport, row.subject, row.connection_id)
        transport.call(
            "revoke_connection", connected_account_id=row.upstream_connection_id
        )
        row.status = "revoked"
        row.revision += 1
        row.scopes_json = "[]"
        revoke_grants(db, row)
    return {"revoked": True}


def grant(row, resource, params):
    if row.status != "active":
        raise ConnectorScopeError("connection_inactive")
    digest = sha256_json(
        {"provider": row.provider, "resource": resource, "params": params}
    )
    return {
        "org_id": row.org_id,
        "grantee_id": row.subject,
        "target_type": "external_connection",
        "target_id": row.connection_id,
        "target_revision": row.revision,
        "payload_hash": digest,
    }


def authorize_read(db, row, resource, params):
    spec = grant(row, resource, params)
    row.scopes_json = json.dumps([spec["payload_hash"]])
    decision = authorization.approve(db, row.subject, actions={"read"}, **spec)
    return {"decision_id": decision.decision_id, "revision": row.revision}


def validate_read(db, row, resource, params):
    try:
        return authorization.validate(db, action="read", **grant(row, resource, params))
    except authorization.AuthorizationError:
        raise ConnectorScopeError("import_not_authorized") from None
