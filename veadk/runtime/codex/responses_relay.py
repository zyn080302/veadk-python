"""Bounded Responses forwarding; Codex retains its native tool loop and SSE.

This relay does not execute tools, synthesize model responses or retry calls.
Only an active invocation can use its session-scoped capability. Credentials
and route capabilities stay in process memory and are never logged.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import secrets
import socket
import weakref
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx
import anyio
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

_MAX_BYTES = 16 * 1024 * 1024
_REQUEST_SECONDS = 60.0
_FINALIZATION_INSTRUCTION = (
    "The investigation window has ended. Do not request or execute further tools. "
    "Answer the current question using only the available authorized evidence. "
    "Keep observations, hypotheses, failed or unperformed queries and specific "
    "missing evidence separate. Do not claim the investigation is complete "
    "or use an internal timeout notice instead of an answer."
)


@dataclass(repr=False)
class RelayTurn:
    api_base: str
    api_key: str
    headers: dict[str, str] | None
    body: dict[str, Any]
    deadline: float
    on_model_call: Callable[[], None]
    allowed_tools: frozenset[str] | None = None
    query_deadline: float | None = None
    finalization_required: Callable[[], bool] | None = None
    tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    error: Exception | None = None


class ResponsesRelay:
    def __init__(self) -> None:
        self._secret = secrets.token_bytes(32)
        self._turns: dict[str, RelayTurn] = {}
        self.url = ""
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task[Any] | None = None
        self._socket: socket.socket | None = None
        self.app = FastAPI()
        self.app.post("/v1/responses")(self.responses)

    def token(self, identity: tuple[Any, ...], api_base: str, api_key: str) -> str:
        value = json.dumps(
            [identity, api_base, api_key], separators=(",", ":")
        ).encode()
        return hmac.new(self._secret, value, hashlib.sha256).hexdigest()

    def register(self, token: str, turn: RelayTurn) -> None:
        if token in self._turns:
            raise RuntimeError("a model relay invocation is already active")
        self._turns[token] = turn

    async def close_turn(self, token: str) -> None:
        turn = self._turns.pop(token, None)
        if turn:
            for task in list(turn.tasks):
                task.cancel()
            if turn.tasks:
                await asyncio.wait(turn.tasks, timeout=5)

    async def responses(self, request: Request) -> Any:
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        turn = self._turns.get(token)
        if turn is None:
            return JSONResponse(
                {"error": {"message": "inactive invocation"}}, status_code=401
            )
        now = asyncio.get_running_loop().time()
        deadline = min(turn.deadline, now + _REQUEST_SECONDS)
        if deadline <= now:
            return JSONResponse(
                {"error": {"message": "invocation deadline reached"}}, status_code=408
            )
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                min(_REQUEST_SECONDS, deadline - now), connect=min(10, deadline - now)
            ),
            follow_redirects=False,
            trust_env=False,
        )
        response = None
        task = asyncio.current_task()
        assert task is not None
        turn.tasks.add(task)
        try:
            with anyio.fail_after(max(0, deadline - asyncio.get_running_loop().time())):
                raw = bytearray()
                async for chunk in request.stream():
                    raw.extend(chunk)
                    if len(raw) > _MAX_BYTES:
                        return JSONResponse(
                            {"error": {"message": "request too large"}}, status_code=413
                        )
                body = json.loads(raw)
                if not isinstance(body, dict):
                    return JSONResponse(
                        {"error": {"message": "invalid request"}}, status_code=400
                    )
                body.update(turn.body)
                # An explicit per-turn thinking switch takes precedence over
                # the native client's default reasoning effort. Ark rejects
                # this combination before generation; do not retry it.
                if body.get("thinking") == {"type": "disabled"}:
                    body.pop("reasoning", None)
                if turn.allowed_tools is not None:
                    body["tools"] = _controlled_tools(
                        body.get("tools", []), turn.allowed_tools
                    )
                # Charge the shared ADK counter before deciding whether this
                # is its last legal request. No await separates charge, policy
                # selection and send; retries cannot regain the allowance.
                turn.on_model_call()
                if (
                    turn.query_deadline is not None
                    and asyncio.get_running_loop().time() >= turn.query_deadline
                ) or (
                    turn.finalization_required is not None
                    and turn.finalization_required()
                ):
                    body["tools"] = []
                    body["tool_choice"] = "none"
                    instructions = body.get("instructions") or ""
                    if not isinstance(instructions, str):
                        raise ValueError("instructions must be text")
                    body["instructions"] = (
                        instructions + "\n\n" + _FINALIZATION_INSTRUCTION
                    )
                headers = {
                    k: v
                    for k, v in (turn.headers or {}).items()
                    if k.lower()
                    not in {"authorization", "x-session-id", "host", "content-length"}
                }
                headers["authorization"] = "Bearer " + turn.api_key
                response = await client.send(
                    client.build_request(
                        "POST",
                        turn.api_base.rstrip("/").removesuffix("/responses")
                        + "/responses",
                        headers=headers,
                        json=body,
                    ),
                    stream=True,
                )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            turn.error = error
            return JSONResponse(
                {"error": {"message": "model request failed"}}, status_code=502
            )
        finally:
            turn.tasks.discard(task)
            if response is None:
                await client.aclose()

        async def stream():
            task = asyncio.current_task()
            assert task is not None
            turn.tasks.add(task)
            size = 0
            try:
                with anyio.fail_after(
                    max(0, deadline - asyncio.get_running_loop().time())
                ):
                    # Unregistration between HTTP headers and stream startup
                    # must not hand data to a later invocation.
                    if self._turns.get(token) is not turn:
                        return
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > _MAX_BYTES:
                            raise ValueError("model response exceeds relay byte limit")
                        yield chunk
            except asyncio.CancelledError:
                raise
            except Exception as error:
                turn.error = error
                raise
            finally:
                await response.aclose()
                await client.aclose()
                turn.tasks.discard(task)

        return StreamingResponse(
            stream(),
            status_code=response.status_code,
            media_type=response.headers.get("content-type", "application/json"),
        )

    async def start(self) -> None:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        sock.setblocking(False)
        self._socket = sock
        self.url = f"http://127.0.0.1:{sock.getsockname()[1]}/v1"
        self._server = uvicorn.Server(
            uvicorn.Config(
                self.app,
                log_level="critical",
                access_log=False,
                lifespan="off",
                timeout_graceful_shutdown=2,
            )
        )
        self._server.install_signal_handlers = lambda: None
        self._task = asyncio.create_task(self._server.serve(sockets=[sock]))
        try:
            with anyio.fail_after(10):
                while not self._server.started:
                    if self._task.done():
                        self._task.result()
                        raise RuntimeError("model relay failed to start")
                    await asyncio.sleep(0.01)
        except BaseException:
            await self.stop()
            raise

    async def stop(self) -> None:
        for token in list(self._turns):
            await self.close_turn(token)
        if self._server:
            self._server.should_exit = True
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=5)
            except (TimeoutError, asyncio.CancelledError):
                self._task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._task
        if self._socket:
            self._socket.close()


_RELAYS: weakref.WeakKeyDictionary[Any, ResponsesRelay] = weakref.WeakKeyDictionary()
_LOCKS: weakref.WeakKeyDictionary[Any, asyncio.Lock] = weakref.WeakKeyDictionary()


def _controlled_tools(
    tools: list[dict[str, Any]], allowed: frozenset[str]
) -> list[dict[str, Any]]:
    """Expose only the current VeADK MCP catalog, including legacy wire names.

    Codex adds resource discovery tools even to an MCP server advertising only
    tools. They are unnecessary here: the bridge has no resource handlers.
    The bridge independently enforces invocation identity and execution rights.
    """
    selected = []
    for tool in tools:
        if tool.get("type") == "namespace":
            if tool.get("name") != "mcp__veadk":
                continue
            children = [
                item
                for item in tool.get("tools", [])
                if item.get("type") == "function" and item.get("name") in allowed
            ]
            if children:
                selected.append({**tool, "tools": children})
        elif tool.get("type") == "function":
            name = tool.get("name", "")
            if name in allowed or (
                name.startswith("mcp__veadk__")
                and name.removeprefix("mcp__veadk__") in allowed
            ):
                selected.append(tool)
    return selected


async def get_relay() -> ResponsesRelay:
    loop = asyncio.get_running_loop()
    lock = _LOCKS.setdefault(loop, asyncio.Lock())
    async with lock:
        if loop not in _RELAYS:
            relay = ResponsesRelay()
            await relay.start()
            _RELAYS[loop] = relay
        return _RELAYS[loop]


async def shutdown_relay() -> None:
    relay = _RELAYS.pop(asyncio.get_running_loop(), None)
    if relay:
        await relay.stop()
