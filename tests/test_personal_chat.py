"""Personal messages never enter the shared Agent runtime or optional budgets."""
import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker, Session
from sqlalchemy.sql.dml import Update

from evoharness.models import Base
from evoharness.personal_chat import (
    PersonalChatSession, PersonalChatBudgetPolicy, PersonalChatStore, personal_chat_budget_scope,
)
from evoharness.governance.models import BudgetLimit, BudgetReservation
from evoharness.governance.budget import set_limit
from evoharness.governance.budget_gateway import require_record, record_context, BudgetRecord
from server.personal_chat import install, PersonalChatConfig, PersonalChatReply


class FakeProvider:
    def __init__(self):
        self.calls = []
        self.entered = asyncio.Event()
        self.release = None
        self.cancelled = False
        self.error = None
        self.reply = PersonalChatReply("实际回答", 19)

    async def complete(self, config, messages):
        require_record(category="personal_chat")
        self.calls.append((config, messages))
        self.entered.set()
        try:
            if self.release is not None:
                await self.release.wait()
            if self.error:
                raise self.error
            return self.reply
        except asyncio.CancelledError:
            self.cancelled = True
            raise


@pytest.fixture
def rig(tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "personal.db"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    fake = FakeProvider()
    config = PersonalChatConfig(api_base="https://configured.invalid/v1", api_key="secret-" + "test-value",
        model="approved-model", max_output_tokens=100, provider=fake)
    state = SimpleNamespace(config=config)
    app = FastAPI()

    @app.middleware("http")
    async def trusted_test_identity(request, call_next):
        if request.headers.get("x-test-account"):
            request.state.workspace_principal = {"tenant": request.headers.get("x-test-tenant", "workspace"),
                                                 "subject": request.headers["x-test-account"]}
        return await call_next(request)

    install(app, lambda: SimpleNamespace(_app=SimpleNamespace(session_factory=factory)),
            lambda principal: state.config)

    def grant(subject="a", limit=100000, tenant="workspace"):
        with factory.begin() as db:
            set_limit(db, scope_kind="principal", scope_id=personal_chat_budget_scope(
                {"tenant": tenant, "subject": subject}), limit_tokens=limit)

    state.app, state.factory, state.fake, state.grant = app, factory, fake, grant
    yield state
    engine.dispose()


def client(rig, account="a", tenant="workspace"):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=rig.app), base_url="https://test.invalid",
        headers={"x-test-account": account, "x-test-tenant": tenant} if account else {})


def payload(**extra):
    return {"session_id": "same-session", "message": "你好", **extra}


def events(response):
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


def test_reply_persists_and_reloads_without_agent_files_or_shared_history(rig):
    rig.grant()

    async def run():
        async with client(rig) as c:
            response = await c.post("/api/access/chat", json=payload())
            assert response.status_code == 200
            frames = events(response)
            assert [f["type"] for f in frames] == ["start", "text", "done", "end"]
            assert frames[1]["data"] == "实际回答"
            assert "secret-test-value" not in response.text
        async with client(rig) as fresh:
            history = (await fresh.get("/api/access/chat/history", params={"session_id": "same-session"})).json()
            assert history == {"messages": [{"role": "user", "text": "你好"},
                                             {"role": "assistant", "text": "实际回答"}]}
            sessions = (await fresh.get("/api/access/chat/sessions")).json()["data"]["sessions"]
            assert len(sessions) == 1 and sessions[0]["title"] == "你好"
            await fresh.post("/api/access/chat", json=payload(message="继续"))
        assert rig.fake.calls[1][1] == [{"role": "user", "content": "你好"},
            {"role": "assistant", "content": "实际回答"}, {"role": "user", "content": "继续"}]
    asyncio.run(run())
    with rig.factory() as db:
        rows = list(db.scalars(select(BudgetReservation)))
        assert len(rows) == 2 and all(r.status == "settled" and r.used_tokens == 19 for r in rows)
        assert all(r.principal_id == personal_chat_budget_scope({"tenant": "workspace", "subject": "a"}) for r in rows)


@pytest.mark.parametrize("extra", [{"api_base": "https://attacker.invalid"}, {"api_key": "client-key"},
    {"api_secret_ref": "ref"}, {"document_refs": []}, {"attachment_refs": []},
    {"model": "other"}, {"permission_mode": "bypassPermissions"}, {"default_token_limit": 100000},
    {"timeout_seconds": 600}])
def test_client_cannot_override_profile_credentials_tools_references_or_budget(rig, extra):
    rig.grant()
    async def run():
        async with client(rig) as c:
            response = await c.post("/api/access/chat", json=payload(**extra))
            assert response.status_code == 422
            assert response.json() == {"ok": False, "reason_code": "personal_chat_invalid_request"}
            assert "client-key" not in response.text
        assert rig.fake.calls == []
    asyncio.run(run())


def test_same_session_id_is_bound_to_both_tenant_and_subject(rig):
    for account, tenant in [("a", "workspace"), ("b", "workspace"), ("a", "other")]:
        rig.grant(account, tenant=tenant)
    async def run():
        for account, tenant, message in [("a", "workspace", "private-a"),
                                          ("b", "workspace", "private-b"), ("a", "other", "private-other")]:
            async with client(rig, account, tenant) as c:
                assert (await c.get("/api/access/chat/history", params={"session_id": "same-session"})).json() == {"messages": []}
                assert (await c.post("/api/access/chat", json=payload(message=message))).status_code == 200
                history = (await c.get("/api/access/chat/history", params={"session_id": "same-session"})).json()
                assert history["messages"][0]["text"] == message
        assert all(len(messages) == 1 for _, messages in rig.fake.calls)
    asyncio.run(run())


def test_missing_budget_fails_closed_and_exhausted_budget_calls_no_provider(rig):
    async def run():
        async with client(rig) as c:
            missing = await c.post("/api/access/chat", json=payload())
            assert missing.status_code == 403 and missing.json()["reason_code"] == "personal_chat_budget_not_configured"
            rig.grant(limit=1)
            assert (await c.post("/api/access/chat", json=payload())).json()["reason_code"] == "personal_chat_budget_exhausted"
        assert rig.fake.calls == []
    asyncio.run(run())


def test_explicit_default_budget_initializes_once_and_never_overrides_zero(rig):
    rig.config = replace(rig.config, default_token_limit=20000)
    rig.grant("b", limit=0)
    async def run():
        async with client(rig) as c:
            assert (await c.post("/api/access/chat", json=payload())).status_code == 200
            rig.config = replace(rig.config, default_token_limit=999999)
            assert (await c.post("/api/access/chat", json=payload())).status_code == 200
        async with client(rig, "b") as c:
            assert (await c.post("/api/access/chat", json=payload())).status_code == 403
    asyncio.run(run())
    with rig.factory() as db:
        limits = list(db.scalars(select(BudgetLimit).order_by(BudgetLimit.limit_tokens)))
        assert [r.limit_tokens for r in limits] == [0, 20000]
        policy = db.scalar(select(PersonalChatBudgetPolicy))
        assert policy.initial_limit == 20000 and policy.source == "deployment.personal_chat.default_token_limit"


def test_busy_stop_and_other_account_stop_cannot_cancel_the_owner(rig):
    rig.grant()
    async def run():
        rig.fake.release = asyncio.Event()
        async with client(rig) as a, client(rig, "b") as b:
            pending = asyncio.create_task(a.post("/api/access/chat", json=payload()))
            await asyncio.wait_for(rig.fake.entered.wait(), 2)
            assert (await b.post("/api/access/chat/stop", json={"session_id": "same-session"})).json()["stopped"] is False
            assert (await a.post("/api/access/chat", json=payload())).status_code == 409
            assert (await a.post("/api/access/chat/stop", json={"session_id": "same-session"})).json()["stopped"] is True
            response = await asyncio.wait_for(pending, 2)
            assert any(f.get("data") == "personal_chat_stopped" for f in events(response))
            assert rig.fake.cancelled
            assert (await a.get("/api/access/chat/history", params={"session_id": "same-session"})).json() == {"messages": []}
    asyncio.run(run())
    with rig.factory() as db:
        reservation = db.scalar(select(BudgetReservation))
        assert reservation.status == "settled" and not reservation.ok
        assert reservation.used_tokens == reservation.reserved_tokens and reservation.usage_status == "unknown"
        assert db.scalar(select(PersonalChatSession)).active_token == ""


@pytest.mark.parametrize("mode", ["timeout", "provider-error", "invalid", "echo-key", "unknown-usage"])
def test_timeout_errors_usage_and_secret_redaction(rig, mode):
    rig.grant()
    if mode == "provider-error":
        rig.fake.error = RuntimeError("https://secret-test-value@example.invalid secret-test-value")
    elif mode == "invalid":
        rig.fake.reply = PersonalChatReply("", 0)
    elif mode == "echo-key":
        rig.fake.reply = PersonalChatReply("echo secret-test-value", 3)
    elif mode == "unknown-usage":
        rig.fake.reply = PersonalChatReply("回答", None)
    async def run():
        if mode == "timeout":
            rig.fake.release = asyncio.Event()
            rig.config = replace(rig.config, timeout_seconds=.03)
        async with client(rig) as c:
            response = await c.post("/api/access/chat", json=payload())
            assert "secret-test-value" not in response.text
            frames = events(response)
            if mode in {"timeout", "provider-error", "invalid"}:
                assert any(f["type"] == "error" for f in frames)
                assert not any(f["type"] == "text" for f in frames)
            else:
                assert any(f["type"] == "text" for f in frames)
            if mode == "unknown-usage":
                done = next(f for f in frames if f["type"] == "done")
                assert done["tokens"]["total"] is None and done["usage_status"] == "unknown"
                assert done["reserved_tokens"] > 0
            assert frames[-1]["type"] == "end"
            history = (await c.get("/api/access/chat/history", params={"session_id": "same-session"})).text
            assert "secret-test-value" not in history
    asyncio.run(run())
    with rig.factory() as db:
        row = db.scalar(select(BudgetReservation))
        assert row.status == "settled"
        if mode in {"timeout", "provider-error", "invalid", "unknown-usage"}:
            assert row.used_tokens == row.reserved_tokens


def test_untrusted_identity_cannot_use_any_endpoint(rig):
    async def run():
        async with client(rig, "") as c:
            for method, path, kwargs in [("POST", "/api/access/chat", {"json": payload()}),
                ("GET", "/api/access/chat/history", {"params": {"session_id": "same-session"}}),
                ("GET", "/api/access/chat/sessions", {}),
                ("POST", "/api/access/chat/stop", {"json": {"session_id": "same-session"}})]:
                assert (await c.request(method, path, **kwargs)).status_code == 401
        assert rig.fake.calls == []
    asyncio.run(run())


def test_disconnect_cancels_provider_and_closes_reservation(rig):
    rig.grant()
    async def run():
        rig.fake.release = asyncio.Event()
        async with client(rig) as c:
            pending = asyncio.create_task(c.post("/api/access/chat", json=payload()))
            await asyncio.wait_for(rig.fake.entered.wait(), 2)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        assert rig.fake.cancelled
    asyncio.run(run())
    with rig.factory() as db:
        reservation = db.scalar(select(BudgetReservation))
        assert reservation.status == "settled" and not reservation.ok
        assert reservation.used_tokens == reservation.reserved_tokens
        assert db.scalar(select(PersonalChatSession)).active_token == ""


def test_concurrent_first_use_does_not_multiply_deployment_credit(rig):
    rig.config = replace(rig.config, default_token_limit=100000)
    async def run():
        async with client(rig) as c:
            replies = await asyncio.gather(*[c.post("/api/access/chat", json=payload(session_id=f"room-{i}"))
                                            for i in range(3)])
            assert all(r.status_code == 200 for r in replies)
    asyncio.run(run())
    with rig.factory() as db:
        assert len(list(db.scalars(select(BudgetLimit)))) == 1
        assert db.scalar(select(BudgetLimit)).limit_tokens == 100000
        assert len(list(db.scalars(select(PersonalChatBudgetPolicy)))) == 1
        assert len(list(db.scalars(select(BudgetReservation)))) == 3


def test_default_provider_has_explicit_profile_no_tools_and_closes_client(monkeypatch):
    import openai
    from server.personal_chat import OpenAIProvider
    seen = {}
    class FakeOpenAI:
        def __init__(self, **kwargs):
            seen["config"] = kwargs
            self.chat = SimpleNamespace(completions=self)
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            seen["closed"] = True
        async def create(self, **kwargs):
            seen["request"] = kwargs
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
                content="真实provider形状", tool_calls=[]))], usage=SimpleNamespace(total_tokens=5))
    monkeypatch.setattr(openai, "AsyncOpenAI", FakeOpenAI)
    async def run():
        config = PersonalChatConfig("https://approved.invalid/v1", "secret-key", "approved-model")
        with record_context(BudgetRecord("reservation", category="personal_chat")):
            result = await OpenAIProvider().complete(config, [{"role": "user", "content": "hi"}])
        assert result == PersonalChatReply("真实provider形状", 5)
    asyncio.run(run())
    assert seen["config"] == {"api_key": "secret-key", "base_url": "https://approved.invalid/v1",
                               "timeout": 90, "max_retries": 0}
    assert set(seen["request"]) == {"model", "messages", "max_tokens", "stream"}
    assert seen["request"]["stream"] is False and seen["closed"]


def test_trusted_deployment_can_configure_600_second_timeout(rig):
    rig.grant()
    rig.config = replace(rig.config, timeout_seconds=600)
    async def run():
        async with client(rig) as c:
            response = await c.post("/api/access/chat", json=payload())
            assert response.status_code == 200
            assert any(event["type"] == "text" for event in events(response))
        assert rig.fake.calls[0][0].timeout_seconds == 600
    asyncio.run(run())


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf"), 3601, True])
def test_deployment_timeout_must_be_finite_positive_and_bounded(rig, timeout):
    rig.grant()
    rig.config = replace(rig.config, timeout_seconds=timeout)
    async def run():
        async with client(rig) as c:
            response = await c.post("/api/access/chat", json=payload())
            assert response.status_code == 503
        assert rig.fake.calls == []
    asyncio.run(run())


def test_boolean_output_limit_is_not_a_valid_deployment_token_count(rig):
    rig.grant()
    rig.config = replace(rig.config, max_output_tokens=True)
    async def run():
        async with client(rig) as c:
            response = await c.post("/api/access/chat", json=payload())
            assert response.status_code == 503
        assert rig.fake.calls == []
    asyncio.run(run())


def test_claim_refreshes_history_when_prior_turn_finishes_between_select_and_update(rig):
    rig.grant()
    principal = {"tenant": "workspace", "subject": "a"}
    first = PersonalChatStore(rig.factory)
    token, messages, record = first.claim(principal, "room", "first",
        timeout_seconds=600, max_output_tokens=100)
    completed = messages + [{"role": "assistant", "content": "first answer"}]
    injected = []

    class HookSession(Session):
        def execute(self, statement, *args, **kwargs):
            if isinstance(statement, Update) and statement.table.name == "personal_chat_sessions" and not injected:
                injected.append(True)
                assert first.finish(principal, "room", token, completed)
            return super().execute(statement, *args, **kwargs)

    engine = rig.factory.kw["bind"]
    second = PersonalChatStore(sessionmaker(engine, class_=HookSession, expire_on_commit=False))
    next_token, observed, next_record = second.claim(principal, "room", "second",
        timeout_seconds=600, max_output_tokens=100)
    expected = completed + [{"role": "user", "content": "second"}]
    assert injected == [True]
    assert observed == expected
    assert next_record.reserved_tokens == len(json.dumps(expected, ensure_ascii=False).encode("utf-8")) + 1124
    assert second.finish(principal, "room", next_token, observed + [{"role": "assistant", "content": "second answer"}])
    assert first.history(principal, "room") == expected + [{"role": "assistant", "content": "second answer"}]
    first.gateway.settle(record, used_tokens=19)
    second.gateway.settle(next_record, used_tokens=19)
