import asyncio
import base64
import json
import sqlite3
from contextlib import AsyncExitStack, asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import OAuthClientInformationFull

from telegram_ping_mcp.config import Config
from telegram_ping_mcp.server import Runtime, create_http_app
from telegram_ping_mcp.telegram import TelegramClient

BASE_URL = "https://connector.example"
MASTER = "synthetic-master-token-for-http-tests-123456"
ALPHA = "synthetic-alpha"
BETA = "synthetic-beta"
GROUP = -100123
FILE_BYTES = b"Synthetic fixture attachment"
TOOLS = {
    "get_profile",
    "get_profiles",
    "get_messages",
    "get_attachment",
    "send_message",
    "edit_message",
}


class SyntheticTelegram:
    def __init__(self):
        self.calls = []
        self.sends = []
        self.downloads = 0
        self.edit_error_code = None
        self.file_bytes = FILE_BYTES

    def __call__(self, request):
        if "/file/" in request.url.path:
            self.downloads += 1
            self.calls.append(("download", {}))
            return httpx.Response(200, content=self.file_bytes)
        method = request.url.path.rsplit("/", 1)[-1]
        arguments = json.loads(request.content)
        self.calls.append((method, arguments))
        if method == "getMe":
            result = {"id": 123, "is_bot": True, "username": "synthetic_bot"}
        elif method == "setMyCommands":
            result = True
        elif method == "getFile":
            result = {
                "file_id": arguments["file_id"],
                "file_path": "documents/fixture.txt",
                "file_size": len(self.file_bytes),
            }
        elif method in {"sendMessage", "sendDocument"}:
            self.sends.append(arguments)
            result = {"message_id": len(self.sends), "chat": {"id": arguments["chat_id"]}}
        elif method == "editMessageText":
            if self.edit_error_code is not None:
                return httpx.Response(
                    self.edit_error_code,
                    json={
                        "ok": False,
                        "error_code": self.edit_error_code,
                        "description": "Synthetic private Telegram error body",
                    },
                )
            result = {"message_id": arguments["message_id"], "chat": {"id": arguments["chat_id"]}}
        else:
            raise AssertionError("Unexpected Telegram API method")
        return httpx.Response(200, json={"ok": True, "result": result})


def payload(result):
    assert not result.isError, result.content
    value = result.structuredContent
    value = value if value is not None else json.loads(result.content[0].text)
    return value["result"] if isinstance(value, dict) and set(value) == {"result"} else value


def update(user_id, message_id, *, group=False):
    return {
        "update_id": message_id,
        "message": {
            "message_id": message_id,
            "chat": {
                "id": GROUP if group else user_id,
                "type": "supergroup" if group else "private",
            },
            "from": {"id": user_id, "is_bot": False},
            "caption": "Synthetic fixture caption",
            "document": {
                "file_id": f"synthetic-file-{message_id}",
                "file_name": "fixture.txt",
                "mime_type": "text/plain",
                "file_size": len(FILE_BYTES),
            },
        },
    }


@asynccontextmanager
async def running_server(tmp_path, *, oauth_enabled=True):
    config = Config(
        bot_token="123:synthetic",
        auth_token=MASTER,
        database_path=tmp_path / "server.sqlite3",
        polling_enabled=False,
        allowed_group_chat_ids=frozenset({GROUP}),
        allowed_hosts=("connector.example",),
        public_mcp_url=BASE_URL + "/mcp" if oauth_enabled else "",
    )
    telegram = SyntheticTelegram()
    async with httpx.AsyncClient(transport=httpx.MockTransport(telegram)) as bot_http:
        runtime = Runtime(config, bot=TelegramClient(config.bot_token, client=bot_http))
        app = create_http_app(runtime)
        async with app.router.lifespan_context(app):
            store = runtime.service.store
            for user_key, user_id, username, display_name in (
                (ALPHA, 7001, "synthetic_alpha", "Alpha connection"),
                (BETA, 7002, None, "Beta connection"),
            ):
                link = store.create_link(user_key, display_name)
                store.consume_link(link["token"], user_id, user_id, username, user_key)
            for user_id, message_id, group in (
                (7001, 11, False),
                (7002, 12, False),
                (7001, 13, True),
            ):
                await runtime.handle_update(update(user_id, message_id, group=group))
            messages = runtime.inbox.list_messages()
            tokens = {"legacy": MASTER}
            if runtime.oauth is not None:
                client = OAuthClientInformationFull(
                    client_id="synthetic-test-client",
                    client_name="Synthetic integration fixture",
                    redirect_uris=["https://client.example/callback"],
                    token_endpoint_auth_method="none",
                    grant_types=["authorization_code", "refresh_token"],
                    response_types=["code"],
                )
                await runtime.oauth.register_client(client)
                # Seed real grants here; protocol and consent have dedicated provider tests.
                for name, user_key, user_id in (("alpha", ALPHA, 7001), ("beta", BETA, 7002)):
                    with runtime.oauth._db() as database:
                        token = runtime.oauth._issue(
                            database, client.client_id, user_key, user_id, ["telegram"]
                        )
                    tokens[name] = token.access_token
            assert len(messages) == 3
            telegram.calls.clear()
            yield SimpleNamespace(
                runtime=runtime,
                app=app,
                telegram=telegram,
                tokens=tokens,
                own=next(item for item in messages if item["chat_id"] == 7001),
                foreign=next(item for item in messages if item["chat_id"] == 7002),
                group=next(item for item in messages if item["chat_id"] == GROUP),
            )


@pytest.fixture
def server(tmp_path):
    # AnyIO lifespan scopes must enter and exit in the same test task.
    return lambda: running_server(tmp_path)


@asynccontextmanager
async def connected(fixture, name):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fixture.app),
        base_url=BASE_URL,
        headers={"Authorization": "Bearer " + fixture.tokens[name]},
    ) as http:
        async with streamable_http_client(BASE_URL + "/mcp", http_client=http) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                await session.list_tools()
                yield session


def link_count(fixture):
    with sqlite3.connect(fixture.runtime.config.database_path) as database:
        return database.execute("SELECT COUNT(*) FROM link_tokens").fetchone()[0]


async def test_oauth_profile_returns_only_connected_account_with_direct_json(server):
    async with server() as server:
        for account, user_id, label in (
            ("alpha", "7001", "@synthetic_alpha"),
            ("beta", "7002", "Beta connection"),
        ):
            async with connected(server, account) as session:
                result = await session.call_tool("get_profile", {})
                assert not result.isError
                expected = {"id": user_id, "name": label, "nickname": label}
                assert result.structuredContent == expected
                assert len(result.content) == 1
                assert result.content[0].type == "text"
                assert json.loads(result.content[0].text) == expected
        assert server.telegram.calls == []


async def test_oauth_profile_id_survives_account_label_changes(server):
    async with server() as server:
        async with connected(server, "beta") as session:
            before = await session.call_tool("get_profile", {})
            server.runtime.oauth.set_account_name(BETA, 7002, "Chosen account name")
            after = await session.call_tool("get_profile", {})
            assert payload(before)["id"] == payload(after)["id"] == "7002"
            assert payload(after) == {
                "id": "7002",
                "name": "Chosen account name",
                "nickname": "Chosen account name",
            }
        assert server.telegram.calls == []


async def test_edit_outgoing_text_scopes_target_and_deduplicates_exact_retries(server):
    async with server() as server:
        async with connected(server, "alpha") as session:
            profile = {"profile_id": "7001"}
            sent = payload(
                await session.call_tool(
                    "send_message",
                    {
                        **profile,
                        "request_id": "initial",
                        "source": "Test agent",
                        "text": "Synthetic original text",
                    },
                )
            )
            [target] = payload(
                await session.call_tool(
                    "get_messages", {**profile, "direction": "outgoing", "include_content": False}
                )
            )
            assert target["telegram_message_id"] == sent["message_id"]
            assert target["id"] != sent["message_id"]
            edit = {
                **profile,
                "message_id": target["id"],
                "request_id": "first-edit",
                "source": "Test agent",
                "text": "Synthetic revised text",
            }
            assert payload(await session.call_tool("edit_message", edit)) == {
                "status": "edited",
                "message_id": target["id"],
                "request_id": "first-edit",
                "duplicate": False,
            }
            latest = {**edit, "request_id": "second-edit", "text": "Synthetic latest text"}
            assert payload(await session.call_tool("edit_message", latest))["status"] == "edited"
            assert payload(await session.call_tool("edit_message", edit))["duplicate"] is True

            inbox = server.runtime.require_inbox()
            inbox.record_outgoing(
                server.runtime.require_service().get_user(ALPHA),
                {
                    "message_id": 50,
                    "chat": {"id": 7001},
                    "document": {"file_id": "synthetic-outgoing-file"},
                },
            )
            [file_row] = [
                item
                for item in inbox.list_messages(user_key=ALPHA, direction="outgoing")
                if item["attachment"] is not None
            ]
            for overrides in (
                {"profile_id": "7002"},
                {"message_id": server.own["id"]},
                {"message_id": server.foreign["id"]},
                {"message_id": server.group["id"]},
                {"message_id": file_row["id"]},
                {"message_id": True},
                {"text": "😀" * 2049},
                {"text": "Different text using the same request ID"},
            ):
                assert (await session.call_tool("edit_message", {**edit, **overrides})).isError

        async with connected(server, "beta") as session:
            assert (await session.call_tool("edit_message", {**edit, "profile_id": "7002"})).isError
        header = "🤖 Агент: Test agent"
        entity = {"type": "bold", "offset": 0, "length": len(header.encode("utf-16-le")) // 2}
        assert [args for method, args in server.telegram.calls if method == "editMessageText"] == [
            {
                "chat_id": 7001,
                "message_id": sent["message_id"],
                "text": f"{header}\n\n{edit['text']}",
                "entities": [entity],
            },
            {
                "chat_id": 7001,
                "message_id": sent["message_id"],
                "text": f"{header}\n\n{latest['text']}",
                "entities": [entity],
            },
        ]
        with sqlite3.connect(server.runtime.config.database_path) as database:
            assert database.execute(
                "SELECT text, caption FROM inbound_messages WHERE direction = 'outgoing'"
            ).fetchall() == [(None, None), (None, None)]
            assert edit["text"] not in "\n".join(database.iterdump())
            assert latest["text"] not in "\n".join(database.iterdump())
            assert edit["source"] not in "\n".join(database.iterdump())


@pytest.mark.parametrize(("code", "status"), [(400, "failed"), (502, "unknown")])
async def test_edit_status_is_sanitized_and_reused_after_telegram_error(server, code, status):
    async with server() as server:
        inbox = server.runtime.require_inbox()
        user = server.runtime.require_service().get_user(ALPHA)
        inbox.record_outgoing(user, {"message_id": 50, "chat": {"id": 7001}})
        [target] = inbox.list_messages(user_key=ALPHA, direction="outgoing", include_direction=True)
        server.telegram.edit_error_code = code
        async with connected(server, "alpha") as session:
            args = {
                "profile_id": "7001",
                "message_id": target["id"],
                "request_id": "edit-error",
                "source": "Test agent",
                "text": "Synthetic revised text",
            }
            first = payload(await session.call_tool("edit_message", args))
            repeat = payload(await session.call_tool("edit_message", args))
        assert first["status"] == status
        assert first["message_id"] is None
        assert "Synthetic private" not in first["error"]
        assert repeat == {**first, "duplicate": True}
        assert [method for method, _ in server.telegram.calls] == ["editMessageText"]


async def test_universal_send_runtime_keeps_private_target_reply_file_and_dedup(server):
    async with server() as server:
        async with connected(server, "alpha") as session:
            assert payload(await session.call_tool("get_profiles", {})) == [
                {"id": "7001", "name": "@synthetic_alpha", "nickname": "@synthetic_alpha"}
            ]
            assert payload(await session.call_tool("get_messages", {})) == [
                {
                    **server.own,
                    "direction": "incoming",
                    "content_source": "stored",
                    "content_available": True,
                }
            ]
            arguments = {
                "profile_id": "7001",
                "request_id": "synthetic-universal-text",
                "source": "Test agent",
                "text": "Synthetic universal text",
            }
            sent = payload(await session.call_tool("send_message", arguments))
            duplicate = payload(await session.call_tool("send_message", arguments))
            assert sent["status"] == duplicate["status"] == "sent"
            assert sent["request_id"] == duplicate["request_id"] == arguments["request_id"]
            assert duplicate["duplicate"] is True
            assert len(server.telegram.sends) == 1
            assert server.telegram.sends[-1]["chat_id"] == 7001
            reply = payload(
                await session.call_tool(
                    "send_message",
                    {
                        **arguments,
                        "request_id": "synthetic-universal-reply",
                        "message_id": server.own["id"],
                    },
                )
            )
            assert reply["status"] == "sent"
            assert server.telegram.sends[-1]["reply_parameters"] == {
                "message_id": server.own["telegram_message_id"],
                "allow_sending_without_reply": False,
            }
            attachment = payload(
                await session.call_tool(
                    "send_message",
                    {
                        **arguments,
                        "request_id": "synthetic-universal-file",
                        "message_id": server.own["id"],
                        "attachment_id": server.own["attachment"]["id"],
                    },
                )
            )
            assert attachment["status"] == "sent"
            assert len(server.telegram.sends) == 3
            assert server.telegram.sends[-1]["chat_id"] == 7001
            assert server.telegram.sends[-1]["caption"] == (
                "🤖 Агент: Test agent\n\n" + arguments["text"]
            )
            assert server.telegram.sends[-1]["document"] == "synthetic-file-11"
            assert server.telegram.downloads == 0
            for denied in (
                {"profile_id": "7002"},
                {"message_id": server.foreign["id"]},
                {"message_id": server.group["id"]},
                {"attachment_id": server.foreign["attachment"]["id"]},
                {"attachment_id": server.group["attachment"]["id"]},
            ):
                result = await session.call_tool(
                    "send_message",
                    {**arguments, "request_id": "synthetic-denied-universal", **denied},
                )
                assert result.isError
                assert "Access denied." in result.content[0].text
            assert len(server.telegram.sends) == 3


async def test_oauth_mixed_history_fetches_only_own_outgoing_and_preserves_connections(server):
    class LiveReader:
        def __init__(self):
            self.calls = []

        async def fetch_recorded(self, ids):
            return {}

        async def fetch_outgoing(self, chat_id, ids):
            self.calls.append((chat_id, ids))
            return {
                native_id: {"text": f"Synthetic sent to {chat_id}", "has_media": False}
                for native_id in ids
            }

    async with server() as fixture:
        reader = LiveReader()
        fixture.runtime.history.reader = reader
        for key, native_id in ((ALPHA, 101), (BETA, 102)):
            user = fixture.runtime.service.store.get_user(key)
            fixture.runtime.inbox.record_outgoing(
                user, {"message_id": native_id, "chat": {"id": user["chat_id"]}}
            )
        foreign = fixture.runtime.inbox.list_messages(
            BETA, direction="outgoing", include_direction=True
        )[0]
        async with connected(fixture, "alpha") as session:
            items = payload(await session.call_tool("get_messages", {"order": "oldest"}))
            assert [item["direction"] for item in items] == ["incoming", "outgoing"]
            assert items[-1]["text"] == "Synthetic sent to 7001"
            assert reader.calls == [(7001, [101])]
            assert (await session.call_tool("get_messages", {"message_id": foreign["id"]})).isError
            assert reader.calls == [(7001, [101])]
            result = payload(
                await session.call_tool(
                    "send_message",
                    {
                        "profile_id": "7001",
                        "request_id": "reply-to-outgoing",
                        "source": "Test agent",
                        "text": "Synthetic",
                        "message_id": items[-1]["id"],
                    },
                )
            )
            assert result["status"] == "sent"
            assert fixture.telegram.sends[-1]["reply_parameters"]["message_id"] == 101
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=fixture.app),
            base_url=BASE_URL,
            headers={"Authorization": "Bearer " + fixture.tokens["alpha"]},
        ) as http:
            response = await http.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/list",
                    "params": {},
                },
                headers={"Accept": "application/json, text/event-stream"},
            )
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            assert response.headers["x-accel-buffering"] == "no"


async def test_oauth_tools_reject_foreign_and_group_resources_before_side_effects(server):
    async with server() as server:
        async with AsyncExitStack() as stack:
            alpha = await stack.enter_async_context(connected(server, "alpha"))
            beta = await stack.enter_async_context(connected(server, "beta"))
            assert {tool.name for tool in (await alpha.list_tools()).tools} == TOOLS
            denied = [
                ("create_user_link", {"user_key": "blocked-third", "display_name": "Synthetic"}),
                (
                    "ping_group",
                    {
                        "chat_id": GROUP,
                        "user_keys": [ALPHA],
                        "text": "Synthetic",
                        "request_id": "group",
                    },
                ),
                ("get_user", {"user_key": BETA}),
                ("unlink_user", {"user_key": BETA}),
                (
                    "ping_user",
                    {"user_key": BETA, "text": "Synthetic", "request_id": "foreign-ping"},
                ),
                ("list_messages", {"user_key": BETA}),
                ("list_messages", {"chat_id": 7002}),
                ("list_messages", {"chat_id": GROUP}),
            ]
            for message in (server.foreign, server.group, {"id": 999999}):
                denied.extend(
                    [
                        ("get_message", {"message_id": message["id"]}),
                        ("mark_read", {"message_id": message["id"]}),
                        (
                            "reply_message",
                            {
                                "message_id": message["id"],
                                "text": "Synthetic",
                                "request_id": f"blocked-reply-{message['id']}",
                            },
                        ),
                        (
                            "reply_attachment",
                            {
                                "message_id": message["id"],
                                "request_id": f"blocked-file-{message['id']}",
                            },
                        ),
                    ]
                )
            for message in (server.foreign, server.group):
                denied.append(("get_attachment", {"attachment_id": message["attachment"]["id"]}))
            denied.append(("get_attachment", {"attachment_id": "z" * 32}))
            initial_links = link_count(server)
            for name, arguments in denied:
                result = await alpha.call_tool(name, arguments)
                assert result.isError, (name, arguments)
                expected = (
                    "operator access"
                    if name in {"create_user_link", "ping_group"}
                    else "Access denied."
                )
                assert expected in result.content[0].text
            assert server.telegram.calls == []
            assert link_count(server) == initial_links
            assert server.runtime.service.get_user(BETA) is not None
            assert not server.runtime.inbox.get_message(server.foreign["id"])["read"]
            assert not server.runtime.inbox.get_message(server.group["id"])["read"]

            own_lists = await asyncio.gather(
                alpha.call_tool("list_messages", {}), beta.call_tool("list_messages", {})
            )
            assert [item["id"] for item in payload(own_lists[0])] == [server.own["id"]]
            assert [item["id"] for item in payload(own_lists[1])] == [server.foreign["id"]]
            assert [
                item["user_key"] for item in payload(await alpha.call_tool("find_users", {}))
            ] == [ALPHA]
            assert payload(await alpha.call_tool("find_users", {"query": BETA})) == []
            assert [
                item["user_key"] for item in payload(await beta.call_tool("find_users", {}))
            ] == [BETA]
            assert (
                payload(await alpha.call_tool("get_user", {"user_key": ALPHA}))["telegram_user_id"]
                == 7001
            )
            assert (
                payload(await alpha.call_tool("get_message", {"message_id": server.own["id"]}))[
                    "id"
                ]
                == server.own["id"]
            )
            assert payload(await alpha.call_tool("mark_read", {"message_id": server.own["id"]}))[
                "read"
            ]
            assert (
                payload(
                    await alpha.call_tool(
                        "ping_user",
                        {"user_key": ALPHA, "text": "Synthetic ping", "request_id": "own-ping"},
                    )
                )["status"]
                == "sent"
            )
            assert (
                payload(
                    await alpha.call_tool(
                        "reply_message",
                        {
                            "message_id": server.own["id"],
                            "text": "Synthetic reply",
                            "request_id": "own-reply",
                        },
                    )
                )["status"]
                == "sent"
            )
            assert (
                payload(
                    await alpha.call_tool(
                        "reply_attachment",
                        {"message_id": server.own["id"], "request_id": "own-file"},
                    )
                )["status"]
                == "sent"
            )
            result = await alpha.call_tool(
                "get_attachment", {"attachment_id": server.own["attachment"]["id"]}
            )
            assert not result.isError
            resource = next(block.resource for block in result.content if block.type == "resource")
            assert base64.b64decode(resource.blob) == FILE_BYTES
            assert len(server.telegram.sends) == 3
            assert all(arguments["chat_id"] == 7001 for arguments in server.telegram.sends)


async def test_oauth_delivery_request_ids_are_independent_per_user(server):
    async with server() as server:
        async with AsyncExitStack() as stack:
            alpha = await stack.enter_async_context(connected(server, "alpha"))
            beta = await stack.enter_async_context(connected(server, "beta"))
            request_id = "synthetic-shared-request-id"
            arguments = {"text": "Synthetic shared text", "request_id": request_id}
            originals = await asyncio.gather(
                alpha.call_tool("ping_user", {**arguments, "user_key": ALPHA}),
                beta.call_tool("ping_user", {**arguments, "user_key": BETA}),
            )
            for result in originals:
                sent = payload(result)
                assert sent["status"] == "sent"
                assert sent["request_id"] == request_id
                assert not sent["duplicate"]
            assert sorted(arguments["chat_id"] for arguments in server.telegram.sends) == [
                7001,
                7002,
            ]
            repeated = await asyncio.gather(
                alpha.call_tool("ping_user", {**arguments, "user_key": ALPHA}),
                beta.call_tool("ping_user", {**arguments, "user_key": BETA}),
            )
            for original, result in zip(originals, repeated, strict=True):
                duplicate = payload(result)
                assert duplicate["status"] == "sent"
                assert duplicate["request_id"] == request_id
                assert duplicate["duplicate"]
                assert duplicate["message_id"] == payload(original)["message_id"]
            assert len(server.telegram.sends) == 2


async def test_legacy_master_retains_all_tools_and_group_access(server):
    async with server() as server:
        async with connected(server, "legacy") as session:
            result = await session.call_tool("get_profile", {})
            assert result.isError
            assert "personal OAuth connection" in result.content[0].text
            assert (
                payload(
                    await session.call_tool(
                        "create_user_link", {"user_key": "synthetic-third", "display_name": "Third"}
                    )
                )["user_key"]
                == "synthetic-third"
            )
            assert {
                item["user_key"] for item in payload(await session.call_tool("find_users", {}))
            } == {ALPHA, BETA}
            assert (
                payload(await session.call_tool("get_user", {"user_key": BETA}))["telegram_user_id"]
                == 7002
            )
            assert len(payload(await session.call_tool("list_messages", {}))) == 3
            assert (
                payload(await session.call_tool("get_message", {"message_id": server.group["id"]}))[
                    "chat_id"
                ]
                == GROUP
            )
            assert payload(
                await session.call_tool("mark_read", {"message_id": server.group["id"]})
            )["read"]
            sends = [
                ("ping_user", {"user_key": BETA, "text": "Synthetic", "request_id": "legacy-ping"}),
                (
                    "ping_group",
                    {
                        "chat_id": GROUP,
                        "user_keys": [ALPHA, BETA],
                        "text": "Synthetic",
                        "request_id": "legacy-group",
                    },
                ),
                (
                    "reply_message",
                    {
                        "message_id": server.group["id"],
                        "text": "Synthetic",
                        "request_id": "legacy-reply",
                    },
                ),
                (
                    "reply_attachment",
                    {"message_id": server.group["id"], "request_id": "legacy-file"},
                ),
            ]
            for name, arguments in sends:
                assert payload(await session.call_tool(name, arguments))["status"] == "sent"
            result = await session.call_tool(
                "get_attachment", {"attachment_id": server.foreign["attachment"]["id"]}
            )
            assert not result.isError
            assert [arguments["chat_id"] for arguments in server.telegram.sends] == [
                7002,
                GROUP,
                GROUP,
                GROUP,
            ]
            assert payload(await session.call_tool("unlink_user", {"user_key": BETA}))["unlinked"]
            assert await server.runtime.oauth.load_access_token(server.tokens["beta"]) is None


async def test_public_discovery_challenges_and_attachment_http_ownership(server):
    async with server() as server:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url=BASE_URL
        ) as http:
            metadata_path = "/.well-known/oauth-protected-resource/mcp"
            response = await http.get(metadata_path)
            assert response.status_code == 200
            assert response.json()["resource"] == BASE_URL + "/mcp"
            assert response.json()["authorization_servers"] == [BASE_URL + "/"]
            response = await http.get("/.well-known/oauth-authorization-server")
            assert response.status_code == 200
            assert response.json()["issuer"].rstrip("/") == BASE_URL
            assert (
                await http.get(metadata_path, headers={"Host": "attacker.invalid"})
            ).status_code == 421
            path = "/attachments/" + server.own["attachment"]["id"]
            for protected_path in ("/mcp", path):
                for headers in (
                    {},
                    {"Authorization": "Bearer wrong"},
                    [("Authorization", "Bearer " + MASTER), ("Authorization", "Bearer wrong")],
                ):
                    response = await http.get(protected_path, headers=headers)
                    assert response.status_code == 401
                    assert (
                        f'resource_metadata="{BASE_URL}{metadata_path}"'
                        in response.headers["www-authenticate"]
                    )
                    assert response.headers["cache-control"] == "no-store"
            for token, item in (
                (server.tokens["beta"], server.own),
                (server.tokens["alpha"], server.foreign),
                (server.tokens["alpha"], server.group),
            ):
                response = await http.get(
                    "/attachments/" + item["attachment"]["id"],
                    headers={"Authorization": "Bearer " + token},
                )
                assert response.status_code == 403
                assert response.json() == {"error": "Access denied."}
            assert server.telegram.calls == []
            for token, item in ((server.tokens["alpha"], server.own), (MASTER, server.group)):
                response = await http.get(
                    "/attachments/" + item["attachment"]["id"],
                    headers={"Authorization": "Bearer " + token},
                )
                assert response.status_code == 200
                assert response.content == FILE_BYTES
                assert response.headers["cache-control"] == "no-store"
            assert server.telegram.downloads == 2
            assert (
                await http.get(
                    path, headers={"Authorization": "Bearer " + MASTER, "Host": "attacker.invalid"}
                )
            ).status_code == 421
            server.runtime.oauth.revoke_user(ALPHA)
            response = await http.get(
                path, headers={"Authorization": "Bearer " + server.tokens["alpha"]}
            )
            assert response.status_code == 401
            assert server.telegram.downloads == 2


@pytest.mark.parametrize("indexed_size", [None, 10 * 1024 * 1024 + 1], ids=["unknown", "large"])
async def test_oauth_attachment_temporary_download_link_is_scoped_and_revocable(
    server, indexed_size
):
    async with server() as server:
        attachment_id = server.own["attachment"]["id"]
        # Exercise the index-size branch without allocating or transferring a large fixture.
        with sqlite3.connect(server.runtime.config.database_path) as database:
            database.execute(
                "UPDATE inbound_messages SET attachment_size = ? WHERE attachment_id = ?",
                (indexed_size, attachment_id),
            )
        async with connected(server, "alpha") as session:
            result = await session.call_tool("get_attachment", {"attachment_id": attachment_id})
            assert not result.isError, result.content
            assert len(result.content) == 1
            assert result.content[0].type == "text"
            metadata = json.loads(result.content[0].text)

        assert server.telegram.calls == []
        assert metadata["size"] == indexed_size
        assert metadata["download_path"] == f"/attachments/{attachment_id}"
        url = httpx.URL(metadata["download_url"])
        assert url.scheme == "https"
        assert url.host == "connector.example"
        assert url.port in {None, 443}
        assert not url.username and not url.password and not url.fragment
        assert url.path == metadata["download_path"]
        assert set(url.params) == {"download"}
        assert url.params["download"]
        assert all(token not in str(url) for token in server.tokens.values())

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url=BASE_URL
        ) as http:
            # The bearer-protected path does not become public when a link is minted.
            response = await http.get(metadata["download_path"])
            assert response.status_code == 401
            token = url.params["download"]
            tampered = url.copy_set_param(
                "download", token[:-1] + ("0" if token[-1] != "0" else "1")
            )
            for denied_url in (
                tampered,
                url.copy_with(path="/attachments/" + server.foreign["attachment"]["id"]),
                url.copy_with(path="/attachments/" + server.group["attachment"]["id"]),
            ):
                response = await http.get(denied_url)
                assert response.status_code in {401, 403}
                assert server.telegram.calls == []
                assert server.telegram.downloads == 0

            response = await http.get(url)
            assert response.status_code == 200
            assert response.content == FILE_BYTES
            assert response.headers["cache-control"] == "no-store"
            assert server.telegram.downloads == 1

            response = await http.get(
                metadata["download_path"],
                headers={"Authorization": "Bearer " + server.tokens["alpha"]},
            )
            assert response.status_code == 200
            assert response.content == FILE_BYTES
            assert server.telegram.downloads == 2

            calls_before_revoke = list(server.telegram.calls)
            server.runtime.oauth.revoke_user(ALPHA)
            response = await http.get(url)
            assert response.status_code in {401, 403}
            assert server.telegram.calls == calls_before_revoke
            assert server.telegram.downloads == 2


@pytest.mark.parametrize(
    ("size", "indexed_size"),
    [(7_000_000, 7_000_000), (10 * 1024 * 1024, 10 * 1024 * 1024), (7_000_000, 1000)],
)
async def test_large_attachment_keeps_mcp_response_small_and_downloads_all_bytes(
    server, size, indexed_size
):
    async with server() as server:
        attachment_id = server.own["attachment"]["id"]
        server.telegram.file_bytes = b"synthetic\n" * (size // 10) + b"x" * (size % 10)
        assert len(server.telegram.file_bytes) == size
        with sqlite3.connect(server.runtime.config.database_path) as database:
            database.execute(
                "UPDATE inbound_messages SET attachment_size = ?, "
                "attachment_mime_type = 'application/octet-stream' WHERE attachment_id = ?",
                (indexed_size, attachment_id),
            )

        async with connected(server, "alpha") as session:
            result = await session.call_tool("get_attachment", {"attachment_id": attachment_id})
            assert not result.isError
            assert len(result.content) == 1 and result.content[0].type == "text"
            assert len(result.model_dump_json().encode()) < 2048
            metadata = json.loads(result.content[0].text)
            assert metadata["size"] == size
            assert "download_url" in metadata
        expected_downloads = int(size != indexed_size)
        assert server.telegram.downloads == expected_downloads

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url=BASE_URL
        ) as http:
            response = await http.get(metadata["download_url"])
            assert response.status_code == 200
            assert response.content == server.telegram.file_bytes
            assert int(response.headers["content-length"]) == size
        assert server.telegram.downloads == expected_downloads + 1


async def test_oauth_unlink_own_user_revokes_only_their_grant(server):
    async with server() as server:
        async with connected(server, "alpha") as session:
            # Model a client that cached this retired tool before discovery was reduced.
            # Refreshing schemas after unlink would correctly fail with the revoked grant.
            session._tool_output_schemas["unlink_user"] = None
            assert payload(await session.call_tool("unlink_user", {"user_key": ALPHA}))["unlinked"]
        assert server.runtime.service.get_user(ALPHA) is None
        assert server.runtime.service.get_user(BETA) is not None
        assert await server.runtime.oauth.load_access_token(server.tokens["alpha"]) is None
        assert await server.runtime.oauth.load_access_token(server.tokens["beta"]) is not None
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url=BASE_URL
        ) as http:
            for path in ("/mcp", "/attachments/" + server.own["attachment"]["id"]):
                response = await http.get(
                    path, headers={"Authorization": "Bearer " + server.tokens["alpha"]}
                )
                assert response.status_code == 401
        async with connected(server, "beta") as session:
            assert [
                item["user_key"] for item in payload(await session.call_tool("find_users", {}))
            ] == [BETA]
        assert server.telegram.calls == []


async def test_without_public_url_retains_legacy_auth_without_oauth_metadata(tmp_path):
    async with running_server(tmp_path, oauth_enabled=False) as fixture:
        assert fixture.runtime.oauth is None
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=fixture.app), base_url=BASE_URL
        ) as http:
            for path in ("/mcp", "/.well-known/oauth-protected-resource/mcp"):
                response = await http.get(path)
                assert response.status_code == 401
                assert response.headers["www-authenticate"] == "Bearer"
        async with connected(fixture, "legacy") as session:
            assert len(payload(await session.call_tool("find_users", {}))) == 2
            assert len(payload(await session.call_tool("list_messages", {}))) == 3
