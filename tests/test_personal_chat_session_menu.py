# -*- coding: utf-8 -*-
"""R1208-11：为会话重命名/删除补回归测试（用户 2026-12-07 第 5 条的功能面）。

覆盖 6 个不变量：
1. 改名真的写库：重新 GET /sessions 能读到新标题；
2. 改名不影响其他主体：同 session_id 在另一个 subject 下仍是自己的标题；
3. 空标题被拒（422 personal_chat_title_required），不会把标题清成空；
4. 超长标题按列宽截断到 80，而不是写失败或撑破列；
5. 删除后会话从列表消失、历史读出空消息；
6. 生成中删除返回 409 personal_chat_busy，不能把正在跑的一轮的落点删掉。
"""
from __future__ import annotations

import asyncio

import pytest

from tests.test_personal_chat import client, events, payload, rig  # noqa: F401 — fixture 复用


def _session_titles(response):
    return [item["title"] for item in response.json()["data"]["sessions"]]


def test_rename_persists_and_is_visible_to_the_owner(rig):
    rig.grant()

    async def run():
        async with client(rig) as c:
            assert (await c.post("/api/access/chat", json=payload())).status_code == 200
            renamed = await c.post("/api/access/chat/rename",
                                   json={"session_id": "same-session", "title": "季度复盘"})
            assert renamed.status_code == 200
            assert renamed.json() == {"ok": True, "data": {"session_id": "same-session", "title": "季度复盘"}}
            sessions = await c.get("/api/access/chat/sessions")
            assert _session_titles(sessions) == ["季度复盘"]
    asyncio.run(run())


def test_rename_does_not_touch_another_subject(rig):
    rig.grant("a")
    rig.grant("b")

    async def run():
        async with client(rig, "a") as a, client(rig, "b") as b:
            assert (await a.post("/api/access/chat", json=payload())).status_code == 200
            assert (await b.post("/api/access/chat", json=payload(message="B 的会话"))).status_code == 200
            renamed = await a.post("/api/access/chat/rename",
                                   json={"session_id": "same-session", "title": "A 改名"})
            assert renamed.json()["ok"] is True
            # B 用同一个 session_id，标题不受影响
            assert _session_titles(await b.get("/api/access/chat/sessions")) == ["B 的会话"]
            # A 改不到 B 的会话（只要 B 不存在该 id 就 404，实际同一 id 但主体不同 → 各自独立）
            assert (await b.post("/api/access/chat/rename",
                                 json={"session_id": "not-mine", "title": "x"})).status_code == 404
    asyncio.run(run())


def test_rename_rejects_blank_title_without_clearing_it(rig):
    rig.grant()

    async def run():
        async with client(rig) as c:
            assert (await c.post("/api/access/chat", json=payload())).status_code == 200
            # 空串被请求模型挡下（422 契约 → 统一回 personal_chat_invalid_request）
            empty = await c.post("/api/access/chat/rename",
                                 json={"session_id": "same-session", "title": ""})
            assert empty.status_code == 400
            assert empty.json()["reason_code"] == "personal_chat_invalid_request"
            # 纯空白通过请求模型，但存储层拒绝：不能把标题清成空
            blank = await c.post("/api/access/chat/rename",
                                 json={"session_id": "same-session", "title": "   "})
            assert blank.status_code == 422
            assert blank.json()["reason_code"] == "personal_chat_title_required"
            # 两次都失败 → 原标题仍在
            assert _session_titles(await c.get("/api/access/chat/sessions")) == ["你好"]
    asyncio.run(run())


def test_rename_truncates_to_column_width(rig):
    rig.grant()

    async def run():
        async with client(rig) as c:
            assert (await c.post("/api/access/chat", json=payload())).status_code == 200
            long_title = "长" * 200
            response = await c.post("/api/access/chat/rename",
                                    json={"session_id": "same-session", "title": long_title})
            assert response.status_code == 200
            assert len(response.json()["data"]["title"]) == 80
            assert _session_titles(await c.get("/api/access/chat/sessions"))[0] == "长" * 80
    asyncio.run(run())


def test_delete_removes_session_and_history(rig):
    rig.grant()

    async def run():
        async with client(rig) as c:
            assert (await c.post("/api/access/chat", json=payload())).status_code == 200
            deleted = await c.post("/api/access/chat/delete", json={"session_id": "same-session"})
            assert deleted.status_code == 200
            assert deleted.json() == {"ok": True, "data": {"session_id": "same-session"}}
            assert (await c.get("/api/access/chat/sessions")).json()["data"]["sessions"] == []
            history = await c.get("/api/access/chat/history", params={"session_id": "same-session"})
            assert history.json() == {"messages": []}
            # 再删一次：404，不假装成功
            assert (await c.post("/api/access/chat/delete",
                                  json={"session_id": "same-session"})).status_code == 404
    asyncio.run(run())


def test_delete_is_refused_while_a_turn_is_running(rig):
    rig.grant()
    rig.fake.release = asyncio.Event()

    async def run():
        async with client(rig) as c:
            task = asyncio.create_task(c.post("/api/access/chat", json=payload()))
            await asyncio.wait_for(rig.fake.entered.wait(), timeout=5)
            busy = await c.post("/api/access/chat/delete", json={"session_id": "same-session"})
            assert busy.status_code == 409
            assert busy.json()["reason_code"] == "personal_chat_busy"
            rig.fake.release.set()
            await task
            # 轮次结束后可以删
            assert (await c.post("/api/access/chat/delete",
                                  json={"session_id": "same-session"})).status_code == 200
    asyncio.run(run())
