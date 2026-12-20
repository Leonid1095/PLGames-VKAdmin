"""Optional single-owner OAuth for ChatGPT. VK login is independent of this flow."""

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from collections import deque
from html import escape
from urllib.parse import unquote, urlencode

from fastapi import Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    PlainTextResponse,
)
from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.handlers.register import RegistrationHandler
from mcp.server.auth.handlers.revoke import RevocationHandler
from mcp.server.auth.handlers.token import TokenHandler
from mcp.server.auth.middleware.client_auth import ClientAuthenticator
from mcp.server.auth.provider import (
    AuthorizationCode,
    AccessToken,
    RefreshToken,
    AuthorizeError,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import ClientRegistrationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from sqlalchemy import delete, select

from core import auth
from core.config import settings
from core.crypto import decrypt_token, encrypt_token
from database.engine import async_session
from database.models import MCPCredential as Entry
from web.dashboard.routes import _base_html

ISSUER = settings.BASE_URL.rstrip("/")
RESOURCE = ISSUER + "/mcp"
CALLBACK = "https://chatgpt.com/connector_platform_oauth_redirect"
METHODS = ["client_secret_post", "client_secret_basic", "none"]
LABELS = {
    "read": "Читать список групп и статистику",
    "post": "Публиковать записи и фотографии",
    "message": "Отправлять личные сообщения и фотографии",
}


def _key(kind, value):
    return hashlib.sha256(f"{kind}:{value}".encode()).hexdigest()


def _subject():
    # A change in the authorized groups or dashboard password requires fresh consent.
    name = settings.MCP_LOCAL_GRANT
    data = json.dumps(
        [ISSUER, name, settings.MCP_CLIENTS[name], settings.DASHBOARD_PASSWORD],
        sort_keys=True,
    )
    return hmac.digest(settings.ENCRYPTION_KEY.encode(), data.encode(), "sha256").hex()


def _entry(kind, key, obj, expires, pair=None):
    return Entry(
        digest=_key(kind, key),
        pair=pair,
        expires=expires,
        payload=encrypt_token(obj.model_dump_json()),
    )


async def _load(kind, key, model):
    async with async_session() as db:
        raw = await db.scalar(
            select(Entry.payload).where(
                Entry.digest == _key(kind, key), Entry.expires > time.time()
            )
        )
    if raw is None:
        return None
    obj = model.model_validate_json(decrypt_token(raw))
    if kind != "client" and (obj.subject != _subject() or obj.resource != RESOURCE):
        return None
    return obj


async def _take(db, kind, key):
    # DELETE ... RETURNING serializes simultaneous exchanges of the same credential.
    row = (
        await db.execute(
            delete(Entry)
            .where(Entry.digest == _key(kind, key), Entry.expires > time.time())
            .returning(Entry.pair)
        )
    ).first()
    if row and row.pair:
        await db.execute(delete(Entry).where(Entry.pair == row.pair))
    return bool(row)


class Pending(AuthorizationCode):
    state: str | None


class OwnerProvider:
    async def get_client(self, client_id):
        return await _load("client", client_id, OAuthClientInformationFull)

    async def register_client(self, client_info):
        if not client_info.redirect_uris or any(
            str(uri) != CALLBACK
            and not re.fullmatch(
                r"https://chatgpt\.com/connector/oauth/[A-Za-z0-9_-]{1,160}", str(uri)
            )
            for uri in client_info.redirect_uris
        ):
            raise RegistrationError(
                "invalid_redirect_uri", "Only ChatGPT callbacks are enabled"
            )
        if client_info.token_endpoint_auth_method not in METHODS:
            raise RegistrationError("invalid_client_metadata")
        async with async_session.begin() as db:
            await db.execute(delete(Entry).where(Entry.expires <= time.time()))
            # Unused registrations expire. Extend once the owner actually approves.
            db.add(
                _entry(
                    "client",
                    client_info.client_id,
                    client_info,
                    int(time.time()) + 86400 * 30,
                )
            )

    async def authorize(self, client, params):
        if params.resource != RESOURCE or not re.fullmatch(
            r"[a-zA-Z0-9_-]{43}", params.code_challenge
        ):
            raise AuthorizeError(
                "invalid_request", "Expected MCP resource and PKCE S256"
            )
        scopes = params.scopes or (client.scope or "").split()
        if not scopes or not set(scopes) <= set(
            settings.MCP_CLIENTS[settings.MCP_LOCAL_GRANT]["scopes"]
        ):
            raise AuthorizeError("invalid_scope")
        ticket = secrets.token_urlsafe(32)
        expiry = int(time.time()) + 600
        pending = Pending(
            **params.model_dump(exclude={"scopes"}),
            scopes=scopes,
            client_id=client.client_id,
            code="",
            subject=_subject(),
            expires_at=expiry,
        )
        async with async_session.begin() as db:
            await db.execute(delete(Entry).where(Entry.expires <= time.time()))
            db.add(_entry("pending", ticket, pending, expiry))
        return f"{ISSUER}/oauth/approve/{ticket}"

    async def load_authorization_code(self, client, authorization_code):
        return await _load("code", authorization_code, AuthorizationCode)

    async def load_access_token(self, token):
        return await _load("access", token, AccessToken)

    async def load_refresh_token(self, client, refresh_token):
        return await _load("refresh", refresh_token, RefreshToken)

    async def exchange_authorization_code(self, client, authorization_code):
        return await self._exchange(
            client, "code", authorization_code.code, authorization_code.scopes
        )

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        return await self._exchange(client, "refresh", refresh_token.token, scopes)

    async def _exchange(self, client, kind, key, scopes):
        now = int(time.time())
        common = dict(
            client_id=client.client_id,
            scopes=scopes,
            subject=_subject(),
            resource=RESOURCE,
        )
        access = AccessToken(
            token="mcp_" + secrets.token_urlsafe(40), expires_at=now + 3600, **common
        )
        refresh = RefreshToken(
            token=secrets.token_urlsafe(48), expires_at=now + 30 * 86400, **common
        )
        pair = secrets.token_hex(24)
        async with async_session.begin() as db:
            consumed = await _take(db, kind, key)
            if consumed:
                db.add(_entry("access", access.token, access, access.expires_at, pair))
                db.add(
                    _entry("refresh", refresh.token, refresh, refresh.expires_at, pair)
                )
        if not consumed:
            raise TokenError("invalid_grant")
        return OAuthToken(
            access_token=access.token,
            refresh_token=refresh.token,
            expires_in=3600,
            scope=" ".join(scopes),
        )

    async def revoke_token(self, token):
        async with async_session.begin() as db:
            await _take(
                db,
                "access" if isinstance(token, AccessToken) else "refresh",
                token.token,
            )


async def approve(request: Request, ticket: str):
    pending = await _load("pending", ticket, Pending)
    if not pending:
        return PlainTextResponse(
            "Запрос устарел. Повторите подключение в ChatGPT.", 400
        )
    error = ""
    if request.method == "POST":
        if request.headers.get(
            "origin", ISSUER
        ) != ISSUER or not await auth.verify_csrf_token(request):
            return PlainTextResponse("Повторите вход.", 403)
        form = await request.form()
        deny = form.get("decision") != "approve"
        if not deny and auth.login_retry_after(request):
            return PlainTextResponse(
                "Слишком много попыток. Повторите через 15 минут.", 429
            )
        password = str(form.get("password", "")).encode()
        if not deny and not hmac.compare_digest(
            password, auth.get_dashboard_password().encode()
        ):
            auth.record_login_failure(request)
            error = "Неверный пароль"
        else:
            params = {"state": pending.state, "iss": ISSUER}
            async with async_session.begin() as db:
                if not await _take(db, "pending", ticket):
                    return PlainTextResponse("Запрос устарел", 400)
                if deny:
                    params["error"] = "access_denied"
                else:
                    auth.record_login_success(request)
                    code = secrets.token_urlsafe(40)
                    expiry = int(time.time()) + 90
                    pending.code = code
                    pending.expires_at = expiry
                    db.add(_entry("code", code, pending, expiry))
                    client = await db.get(Entry, _key("client", pending.client_id))
                    if client is None:
                        return PlainTextResponse("Повторите регистрацию клиента", 400)
                    client.expires = 253402300799
                    params["code"] = code
            return RedirectResponse(
                construct_redirect_uri(str(pending.redirect_uri), **params), 303
            )

    csrf = auth.get_csrf_token(request)
    rights = "".join(f"<li>{LABELS[s]}</li>" for s in pending.scopes)
    count = len(settings.MCP_CLIENTS[settings.MCP_LOCAL_GRANT]["groups"])
    html = f"""
    <div class="card">
        <h1>Подключить ChatGPT к VKAdmin?</h1>
        <p>Количество доступных сообществ — {count}.</p>
        <h2>Запрошенные права</h2><ul>{rights}</ul>
        <p>Подтверждайте только подключение, которое начали сами. Разрешённые действия агент сможет выполнять без повторного входа.</p>
        <form method="post">
            <input type="hidden" name="_csrf" value="{escape(csrf)}">
            <div class="form-group">
                <label for="password">Пароль панели VKAdmin</label>
                <input type="password" id="password" name="password" autocomplete="current-password" required>
                <p role="alert">{error}</p>
            </div>
            <button type="submit" class="btn" name="decision" value="approve">Разрешить доступ</button>
            <button type="submit" class="btn" name="decision" value="deny" formnovalidate>Отмена</button>
        </form>
    </div>"""
    response = HTMLResponse(_base_html("Подключение ChatGPT", html))
    auth.set_csrf_cookie(response, csrf)
    return response


def _invalid():
    return JSONResponse({"error": "invalid_request"}, 400)


async def _client_request(request, handler, revoke=False):
    # The SDK requires client_id in the form even when Basic auth supplies it.
    if (
        request.headers.get("content-type", "").split(";")[0]
        != "application/x-www-form-urlencoded"
    ):
        return _invalid()
    form = await request.form()
    if len(form) != len(form.multi_items()):
        return _invalid()
    data = dict(form)
    if not revoke:
        if data.get("resource", RESOURCE) != RESOURCE:
            return JSONResponse({"error": "invalid_target"}, 400)
        if data.get("grant_type") == "authorization_code" and not re.fullmatch(
            r"[a-zA-Z0-9._~-]{43,128}", data.get("code_verifier", "")
        ):
            return _invalid()
    else:
        data.setdefault("client_secret", "")
    header = request.headers.get("Authorization", "")
    if header.startswith("Basic "):
        try:
            client_id, _ = (
                base64.b64decode(header[6:], validate=True).decode().split(":", 1)
            )
        except ValueError:
            return _invalid()
        data.setdefault("client_id", unquote(client_id))

    async def receive():
        return {
            "type": "http.request",
            "body": urlencode(data).encode(),
            "more_body": False,
        }

    return await handler.handle(Request(request.scope, receive))


def mount_oauth(app):
    grant = settings.MCP_CLIENTS.get(settings.MCP_LOCAL_GRANT)
    if (
        not grant
        or not settings.DASHBOARD_PASSWORD
        or settings.MCP_ISSUER
        or not ISSUER.startswith("https://")
    ):
        raise ValueError(
            "MCP_LOCAL_GRANT needs a configured grant, HTTPS and a dashboard password without an external issuer"
        )
    scopes = grant["scopes"]
    provider = OwnerProvider()
    authn = ClientAuthenticator(provider)
    registration = RegistrationHandler(
        provider,
        ClientRegistrationOptions(
            enabled=True, valid_scopes=scopes, default_scopes=scopes
        ),
    )
    authorization = AuthorizationHandler(provider)
    exchange = TokenHandler(provider, authn)
    revocation = RevocationHandler(provider, authn)

    @app.get("/.well-known/oauth-protected-resource", include_in_schema=False)
    @app.get("/.well-known/oauth-protected-resource/mcp", include_in_schema=False)
    async def resource():
        return dict(
            resource=RESOURCE,
            authorization_servers=[ISSUER],
            scopes_supported=scopes,
            bearer_methods_supported=["header"],
            resource_name="VKAdmin",
        )

    @app.get("/.well-known/oauth-authorization-server", include_in_schema=False)
    async def discovery():
        return dict(
            issuer=ISSUER,
            authorization_endpoint=ISSUER + "/authorize",
            token_endpoint=ISSUER + "/token",
            registration_endpoint=ISSUER + "/register",
            revocation_endpoint=ISSUER + "/revoke",
            scopes_supported=scopes,
            response_types_supported=["code"],
            grant_types_supported=["authorization_code", "refresh_token"],
            code_challenge_methods_supported=["S256"],
            authorization_response_iss_parameter_supported=True,
            token_endpoint_auth_methods_supported=METHODS,
        )

    registrations = deque()
    authorizations = deque()

    def limited(recent, limit):
        now = time.monotonic()
        while recent and recent[0] <= now - 60:
            recent.popleft()
        if len(recent) >= limit:
            return True
        recent.append(now)
        return False

    @app.post("/register", include_in_schema=False)
    async def register(request: Request):
        if limited(registrations, 20):
            return JSONResponse({"error": "temporarily_unavailable"}, 429)
        if len(await request.body()) > 8192:
            return _invalid()
        try:
            return await registration.handle(request)
        except (ValueError, RecursionError):
            return _invalid()

    @app.api_route("/authorize", methods=["GET", "POST"], include_in_schema=False)
    async def authorize(request: Request):
        if limited(authorizations, 60):
            return JSONResponse({"error": "temporarily_unavailable"}, 429)
        if request.method == "POST" and len(await request.body()) > 8192:
            return _invalid()
        response = await authorization.handle(request)
        location = response.headers.get("location")
        if location and location.startswith("https://chatgpt.com/"):
            response.headers["location"] = construct_redirect_uri(location, iss=ISSUER)
        return response

    app.add_api_route(
        "/oauth/approve/{ticket}",
        approve,
        methods=["GET", "POST"],
        include_in_schema=False,
    )

    @app.post("/token", include_in_schema=False)
    async def token(request: Request):
        return await _client_request(request, exchange)

    @app.post("/revoke", include_in_schema=False)
    async def revoke(request: Request):
        return await _client_request(request, revocation, True)
