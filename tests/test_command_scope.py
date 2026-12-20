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


def _step_question(count=3):
    packet = _question_payload()
    guide = packet["tools"][-1]["function"]
    guide["parameters"]["properties"]["step"] = {"type": "string"}
    text = packet["messages"][-1]["content"]
    fields = json.dumps([text, guide["name"], count], separators=(",", ":"))
    digest = hashlib.sha256(fields.encode()).hexdigest()
    packet["messages"][0]["content"] = (
        f"[wingman-question-scope/v1 100 lessons_explain {digest} steps={count}]"
    )
    return packet


def test_a_numbered_lesson_only_selects_one_of_its_existing_replies():
    from copy import deepcopy

    payload = _step_question()
    saved = deepcopy(payload)
    offered, guard = consume_scope(payload, None, now_ns=101)
    assert payload == saved and guard.command_name is None
    assert guard.step_options == ("0", "1", "2", "3")
    tool, = offered["tools"]
    shape = tool["function"]["parameters"]
    assert list(shape["properties"]) == shape["required"] == ["question", "step"]
    assert shape["properties"]["step"]["enum"] == list(guard.step_options)
    assert not shape["additionalProperties"]
    assert "scope/v1" not in offered["messages"][0]["content"]

    def accepted(args):
        call = {"id": "one", "type": "function",
                "function": {"name": "lessons_explain", "arguments": json.dumps(args)}}
        message = {"role": "assistant", "tool_calls": [call]}
        body = json.dumps({"choices": [{"finish_reason": "tool_calls", "message": message}]})
        checked = json.loads(validate_response(body.encode(), guard, None, now_ns=102))
        return checked["choices"][0]["message"] == message

    assert accepted(dict(question="What comes after that?", step="2"))
    assert accepted(dict(question="Which step?", step="0"))
    for field in (None, 1, True, [], {}, "4", "", "do_it", "01", "１", "-1", "2 "):
        assert not accepted(dict(question="What comes after that?", step=field))
    assert not accepted(dict(question="Which step?"))
    assert not accepted(dict(question="Which step?", step="1", operation="done"))
    assert not accepted(dict(question="Which step?", step="1", command_name="read_status"))


def test_step_selection_cannot_add_a_field_or_expand_the_offered_choices():
    from copy import deepcopy

    original = _step_question()
    for case in ("changed", "missing", "wrong_type", "smaller", "no_guide",
                 "wrong_question", "zero", "large"):
        payload = deepcopy(original)
        props = payload["tools"][-1]["function"]["parameters"]["properties"]
        if case == "changed":
            prompt = payload["messages"][0]
            prompt["content"] = prompt["content"].replace("steps=3", "steps=4")
        if case == "missing":
            del props["step"]
        if case == "wrong_type":
            props["step"] = {"type": "integer"}
        if case == "smaller":
            props["step"]["enum"] = ["0", "1"]
        if case == "no_guide":
            payload["tools"].pop()
        if case == "wrong_question":
            payload["messages"][-1]["content"] = "Press the switch."
        if case == "zero":
            payload = _step_question(0)
        if case == "large":
            payload = _step_question(100)
        forwarded, guard = consume_scope(payload, None, now_ns=101)
        assert not guard.permitted and not forwarded.get("tools")
        assert "question-scope" not in forwarded["messages"][0]["content"]


def _question_payload(text="Go back to the last step.", name="lessons_explain"):
    digest = hashlib.sha256(json.dumps([text, name], separators=(",", ":")).encode()).hexdigest()
    payload = _payload(f"[wingman-question-scope/v1 100 {name} {digest}]")
    payload["messages"][-1]["content"] = text
    payload["tools"].append({
        "type": "function",
        "function": {
            "name": name,
            "parameters": {
                "type": "object",
                "properties": {"question": {"type": "string"}, "intent": {"type": "string"}},
                "required": ["question"],
            },
        },
    })
    return payload


def test_a_question_can_only_narrow_a_current_menu_to_one_offered_guide():
    from copy import deepcopy

    original = _question_payload()
    saved = deepcopy(original)
    forwarded, guard = consume_scope(original, None, now_ns=101)
    assert original == saved
    assert guard.permitted and guard.question_tool == "lessons_explain"
    assert guard.command_name is None
    assert "question-scope" not in forwarded["messages"][0]["content"]
    guide, = forwarded["tools"]
    assert guide["function"]["name"] == guard.question_tool
    schema = guide["function"]["parameters"]
    assert list(schema["properties"]) == schema["required"] == ["question"]
    assert schema["additionalProperties"] is False

    def assert_text_only(payload, now=101):
        forwarded, guard = consume_scope(payload, None, now_ns=now)
        assert guard and not guard.permitted
        assert "tools" not in forwarded and "tool_choice" not in forwarded
        assert "question-scope" not in forwarded["messages"][0]["content"]

    for change in ("ambiguous", "missing", "extra", "replaced", "wrong_role", "older", "mixed"):
        bad = deepcopy(original)
        if change == "ambiguous":
            bad["tools"].append(bad["tools"][-1])
        if change == "missing":
            bad["tools"].pop()
        if change == "extra":
            bad["tools"][-1]["function"]["parameters"]["required"].append("intent")
        if change == "replaced":
            bad["messages"][-1]["content"] = "Start the engines."
        if change == "wrong_role":
            bad["messages"][-1]["role"] = "assistant"
        if change == "older":
            bad["messages"].append({"role": "tool", "content": "handled"})
        if change == "mixed":
            bad["messages"][0]["content"] += "\n" + _marker("Read it.", Command())
        assert_text_only(bad)
    assert_text_only(_question_payload(name="execute_command"))
    assert_text_only(dict(original, tool_choice="none"))
    assert_text_only(dict(original, functions=[]))
    assert_text_only(original, 5_000_000_101)
    assert_text_only(original, 99)


def test_reject_commands_extra_rounds_and_hidden_calls_in_place_of_guide_questions():
    from copy import deepcopy

    _, guard = consume_scope(_question_payload(), None, now_ns=101)
    args = {"question": "Go back to the last step."}
    proposal = {
        "id": "c1", "type": "function",
        "function": {"name": "lessons_explain", "arguments": json.dumps(args)},
    }
    msg = {"role": "assistant", "tool_calls": [proposal]}

    def checked(message, now=101):
        data = {"choices": [{"message": message, "finish_reason": "tool_calls"}]}
        body = json.dumps(data).encode()
        parsed = json.loads(validate_response(body, guard, None, now_ns=now))
        return parsed["choices"][0]["message"]

    assert checked(msg) == msg
    for name, params in [
        ("execute_command", args),
        ("lessons_explain", {"question": "Hello", "intent": "do_it"}),
        ("lessons_explain", {"question": "  "}),
        ("lessons_explain", {"question": False}),
        ("lessons_explain", {"question": "x" * 501}),
    ]:
        bad = deepcopy(msg)
        bad["tool_calls"][0]["function"].update(name=name, arguments=json.dumps(params))
        assert "tool_calls" not in checked(bad)
    assert "tool_calls" not in checked(dict(msg, tool_calls=[proposal, proposal]))
    assert "tool_calls" not in checked(msg, now=5_000_000_101)
    native = {"type": "tool_use", "id": "c1", "name": "lessons_explain", "input": args}
    state = {"version": 1, "model": "native", "blocks": [native]}
    assert checked(dict(msg, wingman_native_state=state))["tool_calls"] == [proposal]
    native["name"] = "other_guide"
    assert "tool_calls" not in checked(dict(msg, wingman_native_state=state))


def _spoken_report(issued):
    text = "Give me the reading."
    result = {"role": "tool", "content": "Played on this device.",
              "tool_call_id": "talk-1", "name": "local_report"}
    serialized = json.dumps(
        [text, result["tool_call_id"], result["name"], result["content"]],
        separators=(",", ":"),
    ).encode()
    digest = hashlib.sha256(serialized).hexdigest()
    return {
        "messages": [
            {"role": "system",
             "content": f"Start.\n[wingman-local-reply/v1 {issued} {digest}]\nEnd."},
            {"role": "user", "content": text},
            {"role": "assistant", "tool_calls": [{
                "id": "talk-1", "type": "function",
                "function": {"name": "local_report", "arguments": "{}"},
            }]},
            result,
        ],
        "tools": [_tool()],
    }


def test_finish_only_matches_the_current_single_result_and_removes_private_marker():
    from copy import deepcopy

    from provider_fallback_skill.command_scope import consume_local_reply

    now = 10_000_000_000
    original = _spoken_report(now)
    unchanged = deepcopy(original)
    clean, finished = consume_local_reply(original, now_ns=now)
    assert finished and clean["messages"][0]["content"] == "Start.\nEnd."
    assert original == unchanged
    clean["messages"][0]["content"] = "Plain reference"
    assert consume_local_reply(clean, now_ns=now) == (clean, False)
    for invalid in (
        lambda p: p["messages"][1].update(content="A different question"),
        lambda p: p["messages"][2]["tool_calls"][0].update(id="wrong"),
        lambda p: p["messages"][2]["tool_calls"][0]["function"].update(name="execute_command"),
        lambda p: p["messages"][2]["tool_calls"].append({"id": "other"}),
        lambda p: p["messages"][2].update(function_call={"name": "other"}),
        lambda p: p["messages"][3].update(tool_call_id="other"),
        lambda p: p["messages"][3].update(name="not_the_tool"),
        lambda p: p["messages"][3].update(content="No speaker available."),
        lambda p: p["messages"].append({"role": "user", "content": "Now what?"}),
        lambda p: p["messages"].insert(1, p["messages"][0]),
        lambda p: p.update(stream=True),
        lambda p: p.update(tool_choice="required"),
        lambda p: p.update(response_format={"type": "json_object"}),
    ):
        request = deepcopy(original)
        invalid(request)
        clean, finished = consume_local_reply(request, now_ns=now)
        assert not finished and "wingman-local-reply" not in json.dumps(clean)
    assert not consume_local_reply(original, now_ns=now - 1)[1]
    assert not consume_local_reply(original, now_ns=now + 5_000_000_001)[1]
    # A user or a tool cannot invoke this by quoting a marker in its own text.
    original["messages"][0]["role"] = "user"
    assert consume_local_reply(original, now_ns=now) == (original, False)


def test_authenticated_completed_audio_turn_ends_without_any_provider_or_tool_call():
    import time

    async def run():
        requests = []

        def handler(request):
            requests.append(json.loads(request.content))
            return httpx.Response(
                200, stream=httpx.ByteStream(b'{"choices":[{"message":{"content":"normal"}}]}'),
                headers={"content-type": "application/json"},
            )

        router = ProviderWaterfall(
            (RouteSpec("primary", "https://provider.invalid/v1/chat/completions", "fixture"),),
            None,
            client_factory=lambda **kwargs: httpx.AsyncClient(
                transport=httpx.MockTransport(handler), **kwargs
            ),
        )
        app = create_app(router, "test")
        path = "/v1/chat/completions"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1",
        ) as client:
            payload = _spoken_report(time.monotonic_ns())
            assert (await client.post(path, json=payload)).status_code == 401
            client.headers["authorization"] = "Bearer test"
            response = await client.post(path, json=payload)
            assert response.status_code == 200
            assert response.headers["x-wingman-waterfall-route"] == "local-reply"
            data = response.json()
            assert data["choices"] == [{
                "index": 0, "finish_reason": "stop",
                "message": {"role": "assistant", "content": ""},
            }]
            assert data["usage"]["total_tokens"] == 0 and not requests
            payload["messages"][-1]["content"] = "I could not play the reply."
            normal = await client.post(path, json=payload)
            assert normal.headers["x-wingman-waterfall-route"] == "primary"
            assert len(requests) == 1 and "wingman-local-reply" not in json.dumps(requests)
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
