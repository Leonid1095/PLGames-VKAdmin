import asyncio
import logging
from openai import AsyncOpenAI, AuthenticationError, PermissionDeniedError
from core.config import settings

logger = logging.getLogger(__name__)

# ─── OpenRouter client ───────────────────────────────────────────────────────

def _get_client() -> AsyncOpenAI:
    return AsyncOpenAI(
        base_url=settings.OPENROUTER_BASE_URL,
        api_key=settings.OPENROUTER_API_KEY,
        timeout=120.0,
    )

# ─── Core AI call ─────────────────────────────────────────────────────────────

async def _call_llm(messages: list[dict], model: str = None, group_id: int = None) -> str:
    """Low-level call to AI provider. Fetches model from DB if not provided."""
    if not model:
        from database.service import get_setting
        if group_id:
            model = await get_setting(group_id, "active_model", settings.DEFAULT_MODEL)
        else:
            model = settings.DEFAULT_MODEL
    client = _get_client()
    max_retries = 3
    for attempt in range(max_retries):
        try:
            response = await client.chat.completions.create(
                model=model,
                messages=messages,
                extra_headers={
                    "HTTP-Referer": "https://github.com/vk-ai-admin",
                    "X-Title": "VK AI Admin Bot",
                }
            )
            content = response.choices[0].message.content
            if content is None:
                return "ИИ вернул пустой ответ."
            return content
        except (AuthenticationError, PermissionDeniedError) as e:
            # Auth/permission errors are not transient — retrying just wastes
            # time and quota. Surface immediately (the startup health-check and
            # /api/health/llm explain the root cause to the operator).
            logger.error(f"AI provider rejected the key (no retry): {type(e).__name__}")
            return "Извините, произошла ошибка при обращении к ИИ. Попробуйте позже."
        except Exception as e:
            logger.warning(f"AI provider error (attempt {attempt + 1}/{max_retries}): {type(e).__name__}")
            if attempt < max_retries - 1:
                await asyncio.sleep(2 ** attempt)
            else:
                logger.error(f"AI provider failed after {max_retries} attempts: {type(e).__name__}")
                return "Извините, произошла ошибка при обращении к ИИ. Попробуйте позже."

# ─── Group context helper ────────────────────────────────────────────────────

async def _get_group_ai_context(group_id: int) -> dict:
    """Load AI settings for a group from DB."""
    from database.service import get_setting

    return {
        "ai_system_prompt": await get_setting(group_id, "ai_system_prompt", ""),
        "ai_moderation_rules": await get_setting(group_id, "ai_moderation_rules", ""),
        "ai_content_topics": await get_setting(group_id, "ai_content_topics", ""),
        "ai_group_description": await get_setting(group_id, "group_description")
        or await get_setting(group_id, "ai_group_description"),
        "ai_tone": await get_setting(group_id, "ai_tone", "friendly"),
        # Зона знаний «живого админа»: ручной FAQ и выжимка с сайта группы.
        "ai_faq": await get_setting(group_id, "ai_faq", ""),
        "ai_site_knowledge": await get_setting(group_id, "ai_site_knowledge", ""),
    }

# ─── Public: One-shot generation (no memory) ─────────────────────────────────

async def generate_response(prompt: str, system_prompt: str = "", model: str = None, group_id: int = None) -> str:
    """One-shot generation without memory."""
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})
    return await _call_llm(messages, model=model, group_id=group_id)

# ─── Public: Moderation ───────────────────────────────────────────────────────

# Moderation level 1-5 (simple scale for users)
_MODERATION_LEVEL_PROMPTS = {
    1: "Удаляй только явный мат и прямые угрозы насилия. Во всём остальном отвечай НЕТ.",
    2: "Удаляй мат и прямые оскорбления. Спам и ссылки оставляй.",
    3: "Удаляй мат, оскорбления, спам и подозрительные ссылки.",
    4: "Удаляй мат, оскорбления, спам, ссылки и агрессивный негатив.",
    5: "Удаляй мат, оскорбления, спам, ссылки, негатив любого рода, жалобы и рекламу.",
}

# Backward compat: old string values -> numeric
_LEGACY_MODERATION_MAP = {"low": "2", "medium": "3", "high": "4"}

async def analyze_toxicity(group_id: int, text: str) -> bool | None:
    """Returns True if the comment should be deleted. Uses group-specific rules."""
    from database.service import get_setting

    ctx = await _get_group_ai_context(group_id)
    raw_level = await get_setting(group_id, "moderation_level", "3")
    # Support legacy string values
    raw_level = _LEGACY_MODERATION_MAP.get(raw_level, raw_level)
    try:
        level = max(1, min(5, int(raw_level)))
    except ValueError:
        level = 3
    extra = _MODERATION_LEVEL_PROMPTS[level]

    # Add group-specific moderation rules
    group_rules = ""
    if ctx["ai_moderation_rules"]:
        group_rules = f"\nПравила этой группы: {ctx['ai_moderation_rules']}"
    if ctx["ai_group_description"]:
        group_rules += f"\nГруппа: {ctx['ai_group_description']}"

    system_prompt = (
        f"Ты строгий модератор сообщества ВКонтакте. {extra}{group_rules} "
        "Ответь ТОЛЬКО одним словом: ДА (если надо удалить) или НЕТ (если оставить)."
    )
    result = await generate_response(prompt=text, system_prompt=system_prompt, group_id=group_id)
    # The model is instructed to answer ONE word (ДА/НЕТ). Compare the first
    # token exactly — a substring check matched any word containing «да»
    # (e.g. «вода»→«ВОДА», «правда»→«ПРАВДА»), causing false deletions/auto-bans.
    # On an LLM error the reply starts with «Извините…» → not «ДА» → fail-safe (keep).
    tokens = (result or "").strip().upper().split()
    first = tokens[0].strip(".!?,:;»«\"'()") if tokens else ""
    return {"ДА": True, "НЕТ": False}.get(first)


# ─── Public: Post generation ──────────────────────────────────────────────────

async def generate_post(group_id: int, topic: str = "") -> str:
    """
    Generate a VK wall post. Used by manual /пост command.
    For automated posting, use content_writer.write_from_source() instead.
    """

    ctx = await _get_group_ai_context(group_id)

    if topic:
        topics = topic
    elif ctx["ai_content_topics"]:
        topics = ctx["ai_content_topics"]
    else:
        # No topic and no group-level topic list — refuse rather than fabricate.
        return ""

    group_context = ""
    if ctx["ai_group_description"]:
        group_context = f" Группа: {ctx['ai_group_description']}."
    tone_hint = ""
    if ctx["ai_tone"] and ctx["ai_tone"] != "friendly":
        tone_map = {
            "formal": "Пиши в деловом стиле.",
            "casual": "Пиши неформально, как друг.",
            "gaming": "Пиши в геймерском стиле, с соответствующим сленгом.",
            "professional": "Пиши профессионально и экспертно.",
        }
        tone_hint = " " + tone_map.get(ctx["ai_tone"], "")

    system_prompt = (
        f"Ты копирайтер группы ВКонтакте.{group_context}{tone_hint} "
        "Напиши пост для стены. Можно использовать эмодзи. Без хэштегов. "
        "Пиши грамотным русским языком, каждое предложение должно нести смысл. "
        "Пиши 10-15 предложений, раскрой тему с конкретикой и фактами. "
        "Не лей воду, не повторяйся. "
        "ВАЖНО: каждый пост должен быть УНИКАЛЬНЫМ. Не используй шаблонные вступления вроде "
        "'Друзья!', 'Сегодня поговорим о...', 'Привет, подписчики!'. "
        "Начинай сразу с сути — с интересного факта, вопроса или утверждения."
    )
    return await generate_response(
        prompt=f"Напиши содержательный и УНИКАЛЬНЫЙ пост на тему: {topics}. "
               "Включи конкретные факты, примеры или практические советы. "
               "Не пиши общие фразы — давай полезную информацию. "
               "Придумай нестандартный заход — не начинай с приветствия.",
        system_prompt=system_prompt,
        group_id=group_id,
    )
