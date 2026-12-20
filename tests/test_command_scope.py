import asyncio
import hashlib
import json

import httpx
from provider_fallback_skill.command_scope import consume_scope, validate_response
from provider_fallback_skill.routing import ProviderWaterfall, RouteSpec
from provider_fallback_skill.server import create_app


class Command:
    def __init__(self, name="read_status", actions=None, **flags):
        self.name = name
        self.actions = actions or [{"kind": "read", "target": "status"}]
        for key, value in flags.items():
            setattr(self, key, value)

    def model_dump(self, *, mode, exclude_none):
        assert mode == "json" and exclude_none is True
        return {"name": self.name, "actions": self.actions}


class CommandSource:
    def __init__(self, commands):
        self.commands = commands

    def all(self):
        return tuple(self.commands)

    def get(self, name):
        return next((command for command in self.commands if command.name == name), None)


def _tool(names=("read_status", "send_message")):
    return {
        "type": "function",
        "function": {
            "name": "execute_command",
            "description": "Long shared command catalogue",
            "parameters": {
                "type": "object",
                "properties": {"command_name": {"type": "string", "enum": list(names)}},
                "required": ["command_name"],
            },
        },
    }


def _marker(user_text, command, *, issued_ns=100_000_000_000):
    body = json.dumps(
        [user_text, command.name, command.actions],
        ensure_ascii=True,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    digest = hashlib.sha256(body).hexdigest()
    return f"[wingman-command-scope/v1 {issued_ns} {digest}]"


def _payload(marker, *, choice="auto"):
    return {
        "messages": [
            {"role": "system", "content": "Use the normal response rules.\n" + marker},
            {"role": "user", "content": "Read the current status."},
        ],
        "tools": [_tool()],
        "tool_choice": choice,
    }


def test_scope_consumes_marker_narrows_tools_and_rechecks_one_exact_proposal():
    command = Command()
    source = CommandSource([command, Command("send_message")])
    payload = _payload(_marker("Read the current status.", command))
    forwarded, guard = consume_scope(payload, source, now_ns=104_000_000_000)
    assert "wingman-command-scope" not in forwarded["messages"][0]["content"]
    assert [tool["function"]["name"] for tool in forwarded["tools"]] == ["execute_command"]
    assert forwarded["tools"][0]["function"]["parameters"]["properties"]["command_name"][
        "enum"
    ] == ["read_status"]
    assert forwarded["tool_choice"] == "auto"
    reply = json.dumps(
        {
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "type": "function", "id": "test-1",
                                "function": {
                                    "name": "execute_command",
                                    "arguments": '{"command_name":"read_status"}',
                                },
                            }
                        ],
                    }
                }
            ]
        }
    ).encode()
    assert validate_response(reply, guard, source, now_ns=104_500_000_000) == reply
    original = payload["tools"][0]["function"]["parameters"]["properties"]["command_name"]
    assert original["enum"] == ["read_status", "send_message"]
    for flag in ("force_instant_activation", "is_system_command"):
        setattr(command, flag, True)
        assert not consume_scope(payload, source, now_ns=104_000_000_000)[1].permitted
        assert b"tool_calls" not in validate_response(reply, guard, source, now_ns=104_500_000_000)
        setattr(command, flag, False)
    for broken in (
        reply.replace(b'"tool_calls",', b'"length",'),
        reply.replace(b'"test-1"', b'""'),
    ):
        assert b"tool_calls" not in validate_response(broken, guard, source, now_ns=104_500_000_000)
    no_choice = _payload(_marker("Read the current status.", command))
    no_choice.pop("tool_choice")
    forwarded, _guard = consume_scope(no_choice, source, now_ns=104_000_000_000)
    assert "tool_choice" not in forwarded
    other_choice = _payload(
        _marker("Read the current status.", command),
        choice={"type": "function", "function": {"name": "other_tool"}},
    )
    forwarded, _guard = consume_scope(other_choice, source, now_ns=104_000_000_000)
    assert "tools" not in forwarded and "tool_choice" not in forwarded
    legacy = _payload(_marker("Read the current status.", command))
    legacy["functions"] = [{"name": "other_tool"}]
    forwarded, _guard = consume_scope(legacy, source, now_ns=104_000_000_000)
    assert "tools" not in forwarded and "functions" not in forwarded


def test_scope_denies_stale_duplicate_malformed_and_changed_proposals():
    command = Command()
    source = CommandSource([command])
    marker = _marker("Read the current status.", command)
    payload = _payload(marker)
    forwarded, guard = consume_scope(payload, source, now_ns=106_000_000_000)
    assert "tools" not in forwarded and "tool_choice" not in forwarded
    assert (
        validate_response(b"{}", guard, source, now_ns=106_000_000_000).find(
            b"I couldn't verify that command"
        )
        >= 0
    )

    forwarded, guard = consume_scope(_payload(marker), source, now_ns=104_000_000_000)
    bad_replies = [
        b'{"choices":[{"message":{"function_call":{"name":"execute_command"}}}]}',
        b'{"choices":[{"message":{"tool_calls":[{},{}]}}]}',
        b'{"choices":[{"message":{"tool_calls":[{"type":"function","function":{"name":"execute_command","arguments":"{\\"command_name\\":\\"other\\"}"}}]}}]}',
        b'{"choices":[{"message":{"tool_calls":[{"type":"function","function":{"name":"execute_command","arguments":"{\\"command_name\\":\\"read_status\\",\\"command_name\\":\\"send_message\\"}"}}]}}]}',
    ]
    for reply in bad_replies:
        checked = validate_response(reply, guard, source, now_ns=104_500_000_000)
        assert b"I couldn't verify that command" in checked
        assert b"tool_calls" not in checked and b"function_call" not in checked
    assert validate_response(
        b'{"choices":[{"message":{"tool_calls":null,"content":"safe"}}]}',
        guard,
        source,
        now_ns=104_500_000_000,
    ).endswith(b'"safe"}}]}')
    command.actions.append({"kind": "write", "target": "unknown"})
    checked = validate_response(bad_replies[0], guard, source, now_ns=104_500_000_000)
    assert b"I couldn't verify that command" in checked


def test_unmarked_request_is_unchanged_through_main_and_marker_is_not_in_vision():
    async def run():
        sent = []
        response = b'{"choices":[{"message":{"role":"assistant","content":"ordinary"}}]}'

        def handler(request):
            sent.append(json.loads(request.content))
            return httpx.Response(
                200,
                stream=httpx.ByteStream(response),
                headers={"content-type": "application/json"},
            )

        router = ProviderWaterfall(
            (RouteSpec("primary", "https://provider.invalid/v1/chat/completions", "fixture"),),
            None,
            client_factory=lambda **kwargs: httpx.AsyncClient(
                transport=httpx.MockTransport(handler), **kwargs
            ),
        )
        app = create_app(router, "test", command_source=CommandSource([Command()]))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://local",
            headers={"authorization": "Bearer test"},
        ) as client:
            ordinary = {"messages": [{"role": "user", "content": "hello"}], "temperature": 0.2}
            result = await client.post("/v1/chat/completions", json=ordinary)
            assert result.content == response
            assert sent[0]["messages"] == ordinary["messages"]
            assert sent[0]["temperature"] == ordinary["temperature"]
        await router.aclose()

    asyncio.run(run())


def test_one_marked_request_yields_at_most_one_command_and_never_forwards_local_proof():
    import gzip
    import time

    async def run():
        command = Command()
        calls = []
        choice = {"type": "function", "id": "call-1", "function": {
            "name": "execute_command",
            "arguments": '{"command_name":"read_status"}',
        }}
        result = json.dumps({"choices": [{
            "finish_reason": "tool_calls",
            "message": {"role": "assistant", "tool_calls": [choice]},
        }]}).encode()

        def handler(request):
            forwarded = json.loads(request.content)
            calls.append(forwarded)
            assert "wingman-command-scope" not in str(forwarded)
            assert "send_message" not in str(forwarded)
            return httpx.Response(200, stream=httpx.ByteStream(gzip.compress(result)),
                                  headers={"content-encoding": "gzip"})

        router = ProviderWaterfall(
            (RouteSpec("primary", "https://provider.invalid/v1/chat/completions", "fixture"),),
            None,
            client_factory=lambda **kwargs: httpx.AsyncClient(
                transport=httpx.MockTransport(handler), **kwargs
            ),
        )
        app = create_app(router, "test", command_source=CommandSource([command]))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local",
            headers={"authorization": "Bearer test"}
        ) as client:
            marker = _marker("Read the current status.", command, issued_ns=time.monotonic_ns())
            request = _payload(marker)
            a, b = await asyncio.gather(*(
                client.post("/v1/chat/completions", json=request) for _ in range(2)
            ))
            assert sum(r.json()["choices"][0]["message"].get("tool_calls") == [choice]
                       for r in (a, b)) == 1
            assert len(calls) == 1
            assert all("content-encoding" not in r.headers for r in (a, b))
            inactive = _payload(marker, choice="none")
            # No tools should be offered, even if the provider tries one.
            denied = await client.post("/v1/chat/completions", json=inactive)
            assert "tool_calls" not in denied.json()["choices"][0]["message"]
            assert "tools" not in calls[-1] and "tool_choice" not in calls[-1]
        await router.aclose()

    asyncio.run(run())
