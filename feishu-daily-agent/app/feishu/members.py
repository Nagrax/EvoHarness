"""Read a complete user roster before atomically replacing a policy snapshot."""
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from app.core.clock import utcnow
from app.core.config import get_settings


@dataclass(frozen=True)
class Member:
    open_id: str
    name: str


def _page(chat_id, size, token):
    from lark_oapi.api.im.v1 import GetChatMembersRequest
    from app.feishu.transport import get_transport

    request = (GetChatMembersRequest.builder().chat_id(chat_id)
               .member_id_type("open_id").page_size(size))
    if token:
        request.page_token(token)
    response = get_transport().client().im.v1.chat_members.get(request.build())
    if not response.success() or response.data is None:
        raise RuntimeError("member_sync_failed")
    return response.data


def list_chat_members(chat_id: str, *, page_size: int = 100, fetch=None) -> list[Member]:
    token, tokens, members = "", set(), {}
    while True:
        page = (fetch or _page)(chat_id, page_size, token)
        if getattr(page, "trigger_security_conf_limit", False) or page.items is None:
            raise ValueError("partial_member_list")
        for item in page.items:
            ident = item.member_id or ""
            if ident.startswith("ou_"):
                members.setdefault(ident, Member(ident, item.name or ""))
        if not page.has_more:
            return list(members.values())
        token = page.page_token
        if not token or token in tokens:
            raise ValueError("invalid_member_cursor")
        tokens.add(token)


def snapshot(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("invalid_member_snapshot")
    return data


def sync_members(chat_id, *, dry_run=False, fetch=None):
    settings = get_settings()
    if not settings.is_whitelisted(chat_id):
        raise PermissionError("chat_not_whitelisted")
    members = list_chat_members(chat_id, fetch=fetch)
    stamp = utcnow().isoformat()
    rows = [dict(asdict(member), synced_at=stamp) for member in members]
    if not dry_run:
        path = Path(settings.policy_members_path)
        data = snapshot(path) if path.exists() else {}
        data[chat_id] = rows
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        try:
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)
    return rows
