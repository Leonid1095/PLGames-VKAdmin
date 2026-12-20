"""One quota reservation per campaign, one durable receipt per member."""

import asyncio
from datetime import datetime, timedelta, timezone
import logging
from sqlalchemy import select, update, func
from vkbottle import API
from core.crypto import decrypt_token
from core.operations import digest
from core.text_guard import is_delivery_error
from database.engine import async_session
from database.service import _upsert, get_group
from database.models import Newsletter, GroupSettings, Delivery

logger = logging.getLogger(__name__)


async def enqueue(ctx, text):
    if is_delivery_error(text) or not 10 <= len(text.strip()) <= 4000:
        raise ValueError("Проверьте текст рассылки (10–4000 символов)")
    total = (await ctx.api.groups.get_members(group_id=ctx.group_id, count=0)).count
    if not total:
        raise ValueError("В группе нет участников")
    now = datetime.now(timezone.utc)
    async with async_session.begin() as s:
        quota = await s.execute(
            _upsert(GroupSettings)
            .values(
                group_id=ctx.group_id, key="_last_newsletter_at", value=now.isoformat()
            )
            .on_conflict_do_update(
                index_elements=["group_id", "key"],
                set_={"value": now.isoformat()},
                where=GroupSettings.value <= (now - timedelta(hours=24)).isoformat(),
            )
        )
        if not quota.rowcount or await s.scalar(
            select(Newsletter.id).where(
                Newsletter.group_id == ctx.group_id, Newsletter.status == "sending"
            )
        ):
            raise ValueError("Рассылка уже идёт или с запуска прошло меньше 24 часов")
        row = Newsletter(
            group_id=ctx.group_id,
            text=text,
            created_by=ctx.admin_vk_id,
            total_recipients=total,
        )
        s.add(row)
        await s.flush()
        return {"ok": True, "total": total, "newsletter_id": row.id}


async def _batch(nl, api):
    if nl.offset < nl.total_recipients:
        page = await api.groups.get_members(
            group_id=nl.group_id,
            offset=nl.offset,
            count=min(100, nl.total_recipients - nl.offset),
        )
        if page is None:
            raise ValueError
        async with async_session.begin() as s:
            if page.items:
                await s.execute(
                    _upsert(Delivery)
                    .values(
                        [dict(newsletter_id=nl.id, recipient=uid) for uid in page.items]
                    )
                    .on_conflict_do_nothing()
                )
                nl.offset += len(page.items)
            else:
                nl.offset = nl.total_recipients
            await s.execute(
                update(Newsletter)
                .where(Newsletter.id == nl.id)
                .values(offset=nl.offset)
            )
    campaign = Delivery.newsletter_id == nl.id
    async with async_session() as s:
        pending = list(
            await s.scalars(
                select(Delivery)
                .where(campaign, Delivery.status == "pending")
                .limit(100)
            )
        )
    for row in pending:
        if not await get_group(nl.group_id):
            return
        rid = int(digest(["newsletter", nl.id, row.recipient])[:7], 16) or 1
        status = "failed"
        try:
            if await api.messages.send(
                user_id=row.recipient, message=nl.text, random_id=rid
            ):
                status = "sent"
        except Exception as exc:
            if getattr(exc, "code", None) not in (901, 902, 15) and row.attempts < 2:
                status = "pending"
        async with async_session.begin() as s:
            await s.execute(
                update(Delivery)
                .where(campaign, Delivery.recipient == row.recipient)
                .values(status=status, attempts=row.attempts + 1)
            )
        await asyncio.sleep(0.06)
    async with async_session.begin() as s:
        sent = await s.scalar(
            select(func.count())
            .select_from(Delivery)
            .where(campaign, Delivery.status == "sent")
        )
        state = "sending"
        if nl.offset >= nl.total_recipients and not await s.scalar(
            select(Delivery.recipient).where(campaign, Delivery.status == "pending")
        ):
            state = (
                "sent"
                if sent == nl.total_recipients
                else "partial"
                if sent
                else "failed"
            )
        await s.execute(
            update(Newsletter)
            .where(Newsletter.id == nl.id)
            .values(sent_count=sent, status=state)
        )


async def run_newsletters():
    async with async_session() as s:
        active = list(
            await s.scalars(select(Newsletter).where(Newsletter.status == "sending"))
        )
    for nl in active:
        try:
            group = await get_group(nl.group_id)
            if group:
                await _batch(nl, API(token=decrypt_token(group.access_token)))
        except Exception as e:
            logger.warning("Newsletter %s paused (%s)", nl.id, type(e).__name__)
