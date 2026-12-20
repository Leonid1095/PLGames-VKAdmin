import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx
from core.config import settings
from core.crypto import encrypt_token
from database.service import create_group
from web import connector


async def test_connector(db, monkeypatch):
    secret = "X" * 40
    monkeypatch.setattr(
        settings,
        "MCP_CLIENTS",
        {
            "writer": {
                "groups": [91],
                "scopes": ["read", "post", "message"],
                "sha256": hashlib.sha256(secret.encode()).hexdigest(),
            }
        },
    )
    for gid in (91, 92):
        await create_group(gid, "Test", encrypt_token("fake"), 1)
    post = AsyncMock(return_value=SimpleNamespace(post_id=42))
    send = AsyncMock(return_value=12)
    monkeypatch.setattr(
        connector.vkbottle,
        "API",
        lambda token: SimpleNamespace(
            wall=SimpleNamespace(post=post), messages=SimpleNamespace(send=send)
        ),
    )
    server = connector.build_server()
    transport = httpx.ASGITransport(app=server.streamable_http_app())
    async with (
        server.session_manager.run(),
        httpx.AsyncClient(
            transport=transport,
            base_url=settings.BASE_URL,
            headers={"Accept": "application/json, text/event-stream"},
        ) as c,
    ):

        async def rpc(method="tools/list", **params):
            return await c.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            )

        async def call(name, **kwargs):
            return (await rpc("tools/call", name=name, arguments=kwargs)).json()[
                "result"
            ]

        assert (await rpc()).status_code == 401
        c.headers["Authorization"] = "Bearer " + secret
        tools = (await rpc()).json()["result"]["tools"]
        assert len(tools) == 4
        assert tools[-1]["_meta"]["openai/fileParams"] == ["photo"]
        assert set(tools[-1]["inputSchema"]["properties"]["photo"]["required"]) == {
            "download_url",
            "file_id",
        }
        assert (await call("list_groups"))["structuredContent"]["groups"] == [
            {"id": 91, "name": "Test"}
        ]
        args = {"text": "Привет", "request_id": "command-100"}
        assert (await call("publish_post", group_id=92, **args))["isError"]
        for _ in range(2):
            assert (await call("publish_post", group_id=91, **args))[
                "structuredContent"
            ]["vk_post_id"] == 42
        assert (
            await call(
                "publish_post",
                group_id=91,
                text="другой",
                request_id=args["request_id"],
            )
        )["isError"]
        failed = await call(
            "publish_post",
            group_id=91,
            text="Тест",
            request_id="command-101",
            photo={"file_id": "f", "download_url": "https://127.0.0.1/x"},
        )
        assert not failed["structuredContent"]["ok"]
        post.assert_awaited_once()
        assert (await call("send_message", group_id=91, peer_id=8, **args))[
            "structuredContent"
        ]["message_id"] == 12
        send.assert_awaited_once()


async def test_chat_photo_upload(monkeypatch):
    from io import BytesIO
    from PIL import Image

    out = BytesIO()
    Image.new("RGB", (25, 21), "red").save(out, format="PNG")
    link = "https://test.invalid/file"
    photo = connector.ChatFile(file_id="file-1", download_url=link)
    monkeypatch.setattr(
        connector,
        "safe_get",
        AsyncMock(
            return_value=httpx.Response(
                200, content=out.getvalue(), request=httpx.Request("GET", link)
            )
        ),
    )
    monkeypatch.setattr(
        connector.admin_key, "fresh_token", AsyncMock(return_value="fake")
    )
    wall = AsyncMock(return_value="photo-91_42")
    monkeypatch.setattr(connector.images, "upload_photo_to_vk", wall)
    assert await connector._attachment(None, 91, None, photo) == "photo-91_42"
    assert wall.await_args.args[2].startswith(b"\xff\xd8")
    api = SimpleNamespace(
        photos=SimpleNamespace(
            get_messages_upload_server=AsyncMock(
                return_value=SimpleNamespace(upload_url=link)
            ),
            save_messages_photo=AsyncMock(
                return_value=[SimpleNamespace(owner_id=1, id=4, access_key="key")]
            ),
        )
    )
    client = httpx.AsyncClient

    def upload(req):
        assert req.method == "POST" and b"image/jpeg" in req.content
        return httpx.Response(200, json={"server": 1, "hash": "abc", "photo": "x"})

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(upload))
    )
    assert await connector._attachment(api, 91, 5, photo) == "photo1_4_key"
    api.photos.get_messages_upload_server.assert_awaited_once_with(peer_id=5)


async def test_scoped_oauth(monkeypatch):
    from datetime import datetime, timezone, timedelta
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    issuer = "https://issuer.invalid"
    monkeypatch.setattr(settings, "MCP_ISSUER", issuer)
    monkeypatch.setattr(settings, "MCP_JWKS_URL", issuer + "/jwks")
    monkeypatch.setattr(
        settings,
        "MCP_CLIENTS",
        {"chat": {"groups": [91], "subject": "uid", "scopes": ["read", "post"]}},
    )
    verifier = connector.Verifier()
    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(
        verifier.jwks,
        "get_signing_key_from_jwt",
        lambda _: SimpleNamespace(key=signing_key.public_key()),
    )

    def token(aud=connector.RESOURCE):
        return jwt.encode(
            dict(
                iss=issuer,
                aud=aud,
                scope="read message",
                sub="uid",
                exp=datetime.now(timezone.utc) + timedelta(minutes=5),
            ),
            signing_key,
            algorithm="RS256",
        )

    assert (await verifier.verify_token(token())).scopes == ["read"]
    assert await verifier.verify_token(token("https://other.invalid")) is None
