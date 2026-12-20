"""VK Callback API endpoint — receives events from all connected groups."""

import asyncio
import json
from sqlalchemy import update, select, delete
from core.operations import digest
from core.crypto import encrypt_token
from database.models import CallbackEvent
from database.engine import async_session
from database.service import _upsert
import hmac
import logging
import re
import time
from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse
from vkbottle import API

from core.config import settings
from core.group_context import GroupContext
from core.crypto import decrypt_token
from core.agent import run_agent
from core.onboarding import is_onboarding_needed, run_onboarding
from core.text_guard import is_llm_failure
from database.service import (
    get_group, get_setting, add_xp_activity,
    record_member_join, record_member_leave,
    is_human_mode_active, set_human_mode,
)
from handlers.comments import handle_wall_comment

logger = logging.getLogger(__name__)
router = APIRouter()

# Strong refs to in-flight handlers so they aren't garbage-collected mid-run
# (asyncio only holds a weak ref to tasks). Discarded when each task finishes.
_background_tasks: set[asyncio.Task] = set()

# Basic rate limiting: max events per group per window
_RATE_LIMIT_WINDOW = 60  # seconds
_RATE_LIMIT_MAX = 120  # max events per group per window
_rate_counters: dict[int, tuple[float, int]] = {}  # group_id -> (window_start, count)


def _check_rate_limit(group_id: int) -> bool:
    """Returns True if rate limit exceeded for this group."""
    now = time.monotonic()
    entry = _rate_counters.get(group_id)
    if entry is None or now - entry[0] > _RATE_LIMIT_WINDOW:
        _rate_counters[group_id] = (now, 1)
        return False
    window_start, count = entry
    if count >= _RATE_LIMIT_MAX:
        return True
    _rate_counters[group_id] = (window_start, count + 1)
    return False


def _event_key(group_id: int, event_id: str) -> str:
    return f"{group_id}:{event_id}"


def _spawn(coro, event_key: str | None) -> None:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)

    def _done(t: asyncio.Task) -> None:
        _background_tasks.discard(t)
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            logger.error("Callback handler failed (%s)", type(exc).__name__)

    task.add_done_callback(_done)


async def _build_context(group_id: int) -> GroupContext | None:
    group = await get_group(group_id)
    if not group:
        logger.warning(f"Received event for unknown/inactive group {group_id}")
        return None

    try:
        token = decrypt_token(group.access_token)
    except Exception as e:
        logger.error(f"Failed to decrypt token for group {group_id}: {e}")
        return None

    api = API(token=token)
    return GroupContext(group_id=group_id, api=api, admin_vk_id=group.admin_vk_id)


# ─── Event processors ───────────────────────────────────────────────────────

_dialog_locks = [asyncio.Lock() for _ in range(256)]


async def _process_message(ctx: GroupContext, obj: dict):
    message = obj.get("message", obj)
    uid = message.get("from_id", 0)
    if uid <= 0:
        return
    async with _dialog_locks[hash((ctx.group_id, uid, message.get("peer_id", uid))) % len(_dialog_locks)]:
        await _reply(ctx, obj)


async def _reply(ctx, obj):
    message = obj.get("message", obj)
    from_id = message.get("from_id", 0)
    text = message.get("text", "")
    peer_id = message.get("peer_id", from_id)
    attachments = message.get("attachments", []) or []

    is_admin = from_id == ctx.admin_vk_id and peer_id == from_id
    is_chat = peer_id >= 2_000_000_000

    # ── Живой админ в диалоге: после эскалации или ручного ответа админа
    # бот уступает личку человеку и молчит до таймаута/resume_bot.
    if not is_admin and not is_chat and await is_human_mode_active(ctx.group_id, from_id):
        logger.info(f"[HUMAN MODE] group={ctx.group_id} user={from_id} — bot stays silent")
        return

    # ── Беседы: живой админ не встревает в каждую реплику чата —
    # отвечаем только при упоминании группы или обращении «бот, …».
    if is_chat:
        mentioned = f"[club{ctx.group_id}|" in text
        if not (mentioned or text.lower().lstrip().startswith("бот")):
            return
        text = re.sub(r"\[club\d+\|[^\]]*\]\s*,?\s*", "", text).strip()

    # ── Нетекстовые сообщения: скриншот/файл — частый запрос в поддержку,
    # молча игнорировать нельзя.
    if not text.strip():
        if not attachments or is_chat:
            return
        att_types = {a.get("type", "") for a in attachments}
        if att_types & {"photo", "doc", "video", "audio_message", "wall"}:
            from core.escalation import escalate_to_admin
            reply = await escalate_to_admin(
                ctx, from_id,
                reason=f"Прислал вложение без текста ({', '.join(sorted(att_types))}) — нужен человек",
            )
            reply = "Вижу вложение! " + reply
        else:
            reply = ("Я лучше понимаю текст 🙂 Опишите вопрос словами — "
                     "или напишите «позови админа», и подключится человек.")
        try:
            await ctx.api.messages.send(peer_id=peer_id, message=reply, random_id=0)
        except Exception as e:
            logger.error(f"Failed to reply to attachment-only message from {from_id}: {e}")
        return

    # Текст + вложения: агент должен знать, что к сообщению что-то приложено.
    if attachments:
        att_types = sorted({a.get("type", "") for a in attachments})
        text = f"{text}\n[к сообщению приложено: {', '.join(att_types)} — содержимое тебе не видно]"

    # Onboarding: admin's first messages go through setup dialog
    if is_admin and await is_onboarding_needed(ctx.group_id):
        reply = await run_onboarding(ctx, from_id, text.strip())
        if reply:
            try:
                await ctx.api.messages.send(peer_id=peer_id, message=reply, random_id=0)
            except Exception as e:
                logger.error(f"Failed to send onboarding message to {peer_id}: {e}")
            return

    if not is_admin and re.search(
        r"(?i)\b(?:позови(?:те)?|вызови(?:те)?|нужен)\s+(?:живой\s+)?(?:админ\w*|человек\w*|оператор\w*)", text
    ):
        from core.escalation import escalate_to_admin

        reply = await escalate_to_admin(ctx, from_id, text, peer_id=peer_id)
    else:
        reply = await run_agent(ctx, user_id=from_id, text=text.strip(), is_admin=is_admin, peer_id=peer_id)
    if (
        not is_admin
        and not is_chat
        and not reply.startswith("Позвал живого админа")
        and await is_human_mode_active(ctx.group_id, from_id)
    ):
        return
    if reply:
        for start in range(0, len(reply), 3900):
            await ctx.api.messages.send(peer_id=peer_id, message=reply[start : start + 3900], random_id=0)


async def _process_message_reply(ctx: GroupContext, obj: dict):
    """Ручной ответ админа из интерфейса сообщества → бот уступает диалог.

    message_reply приходит и на отправки самого бота через API — их отличает
    отсутствие admin_author_id. Живой человек, ответивший из UI, несёт его.
    """
    message = obj.get("message", obj)
    admin_author = message.get("admin_author_id", 0)
    if not admin_author:
        return
    peer_id = message.get("peer_id", 0)
    if peer_id <= 0 or peer_id >= 2_000_000_000:
        return
    until = datetime.now(timezone.utc) + timedelta(hours=2)
    await set_human_mode(ctx.group_id, peer_id, until, extend_only=True)
    logger.info(
        f"[HUMAN MODE] admin {admin_author} replied manually to {peer_id} "
        f"in group {ctx.group_id} — bot silent for 2h"
    )


async def _process_wall_reply(ctx: GroupContext, obj: dict):
    await handle_wall_comment(ctx, obj)


async def _process_group_join(ctx: GroupContext, obj: dict):
    """Welcome new group member."""
    user_id = obj.get("user_id", 0)
    if not user_id:
        return
    # join_type=request — заявка в закрытую группу, человек ещё не вступил.
    if obj.get("join_type") == "request":
        return

    # Resolve user name for placeholders and AI
    try:
        users = await ctx.api.users.get(user_ids=[user_id])
        first_name = users[0].first_name if users else "друг"
        last_name = users[0].last_name if users else ""
    except Exception:
        first_name = "друг"
        last_name = ""

    # Учитываем вступление ВСЕГДА — по счётчику строится дайджест админу,
    # а ЛС-приветствие ниже — по возможности (VK режет его большинству).
    try:
        await record_member_join(ctx.group_id)
    except Exception as e:
        logger.warning(f"Failed to record join for {user_id} in group {ctx.group_id}: {e}")

    welcome_msg = await get_setting(ctx.group_id, "welcome_message", "")
    use_ai = (await get_setting(ctx.group_id, "welcome_ai", "false")).lower() == "true"

    if not welcome_msg and not use_ai:
        return

    # Support placeholders in static welcome message
    if welcome_msg and not use_ai:
        try:
            members_resp = await ctx.api.groups.get_members(group_id=ctx.group_id, count=0)
            member_count = str(members_resp.count) if members_resp else "?"
        except Exception:
            member_count = "?"
        welcome_msg = (
            welcome_msg
            .replace("{name}", first_name)
            .replace("{username}", first_name)
            .replace("{first_name}", first_name)
            .replace("{last_name}", last_name)
            .replace("{member_count}", member_count)
        )

    if use_ai:
        from core.ai_brain import generate_response
        name = first_name

        # Use group-aware prompt for welcome
        from core.ai_brain import _get_group_ai_context
        ai_ctx = await _get_group_ai_context(ctx.group_id)

        if ai_ctx["ai_system_prompt"]:
            welcome_system = (
                f"{ai_ctx['ai_system_prompt']}\n"
                "Напиши короткое, тёплое приветствие для нового участника (2-3 предложения). "
                "Расскажи что интересного есть в группе."
            )
        else:
            welcome_system = (
                "Ты дружелюбный администратор группы ВКонтакте. Напиши короткое, "
                "тёплое приветствие для нового участника (2-3 предложения). "
                "Расскажи что интересного есть в группе."
            )

        welcome_msg = await generate_response(
            prompt=f"Пользователь {name} вступил в группу. Поприветствуй его!",
            system_prompt=welcome_system,
            group_id=ctx.group_id,
        )

    # Never send an LLM error string as a welcome. If AI generation failed,
    # stay silent rather than greeting newcomers with "Извините, произошла ошибка".
    if not is_llm_failure(welcome_msg):
        try:
            await ctx.api.messages.send(user_id=user_id, message=welcome_msg, random_id=0)
            logger.info(f"Welcome message sent to {user_id} in group {ctx.group_id}")
        except Exception as e:
            logger.warning(f"Failed to send welcome to {user_id}: {e}")


async def _process_like(ctx: GroupContext, obj: dict):
    """Award XP when someone likes a post (only if gamification enabled)."""
    if (await get_setting(ctx.group_id, "gamification_enabled", "false")).lower() != "true":
        return
    liker_id = obj.get("liker_id", 0)
    if not liker_id or liker_id < 0:
        return
    try:
        xp = int(await get_setting(ctx.group_id, "xp_per_like", "2"))
    except ValueError:
        xp = 2
    if xp > 0:
        await add_xp_activity(ctx.group_id, liker_id, xp)


async def _process_repost(ctx: GroupContext, obj: dict):
    """Award XP when someone reposts (only if gamification enabled)."""
    if (await get_setting(ctx.group_id, "gamification_enabled", "false")).lower() != "true":
        return
    from_id = obj.get("from_id", 0)
    if not from_id or from_id < 0:
        return
    try:
        xp = int(await get_setting(ctx.group_id, "xp_per_repost", "5"))
    except ValueError:
        xp = 5
    if xp > 0:
        await add_xp_activity(ctx.group_id, from_id, xp)


async def _process_group_leave(ctx: GroupContext, obj: dict):
    """Record a leave so churn shows up in the admin's daily digest."""
    user_id = obj.get("user_id", 0)
    if user_id:
        logger.info(f"User {user_id} left group {ctx.group_id}")
        try:
            await record_member_leave(ctx.group_id)
        except Exception as e:
            logger.warning(f"Failed to record leave in group {ctx.group_id}: {e}")


# ─── Main callback endpoint ─────────────────────────────────────────────────

@router.post("/api/vk/events")
async def vk_callback(request: Request):
    try:
        data = await request.json()
    except Exception:
        return PlainTextResponse("ok")

    if not isinstance(data, dict) or not isinstance(data.get("group_id"), int):
        return PlainTextResponse("error", 400)
    event_type = data.get("type", "")
    group_id = data.get("group_id", 0)
    event_id = data.get("event_id", "")

    # ── Confirmation ──
    if event_type == "confirmation":
        group = await get_group(group_id)
        if group and group.confirmation_code:
            logger.info(f"Confirmation request for group {group_id} — answered with stored code")
            return PlainTextResponse(group.confirmation_code)
        # Код может отсутствовать: некоторые токены не могут вызвать
        # getCallbackConfirmationCode (VK err 1051) — тогда код нужно взять
        # из UI VK (Работа с API → Callback API) и записать в groups руками.
        logger.warning(
            f"Confirmation request for group {group_id}, but no confirmation_code stored — answered 'error'"
        )
        return PlainTextResponse("error")

    # ── Verify secret key ──
    secret = str(data.get("secret", ""))
    group = await get_group(group_id)
    if not group:
        # Неизвестная/отключённая группа: не заводим под неё счётчики лимитера
        # (иначе мусорные group_id раздувают память) — просто подтверждаем приём.
        logger.warning(f"Event for unknown/inactive group {group_id} dropped")
        return PlainTextResponse("ok")
    if group.secret_key:
        # A secret is configured → it must match (fail-closed for this group).
        if not hmac.compare_digest(secret.encode(), group.secret_key.encode()):
            logger.warning(f"Invalid secret for group {group_id}")
            return PlainTextResponse("ok")
    elif settings.CALLBACK_REQUIRE_SECRET:
        # S4 hardening: once enabled, refuse events for any group that has no
        # secret configured rather than accepting them blindly (fail-closed).
        logger.warning(f"Rejecting event for group {group_id}: no secret_key set")
        return PlainTextResponse("ok")

    if not isinstance(event_type, str) or event_type not in _handlers:
        return PlainTextResponse("ok")
    logger.info("VK event accepted: type=%s group=%s", event_type, group_id)
    obj = data.get("object", {})
    key = _event_key(group_id, str(event_id or digest([event_type, obj])))
    async with async_session.begin() as s:
        created = await s.execute(
            _upsert(CallbackEvent)
            .values(group_id=group_id, event_key=key, payload=encrypt_token(json.dumps([event_type, obj])))
            .on_conflict_do_nothing()
        )
    if created.rowcount and not _check_rate_limit(group_id):
        _spawn(_deliver(key), key)
    return PlainTextResponse("ok")


_handlers = {
    "message_new": _process_message,
    "message_reply": _process_message_reply,
    "wall_reply_new": _process_wall_reply,
    "wall_reply_edit": _process_wall_reply,
    "group_join": _process_group_join,
    "group_leave": _process_group_leave,
    "like_add": _process_like,
    "wall_repost": _process_repost,
}


async def _deliver(key):
    async with async_session.begin() as s:
        event = await s.scalar(
            update(CallbackEvent)
            .where(CallbackEvent.event_key == key, CallbackEvent.status == "queued")
            .values(status="processing", updated_at=datetime.now(timezone.utc))
            .returning(CallbackEvent)
        )
    if not event:
        return
    try:
        kind, obj = json.loads(decrypt_token(event.payload))
        if kind == "wall_reply_edit":
            obj["_edit"] = True
        ctx = await _build_context(event.group_id)
        if not ctx:
            raise RuntimeError
        await _handlers[kind](ctx, obj)
        values = dict(status="done", payload="")
    except Exception as e:
        logger.error("Callback %s needs review (%s)", event.id, type(e).__name__)
        values = dict(status="uncertain")
    async with async_session.begin() as s:
        await s.execute(
            update(CallbackEvent)
            .where(CallbackEvent.id == event.id)
            .values(**values, updated_at=datetime.now(timezone.utc))
        )


async def drain_events():
    now = datetime.now(timezone.utc)
    async with async_session.begin() as s:
        await s.execute(
            update(CallbackEvent)
            .where(CallbackEvent.status == "processing", CallbackEvent.updated_at < now - timedelta(minutes=30))
            .values(status="uncertain")
        )
        await s.execute(
            delete(CallbackEvent).where(
                CallbackEvent.status.in_(["done", "uncertain"]),
                CallbackEvent.updated_at < now - timedelta(days=30),
            )
        )
        pending = list(
            await s.execute(
                select(CallbackEvent.group_id, CallbackEvent.event_key)
                .where(CallbackEvent.status == "queued")
                .order_by(CallbackEvent.id)
                .limit(500)
            )
        )
    for gid, key in pending:
        if not _check_rate_limit(gid):
            _spawn(_deliver(key), key)
