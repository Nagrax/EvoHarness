from app.core.database import session_scope
from app.domain.admission import admit, listen_mode
from tests.helpers import incoming


def test_per_chat_and_fallback(source, approval_mode, monkeypatch):
    monkeypatch.setattr(approval_mode, "group_listen_modes", "oc_1=mentions,oc_2=all")
    with session_scope() as session:
        group = incoming("hi", "m", chat_type="group")
        assert admit(session, group).strength == "ignore"
        group.mention_ids = ["ou_bot"]
        assert admit(session, group).strength == "explicit"
    assert listen_mode("oc_3", approval_mode) == "all"
    monkeypatch.setattr(approval_mode, "feishu_group_reply_only_mention", True)
    assert listen_mode("oc_3", approval_mode) == "mentions"
    assert listen_mode("oc_2", approval_mode) == "all"
