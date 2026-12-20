"""One-turn checks for an explicitly selected command or a completed local reply."""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass

_MARKER_PREFIX = "[wingman-command-scope/v1"
_GUIDE_PREFIX = "[wingman-question-scope/v1"
_GUIDE = re.compile(
    r"\[wingman-question-scope/v1 ([0-9]{1,19}) ([a-z][a-z0-9_]{0,48}_(?:guide|explain)) "
    r"([0-9a-f]{64})(?: steps=([1-9][0-9]?))?\]"
)
_MARKER = re.compile(r"\[wingman-command-scope/v1 ([0-9]{1,19}) ([0-9a-f]{64}|none)\]")
_MAX_AGE_NS = 5_000_000_000
_REFUSAL = "I couldn't verify that command. Please name it."


def _json_no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _loads_strict(text):
    return json.loads(
        text,
        object_pairs_hook=_json_no_duplicates,
        parse_constant=lambda _value: (_ for _ in ()).throw(ValueError("invalid_json_number")),
    )


def _command_name(command):
    name = getattr(command, "name", None)
    return name if type(name) is str else None


def _command_actions(command):
    dump = getattr(command, "model_dump", None)
    if not callable(dump):
        return None
    try:
        data = dump(mode="json", exclude_none=True)
    except Exception:
        return None
    return data.get("actions") if type(data) is dict else None


def _eligible(command):
    if not _command_name(command) or not _command_actions(command):
        return False
    return (not getattr(command, "force_instant_activation", False)
            and not getattr(command, "is_system_command", False))


def _command_digest(user_text, name, actions):
    encoded = json.dumps(
        [user_text, name, actions],
        ensure_ascii=True,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _enum_names(payload):
    tools = payload.get("tools")
    if type(tools) is not list:
        return None
    found = []
    for tool in tools:
        if type(tool) is not dict or tool.get("type") != "function":
            continue
        function = tool.get("function")
        if type(function) is not dict or function.get("name") != "execute_command":
            continue
        schema = function.get("parameters")
        props = schema.get("properties") if type(schema) is dict else None
        command_name = props.get("command_name") if type(props) is dict else None
        enum = command_name.get("enum") if type(command_name) is dict else None
        if type(enum) is not list or any(type(value) is not str for value in enum):
            return None
        found.append((tool, enum))
    if len(found) != 1:
        return None
    return found[0]


@dataclass(frozen=True)
class CommandScope:
    command_name: str | None
    user_text: str | None
    digest: str | None
    issued_ns: int | None
    question_tool: str | None = None
    step_options: tuple[str, ...] = ()

    @property
    def permitted(self):
        return self.command_name is not None or self.question_tool is not None


class RecentRequests:
    """Consume each marked command once per listener. Keep no text or action data."""

    def __init__(self):
        self._claims = set()

    def claim(self, guard):
        # The server calls this synchronously on its one listener loop, before
        # any upstream await. An uncertain first result cannot authorize a retry.
        if not guard.permitted:
            return True
        now = time.monotonic_ns()
        self._claims = {item for item in self._claims if _fresh(item[0], now)}
        key = (guard.issued_ns, guard.digest)
        if key in self._claims or len(self._claims) >= 256 or not _fresh(key[0], now):
            return False
        self._claims.add(key)
        return True


def _fresh(issued_ns, now_ns):
    return type(issued_ns) is int and 0 <= now_ns - issued_ns <= _MAX_AGE_NS


def _resolve_target(payload, source, issued_ns, claimed_digest, now_ns):
    if claimed_digest == "none" or not _fresh(issued_ns, now_ns):
        return None, None
    messages = payload.get("messages")
    if type(messages) is not list:
        return None, None
    if (not messages or type(messages[-1]) is not dict or messages[-1].get("role") != "user"
            or type(messages[-1].get("content")) is not str):
        return None, None
    user_text = messages[-1]["content"]
    enum_pair = _enum_names(payload)
    if enum_pair is None or source is None:
        return None, user_text
    _, public_names = enum_pair
    choice = payload.get("tool_choice", "auto")
    if choice == "none" or type(choice) is dict and choice.get("type") == "none":
        return None, user_text
    choice_ok = (
        choice in {"auto", "required", "none"}
        if type(choice) is str
        else type(choice) is dict
        and choice.get("type") == "function"
        and type(choice.get("function")) is dict
        and choice["function"].get("name") == "execute_command"
    )
    if not choice_ok:
        return None, user_text
    if "functions" in payload or "function_call" in payload:
        return None, user_text
    try:
        commands = list(source.all())
    except Exception:
        return None, user_text
    names = [_command_name(command) for command in commands]
    if any(not name for name in names) or len(names) != len({n.strip().casefold() for n in names}):
        return None, user_text
    matched = []
    for command in commands:
        name = _command_name(command)
        actions = _command_actions(command)
        if (
            name in public_names
            and public_names.count(name) == 1
            and _eligible(command)
            and actions is not None
        ):
            try:
                if hmac.compare_digest(_command_digest(user_text, name, actions), claimed_digest):
                    matched.append((name, actions))
            except (TypeError, ValueError):
                return None, user_text
    if len(matched) != 1:
        return None, user_text
    name, actions = matched[0]
    try:
        current = source.get(name)
    except Exception:
        return None, user_text
    if (_command_name(current) != name or not _eligible(current)
            or _command_actions(current) != actions):
        return None, user_text
    return name, user_text


_AUDIO_PREFIX = "[wingman-local-reply/v1"
_AUDIO = re.compile(r"\[wingman-local-reply/v1 ([0-9]{1,19}) ([0-9a-f]{64})\]")


def _matches_local_reply(payload, marker, now_ns):
    """One self-contained exchange. A checksum binds the request, never grants access."""
    if (not marker or not _fresh(int(marker[1]), now_ns)
            or payload.get("stream") or payload.get("tool_choice", "auto") not in ("auto", None)
            or payload.get("response_format") or payload.get("functions")
            or payload.get("function_call")):
        return False
    messages = payload["messages"]
    if len(messages) < 4:
        return False
    user, assistant, result = messages[-3:]
    if not all(type(m) is dict for m in (user, assistant, result)):
        return False
    if (user.get("role") != "user" or assistant.get("role") != "assistant"
            or result.get("role") != "tool" or assistant.get("function_call")
            or result.get("tool_calls") or result.get("function_call")):
        return False
    calls = assistant.get("tool_calls")
    if type(calls) is not list or len(calls) != 1 or type(calls[0]) is not dict:
        return False
    call = calls[0]
    function = call.get("function")
    if call.get("type") != "function" or type(function) is not dict:
        return False
    name, call_id = function.get("name"), call.get("id")
    fields = [user.get("content"), call_id, name, result.get("content")]
    if not all(type(s) is str and 0 < len(s) <= 1024 for s in fields):
        return False
    if (call_id != result.get("tool_call_id") or result.get("name", name) != name
            or name == "execute_command"):
        return False
    body = json.dumps(fields, ensure_ascii=True, separators=(",", ":")).encode()
    return hmac.compare_digest(hashlib.sha256(body).hexdigest(), marker[2])


def consume_local_reply(payload, *, now_ns=None):
    """Remove a skill's one-turn receipt before routing, even on an invalid or old request."""
    messages = payload.get("messages")
    if type(messages) is not list:
        return payload, False
    marked = []
    changed = None
    for index, message in enumerate(messages):
        if type(message) is not dict or message.get("role") != "system":
            continue
        text = message.get("content")
        if type(text) is not str or _AUDIO_PREFIX not in text:
            continue
        if changed is None:
            changed = list(messages)
        kept = []
        for line in text.splitlines(keepends=True):
            if _AUDIO_PREFIX in line:
                marked.append(_AUDIO.fullmatch(line.rstrip("\r\n")))
            else:
                kept.append(line)
        changed[index] = dict(message, content="".join(kept))
    if changed is None:
        return payload, False
    clean = dict(payload, messages=changed)
    now = time.monotonic_ns() if now_ns is None else now_ns
    return clean, len(marked) == 1 and _matches_local_reply(clean, marked[0], now)


def _question_only(payload, original, match, now):
    """Keep one already offered guide. Never add a tool or manufacture a call."""
    issued, name, digest = int(match[1]), match[2], match[3]
    user = payload["messages"][-1]
    if (not _fresh(issued, now) or type(user) is not dict or user.get("role") != "user"
            or "function_call" in original or "functions" in original
            or payload.get("tool_choice", "auto") not in ("auto", None)
            or type(payload.get("tools")) is not list):
        return None
    text = user.get("content")
    if type(text) is not str or not 0 < len(text) <= 500:
        return None
    count = int(match[4]) if match[4] else None
    binding = [text, name] if count is None else [text, name, count]
    fields = json.dumps(binding, separators=(",", ":")).encode()
    if hashlib.sha256(fields).hexdigest() != digest:
        return None
    matches = [
        t for t in payload["tools"] if type(t) is dict and t.get("type") == "function"
        and type(t.get("function")) is dict and t["function"].get("name") == name
    ]
    if len(matches) != 1:
        return None
    tool = copy.deepcopy(matches[0])
    fn = tool["function"]
    schema = fn.get("parameters")
    if (type(schema) is not dict or schema.get("type") != "object"
            or schema.get("required") != ["question"]
            or type(schema.get("properties")) is not dict):
        return None
    field = schema["properties"].get("question")
    if type(field) is not dict or field.get("type") != "string":
        return None
    # Only narrow fields the caller already offers. A plain question cannot
    # acquire a selector, and no guide can choose an operation or command.
    options = ()
    fields = {"question": field}
    if count is not None:
        step = schema["properties"].get("step")
        if type(step) is not dict or step.get("type") != "string":
            return None
        options = tuple(str(i) for i in range(count + 1))
        if "enum" in step and (
            type(step["enum"]) is not list or any(k not in step["enum"] for k in options)
        ):
            return None
        fields["step"] = {**step, "enum": list(options)}
        schema["required"] = ["question", "step"]
        fn["description"] = (
            "Return the instruction number from this lesson. Use zero if none fits. "
            "No text replies."
        )
    else:
        fn["description"] = (
            "Return this guide request to the current lesson. Only include the original question."
        )
    schema["properties"] = fields
    schema["additionalProperties"] = False
    payload["tools"] = [tool]
    return CommandScope(None, text, digest, issued, question_tool=name, step_options=options)


def consume_scope(payload, command_source, *, now_ns=None):
    """Return (forward_payload, guard); guard is None for an unmarked request."""
    now_ns = time.monotonic_ns() if now_ns is None else now_ns
    messages = payload.get("messages")
    if type(messages) is not list:
        return payload, None
    markers = []
    cleaned = []
    for message in messages:
        if (
            type(message) is not dict
            or message.get("role") != "system"
            or type(message.get("content")) is not str
        ):
            cleaned.append(message)
            continue
        content = message["content"]
        lines = content.splitlines()
        kept = []
        for line in lines:
            if _MARKER_PREFIX in line or _GUIDE_PREFIX in line:
                markers.append(line)
            else:
                kept.append(line)
        updated = dict(message)
        updated["content"] = "\n".join(kept)
        cleaned.append(updated)
    if not markers:
        return payload, None
    guarded = dict(payload)
    guarded["messages"] = cleaned
    target = None
    user_text = None
    digest = None
    issued_ns = None
    if len(markers) == 1:
        match = _MARKER.fullmatch(markers[0])
        if match:
            issued_ns, digest = int(match.group(1)), match.group(2)
            target, user_text = _resolve_target(guarded, command_source, issued_ns, digest, now_ns)
    guarded.pop("functions", None)
    guarded.pop("function_call", None)
    if len(markers) == 1 and (guide := _GUIDE.fullmatch(markers[0])):
        scoped = _question_only(guarded, payload, guide, now_ns)
        if scoped:
            return guarded, scoped
    guard = CommandScope(target, user_text, digest, issued_ns)
    pair = _enum_names(guarded)
    narrowed_tool = None if pair is None or target is None else copy.deepcopy(pair[0])
    if narrowed_tool is not None:
        narrowed_tool["function"]["description"] = "Execute one eligible command for this turn."
        schema = narrowed_tool["function"]["parameters"]
        command_name = schema["properties"]["command_name"]
        command_name["enum"] = [target]
        command_name["description"] = "The exact command selected for this turn."
        schema["properties"] = {"command_name": command_name}
        schema["required"] = ["command_name"]
        schema["additionalProperties"] = False
        guarded["tools"] = [narrowed_tool]
    else:
        guarded.pop("tools", None)
        guarded.pop("tool_choice", None)
    return guarded, guard


def _native_state_matches(message, calls, arguments=None):
    state = message.get("wingman_native_state")
    if state is None:
        return True
    if (
        type(state) is not dict
        or set(state) != {"version", "model", "blocks"}
        or state.get("version") != 1
        or type(state.get("model")) is not str
        or type(state.get("blocks")) is not list
    ):
        return False
    uses = [
        block
        for block in state["blocks"]
        if type(block) is dict and block.get("type") == "tool_use"
    ]
    if len(uses) != len(calls):
        return False
    if not calls:
        return True
    call = calls[0]
    function = call["function"]
    try:
        return (
            uses[0].get("id") == call.get("id")
            and uses[0].get("name") == function.get("name")
            and uses[0].get("input") == arguments
        )
    except (KeyError, TypeError):
        return False


def validate_response(body, guard, command_source, *, now_ns=None, limit_bytes=8 * 1024 * 1024):
    """Return decoded JSON bytes only for safe scoped output; otherwise a text refusal."""
    now_ns = time.monotonic_ns() if now_ns is None else now_ns
    try:
        if len(body) > limit_bytes:
            raise ValueError("response_too_large")
        data = _loads_strict(body.decode("utf-8"))
        if (
            type(data) is not dict
            or type(data.get("choices")) is not list
            or len(data["choices"]) != 1
        ):
            raise ValueError("invalid_completion")
        choice = data["choices"][0]
        message = choice.get("message") if type(choice) is dict else None
        if type(message) is not dict:
            raise ValueError("invalid_message")
        if message.get("function_call") not in (None, {}, []):
            raise ValueError("legacy_function_call")
        calls = message.get("tool_calls")
        if calls is None:
            calls = []
        if type(calls) is not list:
            raise ValueError("invalid_tool_calls")
        if not calls:
            if not _native_state_matches(message, []):
                raise ValueError("hidden_native_tool_call")
            return body
        if len(calls) != 1 or not guard.permitted or not _fresh(guard.issued_ns, now_ns):
            raise ValueError("out_of_scope_call")
        call = calls[0]
        function = call.get("function") if type(call) is dict else None
        if (
            choice.get("finish_reason") != "tool_calls"
            or message.get("role") != "assistant"
            or type(call) is not dict
            or not isinstance(call.get("id"), str)
            or not call["id"].strip()
            or call.get("type") != "function"
            or type(function) is not dict
            or function.get("name") != (guard.question_tool or "execute_command")
            or type(function.get("arguments")) is not str
        ):
            raise ValueError("invalid_tool_call")
        args = _loads_strict(function["arguments"])
        if not _native_state_matches(message, calls, args):
            raise ValueError("native_state_call_mismatch")
        if guard.question_tool:
            required = {"question", "step"} if guard.step_options else {"question"}
            if (type(args) is not dict or set(args) != required
                    or type(args["question"]) is not str or not args["question"].strip()
                    or len(args["question"]) > 500):
                raise ValueError("invalid_question")
            if guard.step_options and args["step"] not in guard.step_options:
                raise ValueError("invalid_step")
            return body
        if type(args) is not dict or args != {"command_name": guard.command_name}:
            raise ValueError("wrong_command")
        commands = list(command_source.all()) if command_source is not None else []
        names = [_command_name(item) for item in commands]
        if (
            any(not name for name in names)
            or len(names) != len({n.strip().casefold() for n in names})
            or guard.command_name not in names
        ):
            raise ValueError("command_not_unique_or_available")
        current = command_source.get(guard.command_name) if command_source is not None else None
        if not _eligible(current) or _command_name(current) != guard.command_name:
            raise ValueError("stale_command")
        if (
            _command_digest(guard.user_text, guard.command_name, _command_actions(current))
            != guard.digest
        ):
            raise ValueError("changed_command")
        return body
    except Exception:
        return json.dumps(
            {
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": (
                            "Please repeat the question." if guard.question_tool else _REFUSAL
                        )},
                        "finish_reason": "stop",
                    }
                ]
            },
            separators=(",", ":"),
        ).encode("utf-8")
