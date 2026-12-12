"""Resolve credentials by subject; only the transport adapter sees plaintext."""

from zale.credentials import SecretError, SecretRef, SecretStore, default_root
from zale.ports import ConnectorError
from zale.work.composio import ComposioError

from .composio_client import ComposioClient


def find_ref(store, subject):
    if not subject:
        raise ConnectorError("principal_required")
    for row in store.list(subject=subject):
        if (
            row["provider"] == "composio"
            and not row["revoked"]
            and not row["org_id"]
            and "connect" in row["allowed_actions"]
            and not row["allowed_targets"]
        ):
            return SecretRef(
                secret_id=row["secret_id"],
                subject=subject,
                provider="composio",
                revision=row["revision"],
                allowed_actions=tuple(row["allowed_actions"]),
            )


def store_api_key(store, actor, key):
    ref = find_ref(store, actor)
    return store.put(
        value=key,
        subject=actor,
        provider="composio",
        purpose="Composio",
        allowed_actions=["connect"],
        secret_id=ref.secret_id if ref else "",
    )


class Transport:
    def __init__(self, subject, store=None):
        self.store = store or SecretStore(default_root())
        self.ref = find_ref(self.store, subject)
        if self.ref:
            try:
                self.store.authorize(self.ref, action="connect", subject=subject)
            except SecretError:
                self.ref = None

    def with_api_key(self, fn):
        if not self.ref:
            raise ConnectorError("composio_key_missing")
        try:
            return self.store.use(
                self.ref,
                action="connect",
                subject=self.ref.subject,
                adapter=lambda value, _: fn(value),
            )
        except (SecretError, ComposioError) as exc:
            raise ConnectorError(exc.code) from None

    def auth_config(self, slug):
        return self.call("ensure_auth_config", toolkit_slug=slug)

    def call(self, operation, **kwargs):
        def send(key):
            client = ComposioClient(api_key_provider=lambda: key)
            return getattr(client, operation)(**kwargs)

        return self.with_api_key(send)
