"""Личный ключ админа группы — для того, чего ключ сообщества VK не умеет.

Ключ сообщества не пускает в photos.getWallUploadServer/saveWallPhoto,
wall.deleteComment, groups.ban/unban, wall.pin/unpin (err 27, проверено
23.09.2026). Владелец подключает свой ключ кнопкой в дашборде через VK ID
(web/oauth.py; oauth.vk.com для нашего приложения отвечает «Security Error»),
здесь — хранение, проверка, продление и выдача API.

Ключ VK ID живёт час; пара «ключ + refresh» продлевается, и после продления
старая пара недействительна. Поэтому копии в группах одного админа
продлеваются вместе и под одним замком. Храним в настройках каждой группы,
где VK подтвердил, что этот человек — админ.

Умершим ключ считается по ошибке VK 5 или когда VK ID отказался продлить;
временные сбои — нет.
"""

import asyncio
import logging
import re
import secrets
import time
from dataclasses import dataclass

import httpx
from vkbottle import API

from core import vk_read
from core.config import settings
from core.crypto import decrypt_token, encrypt_token
from database.service import get_all_active_groups, get_setting, set_setting, set_many_settings

logger = logging.getLogger(__name__)

TOKEN_KEY = "admin_user_token"
REFRESH_KEY = "admin_refresh_token"
DEVICE_KEY = "admin_device_id"
EXPIRES_KEY = "admin_token_expires_at"
USER_ID_KEY = "admin_user_id"
NAME_KEY = "admin_user_name"
ERROR_KEY = "admin_key_error"
ALERTED_KEY = "admin_key_alerted"
REMINDED_KEY = "admin_key_reminded"  # срок ключа, о котором уже напомнили
_ALL_KEYS = (TOKEN_KEY, REFRESH_KEY, DEVICE_KEY, EXPIRES_KEY, USER_ID_KEY,
             NAME_KEY, ERROR_KEY, ALERTED_KEY, REMINDED_KEY)

VKID_TOKEN_URL = "https://id.vk.ru/oauth2/auth"
MINIAPP_URL = (
    f"https://vk.com/app{settings.VK_MINIAPP_ID}"
    if settings.VK_MINIAPP_ID
    else settings.BASE_URL.rstrip("/") + "/dashboard"
)
ADMIN_KEY_HINT = (
    f"подключите личный ключ: {MINIAPP_URL} → «🔑 Личный ключ админа» → «Подключить»"
    if settings.VK_MINIAPP_ID else f"подключите личный ключ в панели {MINIAPP_URL} → «Ключи и доступы»"
)
_AUTH_FAILED = 5  # VK: User authorization failed — ключ отозван или истёк
_REFRESH_MARGIN = 300  # продлеваем за 5 минут до конца часа
_DEAD_REFRESH = {"invalid_grant", "invalid_token", "access_denied", "invalid_client"}
_refresh_lock = asyncio.Lock()
_binding_lock = asyncio.Lock()
_alert_lock = asyncio.Lock()


class AdminKeyError(Exception):
    """Подключить ключ нельзя; текст — для владельца."""


class _TransientError(Exception):
    """VK ID сейчас не ответил — ключ не трогаем, попробуем позже."""


@dataclass
class TokenSet:
    access_token: str
    refresh_token: str
    device_id: str
    expires_in: int
    user_id: int
    scope: str = ""


def _client() -> httpx.AsyncClient:
    # Отдельная фабрика — точка подмены транспорта в тестах.
    return httpx.AsyncClient(timeout=15)


async def _vk(token: str, method: str, **params):
    """Вызов VK; любой сбой — сеть, не-JSON, чужой формат — это VKReadError,
    чтобы подключение ключа показало владельцу причину, а не 500."""
    try:
        async with _client() as client:
            resp = await client.post(
                f"{vk_read.VK_API}/{method}",
                data={**params, "access_token": token, "v": vk_read.VK_API_VERSION},
            )
        data = resp.json()
    except (httpx.HTTPError, ValueError) as e:
        raise vk_read.VKReadError(0, f"VK не ответил на {method}: {e!r}") from e
    if not isinstance(data, dict):
        raise vk_read.VKReadError(0, f"неожиданный ответ VK на {method}")
    if "error" in data:
        err = data["error"]
        raise vk_read.VKReadError(int(err.get("error_code", 0)), str(err.get("error_msg", "")))
    if "response" not in data:
        raise vk_read.VKReadError(0, f"неожиданный ответ VK на {method}")
    return data["response"]


async def _vkid(**form) -> dict:
    """POST на id.vk.ru/oauth2/auth. Сеть и не-JSON — _TransientError."""
    try:
        async with _client() as client:
            resp = await client.post(VKID_TOKEN_URL, data=form)
        data = resp.json()
    except (httpx.HTTPError, ValueError) as e:
        raise _TransientError(repr(e)) from e
    if not isinstance(data, dict):
        raise _TransientError("неожиданный ответ VK ID")
    return data


def _token_set(data: dict, device_id: str) -> TokenSet:
    return TokenSet(
        access_token=str(data.get("access_token", "")),
        refresh_token=str(data.get("refresh_token", "")),
        device_id=device_id,
        expires_in=int(data.get("expires_in") or 3600),
        user_id=int(data.get("user_id") or 0),
        scope=str(data.get("scope", "")),
    )


async def exchange_code(code: str, code_verifier: str, device_id: str, state: str) -> TokenSet:
    """Код из возврата VK ID → пара ключей. Любой отказ — AdminKeyError."""
    try:
        data = await _vkid(
            grant_type="authorization_code", code=code, code_verifier=code_verifier,
            device_id=device_id, state=state, client_id=settings.VK_APP_ID,
            redirect_uri=f"{settings.BASE_URL}/api/vk/callback",
        )
    except _TransientError as e:
        raise AdminKeyError(f"VK ID не ответил при обмене кода ({e}). "
                            "Нажмите «Подключить» ещё раз.") from e
    if "error" in data or not data.get("access_token"):
        reason = data.get("error_description") or data.get("error") or "ключ не выдан"
        raise AdminKeyError(f"VK отказал: {reason}")
    return _token_set(data, device_id)


async def _notify_admin(group_id: int, text: str) -> bool:
    from core.escalation import notify_group_admins
    return await notify_group_admins(group_id, text)


async def _store(group_ids: list[int], tokens: TokenSet, **metadata) -> None:
    access, refresh = encrypt_token(tokens.access_token), encrypt_token(tokens.refresh_token)
    expires_at = str(int(time.time()) + tokens.expires_in)
    values = {
        TOKEN_KEY: access,
        REFRESH_KEY: refresh,
        DEVICE_KEY: tokens.device_id,
        EXPIRES_KEY: expires_at,
        ERROR_KEY: "",
        ALERTED_KEY: "",
        **metadata,
    }
    await set_many_settings({gid: values for gid in group_ids})


# Безопасные методы на чтение: какие из них VK пускает с этим ключом.
_PROBES = (
    ("users.get", {}),
    ("groups.get", {"filter": "admin"}),
    ("groups.getById", {"group_id": "{gid}", "fields": "is_admin,admin_level"}),
    ("wall.get", {"owner_id": "-{gid}", "count": "1"}),
    ("photos.getWallUploadServer", {"group_id": "{gid}"}),
)


async def _probe(token: str) -> str:
    """Карта «метод=ok|код ошибки» для журнала — когда ключ не приняли."""
    groups = await get_all_active_groups()
    gid = groups[0].group_id if groups else 1
    results = []
    for method, params in _PROBES:
        try:
            await _vk(token, method, **{k: v.format(gid=gid) for k, v in params.items()})
            results.append(f"{method}=ok")
        except vk_read.VKReadError as e:
            results.append(f"{method}={e.code}")
    return " ".join(results)


REQUIRED_RIGHTS = {"wall": "Стена", "photos": "Фотографии", "groups": "Сообщества"}


def missing_rights(scope: str) -> list[str]:
    """Названия нужных прав, которых нет в выданном scope ("" — VK не сказал,
    не проверяем). VK ID пишет scope через пробел, VK Bridge — через запятую."""
    if not scope.strip():
        return []
    granted = set(re.split(r"[\s,]+", scope.strip()))
    return [name for key, name in REQUIRED_RIGHTS.items() if key not in granted]


async def connect_admin_key(
    tokens: TokenSet, expected_user_id: int | None = None, *, renew_only=False, selected=None, preview=False
) -> list[tuple[int, str]]:
    """Сохранить ключ для наших групп, где VK подтверждает админство владельца
    ключа. Возвращает [(group_id, name)]; ни одной — AdminKeyError.
    expected_user_id — кто вошёл (мини-приложение): чужой ключ не принимаем."""
    # Do not let a delayed renewal supersede a later manual connection.
    previous = {}
    if renew_only:
        for gid, _, _ in await _renewable_groups(expected_user_id):
            previous[gid] = await get_setting(gid, TOKEN_KEY)
    method = "users.get"
    try:
        users = await _vk(tokens.access_token, method)  # владелец ключа, а не чей-то id из URL
        method = "groups.get"
        admin_of = set((await _vk(tokens.access_token, method, filter="admin")).get("items", []))
    except vk_read.VKReadError as e:
        probe = await _probe(tokens.access_token)
        logger.warning(f"Admin key rejected on {method}: {e}; scope={tokens.scope!r}; probe: {probe}")
        raise AdminKeyError(f"VK не принял ключ: {method} — ошибка {e.code} ({e.message})") from e
    if not users:
        raise AdminKeyError("VK не вернул данные аккаунта. Нажмите «Подключить» ещё раз.")
    user = users[0]
    user_id = int(user.get("id") or tokens.user_id)
    if expected_user_id and user_id != expected_user_id:
        raise AdminKeyError(f"Ключ выдан другому аккаунту VK (id{user_id}), а в приложение вошли вы "
                            f"(id{expected_user_id}). Войдите в VK своим аккаунтом и повторите.")

    ours = [g for g in await get_all_active_groups() if g.group_id in admin_of]
    if selected is not None:
        ours = [g for g in ours if g.group_id in selected]
    if not ours:
        raise AdminKeyError(
            "VK не подтвердил, что этот аккаунт — администратор подключённых групп. "
            "Войдите в VK аккаунтом админа группы и нажмите «Подключить» снова."
        )

    name = f"{user.get('first_name', '')} {user.get('last_name', '')}".strip()
    if preview:
        return [(g.group_id, g.group_name) for g in ours]
    async with _binding_lock:
        if renew_only:
            ours = [
                g
                for g in ours
                if await get_setting(g.group_id, USER_ID_KEY) == str(user_id)
                and previous.get(g.group_id)
                and previous[g.group_id] == await get_setting(g.group_id, TOKEN_KEY)
                and not await self_refreshing(g.group_id)
            ]
            if not ours:
                raise AdminKeyError("Нет действующей привязки для продления.")
        await _store(
            [g.group_id for g in ours],
            tokens,
            **{USER_ID_KEY: str(user_id), NAME_KEY: name, "admin_key_scope": tokens.scope},
        )
    logger.info(f"Admin key connected: user={user_id} groups={[g.group_id for g in ours]} "
                f"scope={tokens.scope!r}")
    return [(g.group_id, g.group_name) for g in ours]


async def disconnect_admin_key(group_id: int) -> None:
    async with _binding_lock:
        await set_many_settings({group_id: dict.fromkeys((*_ALL_KEYS, "admin_key_scope"), "")})
    logger.info(f"Admin key disconnected for group {group_id}")


async def _decrypted(group_id: int, key: str) -> str:
    encrypted = await get_setting(group_id, key, "")
    if not encrypted:
        return ""
    try:
        return decrypt_token(encrypted)
    except Exception:
        logger.warning(f"{key} for group {group_id} does not decrypt")
        return ""


async def admin_token(group_id: int) -> str:
    """Сохранённый ключ как есть (без продления) или ""."""
    return await _decrypted(group_id, TOKEN_KEY)


async def _groups_of(user_id: str) -> list[int]:
    if not user_id or not user_id.isdigit() or int(user_id) <= 0:
        return []
    return [g.group_id for g in await get_all_active_groups()
            if await get_setting(g.group_id, USER_ID_KEY, "") == user_id]


async def _expires_at(group_id: int) -> float:
    try:
        return float(await get_setting(group_id, EXPIRES_KEY, "0") or 0)
    except ValueError:
        return 0.0


async def fresh_token(group_id: int) -> str:
    """Живой ключ (при необходимости продлённый) или "" — нет, умер или VK ID
    не ответил, а старый уже истёк."""
    async with _refresh_lock:
        async with _binding_lock:
            user_id = await get_setting(group_id, USER_ID_KEY)
            access = await admin_token(group_id)
            if not user_id or not access or await get_setting(group_id, ERROR_KEY):
                return ""
            remaining = await _expires_at(group_id) - time.time()
            still_valid = access if remaining > 0 else ""
            refresh = await _decrypted(group_id, REFRESH_KEY)
            if not refresh or remaining > _REFRESH_MARGIN:
                return still_valid
            device_id = await get_setting(group_id, DEVICE_KEY)
            version = await get_setting(group_id, TOKEN_KEY)
        try:
            data = await _vkid(
                grant_type="refresh_token",
                refresh_token=refresh,
                device_id=device_id,
                client_id=settings.VK_APP_ID,
                state=secrets.token_urlsafe(32),
            )
        except _TransientError:
            data = {}
        async with _binding_lock:
            groups = [
                gid
                for gid in await _groups_of(user_id)
                if await get_setting(gid, TOKEN_KEY) == version
                and await _decrypted(gid, REFRESH_KEY) == refresh
            ]
            if not groups:
                return ""
            if data.get("access_token") and data.get("refresh_token"):
                tokens = _token_set(data, device_id)
                if tokens.user_id and str(tokens.user_id) != user_id:
                    return ""
                await _store(groups, tokens)
                return tokens.access_token if group_id in groups else ""
            error = str(data.get("error", ""))
            if error not in _DEAD_REFRESH:
                logger.warning("Admin key refresh incomplete for group %s", group_id)
                return still_valid if group_id in groups else ""
            await set_many_settings({gid: {ERROR_KEY: f"VK ID не продлил ключ: {error}"} for gid in groups})
    await _alert_dead(groups[0])
    return ""


async def get_admin_api(group_id: int) -> API | None:
    """API с ключом админа или None — тогда вызывающий работает ключом сообщества."""
    token = await fresh_token(group_id)
    return API(token=token) if token else None


async def _alert_dead(group_id: int) -> None:
    async with _alert_lock:
        await _notify_dead(group_id)


async def _notify_dead(group_id):
    version = await get_setting(group_id, TOKEN_KEY)
    if (
        not version
        or not await get_setting(group_id, ERROR_KEY)
        or await get_setting(group_id, ALERTED_KEY, "")
    ):
        return
    delivered = await _notify_admin(
        group_id,
        "🔑 Личный ключ админа больше не работает (VK: авторизация не прошла — "
        "сменили пароль или отозвали доступ). Фото к постам, удаление нарушений "
        "и баны снова только вручную.\n"
        f"Чтобы вернуть доступ, {ADMIN_KEY_HINT}.",
    )
    if delivered:
        async with _binding_lock:
            if await get_setting(group_id, TOKEN_KEY) == version:
                await set_setting(group_id, ALERTED_KEY, "1")


async def report_admin_key_failure(group_id: int, e: Exception) -> None:
    """Ошибка VK от ключа админа. Только 5 значит «ключ умер»: помечаем и
    один раз пишем менеджерам; прочие ошибки — про конкретное действие."""
    if getattr(e, "code", None) != _AUTH_FAILED:
        return
    async with _binding_lock:
        if not await admin_token(group_id):
            return
        await set_setting(group_id, ERROR_KEY, "VK: ошибка авторизации 5")
    await _alert_dead(group_id)


# ─── Ключ из мини-приложения: сутки без продления ────────────────────────────
#
# VKWebAppGetAuthToken выдаёт ключ на 24 часа и refresh-токена не даёт.
# Поэтому: стартовая мини-аппа сама берёт новый, если осталось меньше
# RENEW_WITHIN (см. needs_renewal), а за REMIND_BEFORE до конца владельцу
# ключа приходит одно ЛС со ссылкой.

RENEW_WITHIN = 12 * 3600
REMIND_BEFORE = 3 * 3600


async def self_refreshing(group_id: int) -> bool:
    """Ключ VK ID с refresh-токеном продлевается сам; из мини-приложения — нет."""
    return bool(await _decrypted(group_id, REFRESH_KEY))


async def _renewable_groups(user_id: int | None = None) -> list[tuple[int, str, float]]:
    """(group_id, владелец, срок) ключей из мини-приложения (без refresh)."""
    found = []
    for g in await get_all_active_groups():
        owner = await get_setting(g.group_id, USER_ID_KEY, "")
        if not owner or (user_id and owner != str(user_id)):
            continue
        if not await get_setting(g.group_id, TOKEN_KEY, "") or await self_refreshing(g.group_id):
            continue
        found.append((g.group_id, owner, await _expires_at(g.group_id)))
    return found


async def needs_renewal(user_id: int) -> bool:
    """Пора ли стартовой мини-аппа тихо взять новый ключ у этого админа."""
    for gid, _, expires_at in await _renewable_groups(user_id):
        if expires_at - time.time() < RENEW_WITHIN or await get_setting(gid, ERROR_KEY, ""):
            return True
    return False


async def _send_dm(group_id: int, user_id: int, text: str) -> bool:
    """ЛС от имени группы одному человеку — владельцу ключа."""
    from web.vk_callback import _build_context

    ctx = await _build_context(group_id)
    if not ctx:
        return False
    try:
        return bool(await ctx.api.messages.send(user_id=user_id, message=text, random_id=0))
    except Exception as e:
        logger.warning(f"Admin key reminder to {user_id} via group {group_id} failed: {e}")
        return False


async def remind_expiring_keys() -> int:
    """Одно ЛС владельцу ключа, который скоро истечёт (или истёк). Сколько отправлено."""
    now = time.time()
    due: dict[str, list[tuple[int, float]]] = {}
    for gid, owner, expires_at in await _renewable_groups():
        if expires_at - now > REMIND_BEFORE or await get_setting(gid, ERROR_KEY, ""):
            continue
        if await get_setting(gid, REMINDED_KEY, "") == str(int(expires_at)):
            continue
        due.setdefault(owner, []).append((gid, expires_at))

    sent = 0
    for owner, items in due.items():
        expires_at = min(e for _, e in items)
        when = time.strftime("%d.%m %H:%M", time.gmtime(expires_at + 3 * 3600))  # МСК
        state = "истёк" if expires_at <= now else f"истекает {when} (МСК)"
        text = (f"🔑 Личный ключ админа {state}: VK выдаёт его на сутки. "
                f"Откройте {MINIAPP_URL} — бот продлит его сам (или нажмите «🔑 → Подключить»). "
                "Без ключа фото к постам, удаление нарушений и баны — снова вручную.")
        if not settings.VK_MINIAPP_ID:
            text = f"Личный ключ {state}. Переподключите его в панели {MINIAPP_URL}."
        if await _send_dm(items[0][0], int(owner), text):
            for gid, e in items:
                await set_setting(gid, REMINDED_KEY, str(int(e)))
            sent += 1
    return sent
