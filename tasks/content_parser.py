"""Content parser — fetch posts from external sources and create real content."""

import hashlib
import re
import logging
import asyncio
from datetime import datetime, timezone, timedelta
from urllib.parse import urljoin

import feedparser
import httpx

from core.config import settings
from core.content_writer import write_from_source
from core.text_guard import is_publishable
from core.web_reader import read_url, safe_get
from database.service import (
    get_content_sources,
    update_source_fetched,
    create_scheduled_post,
    get_setting,
)

logger = logging.getLogger(__name__)


def _item_hash(item: dict) -> str:
    """Generate a short hash of an item for deduplication."""
    key = (item.get("title", "") + item.get("link", "") + item.get("text", "")[:200]).strip()
    return hashlib.md5(key.encode()).hexdigest()[:12]


def _parse_date(raw) -> datetime | None:
    """Parse an ISO-ish timestamp to an aware datetime, or None if unparseable.

    Used to post the FRESHEST news first and skip stale items — a news admin
    shouldn't resurrect a 3-week-old hotfix after the latest update.
    """
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(raw, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


async def _get_used_hashes(group_id: int) -> set[str]:
    """Get set of already-used content hashes for a group."""
    raw = await get_setting(group_id, "_used_content_hashes", "")
    if not raw:
        return set()
    return set(raw.split(","))


async def parse_rss(url: str) -> list[dict]:
    """Fetch and parse an RSS feed. Returns list of {title, text, link, image_url}."""
    try:
        resp = await safe_get(url, headers={
            "User-Agent": "Mozilla/5.0 (compatible; VKAdminBot/1.0)",
        })
        resp.raise_for_status()
        feed = await asyncio.to_thread(feedparser.parse, resp.content)
        if feed.bozo and not feed.entries:
            raise ValueError("Invalid RSS")
        items = []
        for entry in feed.entries[:1000]:
            title = entry.get("title", "")
            summary = entry.get("summary", entry.get("description", ""))
            # Extract first image from HTML summary before stripping tags
            image_url = ""
            img_match = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', summary or "")
            if img_match:
                image_url = img_match.group(1)
            summary = re.sub(r"<[^>]+>", "", summary).strip()
            link = entry.get("link", "")

            # Try media:content or enclosure for image
            if not image_url:
                media = entry.get("media_content", [])
                if media and isinstance(media, list):
                    for m in media:
                        if m.get("medium") == "image" or (m.get("url", "").split("?")[0].split(".")[-1] in ("jpg", "jpeg", "png", "webp")):
                            image_url = m.get("url", "")
                            break
            if not image_url:
                enclosures = entry.get("enclosures", [])
                for enc in enclosures:
                    if enc.get("type", "").startswith("image/"):
                        image_url = enc.get("href", enc.get("url", ""))
                        break

            date = None
            pub = entry.get("published_parsed") or entry.get("updated_parsed")
            if pub:
                try:
                    date = datetime(*pub[:6], tzinfo=timezone.utc)
                except (TypeError, ValueError):
                    date = None

            if title:
                items.append({
                    "title": title, "text": summary[:500],
                    "link": link, "image_url": image_url, "date": date,
                })
        return items
    except Exception as e:
        raise ValueError("RSS") from e


async def parse_vk_group(source_url: str) -> list[dict]:
    """Fetch recent posts from a VK group wall."""
    try:
        group_id = (
            re.sub(r"^(?:https?://)?(?:www\.)?vk\.(?:com|ru)/", "", source_url.strip())
            .split("/")[0]
            .lstrip("-")
        )
        if not re.fullmatch(r"[a-zA-Z0-9._]+", group_id):
            raise ValueError

        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(
                "https://api.vk.com/method/wall.get",
                params={
                    **({"owner_id": -int(group_id)} if group_id.isdigit() else {"domain": group_id}),
                    "count": 10,
                    "access_token": settings.VK_APP_SERVICE_KEY,
                    "v": "5.199",
                },
            )
        resp.raise_for_status()
        data = resp.json()
        items = []
        for post in data["response"]["items"]:
            text = post.get("text", "").strip()
            if text and len(text) > 30:
                # Extract first photo attachment
                image_url = ""
                for att in post.get("attachments", []):
                    if att.get("type") == "photo":
                        sizes = att.get("photo", {}).get("sizes", [])
                        # Pick largest size
                        if sizes:
                            best = max(sizes, key=lambda s: s.get("width", 0) * s.get("height", 0))
                            image_url = best.get("url", "")
                        break

                items.append(
                    {
                        "title": "",
                        "text": text[:1000],
                        "date": datetime.fromtimestamp(post["date"], timezone.utc),
                        "link": f"https://vk.com/wall{post['owner_id']}_{post['id']}",
                        "image_url": image_url,
                    }
                )
        return items
    except Exception as e:
        raise ValueError("VK") from e


async def parse_api(url: str) -> list[dict]:
    """Fetch news from a JSON API."""
    try:
        resp = await safe_get(url)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict):
            data = data.get("items", data.get("news", data.get("data")))
        if not isinstance(data, list):
            raise ValueError("API format")
        items = []
        for entry in data[:1000]:
            title = entry.get("title") or entry.get("title_ru") or ""
            text = entry.get("text") or entry.get("text_ru") or entry.get("description") or ""
            text = re.sub(r"<[^>]+>", "", text).strip()
            link = entry.get("link") or entry.get("url") or ""
            if link.strip().lower() in ("none", "null"):
                link = ""  # some APIs send the literal string "None"
            image_url = entry.get("image") or entry.get("image_url") or entry.get("thumbnail") or ""
            # Sites often return root-relative paths ("/bg/news/x.jpg"); resolve
            # them against the API origin so the image can actually be downloaded.
            if image_url and not image_url.startswith(("http://", "https://")):
                image_url = urljoin(url, image_url)
            if link and not link.startswith(("http://", "https://")):
                link = urljoin(url, link)
            date = _parse_date(
                entry.get("created_at") or entry.get("published_at")
                or entry.get("date") or entry.get("pubDate")
            )
            if title or text:
                # 4000 — предел поста ВК. Было 500: дословный пост (content_verbatim)
                # обрывался на полуслове. Хэш берёт первые 200 знаков — не меняется.
                items.append({
                    "title": title, "text": text[:4000],
                    "link": link, "image_url": image_url, "date": date,
                })
        return items
    except Exception as e:
        raise ValueError("API") from e


async def parse_web(url: str) -> list[dict]:
    """Fetch a web page and return as single source item."""
    content = await read_url(url)
    if content.startswith("Ошибка"):
        raise ValueError("Web")
    if len(content.strip()) < 50:
        return []
    return [{"title": "", "text": content[:3000], "link": url, "image_url": ""}]


async def fetch_and_schedule(group_id: int) -> int:
    """
    Fetch all sources for a group, create quality content with images, schedule posts.
    Deduplicates by content hash to avoid repeats.
    """
    sources = await get_content_sources(group_id)
    if not sources:
        return 0

    used_hashes = await _get_used_hashes(group_id)
    from database.service import used_materials

    used_hashes.update(await used_materials(group_id))
    scheduled = 0
    pool = []

    for source in sources:
        try:
            if source.source_type == "rss":
                items = await parse_rss(source.source_url)
            elif source.source_type == "vk_group":
                items = await parse_vk_group(source.source_url)
            elif source.source_type == "api":
                items = await parse_api(source.source_url)
            elif source.source_type == "web":
                items = await parse_web(source.source_url)
            else:
                continue
        except Exception as e:
            logger.error("Source %s failed (%s)", source.id, type(e).__name__)
            await update_source_fetched(source.id, "error")
            continue

        await update_source_fetched(source.id, "ok" if items else "empty")

        if not items:
            continue

        # Filter by keywords if set
        keywords = [k.strip().lower() for k in source.filter_keywords.split(",") if k.strip()]
        if keywords:
            items = [
                it for it in items
                if any(kw in (it.get("text", "") + it.get("title", "")).lower() for kw in keywords)
            ]

        if not items:
            continue

        # Filter out already-used items
        fresh_items = [it for it in items if _item_hash(it) not in used_hashes]
        if not fresh_items:
            logger.info(f"Source #{source.id}: all {len(items)} items already used, skipping")
            continue

        # Freshness: skip dated items older than the cutoff so we never resurrect
        # stale news (e.g. a 3-week-old hotfix) after a newer post. Undated items
        # (web pages, feeds without timestamps) can't be judged, so they pass.
        try:
            max_age_days = int(await get_setting(group_id, "content_max_age_days", "14"))
        except ValueError:
            max_age_days = 14
        if max_age_days > 0:
            cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
            recent = [it for it in fresh_items if it.get("date") is None or it["date"] >= cutoff]
            dropped = len(fresh_items) - len(recent)
            if dropped:
                logger.info(f"Source #{source.id}: skipped {dropped} stale item(s) (>{max_age_days}d old)")
            fresh_items = recent
            if not fresh_items:
                continue

        pool.extend(
            (item, source)
            for item in fresh_items
            if not item.get("date") or item["date"] <= datetime.now(timezone.utc)
        )

    epoch = datetime.min.replace(tzinfo=timezone.utc)
    pool.sort(key=lambda pair: pair[0].get("date") or epoch, reverse=True)
    for chosen, source in pool[:25]:
        chosen_hash = _item_hash(chosen)

        # If item has a link and text is short — fetch full content from link
        source_text = chosen.get("text", "")
        title = chosen.get("title", "")
        link = chosen.get("link", "")
        image_url = chosen.get("image_url", "")

        # Свои новости продукта (лента PLGamesBot) — дословно: пересказ моделью
        # 03.10 приписал новости то, чего в ней нет. Тексты продукта пишутся и
        # сверяются с кодом там, где этот код живёт.
        verbatim = (await get_setting(group_id, "content_verbatim", "false")).lower() == "true"
        if verbatim:
            post_text = "\n\n".join(p for p in (title, source_text.strip(), link) if p)
        else:
            if link and len(source_text) < 300:
                try:
                    full_content = await read_url(link)
                    if not full_content.startswith("Ошибка") and len(full_content) > len(source_text):
                        source_text = full_content[:4000]
                except Exception:
                    pass

            # Build full material for the writer
            material = ""
            if title:
                material += f"Заголовок: {title}\n\n"
            material += source_text
            if link:
                material += f"\n\nИсточник: {link}"

            if len(material.strip()) < 100:
                continue

            # Write a real post using the content writer
            post_text = await write_from_source(
                group_id=group_id,
                source_material=material,
                instruction=(
                    "Напиши пост для группы ВКонтакте на основе этого материала. "
                    "Используй ТОЛЬКО факты из исходного материала — не придумывай ничего от себя. "
                    "Перескажи своими словами, выдели самое интересное и полезное."
                ),
            )

        if not is_publishable(post_text) or len(post_text) > 4000:
            continue

        # Upload image: source image > Pexels search > no image
        attachment = ""
        try:
            from core.images import upload_photo_to_vk, find_and_upload_image, download_image_from_url
            from database.service import get_group
            from core.crypto import decrypt_token
            from vkbottle import API

            group = await get_group(group_id)
            if group:
                token = decrypt_token(group.access_token)
                api = API(token=token)

                # Try source image first
                if image_url:
                    image_bytes = await download_image_from_url(image_url)
                    if image_bytes:
                        attachment = await upload_photo_to_vk(api, group_id, image_bytes) or ""

                # Fallback: Pexels search by post keywords
                if not attachment:
                    attachment = await find_and_upload_image(api, group_id, post_text=post_text) or ""
        except Exception as img_err:
            logger.warning(f"Image handling failed for source #{source.id}: {img_err}")

        await create_scheduled_post(
            group_id=group_id,
            text=post_text,
            scheduled_at=datetime.now(timezone.utc),
            source="parsed",
            attachments=attachment,
            content_hash=chosen_hash,
        )
        scheduled += 1
        logger.info(f"Scheduled post from source #{source.id} for group {group_id} (image: {'yes' if attachment else 'no'})")

        # Max 1 post per group per cycle to avoid spam
        break

    return scheduled
