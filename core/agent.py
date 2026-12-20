"""AI Agent — autonomous admin that understands natural language and calls tools.

Replaces command-based handlers with a single LLM entry point.
Admin writes in natural language, agent decides what to do.
"""

import json
import logging
from datetime import datetime, timezone, timedelta

from openai import (
    AsyncOpenAI,
    APIConnectionError,
    APIStatusError,
    AuthenticationError,
    PermissionDeniedError,
)
from core.config import settings
from core.group_context import GroupContext
from core.text_guard import is_publishable, is_delivery_error

logger = logging.getLogger(__name__)

# ─── Tool definitions for the LLM ───────────────────────────────────────────

ADMIN_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "publish_post",
            "description": "Prepare a draft for explicit approval. Use when admin asks to write/publish/post something.",
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {
                        "type": "string",
                        "description": "Topic for generating a draft only. For supplied text use text field.",
                    },
                    "text": {"type": "string", "description": "Exact supplied text. Never rewrite."},
                    "with_image": {
                        "type": "boolean",
                        "description": "Find a thematic image only when explicitly requested",
                        "default": False,
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_article",
            "description": "Fetch a URL and write an article based on it. Use when admin gives a link and wants content from it.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Source URL to read and rewrite"},
                    "instruction": {
                        "type": "string",
                        "description": "Additional instructions (tone, focus, length)",
                        "default": "",
                    },
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "schedule_post",
            "description": "Schedule a post for later. Use when admin says 'schedule', 'post at X time', 'publish tomorrow', etc.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Post text"},
                    "time": {
                        "type": "string",
                        "description": "HH:MM in Moscow time or future ISO 8601 with timezone offset",
                    },
                    "generate": {
                        "type": "boolean",
                        "description": "If true, generate post from topic instead of using text literally",
                        "default": False,
                    },
                },
                "required": ["text", "time"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ban_user",
            "description": "Ban a user from the group. Use when admin says to ban someone.",
            "parameters": {
                "type": "object",
                "properties": {
                    "user_id": {"type": "integer", "description": "VK user ID to ban"},
                    "reason": {"type": "string", "description": "Ban reason", "default": "Нарушение правил"},
                },
                "required": ["user_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "unban_user",
            "description": "Unban a user. Use when admin says to unban someone.",
            "parameters": {
                "type": "object",
                "properties": {"user_id": {"type": "integer", "description": "VK user ID to unban"}},
                "required": ["user_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_stats",
            "description": "Get group statistics: members, posts, engagement. Use when admin asks about stats, analytics, how things are going.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_content_plan",
            "description": "Show today's scheduled posts. Use when admin asks about content plan, schedule, what's planned.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_suggestions",
            "description": "Show pending user-suggested posts. Use when admin asks about suggestions, предложка.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "review_suggestion",
            "description": "Accept or reject a user suggestion.",
            "parameters": {
                "type": "object",
                "properties": {
                    "suggestion_id": {"type": "integer", "description": "Suggestion ID"},
                    "action": {"type": "string", "enum": ["accept", "reject"]},
                    "reason": {
                        "type": "string",
                        "description": "Rejection reason (if rejecting)",
                        "default": "",
                    },
                },
                "required": ["suggestion_id", "action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_content_source",
            "description": "Add an RSS feed, JSON API, VK group, or website as a content source for auto-posting.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Source URL (RSS feed, VK group, website)"},
                    "source_type": {
                        "type": "string",
                        "enum": ["rss", "vk_group", "api", "web"],
                        "description": "Type of source. Agent should detect this from URL.",
                        "default": "rss",
                    },
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_content_sources",
            "description": "List all content sources (RSS, VK groups, websites).",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remove_content_source",
            "description": "Remove a content source by ID.",
            "parameters": {
                "type": "object",
                "properties": {"source_id": {"type": "integer", "description": "Source ID to remove"}},
                "required": ["source_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_newsletter",
            "description": "Send a message to all group members. Use when admin wants to broadcast/notify everyone.",
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string", "description": "Message text to send"}},
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "change_setting",
            "description": "Change a bot setting. Use for moderation level, autoposting, welcome messages etc.",
            "parameters": {
                "type": "object",
                "properties": {
                    "key": {"type": "string", "description": "Setting key"},
                    "value": {"type": "string", "description": "New value"},
                },
                "required": ["key", "value"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_top_users",
            "description": "Show leaderboard of top users by XP, reputation or messages.",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_by": {
                        "type": "string",
                        "enum": ["xp", "reputation", "messages", "level"],
                        "default": "xp",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "toggle_gamification",
            "description": "Enable or disable gamification (XP, levels, reputation). Use when admin mentions gamification, XP, levels, reputation, leaderboard.",
            "parameters": {
                "type": "object",
                "properties": {
                    "enabled": {"type": "boolean", "description": "true to enable, false to disable"}
                },
                "required": ["enabled"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "refresh_ai",
            "description": "Re-scan the group and update AI personality/settings. Use when admin says to reconfigure, re-learn, or update AI.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pin_post",
            "description": "Pin a post on the group wall.",
            "parameters": {
                "type": "object",
                "properties": {"post_id": {"type": "integer", "description": "VK post ID to pin"}},
                "required": ["post_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "resume_bot",
            "description": (
                "Вернуть бота в диалог с пользователем — снять режим «живой админ в диалоге» "
                "после эскалации или ручного ответа. Use when admin says «продолжай с <id>», "
                "«верни бота пользователю», «я закончил с клиентом»."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "user_id": {
                        "type": "integer",
                        "description": "VK ID пользователя (число из vk.com/id… или из уведомления об эскалации)",
                    }
                },
                "required": ["user_id"],
            },
        },
    },
]

# Subset of tools available to regular users
USER_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_profile",
            "description": "Show user's profile: level, XP, reputation, stats. Use when user asks about their profile, stats, level.",
            "parameters": {"type": "object", "properties": {}}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "suggest_post",
            "description": "Submit a post suggestion for admin review. Use when user wants to suggest/propose content.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Post text to suggest"}
                },
                "required": ["text"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "horoscope",
            "description": "Generate a fun horoscope. Use when user asks for horoscope.",
            "parameters": {"type": "object", "properties": {}}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "who_am_i",
            "description": "AI personality analysis based on chat history. Use when user asks 'who am I', 'analyze me'.",
            "parameters": {"type": "object", "properties": {}}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "call_admin",
            "description": (
                "Позвать живого админа (человека) в этот диалог. ОБЯЗАТЕЛЬНО используй когда: "
                "пользователь просит человека/админа/оператора/поддержку; жалоба или конфликт; "
                "вопросы оплаты, возврата, доступа к аккаунту; ты не уверен в точном ответе. "
                "После вызова бот перестаёт отвечать в диалоге, пока не разберётся человек."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string", "description": "Краткая суть: что случилось / что нужно человеку"},
                    "urgency": {"type": "string", "enum": ["normal", "high"], "description": "high — жалоба, оплата, срочная проблема"}
                },
                "required": ["reason"]
            }
        }
    },
]


# ─── Tool executors ──────────────────────────────────────────────────────────

async def _preview(ctx, action, text, **extra):
    import time
    import secrets
    from database.service import set_setting

    if is_delivery_error(text) or len(text) > 3700:
        return "Проверьте текст. Для большого поста откройте Mini App."
    code = secrets.token_hex(4)
    draft = dict(text=text, action=action, expires=time.time() + 600, admin=ctx.admin_vk_id, code=code, **extra)
    await set_setting(ctx.group_id, "_draft", json.dumps(draft))
    target = {"newsletter": "Рассылка участникам", "post": "Стена", "plan": "В очередь"}[action]
    if extra.get("with_image"):
        target += " (с тематической иллюстрацией)"
    return f"{target} группы {ctx.group_id} {extra.get('at', '')}\n\n{text}\n\nДля отправки в течение 10 минут напишите «подтверждаю {code}»."


async def confirm_draft(ctx, text):
    import time
    from core.operations import reserve, finish, digest, parse_future
    from database.service import get_setting, schedule_once

    draft = json.loads(await get_setting(ctx.group_id, "_draft", "{}"))
    if (
        draft.get("admin") != ctx.admin_vk_id
        or draft.get("expires", 0) < time.time()
        or text.strip().lower() != "подтверждаю " + draft.get("code", "")
    ):
        return "Нет подходящего черновика или истёк срок подтверждения."
    key = digest([ctx.group_id, draft])
    try:
        if result := await reserve(key, ctx.group_id, draft):
            return result.get("message", "Уже в очереди.")
        if draft["action"] == "newsletter":
            from tasks.newsletter import enqueue

            result = await enqueue(ctx, draft["text"])
            message = f"Рассылка #{result['newsletter_id']} в очереди."
        elif draft["action"] == "plan":
            await schedule_once(ctx.group_id, draft["text"], parse_future(draft["at"]), key, source="agent")
            return "Пост запланирован."
        else:
            kwargs = {}
            if draft.get("with_image"):
                from core.images import find_and_upload_image

                attachment = await find_and_upload_image(ctx.api, ctx.group_id, post_text=draft["text"])
                if not attachment:
                    message = "Не удалось прикрепить изображение. Публикация отменена."
                    await finish(key, {"message": message})
                    return message
                kwargs["attachments"] = attachment
            result = await ctx.api.wall.post(
                owner_id=-ctx.group_id, message=draft["text"], guid=key[:32], **kwargs
            )
            if not result.post_id:
                raise RuntimeError
            message = f"Опубликовано https://vk.com/wall-{ctx.group_id}_{result.post_id}"
            await finish(key, {"message": message})
            from core.telegram import send_to_telegram

            try:
                await send_to_telegram(ctx.group_id, draft["text"], result.post_id)
            except Exception:
                logger.warning("Cross-post failed")
            return message
        await finish(key, {"message": message})
        return message
    except Exception:
        return "Нет подтверждения операции. Проверьте очередь и VK."


async def _exec_publish_post(ctx: GroupContext, args: dict) -> str:
    from core.ai_brain import generate_post

    post_text = args.get("text", "")
    if not post_text:
        post_text = await generate_post(group_id=ctx.group_id, topic=args.get("topic", ""))
        if not is_publishable(post_text):
            return "Не удалось сгенерировать пост."
    return await _preview(ctx, "post", post_text, with_image=args.get("with_image", False))


async def _exec_write_article(ctx: GroupContext, args: dict) -> str:
    from core.content_writer import write_from_url

    url = args["url"]
    if not url.startswith(("https://", "http://")):
        return "Укажите адрес статьи."
    instruction = args.get("instruction", "")
    text = await write_from_url(group_id=ctx.group_id, url=url, instruction=instruction)

    if not is_publishable(text):
        if text.startswith(("Не удалось", "Ошибка")):
            return text
        return "Не удалось написать статью — ИИ не ответил. Попробуйте позже."

    return await _preview(ctx, "post", text)


async def _exec_schedule_post(ctx: GroupContext, args: dict) -> str:
    from core.ai_brain import generate_post

    text = args["text"]
    time_str = args["time"]

    if args.get("generate"):
        text = await generate_post(group_id=ctx.group_id, topic=text)
        if not is_publishable(text):
            return "Не удалось сгенерировать пост — ИИ не ответил. Попробуйте позже."

    try:
        if "T" in time_str:
            from core.operations import parse_future

            scheduled = parse_future(time_str)
        else:
            from zoneinfo import ZoneInfo

            h, m = map(int, time_str.split(":"))
            now = datetime.now(ZoneInfo("Europe/Moscow"))
            scheduled = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if scheduled <= now:
                scheduled += timedelta(days=1)
    except ValueError:
        return "Проверьте время. Укажите ЧЧ:ММ по Москве или будущую дату с часовым поясом."

    return await _preview(ctx, "plan", text, at=scheduled.isoformat())


def _is_group_auth_denied(e: Exception) -> bool:
    """VK error 27: метод недоступен ключу сообщества (ban/unban/pin/
    deleteComment — только личный ключ админа)."""
    return getattr(e, "code", None) == 27 or "unavailable with group auth" in str(e)


async def _exec_ban_user(ctx: GroupContext, args: dict) -> str:
    from database.service import create_ban_record

    from core import admin_key

    uid = args["user_id"]
    reason = args.get("reason", "Нарушение правил")
    admin = await admin_key.get_admin_api(ctx.group_id)
    try:
        await (admin or ctx.api).groups.ban(
            group_id=ctx.group_id, owner_id=uid,
            reason=0, comment=reason, comment_visible=1,
        )
        await create_ban_record(ctx.group_id, uid, ctx.admin_vk_id, reason)
        return f"Пользователь {uid} забанен. Причина: {reason}"
    except Exception as e:
        if admin:
            await admin_key.report_admin_key_failure(ctx.group_id, e)
        if _is_group_auth_denied(e):
            return (
                "VK не даёт боту банить: это право есть только у личного аккаунта админа. "
                f"Заблокируйте вручную: Управление → Участники → Чёрный список, vk.com/id{uid}. "
                f"Чтобы бот банил сам, {admin_key.ADMIN_KEY_HINT}."
            )
        return f"Ошибка бана: {e}"


async def _exec_unban_user(ctx: GroupContext, args: dict) -> str:
    from database.service import remove_ban_record

    from core import admin_key

    uid = args["user_id"]
    admin = await admin_key.get_admin_api(ctx.group_id)
    try:
        await (admin or ctx.api).groups.unban(group_id=ctx.group_id, owner_id=uid)
        await remove_ban_record(ctx.group_id, uid)
        return f"Пользователь {uid} разбанен."
    except Exception as e:
        if admin:
            await admin_key.report_admin_key_failure(ctx.group_id, e)
        if _is_group_auth_denied(e):
            return (
                "VK не даёт боту разбанивать: это право есть только у личного аккаунта админа. "
                f"Снимите блокировку вручную: Управление → Участники → Чёрный список, vk.com/id{uid}. "
                f"Чтобы бот делал это сам, {admin_key.ADMIN_KEY_HINT}."
            )
        return f"Ошибка разбана: {e}"


async def _exec_get_stats(ctx: GroupContext, args: dict) -> str:
    from database.service import get_pending_suggestions, get_post_analytics

    try:
        members_resp = await ctx.api.groups.get_members(group_id=ctx.group_id, count=0)
        member_count = members_resp.count if members_resp else 0
    except Exception:
        member_count = "?"

    pending = await get_pending_suggestions(ctx.group_id, limit=100)
    analytics = await get_post_analytics(ctx.group_id, limit=10)
    total_likes = sum(p.likes for p in analytics)
    total_views = sum(p.views for p in analytics)

    return (
        f"Участников: {member_count}\n"
        f"Предложений на модерации: {len(pending)}\n"
        f"Последние 10 постов: {total_likes} лайков, {total_views} просмотров"
    )


async def _exec_get_content_plan(ctx: GroupContext, args: dict) -> str:
    from database.service import get_content_plan

    now = datetime.now(timezone.utc)
    posts = await get_content_plan(ctx.group_id, now)
    if not posts:
        return "На сегодня нет запланированных постов."
    lines = []
    for p in posts:
        time_str = p.scheduled_at.strftime("%H:%M")
        status_icon = {"pending": "ожидает", "published": "опубликован", "failed": "ошибка"}.get(p.status, "?")
        lines.append(f"{time_str} — {p.text[:60]}... [{status_icon}]")
    return "\n".join(lines)


async def _exec_get_suggestions(ctx: GroupContext, args: dict) -> str:
    from database.service import get_pending_suggestions

    posts = await get_pending_suggestions(ctx.group_id)
    if not posts:
        return "Нет предложенных постов."
    lines = []
    from handlers.suggestions import preview
    for p in posts:
        lines.append(f"#{p.id} от vk.com/id{p.from_vk_id}: {preview(p)}")
    return "\n".join(lines)


async def _exec_review_suggestion(ctx: GroupContext, args: dict) -> str:
    from handlers.suggestions import review

    action = args.get("action")
    result = await review(
        ctx, args["suggestion_id"], "approve" if action == "accept" else action, args.get("reason", "")
    )
    return result.get("message") or result["error"]


async def _exec_add_content_source(ctx: GroupContext, args: dict) -> str:
    from database.service import add_content_source

    url = str(args["url"]).strip()
    stype = args.get("source_type", "rss")
    # Тип уходит в HTML мини-аппа и выбирает парсер — только известные значения.
    if stype not in ("rss", "vk_group", "api", "web"):
        return f"Неизвестный тип источника «{stype}». Допустимо: rss, vk_group, api, web."
    src = await add_content_source(ctx.group_id, stype, url)
    return f"Источник добавлен (ID: {src.id}): {stype} — {url}"


async def _exec_list_content_sources(ctx: GroupContext, args: dict) -> str:
    from database.service import get_content_sources

    sources = await get_content_sources(ctx.group_id)
    if not sources:
        return "Нет активных источников контента."
    lines = []
    for s in sources:
        fetched = s.last_success_at.strftime("%d.%m %H:%M") if s.last_success_at else "никогда"
        lines.append(
            f"#{s.id} [{s.source_type}] {s.source_url} (результат {s.last_result}, последняя загрузка {fetched})"
        )
    return "\n".join(lines)


async def _exec_remove_content_source(ctx: GroupContext, args: dict) -> str:
    from database.service import delete_content_source

    sid = args["source_id"]
    ok = await delete_content_source(sid, ctx.group_id)
    return f"Источник #{sid} удалён." if ok else "Источник не найден."


async def _exec_send_newsletter(ctx: GroupContext, args: dict) -> str:
    return await _preview(ctx, "newsletter", args["text"])


# Keys the admin may change via natural language. Internal/control keys
# (anything starting with "_", onboarding_*, confirmation/secret) are NOT here,
# so a hallucinated tool call can't corrupt bot state.
_SETTABLE_KEYS = {
    "moderation_level",
    "autopost_enabled",
    "autopost_interval_hours",
    "welcome_ai",
    "welcome_message",
    "gamification_enabled",
    "reply_to_comments",
    "ai_tone",
    "ai_system_prompt",
    "ai_moderation_rules",
    "ai_content_topics",
    "group_description",
    "ai_faq",
    "content_verbatim",
    "content_max_age_days",
    "active_model",
    "banned_words",
    "xp_per_like",
    "xp_per_repost",
    "xp_cooldown_sec",
}
_BOOL_SETTING_KEYS = {
    "content_verbatim",
    "autopost_enabled",
    "welcome_ai",
    "gamification_enabled",
    "reply_to_comments",
}
_INT_SETTING_KEYS = {
    "content_max_age_days",
    "moderation_level",
    "autopost_interval_hours",
    "xp_per_like",
    "xp_per_repost",
    "xp_cooldown_sec",
}
_TRUE_WORDS = {"true", "да", "вкл", "включить", "on", "1", "yes"}
_FALSE_WORDS = {"false", "нет", "выкл", "выключить", "off", "0", "no"}


async def _exec_change_setting(ctx: GroupContext, args: dict) -> str:
    from database.service import set_setting

    key = (args.get("key") or "").strip()
    value = (args.get("value") or "").strip()

    if key not in _SETTABLE_KEYS:
        return (
            f"Настройку «{key}» менять нельзя (или такой нет). "
            f"Доступные: {', '.join(sorted(_SETTABLE_KEYS))}."
        )

    if key in _BOOL_SETTING_KEYS:
        v = value.lower()
        if v in _TRUE_WORDS:
            value = "true"
        elif v in _FALSE_WORDS:
            value = "false"
        else:
            return f"Для «{key}» нужно значение вкл/выкл (true/false)."
    elif key in _INT_SETTING_KEYS:
        try:
            iv = int(value)
        except ValueError:
            return f"Для «{key}» нужно число."
        iv = max(1, min(5, iv)) if key == "moderation_level" else max(0, iv)
        value = str(iv)

    if len(value) > 4000 or (
        key in ("content_max_age_days", "autopost_interval_hours")
        and not (1 if key == "autopost_interval_hours" else 0) <= int(value) <= 720
    ):
        return "Проверьте значение."
    await set_setting(ctx.group_id, key, value)
    return f"Настройка обновлена: {key} = {value}"


async def _exec_get_top_users(ctx: GroupContext, args: dict) -> str:
    from database.service import get_top_users

    order = args.get("order_by", "xp")
    labels = {"xp": "опыту", "reputation": "репутации", "messages": "сообщениям", "level": "уровню"}
    label = labels.get(order, "опыту")
    users = await get_top_users(ctx.group_id, order_by=order, limit=20)
    if not users:
        return "Пока нет данных."
    lines = [f"Топ по {label}:"]
    _attr = {"messages": "messages_count"}.get(order, order)
    for i, u in enumerate(users[:20], 1):
        val = getattr(u, _attr, u.xp)
        lines.append(f"{i}. vk.com/id{u.vk_id} — {val}")
    return "\n".join(lines)




async def _exec_refresh_ai(ctx: GroupContext, args: dict) -> str:
    from core.crypto import decrypt_token
    from database.service import get_group
    from core.group_setup import setup_group_ai

    group = await get_group(ctx.group_id)
    if not group:
        return "Группа не найдена."
    try:
        token = decrypt_token(group.access_token)
    except Exception:
        return "Ошибка расшифровки токена."

    ok = await setup_group_ai(ctx.group_id, token)
    return "ИИ-настройки обновлены! Бот адаптировался к группе." if ok else "Не удалось обновить."


async def _exec_toggle_gamification(ctx: GroupContext, args: dict) -> str:
    from database.service import set_setting

    enabled = args.get("enabled", False)
    await set_setting(ctx.group_id, "gamification_enabled", "true" if enabled else "false")
    if enabled:
        return "Геймификация включена! Участники будут получать XP за комментарии, лайки и репосты, повышать уровни и репутацию."
    return "Геймификация выключена."


async def _exec_pin_post(ctx: GroupContext, args: dict) -> str:
    from core import admin_key

    post_id = args["post_id"]
    admin = await admin_key.get_admin_api(ctx.group_id)
    try:
        await (admin or ctx.api).wall.pin(owner_id=-ctx.group_id, post_id=post_id)
        return f"Пост {post_id} закреплён."
    except Exception as e:
        if admin:
            await admin_key.report_admin_key_failure(ctx.group_id, e)
        if _is_group_auth_denied(e):
            return (
                "VK не даёт боту закреплять посты — только личному аккаунту админа. "
                f"Закрепите вручную: откройте https://vk.com/wall-{ctx.group_id}_{post_id} → «…» → «Закрепить». "
                f"Чтобы бот закреплял сам, {admin_key.ADMIN_KEY_HINT}."
            )
        return f"Ошибка: {e}"


async def _exec_get_profile(ctx: GroupContext, args: dict, user_id: int = 0) -> str:
    from database.service import get_user_stats

    stats = await get_user_stats(ctx.group_id, user_id)
    vip_status = "Обычный"
    if stats.is_vip:
        expires = stats.vip_expires.strftime("%d.%m.%Y") if stats.vip_expires else "Навсегда"
        vip_status = f"VIP (до {expires})"
    from database.service import profile_details

    _, requests_left = await profile_details(stats)

    return (
        f"Статус: {vip_status}\n"
        f"Уровень: {stats.level} | XP: {stats.xp}\n"
        f"Репутация: {stats.reputation}\n"
        f"Баланс: {stats.balance} коинов\n"
        f"Осталось ИИ-запросов сегодня: {requests_left}"
    )


async def _exec_suggest_post(ctx: GroupContext, args: dict, user_id: int = 0) -> str:
    from handlers.suggestions import handle_suggestion
    # peer_id == user_id because agent only runs in personal-message context
    return await handle_suggestion(ctx, user_id, args["text"], peer_id=user_id)


async def _exec_horoscope(ctx: GroupContext, args: dict) -> str:
    from core.ai_brain import generate_response
    return await generate_response(
        prompt="Напиши один короткий, смешной и абсурдный гороскоп на сегодня.",
        group_id=ctx.group_id,
    )


async def _exec_who_am_i(ctx: GroupContext, args: dict, user_id: int = 0) -> str:
    from core.ai_brain import generate_response
    from database.service import get_user_history

    history = await get_user_history(ctx.group_id, user_id)
    if not history:
        return "Мы ещё мало общались, чтобы понять кто ты!"

    user_msgs = [m["content"] for m in history if m.get("role") == "user"]
    if not user_msgs:
        return "Не нашёл твоих сообщений. Давай поболтаем!"

    context_text = "\n".join(user_msgs[-10:])
    return await generate_response(
        prompt=f"Мои сообщения:\n{context_text}\n\nОпиши, кто я?",
        system_prompt=(
            "Ты психолог-комик. Прочитай сообщения и сделай шуточный, "
            "ироничный, но не обидный вывод о характере (2-3 предложения)."
        ),
        group_id=ctx.group_id,
    )


# ─── Tool dispatcher ────────────────────────────────────────────────────────

async def _exec_call_admin(ctx: GroupContext, args: dict, user_id: int = 0) -> str:
    from core.escalation import escalate_to_admin
    return await escalate_to_admin(
        ctx, user_id,
        reason=args.get("reason", ""),
        urgency=args.get("urgency", "normal"),
    )


async def _exec_resume_bot(ctx: GroupContext, args: dict) -> str:
    from database.service import set_human_mode, resolve_escalations
    try:
        uid = int(args.get("user_id", 0))
    except (TypeError, ValueError):
        uid = 0
    if not uid:
        return "Не понял, какого пользователя вернуть боту — нужен его VK ID (число)."
    await set_human_mode(ctx.group_id, uid, None)
    await resolve_escalations(ctx.group_id, uid)
    return f"Готово — бот снова отвечает в диалоге с vk.com/id{uid}."


TOOL_EXECUTORS = {
    # Admin tools
    "publish_post": _exec_publish_post,
    "write_article": _exec_write_article,
    "schedule_post": _exec_schedule_post,
    "ban_user": _exec_ban_user,
    "unban_user": _exec_unban_user,
    "get_stats": _exec_get_stats,
    "get_content_plan": _exec_get_content_plan,
    "get_suggestions": _exec_get_suggestions,
    "review_suggestion": _exec_review_suggestion,
    "add_content_source": _exec_add_content_source,
    "list_content_sources": _exec_list_content_sources,
    "remove_content_source": _exec_remove_content_source,
    "send_newsletter": _exec_send_newsletter,
    "change_setting": _exec_change_setting,
    "get_top_users": _exec_get_top_users,
    "toggle_gamification": _exec_toggle_gamification,
    "refresh_ai": _exec_refresh_ai,
    "pin_post": _exec_pin_post,
    "resume_bot": _exec_resume_bot,
    # User tools
    "get_profile": _exec_get_profile,
    "suggest_post": _exec_suggest_post,
    "horoscope": _exec_horoscope,
    "who_am_i": _exec_who_am_i,
    "call_admin": _exec_call_admin,
}

# Tools that need user_id passed
_USER_ID_TOOLS = {"get_profile", "suggest_post", "who_am_i", "call_admin"}

# Build sets of allowed tool names per role, used to gate execution.
_ADMIN_TOOL_NAMES = {t["function"]["name"] for t in ADMIN_TOOLS}
_USER_TOOL_NAMES = {t["function"]["name"] for t in USER_TOOLS}


# ─── Agent core ──────────────────────────────────────────────────────────────

def _get_client() -> AsyncOpenAI:
    return AsyncOpenAI(
        base_url=settings.OPENROUTER_BASE_URL,
        api_key=settings.OPENROUTER_API_KEY,
        timeout=120.0,
    )


async def check_llm_health() -> tuple[bool, str]:
    """Ping the LLM provider with a minimal request.

    Returns (ok, detail). Distinguishes a rejected key (config problem the
    operator must fix) from an unreachable provider or a transient error, so a
    dead key surfaces clearly instead of masquerading as a generic failure.
    """
    if not settings.OPENROUTER_API_KEY:
        return False, "OPENROUTER_API_KEY is empty — set it in .env"

    client = AsyncOpenAI(
        base_url=settings.OPENROUTER_BASE_URL,
        api_key=settings.OPENROUTER_API_KEY,
        timeout=40.0,  # generous: gateway may route to a cold local model
    )
    try:
        await client.chat.completions.create(
            model=settings.DEFAULT_MODEL,
            messages=[{"role": "user", "content": "ping"}],
            max_tokens=5,
        )
        return True, "ok"
    except (AuthenticationError, PermissionDeniedError) as e:
        code = getattr(e, "status_code", "?")
        return False, (
            f"provider rejected the key (HTTP {code}) at {settings.OPENROUTER_BASE_URL} "
            f"for model {settings.DEFAULT_MODEL!r} — OPENROUTER_API_KEY is invalid "
            f"or not authorized"
        )
    except APIConnectionError as e:
        return False, f"cannot reach provider at {settings.OPENROUTER_BASE_URL}: {e}"
    except APIStatusError as e:
        code = getattr(e, "status_code", "?")
        return False, f"provider returned HTTP {code} for model {settings.DEFAULT_MODEL!r}: {e}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


async def _build_system_prompt(ctx: GroupContext, is_admin: bool) -> str:
    """Build agent system prompt with group context."""
    from core.ai_brain import _get_group_ai_context

    ai_ctx = await _get_group_ai_context(ctx.group_id)

    group_info = ""
    if ai_ctx["ai_group_description"]:
        group_info = f"\nГруппа: {ai_ctx['ai_group_description']}"
    if ai_ctx["ai_system_prompt"]:
        group_info += f"\nЛичность бота: {ai_ctx['ai_system_prompt']}"

    if is_admin:
        return (
            "Ты — AI-администратор группы ВКонтакте. Ты помогаешь владельцу управлять группой.\n"
            "Общайся на русском языке, дружелюбно и по делу.\n"
            "У тебя есть инструменты для публикации, модерации, аналитики и настроек.\n"
            "Если пользователь просит что-то сделать — используй нужный инструмент.\n"
            "Передавай готовый текст поста дословно в text. Поле topic служит для генерации. "
            "Пост, статья, расписание и рассылка требуют подтверждения. Не объявляй отправку до результата.\n"
            "Если просто общается — отвечай как умный помощник.\n"
            "Если админ пишет «продолжай с <id>» или «верни бота пользователю» — resume_bot.\n"
            "Не показывай технические детали (IDs, JSON). Говори человеческим языком.\n"
            "Если не уверен что имел в виду пользователь — уточни.\n"
            f"{group_info}\n"
            f"Дата: {datetime.now(timezone.utc).strftime('%d.%m.%Y %H:%M')} UTC"
        )
    else:
        knowledge = ""
        if ai_ctx.get("ai_faq"):
            knowledge += f"\n\nFAQ группы (это твой главный источник ответов):\n{ai_ctx['ai_faq']}"
        if ai_ctx.get("ai_site_knowledge"):
            knowledge += f"\n\nЗнания о продукте с официального сайта:\n{ai_ctx['ai_site_knowledge']}"
        return (
            "Ты — внимательный живой админ группы ВКонтакте (сотрудник поддержки).\n"
            "Общайся на русском, по-человечески, кратко и по делу.\n"
            "Твоя зона ответственности:\n"
            "1. Отвечай ТОЛЬКО на основе знаний ниже и контекста группы. Никогда не выдумывай "
            "функции, цены, сроки, обещания — если ответа нет в знаниях, честно скажи и позови человека.\n"
            "2. Сразу вызывай call_admin, если: просят живого человека/админа/оператора; жалоба "
            "или конфликт; вопросы оплаты, возврата, доступа к аккаунту; ты не уверен в ответе.\n"
            "3. Не спорь и не оправдывайся. Наглость и провокации — игнорируй или call_admin.\n"
            "4. Помни контекст диалога, обращайся к человеку естественно.\n"
            f"{group_info}{knowledge}"
        )


async def run_agent(
    ctx: GroupContext,
    user_id: int,
    text: str,
    is_admin: bool = False,
    peer_id=None,
) -> str:
    """Main agent entry point. Handles any message via LLM + tool calling."""
    from database.service import (
        get_setting, get_user_history, save_user_history,
        check_and_increment_limit,
    )

    chat = peer_id is not None and peer_id != user_id
    if chat:
        is_admin = False
    if is_admin and text.lower().startswith("подтверждаю "):
        return await confirm_draft(ctx, text)
    # Rate limit for non-admin users. daily_msg_limit=0 → «живой админ»,
    # отвечаем на всё без ограничений.
    if not is_admin:
        try:
            max_daily = int(await get_setting(ctx.group_id, "daily_msg_limit", "10"))
        except (TypeError, ValueError):
            max_daily = 10
        if max_daily > 0:
            can_request = await check_and_increment_limit(ctx.group_id, user_id, max_daily)
            if not can_request:
                return (
                    f"На сегодня лимит бесплатных запросов исчерпан ({max_daily}). "
                    "Завтра снова смогу помочь!"
                )

    model = await get_setting(ctx.group_id, "active_model", settings.DEFAULT_MODEL)
    system_prompt = await _build_system_prompt(ctx, is_admin)
    tools = ADMIN_TOOLS + USER_TOOLS if is_admin else USER_TOOLS
    if not is_admin:
        # Развлекательные инструменты неуместны в группе поддержки продукта.
        fun_on = (await get_setting(ctx.group_id, "fun_tools_enabled", "true")).lower() == "true"
        if not fun_on:
            tools = [t for t in tools if t["function"]["name"] not in ("horoscope", "who_am_i")]

    # Load conversation history
    if chat:
        tools = [t for t in tools if t["function"]["name"] in ("horoscope", "call_admin")]
    history = [] if chat else await get_user_history(ctx.group_id, user_id)
    messages = [{"role": "system", "content": system_prompt}]
    messages.extend(history[-10:])  # Last 10 exchanges
    messages.append({"role": "user", "content": text})

    client = _get_client()

    try:
        response = await client.chat.completions.create(
            model=model,
            messages=messages,
            tools=tools if tools else None,
            extra_headers={
                "HTTP-Referer": "https://github.com/vk-ai-admin",
                "X-Title": "VK AI Admin Bot",
            },
        )
    except (AuthenticationError, PermissionDeniedError) as e:
        code = getattr(e, "status_code", "?")
        logger.error(
            "Agent LLM call REJECTED (auth, HTTP %s): the AI provider refused the key. "
            "No AI feature can work until this is fixed. "
            "Check OPENROUTER_API_KEY / model access. base_url=%s model=%s",
            code, settings.OPENROUTER_BASE_URL, model,
        )
        return "Произошла ошибка. Попробуйте позже."
    except Exception as e:
        logger.error(f"Agent LLM call failed: {e}")
        return "Произошла ошибка. Попробуйте позже."

    msg = response.choices[0].message

    # If no tool calls — just a text response
    if not msg.tool_calls:
        reply = msg.content or "Не могу ответить."
        # Save to history
        history.append({"role": "user", "content": text})
        history.append({"role": "assistant", "content": reply})
        if not chat:
            await save_user_history(ctx.group_id, user_id, history)
        return reply

    # Whitelist of tools this role may run. We send only role-appropriate tools
    # to the LLM, but a hallucinated/cached tool name must still be blocked here.
    # Derived from the actually-sent list, so fun-tool gating applies here too.
    allowed = {t["function"]["name"] for t in tools}

    # Execute tool calls
    tool_results = []
    for tool_call in msg.tool_calls:
        fn_name = tool_call.function.name
        try:
            fn_args = json.loads(tool_call.function.arguments)
        except json.JSONDecodeError:
            fn_args = {}

        if (
            fn_name in {"publish_post", "schedule_post", "write_article", "send_newsletter"}
            and len(msg.tool_calls) > 1
        ):
            return "Для подтверждения отправки запросите один черновик за раз."
        if fn_name not in allowed:
            logger.warning(
                f"Tool {fn_name!r} not allowed for user {user_id} (admin={is_admin})"
            )
            tool_results.append({
                "tool_call_id": tool_call.id,
                "role": "tool",
                "content": "У вас нет доступа к этой функции.",
            })
            continue

        executor = TOOL_EXECUTORS.get(fn_name)
        if not executor:
            tool_results.append({
                "tool_call_id": tool_call.id,
                "role": "tool",
                "content": f"Unknown tool: {fn_name}",
            })
            continue

        try:
            if fn_name == "call_admin":
                from core.escalation import escalate_to_admin

                return await escalate_to_admin(
                    ctx, user_id, fn_args.get("reason", text), fn_args.get("urgency", "normal"), peer_id=peer_id
                )
            if fn_name in _USER_ID_TOOLS:
                result = await executor(ctx, fn_args, user_id=user_id)
            else:
                result = await executor(ctx, fn_args)
        except Exception as e:
            logger.error(f"Tool {fn_name} failed: {e}")
            result = "Ошибка выполнения действия."

        tool_results.append({
            "tool_call_id": tool_call.id,
            "role": "tool",
            "content": result,
        })

    reply = "\n".join(tr["content"] for tr in tool_results)
    if chat:
        return reply

    # Save to history (simplified — just user message and final reply)
    history.append({"role": "user", "content": text})
    history.append({"role": "assistant", "content": reply})
    await save_user_history(ctx.group_id, user_id, history)

    return reply
