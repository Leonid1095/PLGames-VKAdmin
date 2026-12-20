"""Handler for user-suggested posts (Предложка)."""

import logging
import re
import json
from core.group_context import GroupContext
from database.service import create_suggested_post

logger = logging.getLogger(__name__)


async def handle_suggestion(
    ctx: GroupContext, from_id: int, text: str, peer_id: int
) -> str | None:
    """
    Handle !предложить command — user suggests a post for the group wall.
    Returns reply text.
    """
    content = text.strip()
    if not content:
        return "Формат: !предложить <текст поста>\n\nНапиши текст, который хочешь предложить для публикации."

    post = await create_suggested_post(
        group_id=ctx.group_id,
        from_vk_id=from_id,
        text=content,
    )

    # Notify admin
    try:
        await ctx.api.messages.send(
            user_id=ctx.admin_vk_id,
            message=(
                f"Новое предложение для стены (#{post.id}):\n\n"
                f"От: vk.com/id{from_id}\n"
                f"Текст: {content}\n\n"
                f"Чтобы ответить, просто напишите мне:\n"
                f"«одобри #{post.id}» — опубликовать\n"
                f"«отклони #{post.id} причина» — отклонить"
            ),
            random_id=0,
        )
    except Exception as e:
        logger.warning(f"Failed to notify admin about suggestion #{post.id}: {e}")

    return f"Спасибо! Ваше предложение #{post.id} отправлено на рассмотрение администратору."


def attachments(item):
    files = json.loads(item.attachments or "[]")
    if (
        not isinstance(files, list)
        or len(files) > 10
        or not all(
            isinstance(f, str)
            and re.fullmatch(r"(?:photo|video|doc)-?[0-9]+_[0-9]+", f)
            for f in files
        )
    ):
        raise ValueError
    return files


def preview(item):
    try:
        parts = [item.text] + ["https://vk.com/" + file for file in attachments(item)]
    except ValueError:
        return item.text + "\nВложения требуют ручной проверки. Публикация недоступна."
    return "\n".join(parts)


async def review(ctx, sid, action, reason=""):
    from database import service as db
    from core.telegram import send_to_telegram
    from core.text_guard import is_delivery_error

    item = await db.get_suggestion(sid)
    if not item or item.group_id != ctx.group_id or action not in ("approve", "reject"):
        return {"error": "Проверьте предложение и действие"}
    post_id = None
    status = "rejected"
    if action == "approve":
        if is_delivery_error(item.text):
            return {"error": "Недопустимый текст"}
        try:
            files = attachments(item)
        except ValueError:
            return {"error": "Проверьте вложения"}
        if not await db.claim_suggestion(sid, ctx.group_id):
            return {"error": "Уже обработано"}
        try:
            resp = await ctx.api.wall.post(
                owner_id=-ctx.group_id,
                message=item.text,
                attachments=files or None,
                guid=f"suggestion-{ctx.group_id}-{sid}",
            )
            post_id = resp.post_id if resp else None
        except Exception as e:
            if getattr(e, "code", None):
                await db.release_suggestion(sid, ctx.group_id)
                return {"error": "Публикация отклонена"}
        status = "published" if post_id else "uncertain"
    if not await db.review_suggestion(
        sid, ctx.group_id, status, ctx.admin_vk_id, reason, post_id
    ):
        return {"error": "Уже обработано"}
    if status == "uncertain":
        return {"error": "Сверьте публикацию со стеной VK"}
    if post_id:
        try:
            await send_to_telegram(ctx.group_id, item.text, post_id)
        except Exception:
            logger.warning("Telegram cross-post failed for suggestion %s", sid)
    result = "опубликовано" if post_id else "отклонено"
    try:
        await ctx.api.messages.send(
            user_id=item.from_vk_id,
            message=f"Ваше предложение #{sid} {result}. {reason}",
            random_id=0,
        )
    except Exception:
        logger.info("Suggestion notification unavailable for %s", sid)
    return {
        "ok": True,
        "vk_post_id": post_id,
        "message": f"Предложение #{sid} {result}.",
    }
