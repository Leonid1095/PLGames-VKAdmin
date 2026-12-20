from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import asyncio
import httpx
import pytest
from sqlalchemy import select
from core import auth, agent
from core.config import settings
from core.crypto import encrypt_token
from core.group_context import GroupContext
from core.vk_auth import create_miniapp_token
from core.web_reader import safe_get, UnsafeURLError
from database import service as d
from database.engine import init_db, async_session
from database.models import CallbackEvent, GroupSettings
from web import vk_callback as cb
from web.app import app


@pytest.fixture
async def community(db):
    await d.create_group(75, "Test", encrypt_token("fake"), 9, secret_key="secret")
    return GroupContext(
        75,
        SimpleNamespace(
            messages=SimpleNamespace(send=AsyncMock(return_value=1)),
            wall=SimpleNamespace(
                post=AsyncMock(return_value=SimpleNamespace(post_id=42))
            ),
        ),
        9,
    )


def client():
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=settings.BASE_URL
    )


async def test_queued_redelivery(community, monkeypatch):
    event = dict(
        type="message_new",
        group_id=75,
        secret="secret",
        event_id="one",
        object={"message": {"text": "private-text", "from_id": 12}},
    )
    limit = AsyncMock()
    monkeypatch.setitem(cb._handlers, "message_new", limit)
    monkeypatch.setattr(cb, "_check_rate_limit", lambda _: True)
    async with client() as c:
        for _ in range(2):
            assert (await c.post("/api/vk/events", json=event)).text == "ok"
    async with async_session() as s:
        (row,) = list(await s.scalars(select(CallbackEvent)))
        assert row.status == "queued" and "private-text" not in row.payload
    await asyncio.gather(cb._deliver(row.event_key), cb._deliver(row.event_key))
    limit.assert_awaited_once()
    async with async_session() as s:
        assert (await s.get(CallbackEvent, row.id)).payload == ""


async def test_chat_isolation(community, monkeypatch):
    await d.save_user_history(75, 9, [{"role": "user", "content": "private-text"}])
    llm = AsyncMock(
        return_value=SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=[]))
            ]
        )
    )
    monkeypatch.setattr(
        agent,
        "_get_client",
        lambda: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=llm))
        ),
    )
    await cb._process_message(
        community, dict(from_id=9, peer_id=2000000003, text="бот привет")
    )
    assert "private-text" not in str(llm.await_args.kwargs)
    assert "publish_post" not in str(llm.await_args.kwargs["tools"])
    assert len(await d.get_user_history(75, 9)) == 1


async def test_draft_confirmation(community):
    preview = await agent._exec_publish_post(
        community, {"text": "Публикуем ровно этот текст"}
    )
    community.api.wall.post.assert_not_awaited()
    command = preview.split("«")[-1].split("»")[0]
    await asyncio.gather(*(agent.confirm_draft(community, command) for _ in range(2)))
    community.api.wall.post.assert_awaited_once()
    assert (
        community.api.wall.post.await_args.kwargs["message"]
        == "Публикуем ровно этот текст"
    )


async def test_sessions_and_settings(community, monkeypatch):
    async with client() as c:
        url = "/dashboard/group/75/settings"
        c.headers["X-Requested-With"] = "XMLHttpRequest"
        assert (await c.post(url)).status_code == 401
        tok = auth._get_session_token()
        assert auth._get_session_token() != tok
        c.cookies.set(auth.COOKIE_NAME, tok)
        c.cookies.set(auth.CSRF_COOKIE_NAME, "x")
        assert (await c.post(url)).status_code == 403
        assert (
            await c.post(url, data={"_csrf": "x", "key": "_draft", "value": "bad"})
        ).status_code == 400
        await c.get("/dashboard/logout")
        c.cookies.set(auth.COOKIE_NAME, tok)
        assert (await c.post(url)).status_code == 401
        assert (
            await c.get(
                "/miniapp/group/75", params={"token": create_miniapp_token(9, 75)}
            )
        ).status_code == 403
        c.cookies.set("vkmini", create_miniapp_token(9, 75))
        mini = "/miniapp/group/75/settings"
        data = {"key": "moderation_level", "value": "3"}
        assert (await c.post(mini, data=data)).status_code == 401
        c.headers["Origin"] = settings.BASE_URL
        assert (await c.post(mini, data=data)).status_code == 200
        assert (await c.post(mini, data={**data, "value": "0"})).status_code == 400
        assert (await c.post("/miniapp/group/75/widget/refresh")).status_code == 409
        assert await d.get_setting(75, "widget_enabled") != "true"
        await c.post(
            "/miniapp/group/75/widget/save-token",
            data={"widget_token": "private-token"},
        )
        await init_db()
        assert await d.get_setting(75, "widget_token") == "private-token"
        async with async_session() as s:
            raw = await s.scalar(
                select(GroupSettings.value).where(GroupSettings.key == "widget_token")
            )
            assert raw.startswith("enc:") and "private-token" not in raw
        monkeypatch.setattr(settings, "VK_MINIAPP_ID", "")
        from web.dashboard.routes import _admin_key_actions

        assert "/api/vk/admin-oauth" in _admin_key_actions(75, "fail", "")


async def test_cancel_reschedule(community):
    post = await d.create_scheduled_post(
        75, "scheduled", datetime.now(timezone.utc) + timedelta(days=1)
    )
    async with client() as c:
        c.headers["Authorization"] = "Bearer " + create_miniapp_token(9, 75)
        url = f"/miniapp/admin/api/plan/{post.id}?gid=75"
        assert (
            await c.post(url, json={"at": "2000-01-01T10:00:00Z"})
        ).status_code == 400
        assert (
            await c.post(url, json={"at": "2099-01-01T10:00:00+03:00"})
        ).status_code == 200
        assert (await c.post(url, json={"cancel": True})).status_code == 200
        assert (await c.post(url, json={"cancel": True})).status_code == 409


async def test_image_download_limits(monkeypatch):
    from core import web_reader

    mock = httpx.MockTransport(lambda r: httpx.Response(200, content=b"1" * 100))
    monkeypatch.setattr(
        web_reader, "_http_client", lambda _: httpx.AsyncClient(transport=mock)
    )
    for url in (
        "https://93.184.216.34",
        "https://127.0.0.1",
        "https://93.184.216.34:88",
    ):
        with pytest.raises(UnsafeURLError):
            await safe_get(url, public_only=True, max_bytes=50)


async def test_public_scopes(community, monkeypatch):
    import hashlib

    token = "X" * 43
    await d.create_group(22, "Other", encrypt_token("fake"), 9)
    monkeypatch.setattr(
        settings,
        "API_CLIENTS",
        {
            "reader": {
                "groups": [75],
                "scopes": ["feed"],
                "sha256": hashlib.sha256(token.encode()).hexdigest(),
            }
        },
    )
    async with client() as c:
        c.headers["X-API-Key"] = token
        url = "/api/v1/groups"
        groups = (await c.get(url)).json()["groups"]
        assert [x["group_id"] for x in groups] == [75]
        assert (await c.get(url + "/22/feed")).status_code == 404
        assert (await c.get(url + "/75/feed")).status_code == 200
        assert (await c.get(url + "/75/schedule")).status_code == 403


async def test_light_migrations(community):
    from database.engine import engine
    from sqlalchemy import text

    async with engine.begin() as conn:
        for table, col in [
            ("suggested_posts", "claimed_at"),
            ("groups", "callback_state"),
            ("newsletters", "offset"),
            ("scheduled_posts", "claim_id"),
        ]:
            await conn.exec_driver_sql(f"ALTER TABLE {table} DROP COLUMN {col}")
        await conn.execute(
            text(
                "INSERT INTO settings (group_id,key,value) VALUES (75,'widget_token','legacy-plain')"
            )
        )
    await init_db()
    await init_db()
    assert await d.get_setting(75, "widget_token") == "legacy-plain"
    assert (await d.get_group(75)).callback_state == "unknown"


async def test_callback_list_failure_does_not_create_server(monkeypatch):
    from web import oauth

    seen = []
    client_type = httpx.AsyncClient

    def vk(req):
        seen.append(req.url.path)
        return httpx.Response(200, json={"error": {"error_code": 15}})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client_type(transport=httpx.MockTransport(vk)),
    )
    assert not await oauth._setup_callback_api("fake", 75, "secret")
    assert len(seen) == 1 and seen[0].endswith("groups.getCallbackServers")


async def test_edit_later_week_and_toggle_widget(community):
    when = datetime.now(timezone.utc) + timedelta(days=8)
    post = await d.create_scheduled_post(75, "next week", when)
    async with client() as c:
        c.headers["Authorization"] = "Bearer " + create_miniapp_token(9, 75)
        url = f"/miniapp/admin/api/plan/{post.id}?gid=75"
        assert (
            await c.post(url, json={"text": "ИИ вернул пустой ответ."})
        ).status_code == 400
        assert (await c.post(url, json={"text": "edited"})).status_code == 200
        assert "edited" in (await c.get("/miniapp/admin/calendar?gid=75&week=1")).text
        await d.set_setting(75, "widget_token", "fake")
        r = await c.post("/miniapp/group/75/widget/toggle", data={"enabled": "false"})
        assert r.status_code == 303
        assert await d.get_setting(75, "widget_enabled") == "false"
        assert await d.get_setting(75, "widget_token") == "fake"


async def test_suggestion_files(community):
    from handlers.suggestions import preview, review

    item = await d.create_suggested_post(75, 12, "test", '["photo-75_55"]')
    assert "https://vk.com/photo-75_55" in preview(item)
    assert (await review(community, item.id, "approve"))["ok"]
    assert community.api.wall.post.await_args.kwargs["attachments"] == ["photo-75_55"]
    invalid = await d.create_suggested_post(75, 12, "test", "bad file")
    assert "error" in await review(community, invalid.id, "approve")
    community.api.wall.post.assert_awaited_once()


async def test_ambiguous_suggestion(community):
    from handlers.suggestions import review

    community.api.wall.post = AsyncMock(side_effect=TimeoutError)
    item = await d.create_suggested_post(75, 12, "test")
    assert "error" in await review(community, item.id, "approve")
    assert "error" in await review(community, item.id, "reject")
    assert (await d.get_suggestion(item.id)).status == "uncertain"
