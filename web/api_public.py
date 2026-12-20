"""Public API — allows external clients to fetch content from connected groups."""

import hmac
import hashlib
import logging
from datetime import datetime, timezone
from fastapi import APIRouter, Query, HTTPException, Depends, Header

from core.config import settings
from database.service import (
    get_group,
    get_all_active_groups,
    get_post_analytics,
    get_content_plan,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1")


async def _require_api_key(x_api_key: str = Header(default="")):
    if not settings.API_KEY and not settings.API_CLIENTS:
        raise HTTPException(503, "API not configured")
    if x_api_key:
        fingerprint = hashlib.sha256(x_api_key.encode()).hexdigest()
        for grant in settings.API_CLIENTS.values():
            if hmac.compare_digest(
                str(grant.get("sha256", "")).encode(), fingerprint.encode()
            ):
                return grant
        if settings.API_KEY and hmac.compare_digest(
            x_api_key.encode(), settings.API_KEY.encode()
        ):
            return dict(
                groups=[
                    int(x)
                    for x in settings.API_GROUP_IDS.split(",")
                    if x.strip().isdigit()
                ],
                scopes=["feed", "schedule"],
            )
    raise HTTPException(401, "Invalid API key")


@router.get("/groups")
async def list_groups(grant: dict = Depends(_require_api_key)):
    """List all active groups (public info only)."""
    groups = await get_all_active_groups()
    return {
        "groups": [
            {
                "group_id": g.group_id,
                "group_name": g.group_name or f"Group {g.group_id}",
                "connected_at": g.connected_at.replace(tzinfo=timezone.utc).isoformat()
                if g.connected_at
                else None,
            }
            for g in groups
            if g.group_id in grant.get("groups", [])
        ]
    }


@router.get("/groups/{group_id}/feed")
async def group_feed(
    group_id: int,
    limit: int = Query(default=20, ge=1, le=100),
    grant: dict = Depends(_require_api_key),
):
    """
    Get recent posts with analytics for a group.
    External services can use this to display or redistribute content.
    """
    group = await get_group(group_id)
    if not group or group_id not in grant.get("groups", []):
        raise HTTPException(status_code=404, detail="Group not found")

    if "feed" not in grant.get("scopes", []):
        raise HTTPException(403, "Feed access required")
    analytics = await get_post_analytics(group_id, limit=limit)

    return {
        "group_id": group_id,
        "group_name": group.group_name,
        "posts": [
            {
                "vk_post_id": p.vk_post_id,
                "published_at": p.published_at.replace(tzinfo=timezone.utc).isoformat()
                if p.published_at
                else None,
                "likes": p.likes,
                "reposts": p.reposts,
                "comments": p.comments,
                "views": p.views,
                "vk_url": f"https://vk.com/wall-{group_id}_{p.vk_post_id}",
            }
            for p in analytics
        ],
    }


@router.get("/groups/{group_id}/schedule")
async def group_schedule(group_id: int, grant: dict = Depends(_require_api_key)):
    """Get today's content plan for a group."""
    group = await get_group(group_id)
    if not group or group_id not in grant.get("groups", []):
        raise HTTPException(status_code=404, detail="Group not found")

    if "schedule" not in grant.get("scopes", []):
        raise HTTPException(403, "Schedule access required")
    now = datetime.now(timezone.utc)
    posts = await get_content_plan(group_id, now)

    return {
        "group_id": group_id,
        "date": now.strftime("%Y-%m-%d"),
        "posts": [
            {
                "id": p.id,
                "scheduled_at": p.scheduled_at.replace(tzinfo=timezone.utc).isoformat(),
                "status": p.status,
                "source": (p.source or "").split(":")[0],
            }
            for p in posts
        ],
    }
