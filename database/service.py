import json
from core.config import settings
from core.crypto import encrypt_token, decrypt_token
from sqlalchemy import Integer, cast, func
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from sqlalchemy import select, update
from database.engine import async_session, _is_sqlite
from database.models import (
    Group, UserContext, GroupSettings, UserStats,
    SuggestedPost, ContentSource, ScheduledPost, PostAnalytics,
    Newsletter, BanRecord, ContentTask, Escalation,
)

# Dialect-aware INSERT ... ON CONFLICT. Both the sqlite and postgresql dialects
# expose on_conflict_do_update / on_conflict_do_nothing with the same signature,
# which lets get-or-create paths upsert atomically instead of racing on a
# SELECT-then-INSERT (B3: two coroutines both miss the row, both insert, the
# second hits the UNIQUE constraint and crashes).
if _is_sqlite:
    from sqlalchemy.dialects.sqlite import insert as _upsert
else:
    from sqlalchemy.dialects.postgresql import insert as _upsert

logger = logging.getLogger(__name__)

# ─── Default settings seeded per group ───────────────────────────────────────
#
# 3 user-facing settings (simple for group owners):
#   - group_description: what the group is about (or auto-detected)
#   - moderation_level: 1-5 scale (1=minimal, 5=strict)
#   - autopost_enabled: true/false
#
# Everything else is internal (set by AI agent or kept as defaults).

DEFAULT_SETTINGS = {
    # === User-facing (simple) ===
    "group_description": ("", "О чём эта группа (заполняется при онбординге)"),
    "moderation_level": ("3", "Уровень модерации от 1 (мягкий) до 5 (строгий)"),
    "autopost_enabled": ("false", "Автопостинг: true / false"),
    # === Internal (managed by AI agent) ===
    "active_model": (settings.DEFAULT_MODEL, "internal"),
    "system_prompt": (
        "Ты вежливый и отзывчивый помощник-администратор группы ВКонтакте. "
        "Отвечай по делу и дружелюбно. Помни контекст диалога.",
        "internal",
    ),
    "autopost_interval_hours": ("6", "internal"),
    "reply_to_comments": ("true", "internal"),
    "welcome_ai": ("true", "internal"),
    "content_parse_interval_hours": ("4", "internal"),
    "banned_words": ("", "internal"),
    "image_search_enabled": ("true", "internal"),
    "gamification_enabled": ("true", "internal"),
    "xp_per_like": ("2", "internal"),
    "xp_per_repost": ("5", "internal"),
    "xp_cooldown_sec": ("60", "internal"),
    "onboarding_complete": ("false", "internal"),
}

# ─── Group CRUD ──────────────────────────────────────────────────────────────

async def create_group(
    group_id: int,
    group_name: str,
    access_token: str,
    admin_vk_id: int,
    confirmation_code: str = "",
    secret_key: str = "",
) -> Group:
    async with async_session() as session:
        result = await session.execute(select(Group).where(Group.group_id == group_id))
        group = result.scalar_one_or_none()
        if group:
            # Переподключение: пустые значения НЕ затирают рабочие. VK может не
            # отдать код подтверждения (err 1051 — тогда он введён из UI руками)
            # или user_id; пустой секрет выключил бы проверку событий.
            group.access_token = access_token
            if admin_vk_id:
                group.admin_vk_id = admin_vk_id
            if group_name:
                group.group_name = group_name
            if confirmation_code:
                group.confirmation_code = confirmation_code
            if secret_key:
                group.secret_key = secret_key
            group.is_active = True
        else:
            group = Group(
                group_id=group_id, group_name=group_name,
                access_token=access_token, admin_vk_id=admin_vk_id,
                confirmation_code=confirmation_code, secret_key=secret_key,
            )
            session.add(group)
        await session.commit()
        await session.refresh(group)
        return group


async def get_group(group_id: int) -> Group | None:
    async with async_session() as session:
        result = await session.execute(
            select(Group).where(Group.group_id == group_id, Group.is_active.is_(True))
        )
        return result.scalar_one_or_none()


async def get_all_active_groups() -> list[Group]:
    async with async_session() as session:
        result = await session.execute(select(Group).where(Group.is_active.is_(True)))
        return list(result.scalars().all())


async def get_groups_by_admin(admin_vk_id: int) -> list[Group]:
    async with async_session() as session:
        result = await session.execute(
            select(Group).where(Group.admin_vk_id == admin_vk_id, Group.is_active.is_(True))
        )
        return list(result.scalars().all())


async def deactivate_group(group_id: int) -> None:
    async with async_session() as session:
        result = await session.execute(select(Group).where(Group.group_id == group_id))
        group = result.scalar_one_or_none()
        if group:
            group.is_active = False
            await session.commit()


# ─── Settings helpers ────────────────────────────────────────────────────────

async def get_setting(group_id: int, key: str, default: str = "") -> str:
    async with async_session() as session:
        result = await session.execute(
            select(GroupSettings).where(
                GroupSettings.group_id == group_id, GroupSettings.key == key,
            )
        )
        row = result.scalar_one_or_none()
        if row and key in PRIVATE and row.value.startswith("enc:"):
            return decrypt_token(row.value[4:])
        return row.value if row else default


PRIVATE = {"widget_token", "telegram_bot_token"}


async def set_many_settings(changes: dict[int, dict[str, str]]):
    rows = [
        dict(group_id=gid, key=key, value="enc:" + encrypt_token(value) if key in PRIVATE and value else value)
        for gid, values in changes.items()
        for key, value in values.items()
    ]
    if rows:
        async with async_session.begin() as s:
            stmt = _upsert(GroupSettings).values(rows)
            await s.execute(
                stmt.on_conflict_do_update(
                    index_elements=["group_id", "key"], set_={"value": stmt.excluded.value}
                )
            )


async def set_setting(group_id: int, key: str, value: str) -> None:
    await set_many_settings({group_id: {key: value}})


async def seed_default_settings(group_id: int) -> None:
    async with async_session() as session:
        for key, (value, description) in DEFAULT_SETTINGS.items():
            result = await session.execute(
                select(GroupSettings).where(
                    GroupSettings.group_id == group_id, GroupSettings.key == key,
                )
            )
            if not result.scalar_one_or_none():
                session.add(GroupSettings(
                    group_id=group_id, key=key, value=value, description=description
                ))
        await session.commit()
    logger.info(f"Default settings seeded for group {group_id}.")


# ─── Memory helpers ──────────────────────────────────────────────────────────

MAX_MEMORY_MESSAGES = 10

async def get_user_history(group_id: int, vk_id: int) -> list[dict]:
    async with async_session() as session:
        result = await session.execute(
            select(UserContext).where(
                UserContext.group_id == group_id, UserContext.vk_id == vk_id,
            )
        )
        row = result.scalar_one_or_none()
        if row and row.context_data:
            try:
                return json.loads(row.context_data)
            except json.JSONDecodeError:
                return []
        return []


async def save_user_history(group_id: int, vk_id: int, history: list[dict]) -> None:
    values = dict(
        context_data=json.dumps(history[-MAX_MEMORY_MESSAGES * 2 :], ensure_ascii=False),
        last_interaction=datetime.now(timezone.utc),
    )
    async with async_session.begin() as s:
        await s.execute(
            _upsert(UserContext)
            .values(group_id=group_id, vk_id=vk_id, **values)
            .on_conflict_do_update(index_elements=["group_id", "vk_id"], set_=values)
        )


async def set_human_mode(group_id: int, vk_id: int, until: datetime | None, extend_only: bool = False):
    condition = None
    if extend_only and until:
        condition = UserContext.human_mode_until.is_(None) | (UserContext.human_mode_until < until)
    async with async_session.begin() as s:
        await s.execute(
            _upsert(UserContext)
            .values(group_id=group_id, vk_id=vk_id, context_data="", human_mode_until=until)
            .on_conflict_do_update(
                index_elements=["group_id", "vk_id"], set_={"human_mode_until": until}, where=condition
            )
        )


async def is_human_mode_active(group_id: int, vk_id: int) -> bool:
    async with async_session() as session:
        result = await session.execute(
            select(UserContext.human_mode_until).where(
                UserContext.group_id == group_id, UserContext.vk_id == vk_id,
            )
        )
        until = result.scalar_one_or_none()
    if not until:
        return False
    # SQLite отдаёт naive datetime, храним UTC — сравниваем в naive UTC.
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if until.tzinfo is not None:
        until = until.astimezone(timezone.utc).replace(tzinfo=None)
    return until > now


async def create_escalation(
    group_id: int,
    vk_id: int,
    user_name: str,
    reason: str,
    urgency: str = "normal",
    peer_id=None,
) -> int:
    async with async_session() as session:
        row = Escalation(
            peer_id=peer_id,
            group_id=group_id,
            vk_id=vk_id,
            user_name=user_name[:100],
            reason=reason[:300],
            urgency=urgency,
        )
        session.add(row)
        await session.commit()
        return row.id


async def resolve_escalations(group_id: int, vk_id: int) -> None:
    async with async_session() as session:
        await session.execute(
            update(Escalation)
            .where(
                Escalation.group_id == group_id,
                Escalation.vk_id == vk_id,
                Escalation.resolved == False,  # noqa: E712
            )
            .values(resolved=True)
        )
        await session.commit()


async def get_escalations_since(group_id: int, since: datetime) -> list[Escalation]:
    if since.tzinfo is not None:
        since = since.astimezone(timezone.utc).replace(tzinfo=None)
    async with async_session() as session:
        result = await session.execute(
            select(Escalation).where(
                Escalation.group_id == group_id,
                Escalation.created_at >= since,
            ).order_by(Escalation.created_at)
        )
        return list(result.scalars().all())


async def count_active_dialogs(group_id: int, since: datetime) -> int:
    from sqlalchemy import func
    if since.tzinfo is not None:
        since = since.astimezone(timezone.utc).replace(tzinfo=None)
    async with async_session() as session:
        result = await session.execute(
            select(func.count()).select_from(UserContext).where(
                UserContext.group_id == group_id,
                UserContext.last_interaction >= since,
            )
        )
        return int(result.scalar_one() or 0)


async def clear_user_history(group_id: int, vk_id: int) -> None:
    await save_user_history(group_id, vk_id, [])


# ─── Gamification & Stats helpers ────────────────────────────────────────────

@dataclass
class UserStatsDTO:
    group_id: int
    vk_id: int
    xp: int
    level: int
    messages_count: int
    reputation: int
    warnings: int
    is_vip: bool
    vip_expires: datetime | None
    balance: float
    daily_requests: int
    last_request_date: datetime | None


def _stats_to_dto(stats: UserStats) -> UserStatsDTO:
    return UserStatsDTO(
        group_id=stats.group_id,
        vk_id=stats.vk_id,
        xp=stats.xp,
        level=stats.level,
        messages_count=stats.messages_count,
        reputation=stats.reputation,
        warnings=stats.warnings,
        is_vip=bool(
            stats.is_vip
            and (
                not stats.vip_expires
                or stats.vip_expires.replace(tzinfo=timezone.utc) > datetime.now(timezone.utc)
            )
        ),
        vip_expires=stats.vip_expires,
        balance=stats.balance,
        daily_requests=stats.daily_requests
        if stats.last_request_date and stats.last_request_date.date() == datetime.now(timezone.utc).date()
        else 0,
        last_request_date=stats.last_request_date,
    )


async def _ensure_stats_row(session, group_id: int, vk_id: int) -> None:
    """Insert a blank stats row if absent, atomically (B3). Concurrent callers
    race here — ON CONFLICT DO NOTHING makes the loser a no-op instead of a
    UNIQUE-constraint crash. After this the row is guaranteed to exist."""
    await session.execute(
        _upsert(UserStats)
        .values(group_id=group_id, vk_id=vk_id)
        .on_conflict_do_nothing(index_elements=["group_id", "vk_id"])
    )


async def get_user_stats(group_id: int, vk_id: int) -> UserStatsDTO:
    async with async_session() as session:
        await _ensure_stats_row(session, group_id, vk_id)
        result = await session.execute(
            select(UserStats).where(
                UserStats.group_id == group_id, UserStats.vk_id == vk_id,
            )
        )
        return _stats_to_dto(result.scalar_one())


async def check_and_increment_limit(group_id: int, vk_id: int, max_daily: int = 10) -> bool:
    from sqlalchemy import case

    async with async_session() as session:
        await _ensure_stats_row(session, group_id, vk_id)
        await session.commit()
        result = await session.execute(
            select(UserStats).where(
                UserStats.group_id == group_id, UserStats.vk_id == vk_id,
            )
        )
        stats = result.scalar_one()

        now = datetime.now(timezone.utc)
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        max_daily = 1000000 if _stats_to_dto(stats).is_vip or max_daily == 0 else max_daily

        # Effective counter: reset to 0 if last request was before today
        effective_count = case(
            (UserStats.last_request_date.is_(None), 0),
            (UserStats.last_request_date < today_start, 0),
            else_=UserStats.daily_requests,
        )

        # Atomic UPDATE: increment only if under limit
        result = await session.execute(
            update(UserStats)
            .where(
                UserStats.group_id == group_id,
                UserStats.vk_id == vk_id,
                effective_count < max_daily,
            )
            .values(
                daily_requests=effective_count + 1,
                last_request_date=now,
            )
        )
        await session.commit()
        return result.rowcount > 0


async def grant_vip(group_id: int, vk_id: int, days: int) -> None:
    from datetime import timedelta

    if days <= 0:
        raise ValueError("VIP duration must be positive")
    async with async_session() as session:
        await _ensure_stats_row(session, group_id, vk_id)
        result = await session.execute(
            select(UserStats).where(
                UserStats.group_id == group_id, UserStats.vk_id == vk_id,
            )
        )
        stats = result.scalar_one()

        stats.is_vip = True
        now = datetime.now(timezone.utc)
        if stats.vip_expires and stats.vip_expires.replace(tzinfo=timezone.utc) > now:
            stats.vip_expires += timedelta(days=days)
        else:
            stats.vip_expires = now + timedelta(days=days)
        await session.commit()


async def modify_balance(group_id: int, vk_id: int, amount: float) -> float:
    async with async_session() as session:
        await _ensure_stats_row(session, group_id, vk_id)
        result = await session.execute(
            select(UserStats).where(
                UserStats.group_id == group_id, UserStats.vk_id == vk_id,
            )
        )
        stats = result.scalar_one()

        stats.balance += amount
        await session.commit()
        return stats.balance


async def add_xp(group_id: int, vk_id: int, xp_amount: int) -> tuple[int, bool]:
    async with async_session() as session:
        await _ensure_stats_row(session, group_id, vk_id)
        result = await session.execute(
            select(UserStats).where(
                UserStats.group_id == group_id, UserStats.vk_id == vk_id,
            )
        )
        stats = result.scalar_one()

        stats.messages_count += 1
        stats.xp += xp_amount

        old_level = stats.level
        new_level = int((stats.xp / 10) ** 0.5) + 1
        leveled_up = new_level > old_level

        if leveled_up:
            stats.level = new_level

        await session.commit()
        return stats.level, leveled_up


async def add_xp_activity(group_id: int, vk_id: int, xp_amount: int) -> tuple[int, bool]:
    """Add XP for activity (likes, reposts) without incrementing messages_count."""
    async with async_session() as session:
        await _ensure_stats_row(session, group_id, vk_id)
        result = await session.execute(
            select(UserStats).where(
                UserStats.group_id == group_id, UserStats.vk_id == vk_id,
            )
        )
        stats = result.scalar_one()

        stats.xp += xp_amount

        old_level = stats.level
        new_level = int((stats.xp / 10) ** 0.5) + 1
        leveled_up = new_level > old_level

        if leveled_up:
            stats.level = new_level

        await session.commit()
        return stats.level, leveled_up


async def modify_reputation(group_id: int, vk_id: int, amount: int) -> int:
    async with async_session() as session:
        await _ensure_stats_row(session, group_id, vk_id)
        result = await session.execute(
            select(UserStats).where(
                UserStats.group_id == group_id, UserStats.vk_id == vk_id,
            )
        )
        stats = result.scalar_one()

        stats.reputation += amount
        await session.commit()
        return stats.reputation


async def add_warning(group_id: int, vk_id: int) -> int:
    async with async_session() as session:
        await _ensure_stats_row(session, group_id, vk_id)
        result = await session.execute(
            select(UserStats).where(
                UserStats.group_id == group_id, UserStats.vk_id == vk_id,
            )
        )
        stats = result.scalar_one()

        stats.warnings += 1
        await session.commit()
        return stats.warnings


async def clear_warnings(group_id: int, vk_id: int) -> None:
    async with async_session() as session:
        result = await session.execute(
            select(UserStats).where(
                UserStats.group_id == group_id, UserStats.vk_id == vk_id,
            )
        )
        stats = result.scalar_one_or_none()
        if stats:
            stats.warnings = 0
            await session.commit()


async def get_top_users(group_id: int, order_by: str = "xp", limit: int = 10) -> list[UserStatsDTO]:
    col_map = {
        "xp": UserStats.xp, "rep": UserStats.reputation,
        "reputation": UserStats.reputation,
        "messages": UserStats.messages_count, "level": UserStats.level,
    }
    col = col_map.get(order_by, UserStats.xp)
    async with async_session() as session:
        result = await session.execute(
            select(UserStats)
            .where(UserStats.group_id == group_id)
            .order_by(col.desc())
            .limit(limit)
        )
        return [_stats_to_dto(s) for s in result.scalars().all()]


# ─── Suggested Posts (Предложка) ─────────────────────────────────────────────

async def create_suggested_post(group_id: int, from_vk_id: int, text: str, attachments: str = "") -> SuggestedPost:
    async with async_session() as session:
        post = SuggestedPost(
            group_id=group_id, from_vk_id=from_vk_id,
            text=text, attachments=attachments,
        )
        session.add(post)
        await session.commit()
        await session.refresh(post)
        return post


async def get_pending_suggestions(group_id: int, limit: int = 10) -> list[SuggestedPost]:
    async with async_session() as session:
        result = await session.execute(
            select(SuggestedPost)
            .where(SuggestedPost.group_id == group_id, SuggestedPost.status == "pending")
            .order_by(SuggestedPost.created_at.asc())
            .limit(limit)
        )
        return list(result.scalars().all())


async def get_suggestion(suggestion_id: int) -> SuggestedPost | None:
    async with async_session() as session:
        result = await session.execute(
            select(SuggestedPost).where(SuggestedPost.id == suggestion_id)
        )
        return result.scalar_one_or_none()


async def claim_suggestion(suggestion_id: int, group_id: int) -> SuggestedPost | None:
    """Атомарно pending → publishing. Второй клик/вызов получит None и не
    опубликует предложение повторно."""
    async with async_session() as session:
        result = await session.execute(
            update(SuggestedPost)
            .where(
                SuggestedPost.id == suggestion_id,
                SuggestedPost.group_id == group_id,
                SuggestedPost.status == "pending",
            )
            .values(status="publishing", claimed_at=datetime.now(timezone.utc))
        )
        await session.commit()
        if result.rowcount != 1:
            return None
        return await session.get(SuggestedPost, suggestion_id)


async def release_suggestion(suggestion_id: int, group_id: int) -> None:
    """Публикация не удалась — вернуть в очередь, чтобы можно было повторить."""
    async with async_session() as session:
        await session.execute(
            update(SuggestedPost)
            .where(
                SuggestedPost.id == suggestion_id,
                SuggestedPost.group_id == group_id,
                SuggestedPost.status == "publishing",
            )
            .values(status="pending")
        )
        await session.commit()


async def review_suggestion(suggestion_id, group_id, status, reviewed_by, reject_reason="", vk_post_id=None):
    async with async_session.begin() as s:
        changed = await s.execute(
            update(SuggestedPost)
            .where(
                SuggestedPost.id == suggestion_id,
                SuggestedPost.group_id == group_id,
                SuggestedPost.status == ("pending" if status == "rejected" else "publishing"),
            )
            .values(
                status=status,
                reviewed_by=reviewed_by,
                reviewed_at=datetime.now(timezone.utc),
                vk_post_id=vk_post_id,
                reject_reason=reject_reason,
            )
        )
        return changed.rowcount == 1


async def profile_details(stats):
    try:
        cap = int(await get_setting(stats.group_id, "daily_msg_limit", "10"))
    except ValueError:
        cap = 10
    async with async_session() as s:
        higher = await s.scalar(
            select(func.count())
            .select_from(UserStats)
            .where(UserStats.group_id == stats.group_id, UserStats.xp > stats.xp)
        )
    group = await get_group(stats.group_id)
    unlimited = stats.is_vip or cap <= 0 or (group and group.admin_vk_id == stats.vk_id)
    return higher + 1, "Безлимит" if unlimited else max(0, cap - stats.daily_requests)


async def add_content_source(group_id: int, source_type: str, source_url: str, filter_keywords: str = "") -> ContentSource:
    async with async_session() as session:
        src = ContentSource(
            group_id=group_id, source_type=source_type,
            source_url=source_url, filter_keywords=filter_keywords,
        )
        session.add(src)
        await session.commit()
        await session.refresh(src)
        return src


async def get_content_sources(group_id: int) -> list[ContentSource]:
    async with async_session() as session:
        result = await session.execute(
            select(ContentSource).where(
                ContentSource.group_id == group_id,
                ContentSource.is_active.is_(True),
            )
        )
        return list(result.scalars().all())


async def delete_content_source(source_id: int, group_id: int) -> bool:
    async with async_session() as session:
        result = await session.execute(
            select(ContentSource).where(
                ContentSource.id == source_id,
                ContentSource.group_id == group_id,
            )
        )
        src = result.scalar_one_or_none()
        if src:
            src.is_active = False
            await session.commit()
            return True
        return False


async def update_source_fetched(source_id: int, outcome="ok") -> None:
    async with async_session() as session:
        result = await session.execute(
            select(ContentSource).where(ContentSource.id == source_id)
        )
        src = result.scalar_one_or_none()
        if src:
            src.last_fetched_at = datetime.now(timezone.utc)
            src.last_result = outcome
            if outcome != "error":
                src.last_success_at = src.last_fetched_at
            await session.commit()


# ─── Scheduled Posts (Контент-план) ──────────────────────────────────────────

async def create_scheduled_post(
    group_id: int,
    text: str,
    scheduled_at: datetime,
    source: str = "manual",
    attachments: str = "",
    content_hash=None,
) -> ScheduledPost:
    async with async_session() as session:
        post = ScheduledPost(
            group_id=group_id,
            text=text,
            scheduled_at=scheduled_at,
            source=source,
            attachments=attachments,
            content_hash=content_hash,
        )
        session.add(post)
        await session.commit()
        await session.refresh(post)
        return post


async def get_due_posts() -> list[ScheduledPost]:
    now = datetime.now(timezone.utc)
    async with async_session() as session:
        result = await session.execute(
            select(ScheduledPost)
            .where(ScheduledPost.scheduled_at <= now, ScheduledPost.status == "pending")
            .order_by(ScheduledPost.scheduled_at.asc())
        )
        return list(result.scalars().all())


async def reset_stale_publishing(older_than_minutes: int = 15) -> int:
    from datetime import timedelta
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=older_than_minutes)
    async with async_session.begin() as s:
        for model in (ScheduledPost, SuggestedPost):
            res = await s.execute(
                update(model)
                .where(model.status == "publishing", model.claimed_at.is_(None) | (model.claimed_at <= cutoff))
                .values(status="uncertain")
            )
            if model is ScheduledPost:
                count = res.rowcount
        return count


async def claim_due_posts(limit: int = 25):
    import uuid

    now = datetime.now(timezone.utc)
    auto = (ScheduledPost.source == "parsed") | ScheduledPost.source.startswith("task:")
    enabled = select(GroupSettings.group_id).where(
        GroupSettings.key == "autopost_enabled", GroupSettings.value == "true"
    )
    active = select(Group.group_id).where(Group.is_active.is_(True))
    due = (
        select(ScheduledPost.id)
        .where(
            ScheduledPost.group_id.in_(active),
            ScheduledPost.scheduled_at <= now,
            ScheduledPost.status == "pending",
            (~auto | ScheduledPost.group_id.in_(enabled)),
        )
        .order_by(ScheduledPost.scheduled_at)
        .limit(limit)
    )
    async with async_session.begin() as s:
        return list(
            await s.scalars(
                update(ScheduledPost)
                .where(ScheduledPost.id.in_(due), ScheduledPost.status == "pending")
                .values(status="publishing", claimed_at=now, claim_id=uuid.uuid4().hex)
                .returning(ScheduledPost)
            )
        )


async def finish_claim(post, status, vk_id=None):
    async with async_session.begin() as s:
        values = dict(status=status, vk_post_id=vk_id)
        if status == "published":
            values["published_at"] = datetime.now(timezone.utc)
        elif status == "failed":
            values["content_hash"] = None
        elif status == "retry":
            values["attempts"] = post.attempts + 1
            values["status"] = "pending" if post.attempts < 2 else "failed"
            if values["status"] == "failed":
                values["content_hash"] = None
        await s.execute(
            update(ScheduledPost)
            .where(
                ScheduledPost.id == post.id,
                ScheduledPost.status == "publishing",
                ScheduledPost.claim_id == post.claim_id,
            )
            .values(**values)
        )


async def has_parsed_pending(group_id):
    async with async_session() as s:
        return bool(
            await s.scalar(
                select(ScheduledPost.id).where(
                    ScheduledPost.group_id == group_id,
                    ScheduledPost.source == "parsed",
                    ScheduledPost.status.in_(["pending", "publishing", "uncertain"]),
                )
            )
        )


async def used_materials(group_id):
    async with async_session() as s:
        return set(
            await s.scalars(
                select(ScheduledPost.content_hash).where(
                    ScheduledPost.group_id == group_id, ScheduledPost.content_hash.is_not(None)
                )
            )
        )


async def get_content_plan(group_id: int, date: datetime) -> list[ScheduledPost]:
    start = date.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start.replace(hour=23, minute=59, second=59, microsecond=999999)
    async with async_session() as session:
        result = await session.execute(
            select(ScheduledPost)
            .where(
                ScheduledPost.group_id == group_id,
                ScheduledPost.scheduled_at >= start,
                ScheduledPost.scheduled_at <= end,
            )
            .order_by(ScheduledPost.scheduled_at.asc())
        )
        return list(result.scalars().all())


# ─── Post Analytics ──────────────────────────────────────────────────────────

async def upsert_post_analytics(
    group_id: int, vk_post_id: int,
    likes: int = 0, reposts: int = 0, comments: int = 0, views: int = 0,
    published_at: datetime | None = None,
) -> None:
    async with async_session() as session:
        now = datetime.now(timezone.utc)
        stmt = (
            _upsert(PostAnalytics)
            .values(
                group_id=group_id, vk_post_id=vk_post_id,
                likes=likes, reposts=reposts, comments=comments, views=views,
                published_at=published_at, last_checked_at=now,
            )
            .on_conflict_do_update(
                index_elements=["group_id", "vk_post_id"],
                # published_at is intentionally NOT overwritten — keep the first
                # value we recorded for the post.
                set_={
                    "likes": likes, "reposts": reposts, "comments": comments,
                    "views": views, "last_checked_at": now,
                },
            )
        )
        await session.execute(stmt)
        await session.commit()


async def get_post_analytics(group_id: int, limit: int = 20) -> list[PostAnalytics]:
    async with async_session() as session:
        result = await session.execute(
            select(PostAnalytics)
            .where(PostAnalytics.group_id == group_id)
            .order_by(PostAnalytics.published_at.desc().nullslast())
            .limit(limit)
        )
        return list(result.scalars().all())


# ─── Newsletter (Рассылка) ──────────────────────────────────────────────────

async def create_newsletter(group_id: int, text: str, created_by: int, total: int) -> Newsletter:
    async with async_session() as session:
        nl = Newsletter(
            group_id=group_id, text=text,
            created_by=created_by, total_recipients=total,
        )
        session.add(nl)
        await session.commit()
        await session.refresh(nl)
        return nl


async def update_newsletter_progress(newsletter_id: int, sent_count: int, status: str = "sending") -> None:
    async with async_session() as session:
        result = await session.execute(
            select(Newsletter).where(Newsletter.id == newsletter_id)
        )
        nl = result.scalar_one_or_none()
        if nl:
            nl.sent_count = sent_count
            nl.status = status
            await session.commit()


# ─── Ban Records ─────────────────────────────────────────────────────────────

async def create_ban_record(group_id: int, vk_id: int, banned_by: int, reason: str = "") -> BanRecord:
    async with async_session() as session:
        rec = BanRecord(
            group_id=group_id, vk_id=vk_id,
            banned_by=banned_by, reason=reason,
        )
        session.add(rec)
        await session.commit()
        await session.refresh(rec)
        return rec


async def remove_ban_record(group_id: int, vk_id: int) -> None:
    async with async_session() as session:
        result = await session.execute(
            select(BanRecord).where(
                BanRecord.group_id == group_id,
                BanRecord.vk_id == vk_id,
                BanRecord.unbanned_at.is_(None),
            )
        )
        rec = result.scalar_one_or_none()
        if rec:
            rec.unbanned_at = datetime.now(timezone.utc)
            await session.commit()


async def get_ban_history(group_id: int, limit: int = 50) -> list[BanRecord]:
    async with async_session() as session:
        result = await session.execute(
            select(BanRecord)
            .where(BanRecord.group_id == group_id)
            .order_by(BanRecord.banned_at.desc())
            .limit(limit)
        )
        return list(result.scalars().all())


# ─── Content Tasks (Авто-задачи копирайтера) ────────────────────────────────

async def create_content_task(
    group_id: int, name: str, task_type: str, schedule_cron: str,
    source_url: str = "", instruction: str = "", length: str = "auto",
) -> ContentTask:
    async with async_session() as session:
        task = ContentTask(
            group_id=group_id, name=name, task_type=task_type,
            source_url=source_url, instruction=instruction,
            schedule_cron=schedule_cron, length=length,
        )
        session.add(task)
        await session.commit()
        await session.refresh(task)
        return task


async def get_content_tasks(group_id: int) -> list[ContentTask]:
    async with async_session() as session:
        result = await session.execute(
            select(ContentTask).where(
                ContentTask.group_id == group_id,
                ContentTask.is_active.is_(True),
            )
        )
        return list(result.scalars().all())


async def get_all_active_content_tasks() -> list[ContentTask]:
    async with async_session() as session:
        result = await session.execute(select(ContentTask).where(ContentTask.is_active.is_(True)))
        return list(result.scalars().all())


async def update_content_task_run(task_id: int) -> None:
    async with async_session() as session:
        result = await session.execute(
            select(ContentTask).where(ContentTask.id == task_id)
        )
        task = result.scalar_one_or_none()
        if task:
            task.last_run_at = datetime.now(timezone.utc)
            await session.commit()


async def delete_content_task(task_id: int, group_id: int) -> bool:
    async with async_session() as session:
        result = await session.execute(
            select(ContentTask).where(
                ContentTask.id == task_id,
                ContentTask.group_id == group_id,
            )
        )
        task = result.scalar_one_or_none()
        if task:
            task.is_active = False
            task.name = f"deleted-{task.id}-{__import__('uuid').uuid4().hex}"
            await session.commit()
            return True
        return False


# ─── Daily membership state (for proactive digest) ───────────────────────────
#
# Membership events are bursty but low-volume, so we accumulate them in settings
# and let the once-a-day proactive job drain them. Stored as plain settings:
#   _joins_since_digest / _leaves_since_digest : counters for the admin digest


async def _increment(group_id, key):
    async with async_session.begin() as s:
        await s.execute(
            _upsert(GroupSettings)
            .values(group_id=group_id, key=key, value="1")
            .on_conflict_do_update(
                index_elements=["group_id", "key"], set_={"value": cast(GroupSettings.value, Integer) + 1}
            )
        )


async def record_member_join(group_id: int):
    await _increment(group_id, "_joins_since_digest")


async def record_member_leave(group_id: int):
    await _increment(group_id, "_leaves_since_digest")


async def take_daily_membership_state(group_id: int):
    return {k: int(await get_setting(group_id, f"_{k}_since_digest", "0")) for k in ("joins", "leaves")}


async def commit_digest(group_id, counts, timestamp):
    async with async_session.begin() as s:
        for k, n in counts.items():
            await s.execute(
                update(GroupSettings)
                .where(GroupSettings.group_id == group_id, GroupSettings.key == f"_{k}_since_digest")
                .values(value=func.max(0, cast(GroupSettings.value, Integer) - n))
            )
        await s.execute(
            _upsert(GroupSettings)
            .values(group_id=group_id, key="_last_daily_summary", value=timestamp)
            .on_conflict_do_update(index_elements=["group_id", "key"], set_={"value": timestamp})
        )


async def unresolved(group_id):
    async with async_session() as s:
        return list(
            await s.scalars(
                select(Escalation)
                .where(Escalation.group_id == group_id, Escalation.resolved.is_(False))
                .order_by(Escalation.created_at)
            )
        )


async def schedule_once(group_id, text, scheduled_at, key, source="manual", attachments=""):
    from core.operations import finish

    async with async_session.begin() as s:
        post = ScheduledPost(
            group_id=group_id, text=text, scheduled_at=scheduled_at, source=source, attachments=attachments
        )
        s.add(post)
        await s.flush()
        return await finish(key, {"ok": True, "post_id": post.id, "scheduled_at": scheduled_at.isoformat()}, s)
