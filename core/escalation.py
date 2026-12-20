"""Эскалация к живому админу: уведомить менеджеров, замолчать в диалоге."""

import logging
from datetime import datetime, timezone, timedelta

from core.group_context import GroupContext
from database.service import create_escalation, set_human_mode

logger = logging.getLogger(__name__)

HANDOFF_HOURS = 24  # бот молчит в диалоге после эскалации


async def _get_manager_ids(ctx: GroupContext) -> list[int]:
    """Все менеджеры группы; при недоступности API — хотя бы владелец.

    Сырой request вместо типизированного метода: vkbottle падает на валидации
    ответа groups.getMembers с filter=managers.
    """
    manager_ids: list[int] = []
    try:
        resp = await ctx.api.request(
            "groups.getMembers", {"group_id": ctx.group_id, "filter": "managers"}
        )
        for m in resp.get("response", {}).get("items", []):
            mid = m.get("id") if isinstance(m, dict) else (m if isinstance(m, int) else None)
            if mid:
                manager_ids.append(int(mid))
    except Exception as e:
        logger.warning(f"escalate: can't list managers for group {ctx.group_id}: {e}")
    if ctx.admin_vk_id and ctx.admin_vk_id not in manager_ids:
        manager_ids.append(ctx.admin_vk_id)
    return manager_ids


async def notify_group_admins(group_id: int, text: str) -> bool:
    """ЛС менеджерам группы от её имени, когда GroupContext на руках нет
    (фоновые задачи). True — хоть кому-то доставлено."""
    from web.vk_callback import _build_context

    ctx = await _build_context(group_id)
    if not ctx:
        return False
    return await notify_managers(ctx, text) > 0


async def notify_managers(ctx: GroupContext, note: str) -> int:
    """ЛС всем менеджерам группы + опционально Telegram. Возвращает, скольким
    каналам удалось доставить (0 — никто не узнал)."""
    notified = 0
    for mid in await _get_manager_ids(ctx):
        try:
            if await ctx.api.messages.send(user_id=mid, message=note, random_id=0):
                notified += 1
        except Exception as e:
            # У менеджера может не быть диалога с группой — best-effort.
            logger.warning(f"notify: can't DM manager {mid} of group {ctx.group_id}: {e}")

    try:
        from core.telegram import notify_admin_telegram
        if await notify_admin_telegram(ctx.group_id, note):
            notified += 1
    except Exception as e:
        logger.warning(f"notify: telegram failed for group {ctx.group_id}: {e}")
    return notified


async def escalate_to_admin(
    ctx: GroupContext,
    user_id: int,
    reason: str,
    urgency: str = "normal",
    peer_id=None,
) -> str:
    """Позвать человека в диалог: записать эскалацию, оповестить менеджеров
    (ЛС от имени группы + опционально Telegram), включить режим тишины бота.

    Возвращает текст ответа пользователю.
    """
    reason = (reason or "не указана").strip()[:300]

    user_name = f"id{user_id}"
    try:
        users = await ctx.api.users.get(user_ids=[user_id])
        if users:
            user_name = f"{users[0].first_name} {users[0].last_name}".strip()
    except Exception:
        pass

    case_id = await create_escalation(ctx.group_id, user_id, user_name, reason, urgency, peer_id)
    if await _notify_case(ctx, case_id):
        return "Позвал живого админа. Уведомление отправлено."
    return "Заявка записана. Уведомить админа пока не удалось, попробую ещё раз."


async def _notify_case(ctx, case_id):
    from database.engine import async_session
    from database.models import Escalation

    async with async_session() as s:
        row = await s.get(Escalation, case_id)
    if not row or row.resolved or row.notified or row.group_id != ctx.group_id:
        return False
    chat = (row.peer_id or 0) >= 2_000_000_000
    sel = f"c{row.peer_id - 2_000_000_000}" if chat else str(row.vk_id)
    note = (
        f"Нужен админ ({row.urgency}). Заявка #{case_id}\n{row.user_name} (vk.com/id{row.vk_id})\n"
        f"{row.reason}\nhttps://vk.com/gim{ctx.group_id}?sel={sel}"
    )
    if not await notify_managers(ctx, note):
        return False
    async with async_session.begin() as s:
        current = await s.get(Escalation, case_id)
        current.notified = True
        if current.resolved:
            return True
    if not chat:
        await set_human_mode(
            ctx.group_id,
            row.vk_id,
            datetime.now(timezone.utc) + timedelta(hours=HANDOFF_HOURS),
            extend_only=True,
        )
    return True


async def retry_notifications():
    from database.engine import async_session
    from database.models import Escalation
    from sqlalchemy import select
    from web.vk_callback import _build_context

    async with async_session() as s:
        rows = list(
            await s.scalars(
                select(Escalation).where(
                    Escalation.resolved.is_(False),
                    Escalation.notified.is_(False),
                    Escalation.created_at < datetime.now(timezone.utc) - timedelta(minutes=5),
                )
            )
        )
    for row in rows:
        if ctx := await _build_context(row.group_id):
            await _notify_case(ctx, row.id)
