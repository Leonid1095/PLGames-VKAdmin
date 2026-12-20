import asyncio
from types import SimpleNamespace as NS
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock
import httpx
import vkbottle
from sqlalchemy import select
from database import service as d
from database.models import ScheduledPost
from core import admin_key as a, images, agent, escalation
from core.crypto import encrypt_token
from core.vk_auth import create_miniapp_token
from core.ai_brain import _get_group_ai_context
from tasks import scheduler as s, content_parser as cp
from web.app import app


async def group(g=1):
    return await d.create_group(g, "test", encrypt_token("fake"), 5)


def api_mock():
    return NS(
        wall=NS(post=AsyncMock(return_value=NS(post_id=42))),
        messages=NS(send=AsyncMock()),
        groups=NS(get_members=AsyncMock(return_value=NS(count=53))),
    )


def now():
    return datetime.now(timezone.utc)


def client():
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="https://test.invalid",
        headers={"Authorization": "Bearer " + create_miniapp_token(5, 1)},
    )


def query():
    return {"gid": 1}


async def posts():
    async with d.async_session() as x:
        return (await x.scalars(select(ScheduledPost))).all()


async def test_off(db, monkeypatch):
    await group()
    await d.set_setting(1, "autopost_enabled", "false")
    await d.create_scheduled_post(
        1, "news", now() - timedelta(minutes=1), source="parsed"
    )
    api = api_mock()
    monkeypatch.setattr(s, "API", lambda token: api)
    monkeypatch.setattr(s, "_daily_summary_due", lambda *args: True)
    await s._scheduled_posts_job()
    await s._daily_summary_job()
    assert api.wall.post.await_count == 0


async def test_empty_article(db, monkeypatch):
    await group()
    monkeypatch.setattr(images, "find_and_upload_image", AsyncMock(return_value=None))
    cron = f"0 0 * * {(now().weekday() + 2) % 7}"
    async with client() as c:
        r = await c.post(
            "/miniapp/group/1/tasks/add",
            params=query(),
            data={"task_type": "article", "schedule_cron": cron},
        )
        assert 400 <= r.status_code < 500
    await d.set_setting(1, "autopost_enabled", "true")
    await d.create_content_task(
        1, "future", "article", cron, source_url="https://test.invalid"
    )
    fn = AsyncMock()
    monkeypatch.setattr("core.content_writer.write_article", fn)
    await s._content_tasks_job()
    fn.assert_not_awaited()
    assert not await posts()


async def test_reclaim(db):
    await group()
    await d.create_scheduled_post(1, "news", now() - timedelta(hours=1))
    (first,) = await d.claim_due_posts()
    assert await d.reset_stale_publishing() == 0
    assert not await d.claim_due_posts()
    assert await d.reset_stale_publishing(0) == 1
    assert not await d.claim_due_posts()


async def test_inactive(db):
    await group()
    await group(2)
    for i in range(25):
        await d.create_scheduled_post(1, "old", now() - timedelta(hours=1))
    await d.deactivate_group(1)
    await d.create_scheduled_post(2, "new", now() - timedelta(minutes=30))
    assert {p.group_id for p in await d.claim_due_posts()} == {2}


async def test_time(db):
    await group()
    async with client() as c:
        payload = dict(text="test", scheduled_at="2030-01-02T18:00:00+03:00")
        for _ in range(2):
            r = await c.post(
                "/miniapp/admin/api/schedule", params=query(), json=payload
            )
            assert r.status_code == 200
    assert [p.scheduled_at.hour for p in await posts()] == [15]


async def test_counts(db):
    await group()
    await asyncio.gather(*(d.record_member_join(1) for i in range(20)))
    state = await d.take_daily_membership_state(1)
    assert state["joins"] == 20


async def test_keys_atomic(db, monkeypatch):
    await group()
    await group(2)
    await a._store([1], a.TokenSet("t1", "r1", "dev", 1, 5))
    await d.set_setting(1, a.USER_ID_KEY, "5")
    called, release = asyncio.Event(), asyncio.Event()

    async def delayed(**kw):
        called.set()
        await release.wait()
        return dict(access_token="t2", refresh_token="r2", expires_in=3600, user_id=5)

    monkeypatch.setattr(a, "_vkid", delayed)
    t = asyncio.create_task(a.fresh_token(1))
    await asyncio.wait_for(called.wait(), 2)
    await a.disconnect_admin_key(1)
    release.set()
    await t
    results = [bool(await a.admin_token(g)) for g in (1, 2)]
    assert results == [False, False]


async def test_deleted_task(db):
    await group()
    t = await d.create_content_task(1, "article_news", "article", "0 8 * * *")
    await d.delete_content_task(t.id, 1)
    await d.create_content_task(1, "article_news", "article", "0 8 * * *")


async def test_settings(db):
    await group()
    await d.seed_default_settings(1)
    await d.set_setting(1, "group_description", "example")
    ctx = await _get_group_ai_context(1)
    assert "example" in ctx.values()
    assert agent.settings.DEFAULT_MODEL == await d.get_setting(1, "active_model")


async def test_zero_notify(db, monkeypatch):
    await group()
    monkeypatch.setattr(escalation, "notify_managers", AsyncMock(return_value=0))
    await escalation.escalate_to_admin(NS(group_id=1, api=api_mock()), 4, "test")
    assert not await d.is_human_mode_active(1, 4)


async def test_skip(db, monkeypatch):
    await group()
    await d.add_content_source(1, "api", "fake")
    await d.set_setting(1, "content_verbatim", "true")
    monkeypatch.setattr(
        cp,
        "parse_api",
        AsyncMock(
            return_value=[
                dict(title="short", date=now()),
                dict(title="older", text="x" * 120, date=now() - timedelta(hours=1)),
            ]
        ),
    )
    monkeypatch.setattr(images, "find_and_upload_image", AsyncMock(return_value=None))
    assert await cp.fetch_and_schedule(1) == 1


async def test_miniapp(db, monkeypatch, tmp_path):
    await group()
    api = api_mock()
    monkeypatch.setattr(vkbottle, "API", lambda token: api)
    from core import ai_brain

    monkeypatch.setattr(
        ai_brain, "generate_post", AsyncMock(return_value="ИИ вернул пустой ответ.")
    )
    async with client() as c:
        r = await c.post("/miniapp/admin/api/generate", params=query(), json={})
        assert r.status_code == 422
        r = await c.post(
            "/miniapp/admin/api/publish",
            params=query(),
            json={"text": "ИИ вернул пустой ответ."},
        )
        assert r.status_code == 400
        api.wall.post.assert_not_awaited()
        for url in [
            "admin/create-post",
            "group/1",
            "admin/newsletter",
            "admin/analytics",
            "admin/calendar",
            "admin/suggestions",
            "shop",
            "profile",
            "onboarding",
            "leaderboard",
        ]:
            r = await c.get("/miniapp/" + url, params=query())
            assert r.status_code == 200 and "?token=" not in r.text
            (tmp_path / (url.replace("/", "_") + ".html")).write_text(r.text)


async def test_newsletter(db, monkeypatch):
    await group()
    api = api_mock()
    lock = asyncio.Barrier(2)

    async def get(**kw):
        if kw.get("count") == 0:
            await lock.wait()
        return NS(count=1, items=[3])

    api.groups.get_members = get
    api.messages.send = AsyncMock(side_effect=RuntimeError("offline"))
    ctx = NS(group_id=1, api=api, admin_vk_id=5)
    from tasks.newsletter import enqueue, _batch

    results = await asyncio.wait_for(
        asyncio.gather(
            *(enqueue(ctx, "test message") for _ in range(2)), return_exceptions=True
        ),
        5,
    )
    assert sum(isinstance(r, ValueError) for r in results) == 1
    async with d.async_session() as x:
        (row,) = (await x.scalars(select(d.Newsletter))).all()
    for _ in range(3):
        await _batch(row, api)
    async with d.async_session() as x:
        nl = await x.get(d.Newsletter, row.id)
        assert nl.status == "failed" and nl.sent_count == 0
    assert len({c.kwargs["random_id"] for c in api.messages.send.await_args_list}) == 1


async def test_history(db):
    await group()
    results = await asyncio.gather(
        *(
            d.save_user_history(1, 5, [{"role": "user", "content": str(i)}])
            for i in range(10)
        ),
        return_exceptions=True,
    )
    assert results == [None] * 10
    assert len(await d.get_user_history(1, 5)) == 1


async def test_unicode_login(db):
    from core.auth import CSRF_COOKIE_NAME

    async with client() as c:
        await c.get("/dashboard/login")
        r = await c.post(
            "/dashboard/login",
            data={"_csrf": c.cookies[CSRF_COOKIE_NAME], "password": "тест"},
        )
        assert r.status_code == 303


async def test_oauth(db, monkeypatch):
    from web import oauth
    from core import auth
    from tests.test_oauth_security import _vk_accepts_any_token

    async with client() as c:
        c.cookies.set(auth.COOKIE_NAME, auth._get_session_token())
        c.cookies.set("vkadmin_oauth_state", "test123")
        _vk_accepts_any_token(monkeypatch)
        monkeypatch.setattr(oauth, "_setup_callback_api", AsyncMock(return_value=False))
        monkeypatch.setattr(
            oauth,
            "_exchange_code",
            AsyncMock(return_value={"access_token_1": "test", "user_id": 5}),
        )
        r = await c.get("/api/vk/callback", params={"state": "test123", "code": "test"})
        assert r.status_code == 502 and "Ошибка Callback" in r.text


async def test_suggestion(db, monkeypatch):
    await group()
    p = await d.create_suggested_post(1, 4, "a" * 600 + "end-of-post")
    api = api_mock()
    monkeypatch.setattr("web.vk_callback.API", lambda token: api)
    async with client() as c:
        r = await c.get("/miniapp/admin/suggestions", params=query())
        assert "end-of-post" in r.text
        r = await c.post(
            "/miniapp/admin/api/review-suggestion",
            params=query(),
            json={"suggestion_id": p.id, "action": "approve"},
        )
        assert (
            r.json()["ok"]
            and "end-of-post" in api.wall.post.await_args.kwargs["message"]
        )


async def test_digest(db, monkeypatch):
    await group()
    await d.record_member_join(1)
    api = api_mock()
    api.messages.send = AsyncMock(side_effect=RuntimeError("offline"))
    monkeypatch.setattr(s, "API", lambda token: api)
    monkeypatch.setattr(s, "_daily_summary_due", lambda *args: True)
    await s._daily_summary_job()
    assert not await d.get_setting(1, "_last_daily_summary", "")
    assert (await d.take_daily_membership_state(1))["joins"] == 1


async def test_admin_reconnect(db, monkeypatch):
    await group()
    await group(2)

    async def vk(t, m, **kw):
        return [{"id": 5}] if m == "users.get" else {"items": [1, 2]}

    monkeypatch.setattr(a, "_vk", vk)
    await a.connect_admin_key(a.TokenSet("fake", "", "", 3600, 5), expected_user_id=5)
    await a.disconnect_admin_key(2)
    assert await a.needs_renewal(5)
    async with client() as c:
        r = await c.post(
            "/miniapp/admin-key",
            params=query(),
            data={
                "renew": "1",
                "access_token": "test2",
                "scope": "wall,photos,groups",
                "expires": "86400",
            },
        )
        assert r.json()["ok"]
    assert not await a.admin_token(2)
