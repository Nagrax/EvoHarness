"""Channel-neutral transport result; receipts remain explicit facts."""
from dataclasses import dataclass
IDEMPOTENCY_WINDOW_SECONDS = 3600
@dataclass
class TransportResult:
    outcome: str
    receipt_id: str = ""
    error: str = ""
    retry_after: float | None = None


class ConnectorError(ValueError):
    def __init__(self, reason_code, kind="permanent", status=0):
        super().__init__(reason_code)
        self.reason_code = reason_code
        self.kind = kind
        self.retryable = kind == "retryable"
        self.status = status


class ConnectorScopeError(ConnectorError):
    pass


@dataclass(frozen=True)
class ProviderResponse:
    data: object
    status: int
    connected_account_id: str = ""


@dataclass(frozen=True)
class ConnectionLink:
    redirect_url: str
    connected_account_id: str
    expires_at: str = ""


@dataclass(frozen=True)
class ConnectionStatus:
    connected_account_id: str
    user_id: str
    toolkit_slug: str
    status: str
    auth_config_id: str = ""
