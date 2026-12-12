"""Shared entry point for WorkApi and HTTP. Only trusted principals can create grants."""

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from zale.channels.documents import DocumentError
from zale.config import connectors_enabled
from zale.credentials import SecretError
from zale.ports import ConnectorError
from zale.work.composio import TOOLKIT_SLUGS

from . import connections as links
from .imports import import_external
from .models import ExternalConnection
from .secrets import Transport
from .source_reader import RESOURCE_EXAMPLES, check_resource


def catalog(rows, ref, enabled, *, allow_import=False):
    apps = []
    for name in TOOLKIT_SLUGS:
        match = next(
            (
                r
                for r in rows
                if r.provider == name
                and r.status == "active"
                and ref
                and (r.secret_id, r.secret_revision) == (ref.secret_id, ref.revision)
            ),
            None,
        )
        state = (
            "connected"
            if match
            else "configured_unverified"
            if ref
            else "not_configured"
        )
        latest = next((r for r in rows if r.provider == name), None)
        if not match and latest and latest.status == "revoked" and ref:
            state = "revoked"
        actions = (
            ["status", "revoke"] if match else ["connect"] if enabled and ref else []
        )
        if match and allow_import and name in RESOURCE_EXAMPLES:
            actions.append("import")
        apps.append(
            {
                "id": name,
                "state": state,
                "connected": bool(match),
                "available_actions": actions,
                "resource_example": RESOURCE_EXAMPLES[name]
                if "import" in actions
                else "",
                "revision": match.revision if match else None,
                "connection_id": match.connection_id if match else "",
            }
        )
    return {
        "catalog": apps,
        "configured": bool(ref),
        "enabled": enabled,
        "connections": [links.public(row) for row in rows],
    }


def dispatch(api, op, principal=None, org_id="", **args):
    subject = api._principal_subject(principal)
    if not connectors_enabled():
        return (
            api._ok(catalog([], None, False))
            if op == "view"
            else api._fail("connectors_disabled")
        )
    if not subject:
        return api._fail("principal_required")
    if org_id and (denied := api._principal_org_denial(principal, org_id)):
        return denied
    if op in ("authorize", "import") and principal.get("tenant") == "workspace":
        return api._fail("workspace_use_delegation")
    if op in ("revoke", "authorize") and args.pop("confirm", False) is not True:
        return api._fail("confirmation_required")
    if args.pop("actor", "") not in ("", subject):
        return api._fail("principal_actor_mismatch")
    try:
        transport = Transport(subject)
        with api._session() as db:
            if op == "view":
                return api._ok(
                    catalog(
                        links.list_connections(db, org_id, subject),
                        transport.ref,
                        True,
                        allow_import=principal.get("tenant") != "workspace",
                    )
                )
            if op == "connect":
                return api._ok(
                    links.connect(db, transport, subject, org_id=org_id, **args)
                )
            cid = args.pop("connection_id")
            row = db.get(ExternalConnection, cid)
            if not row or row.subject != subject:
                return api._fail("connection_unavailable")
            if row.org_id and (
                denied := api._principal_org_denial(principal, row.org_id)
            ):
                return denied
            if row.status == "revoked" and op == "status":
                return api._ok(links.public(row))
            row = links.bound(db, transport, subject, cid)
            try:
                if op == "status":
                    return api._ok(links.refresh_status(db, transport, row))
                if op == "revoke":
                    return api._ok(links.revoke(db, transport, row))
                params = {} if args.get("params") is None else args["params"]
                resource = args["resource"]
                check_resource(
                    row.provider,
                    resource,
                    params,
                    args.get("method", "GET"),
                    args.get("body"),
                )
                if op == "authorize":
                    if args["revision"] != row.revision:
                        return api._fail("connection_revision_changed")
                    return api._ok(links.authorize_read(db, row, resource, params))
                return api._ok(import_external(db, transport, row, resource, params))
            except ConnectorError as exc:
                if (
                    exc.reason_code == "connection_identity_mismatch"
                    or exc.status in (401, 403, 404)
                    and op == "status"
                ):
                    row.status = "failed"
                    row.revision += 1
                    row.scopes_json = "[]"
                    links.revoke_grants(db, row)
                row.last_error = exc.reason_code
                return api._envelope(
                    False, reason_code=exc.reason_code, retryable=exc.retryable
                )
    except ConnectorError as exc:
        return api._envelope(
            False, reason_code=exc.reason_code, retryable=exc.retryable
        )
    except (DocumentError, SecretError) as exc:
        return api._fail(exc.code)
    except (IntegrityError, StaleDataError):
        return api._fail("connection_conflict")
