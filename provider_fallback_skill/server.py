"""Authenticated loopback proxy. Upstream status is known before HTTP headers."""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import time
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from .command_scope import RecentRequests, consume_local_reply, consume_scope, validate_response
from .routing import RoutingFailure

_FRAME_DEADLINE = "x-wingman-waterfall-frame-deadline-ns"


def create_app(
    router,
    bearer,
    *,
    request_limit_bytes=8 * 1024 * 1024,
    support_only=False,
    command_source=None,
):
    if (
        type(bearer) is not str
        or not bearer
        or type(request_limit_bytes) is not int
        or request_limit_bytes <= 0
    ):
        raise ValueError("Bridge bearer and positive request budget required")

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            await router.aclose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    recent = RecentRequests()

    @app.middleware("http")
    async def authenticate(request, call_next):
        if support_only:
            try:
                local = ipaddress.ip_address(request.client.host).is_loopback
            except (ValueError, AttributeError):
                local = False
            if (
                not local
                or request.headers.get("origin")
                or request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}
                or (request.method, request.url.path)
                not in {
                    ("GET", "/v1/models"),
                    ("POST", "/v1/chat/completions"),
                }
            ):
                return JSONResponse(
                    {"error": {"code": "support_local_contract_only"}}, status_code=403
                )
        supplied = request.headers.get("authorization", "")
        if not hmac.compare_digest(supplied.encode(), ("Bearer " + bearer).encode()):
            return JSONResponse({"error": {"code": "bridge_unauthorized"}}, status_code=401)
        return await call_next(request)

    @app.exception_handler(RoutingFailure)
    async def failed(_request, error):
        detail = {"code": error.code}
        if error.code == "context_budget_exceeded":
            detail["message"] = (
                "This request exceeds the selected route's configured input budget. "
                "Shorten the conversation or review that model's context and reserves. "
                "No messages were discarded or sent to this provider."
            )
        elif error.code == "reply_budget_below_thinking_budget":
            detail["message"] = "The reply limit must exceed the configured thinking budget."
        if getattr(error, "budget", None) is not None:
            detail["budget"] = error.budget
        if error.request_id:
            detail["request_id"] = error.request_id
        return JSONResponse({"error": detail}, status_code=error.status)

    @app.get("/v1/models")
    async def models():
        data = [{"id": "local-model" if support_only else "waterfall", "object": "model"}]
        routes = getattr(router, "routes", ())
        if not support_only and routes and routes[0].context_window is not None:
            # This is the real primary model, not a name invented to force Core's table.
            data.append({"id": routes[0].model, "object": "model"})
        return {"object": "list", "data": data}

    @app.get("/status")
    async def status():
        return router.status()

    @app.post("/reset")
    async def reset():
        return router.reset()

    @app.get("/providers/{route_id}/models")
    async def discover(route_id: str):
        try:
            return {"models": await router.discover_models(route_id)}
        except ValueError:
            return JSONResponse({"error": {"code": "unknown_route"}}, status_code=404)

    @app.post("/v1/chat/completions")
    async def completion(request: Request):
        return await complete(request, allow_command_scope=True)

    @app.post("/v1/vision/chat/completions")
    async def vision_completion(request: Request):
        deadline = request.headers.get(_FRAME_DEADLINE)
        try:
            local = ipaddress.ip_address(request.client.host).is_loopback
        except (ValueError, AttributeError):
            local = False
        if (
            support_only
            or not local
            or deadline is None
            or not deadline.isascii()
            or (not deadline.isdecimal() or len(deadline) > 19)
        ):
            return JSONResponse({"error": {"code": "invalid_frame_deadline"}}, status_code=400)
        frame_deadline_ns = int(deadline)
        remaining = (frame_deadline_ns - time.monotonic_ns()) / 1_000_000_000
        if remaining > 0:
            try:
                async with asyncio.timeout(min(remaining, router.timeout_seconds)):
                    result = await complete(request, frame_deadline_ns=frame_deadline_ns)
                    if time.monotonic_ns() < frame_deadline_ns:
                        return result
            except TimeoutError:
                pass
        return JSONResponse({"error": {"code": "frame_deadline_exceeded"}}, status_code=504)

    async def complete(request: Request, *, frame_deadline_ns=None, allow_command_scope=False):
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > request_limit_bytes:
                return JSONResponse({"error": {"code": "request_too_large"}}, status_code=413)
            raw.extend(chunk)
        try:
            payload = json.loads(raw, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            if type(payload) is not dict or type(payload.get("messages")) is not list:
                raise ValueError()
            if "stream" in payload and type(payload["stream"]) is not bool:
                raise ValueError()
            if frame_deadline_ns is not None and (
                payload.get("stream")
                or set(payload) & {"tools", "tool_choice", "functions", "function_call"}
            ):
                raise ValueError()
            if support_only and (
                payload.get("stream", False)
                or set(payload) & {"tools", "tool_choice", "functions", "function_call"}
                or not payload["messages"]
                or any(
                    type(m) is not dict
                    or m.get("role") not in {"system", "user"}
                    or type(m.get("content")) is not str
                    or set(m) - {"role", "content"}
                    for m in payload["messages"]
                )
            ):
                raise ValueError()
        except (ValueError, UnicodeError):
            return JSONResponse({"error": {"code": "invalid_chat_request"}}, status_code=400)
        # An opt-in skill can already have spoken the answer. Never silence a
        # command decision, a streaming caller, a visual request or Support.
        payload, replied = consume_local_reply(payload)
        command_guard = None
        if allow_command_scope and not support_only:
            payload, command_guard = consume_scope(payload, command_source)
            if replied and command_guard is None and router.role == "main":
                request_id = uuid4().hex
                return JSONResponse(
                    {
                        "id": "chatcmpl-" + request_id,
                        "object": "chat.completion",
                        "created": int(time.time()),
                        "model": "local-reply",
                        "choices": [{
                            "index": 0,
                            "message": {"role": "assistant", "content": ""},
                            "finish_reason": "stop",
                        }],
                        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                    },
                    headers={
                        "x-wingman-waterfall-request-id": request_id,
                        "x-wingman-waterfall-role": "main",
                        "x-wingman-waterfall-route": "local-reply",
                    },
                )
            if command_guard is not None and (
                payload.get("stream") or not recent.claim(command_guard)
            ):
                refusal = validate_response(b"{}", command_guard, command_source)
                return Response(refusal, status_code=200, media_type="application/json")
        if frame_deadline_ns is None:
            upstream = await router.open(payload, bridge_port=request.url.port)
        else:
            upstream = await router.open(
                payload, bridge_port=request.url.port, frame_deadline_ns=frame_deadline_ns
            )

        async def chunks():
            size = 0
            try:
                async for chunk in upstream.response.aiter_raw():
                    size += len(chunk)
                    if size > router.response_limit_bytes:
                        raise RoutingFailure(502, "upstream_response_too_large")
                    yield chunk
            finally:
                await upstream.aclose()

        headers = {
            "x-wingman-waterfall-route": upstream.route_id,
            "x-wingman-waterfall-request-id": upstream.request_id,
            "x-wingman-waterfall-role": router.role,
        }
        if frame_deadline_ns is not None:
            headers["x-wingman-waterfall-frame-deadline"] = "applied"
        for key in ("content-type", "content-encoding"):
            if key in upstream.response.headers and not command_guard:
                headers[key] = upstream.response.headers[key]
        if command_guard is not None:
            try:
                body = bytearray()
                async for chunk in upstream.response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > router.response_limit_bytes:
                        raise RoutingFailure(502, "upstream_response_too_large")
                checked = validate_response(
                    bytes(body),
                    command_guard,
                    command_source,
                    limit_bytes=router.response_limit_bytes,
                )
                return Response(
                    checked, status_code=200, headers=headers, media_type="application/json"
                )
            except (httpx.HTTPError, TimeoutError):
                return JSONResponse(
                    {"error": {"code": "upstream_transport_unknown"}}, status_code=502
                )
            finally:
                await upstream.aclose()
        if payload.get("stream"):
            # A later stream failure terminates this response; never try another model.
            return StreamingResponse(
                chunks(),
                status_code=200,
                headers=headers,
                background=BackgroundTask(upstream.aclose),
            )
        try:
            body = bytearray()
            async for chunk in chunks():
                body.extend(chunk)
            return Response(bytes(body), status_code=200, headers=headers)
        except (httpx.HTTPError, TimeoutError):
            return JSONResponse({"error": {"code": "upstream_transport_unknown"}}, status_code=502)

    return app


def create_support_app(router, *, request_limit_bytes=8 * 1024 * 1024):
    """Match Core's fixed local Support authentication without exposing Main admin."""
    if router.role != "support":
        raise ValueError("Support router required")
    return create_app(
        router,
        "not-needed",
        request_limit_bytes=request_limit_bytes,
        support_only=True,
    )
