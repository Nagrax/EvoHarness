from types import SimpleNamespace as NS
import json

import pytest

from app.core.database import session_scope
from app.domain.admission import admit
from app.feishu.members import sync_members
from tests.helpers import incoming


def test_snapshot_fallback_and_group_only(tmp_path, source, approval_mode, monkeypatch):
    path = tmp_path / "members.json"
    monkeypatch.setattr(approval_mode, "policy_members_path", str(path))
    group = incoming("test", "m", chat_type="group", mentions=["ou_bot"])
    with session_scope() as session:
        assert admit(session, group).accepted
        path.write_text("{")
        assert admit(session, group).accepted
        path.write_text(json.dumps({"oc_1": [{"open_id": "ou_other"}]}))
        assert admit(session, group).reason == "sender_not_allowed"
        assert admit(session, incoming("p2p", "p")).accepted
        group.sender_id = "ou_other"
        assert admit(session, group).accepted


def test_sync_is_complete_or_keeps_old_file(approval_mode, tmp_path, monkeypatch):
    path = tmp_path / "members.json"
    monkeypatch.setattr(approval_mode, "policy_members_path", str(path))

    def fetch(chat, size, token):
        items = ["ou_b", "bot"] if not token else ["ou_a", "ou_b"]
        return NS(items=[NS(member_id=i, name=i) for i in items], page_token="2", has_more=not token)

    assert len(sync_members("oc_1", dry_run=True, fetch=fetch)) == 2
    assert not path.exists()
    rows = sync_members("oc_1", fetch=fetch)
    assert [m["open_id"] for m in rows] == ["ou_b", "ou_a"]
    with pytest.raises(ValueError):
        sync_members("oc_1", fetch=lambda *a: fetch("oc_1", 100, ""))
    assert json.loads(path.read_text()) == {"oc_1": rows}


def test_failed_sync_is_visible_without_erasing_roster(approval_mode, tmp_path, monkeypatch):
    from app.domain.admission import ensure_source, person_allowed
    from app.feishu import members
    from app.pipeline import scheduler

    path = tmp_path / "roster.json"
    path.write_text('{"oc_1": [{"open_id": "ou_allowed"}]}')
    monkeypatch.setattr(approval_mode, "policy_members_path", str(path))
    with session_scope() as session:
        ensure_source(session, tenant=approval_mode.tenant_id, owner="ou_a", chat_id="oc_1",
                      source_type="group")
    beats = {}

    def fail(chat):
        raise TimeoutError()

    monkeypatch.setattr(members, "sync_members", fail)
    monkeypatch.setattr(scheduler.health, "heartbeat", lambda key, data: beats.update({key: data}))
    scheduler._policy_sync_job()
    assert beats["policy_sync"] == {"status": "warning", "failed": 1}
    assert person_allowed("ou_allowed", "oc_1") and not person_allowed("ou_other", "oc_1")
