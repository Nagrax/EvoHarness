import pytest

from app.core.database import session_scope
from app.domain import policy
from app.models import Outbox
from tests.test_policy import _decision_for


def test_budget(monkeypatch):
    for count in (99, 100, 101):
        for text in ("词" * count, "word " * count):
            assert policy.reply_word_count(text) == count
            if count > 100:
                with pytest.raises(policy.ReplyTooLong):
                    policy.enforce_reply_budget(text)
            else:
                assert policy.enforce_reply_budget(text) == text
    assert policy.reply_word_count("请看 https://a.example/1?q=two 说明") == 5
    monkeypatch.setattr(policy, "MAX_REPLY_WORDS", 0)
    assert policy.enforce_reply_budget("字" * 101)


def test_long_reply_is_preserved_for_editing(source, auto_mode, monkeypatch):
    draft, decision = _decision_for(source, auto_mode, monkeypatch, answer="答" * 101)
    assert draft.draft_content == "答" * 101
    assert "reply_budget" in decision.reasons() and not decision.rule_pass
    assert decision.decision == "draft_only"
    with session_scope() as session:
        assert not session.query(Outbox).count()


def test_overlong_approval_requires_shorter_text(source, approval_mode, monkeypatch):
    from app.domain.review import approve_draft_direct, ReviewError
    from app.services import reply_engine
    from tests.helpers import incoming

    monkeypatch.setattr(reply_engine, "generate_fallback_reply", lambda _: "答" * 101)
    with session_scope() as session:
        draft = reply_engine.process_incoming(session, incoming("请问年假怎么申请？", "reply-edit"), source=source)
        assert draft and "reply_budget" in draft.note
        with pytest.raises(ReviewError, match="reply_budget"):
            approve_draft_direct(session, draft.id, actor="ou_owner")
        assert not session.query(Outbox).count()
        approve_draft_direct(session, draft.id, actor="ou_owner", edited_content="已收到。")
        assert session.query(Outbox).count() == 1
