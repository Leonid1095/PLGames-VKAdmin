import asyncio
import base64
import hashlib
import secrets
from urllib.parse import urlsplit, parse_qs

import httpx
import pytest
from fastapi import FastAPI

from core.config import settings
from web import connector

CALLBACK = "https://chatgpt.com/connector_platform_oauth_redirect"


@pytest.fixture
async def oauth(db, monkeypatch):
    monkeypatch.setattr(settings, "MCP_LOCAL_GRANT", "owner", raising=False)
    monkeypatch.setattr(
        settings,
        "MCP_CLIENTS",
        {
            "owner": {
                "groups": [91],
                "scopes": ["read", "post", "message"],
                "sha256": "0" * 64,
            }
        },
    )
    app = FastAPI()
    server = connector.mount_connector(app)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=settings.BASE_URL,
        headers={"Accept": "application/json, text/event-stream"},
    ) as client:
        client.server = server
        yield client


async def test_discovery(oauth):
    challenge = await oauth.get("/mcp")
    assert challenge.status_code == 401
    url = (
        challenge.headers["www-authenticate"]
        .split('resource_metadata="')[1]
        .split('"')[0]
    )
    resource = (await oauth.get(url)).json()
    assert resource["resource"] == connector.RESOURCE
    (issuer,) = resource["authorization_servers"]
    result = await oauth.get(
        issuer.rstrip("/") + "/.well-known/oauth-authorization-server"
    )
    assert result.status_code == 200
    meta = result.json()
    assert meta["issuer"] == issuer
    assert resource == (await oauth.get("/.well-known/oauth-protected-resource")).json()
    assert meta["code_challenge_methods_supported"] == ["S256"]
    assert meta["authorization_response_iss_parameter_supported"]
    for field in ("token_endpoint", "registration_endpoint", "authorization_endpoint"):
        assert meta[field].startswith(settings.BASE_URL + "/")
    assert set(resource["scopes_supported"]) == {"read", "post", "message"}


@pytest.mark.parametrize(
    "method", ["none", "client_secret_post", "client_secret_basic"]
)
async def test_local_oauth(oauth, method):
    bad = await oauth.post(
        "/register", json={"redirect_uris": ["https://invalid.example/cb"]}
    )
    assert bad.status_code == 400
    result = await oauth.post(
        "/register",
        json={"redirect_uris": [CALLBACK], "token_endpoint_auth_method": method},
    )
    assert result.status_code == 201
    info = result.json()
    client_id = info["client_id"]
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    req = dict(
        response_type="code",
        code_challenge_method="S256",
        code_challenge=challenge,
        client_id=client_id,
        redirect_uri=CALLBACK,
        resource=connector.RESOURCE,
        scope="read",
        state="abc",
    )
    bad = await oauth.get(
        "/authorize", params={**req, "resource": "https://other.invalid"}
    )
    assert "error=" in bad.headers["location"] and "iss=" in bad.headers["location"]
    res = await oauth.get("/authorize", params=req)
    assert res.status_code == 302
    page = await oauth.get(res.headers["location"])
    assert page.status_code == 200
    decision = {"password": settings.DASHBOARD_PASSWORD, "decision": "approve"}
    assert (await oauth.post(page.url, data=decision)).status_code == 403
    decision["_csrf"] = oauth.cookies["vkadmin_csrf"]
    redirect = await oauth.post(page.url, data=decision)
    assert redirect.status_code == 303
    callback = redirect.headers["location"]
    assert callback.startswith(CALLBACK + "?")
    params = parse_qs(urlsplit(callback).query)
    assert params["state"] == ["abc"] and params["iss"] == [settings.BASE_URL]
    assert (await oauth.post(page.url, data=decision)).status_code == 400
    auth = None
    data = {"client_id": client_id, "resource": connector.RESOURCE}
    if method == "client_secret_post":
        data["client_secret"] = info["client_secret"]
    if method == "client_secret_basic":
        auth = (data.pop("client_id"), info["client_secret"])
    code = dict(
        **data,
        grant_type="authorization_code",
        code=params["code"][0],
        code_verifier=verifier,
        redirect_uri=CALLBACK,
    )
    for k, v in (("resource", "https://other.invalid"), ("code_verifier", "x" * 64)):
        assert (
            await oauth.post("/token", auth=auth, data={**code, k: v})
        ).status_code == 400
    first, second = await asyncio.gather(
        *(oauth.post("/token", auth=auth, data=code) for _ in range(2))
    )
    assert sorted([first.status_code, second.status_code]) == [200, 400]
    token = first if first.status_code == 200 else second
    assert (await oauth.post("/token", auth=auth, data=code)).status_code == 400

    async def read(access):
        return await oauth.post(
            "/mcp",
            headers={"Authorization": "Bearer " + access},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "list_groups", "arguments": {}},
            },
        )

    async with oauth.server.session_manager.run():
        await verify_tokens(oauth, token, read, auth, data)


async def verify_tokens(oauth, token, read, auth, data):
    access = token.json()["access_token"]
    assert not (await read(access)).json()["result"]["isError"]
    assert (await connector.Verifier().verify_token(access)).scopes == ["read"]
    refresh = dict(
        **data, grant_type="refresh_token", refresh_token=token.json()["refresh_token"]
    )
    assert (
        await oauth.post("/token", auth=auth, data={**refresh, "scope": "post"})
    ).status_code == 400
    nxt = await oauth.post("/token", auth=auth, data=refresh)
    assert nxt.status_code == 200
    assert (await oauth.post("/token", auth=auth, data=refresh)).status_code == 400
    assert (await read(access)).status_code == 401
    assert (
        await oauth.post(
            "/revoke", auth=auth, data={**data, "token": nxt.json()["refresh_token"]}
        )
    ).status_code == 200
    assert (await read(nxt.json()["access_token"])).status_code == 401


async def test_consent_required(oauth):
    cb = "https://chatgpt.com/connector/oauth/test-client"
    info = (await oauth.post("/register", json={"redirect_uris": [cb]})).json()
    req = dict(
        response_type="code",
        code_challenge_method="S256",
        code_challenge="A" * 43,
        client_id=info["client_id"],
        redirect_uri=cb,
        resource=connector.RESOURCE,
        state="return",
    )
    auth = await oauth.get("/authorize", params=req)
    page = await oauth.get(auth.headers["location"])
    assert "Публиковать" in page.text and "Отправлять" in page.text
    form = {
        "decision": "approve",
        "password": "wrong",
        "_csrf": oauth.cookies["vkadmin_csrf"],
    }
    bad = await oauth.post(page.url, data=form)
    assert "Неверный пароль" in bad.text and "location" not in bad.headers
    deny = await oauth.post(page.url, data={**form, "decision": "deny"})
    loc = deny.headers["location"]
    assert loc.startswith(cb + "?")
    assert parse_qs(urlsplit(loc).query) == {
        "state": ["return"],
        "iss": [settings.BASE_URL],
        "error": ["access_denied"],
    }
    assert (await oauth.get(page.url)).status_code == 400
