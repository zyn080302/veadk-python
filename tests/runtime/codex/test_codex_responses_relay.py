"""Real HTTP forwarding, incremental SSE, deadline and capability isolation."""

import asyncio
from contextlib import asynccontextmanager

import httpx
import pytest
from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse

from veadk.runtime.codex.responses_relay import RelayTurn, ResponsesRelay


@asynccontextmanager
async def servers(handler):
    backend = ResponsesRelay()
    backend.app.router.routes.clear()
    backend.app.post("/v1/responses")(handler)
    relay = ResponsesRelay()
    await backend.start()
    await relay.start()
    try:
        yield backend, relay
    finally:
        await relay.stop()
        await backend.stop()


def turn(backend, **kwargs):
    values = dict(
        api_base=backend.url,
        api_key="synthetic-provider-key",
        headers={"X-Session-Id": "must-not-forward"},
        body={"max_output_tokens": 256, "temperature": 0.2},
        deadline=asyncio.get_running_loop().time() + 5,
        on_model_call=lambda: None,
    )
    values.update(kwargs)
    return RelayTurn(**values)


@pytest.mark.asyncio
async def test_query_deadline_removes_tools_but_preserves_finalization_request():
    seen = []

    async def provider(request: Request):
        seen.append(await request.json())
        return JSONResponse({"output": "CPU increased; the cause remains unknown."})

    async with servers(provider) as (backend, relay):
        state = turn(backend, allowed_tools=frozenset({"lookup"}))
        # Setting the policy after construction also reproduces the missing
        # enforcement on the pre-reserve candidate, without a constructor error.
        state.query_deadline = asyncio.get_running_loop().time() - 1
        relay.register("reserve-test", state)
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            result = await client.post(
                relay.url + "/responses",
                headers={"Authorization": "Bearer reserve-test"},
                json={
                    "instructions": "Preserve source attribution.",
                    "input": [{"role": "user", "content": "CPU increased."}],
                    "tools": [{"type": "function", "name": "lookup"}],
                    "tool_choice": "required",
                },
            )
        assert result.json()["output"] == "CPU increased; the cause remains unknown."
        assert seen[0]["tools"] == []
        assert seen[0]["tool_choice"] == "none"
        assert seen[0]["instructions"].startswith("Preserve source attribution.")
        assert "current question" in seen[0]["instructions"]
        assert seen[0]["input"] == [{"role": "user", "content": "CPU increased."}]
        assert seen[0]["max_output_tokens"] == 256
        assert state.error is None
        await relay.close_turn("reserve-test")
        # Closing one invocation does not disable tools in a later turn.
        next_turn = turn(backend, allowed_tools=frozenset({"lookup"}))
        next_turn.query_deadline = asyncio.get_running_loop().time() + 5
        relay.register("reserve-test", next_turn)
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            await client.post(
                relay.url + "/responses",
                headers={"Authorization": "Bearer reserve-test"},
                json={"tools": [{"type": "function", "name": "lookup"}]},
            )
        assert seen[1]["tools"] == [{"type": "function", "name": "lookup"}]


@pytest.mark.asyncio
async def test_real_forwarding_and_current_turn_policy():
    seen = []

    async def provider(request: Request):
        seen.append((await request.json(), dict(request.headers)))
        return JSONResponse({"output": "synthetic-answer"})

    async with servers(provider) as (backend, relay):
        identity = ("store-a", "app", "user", "session", "agent")
        token = relay.token(identity, backend.url, "synthetic-provider-key")
        assert token != relay.token(
            (*identity[:-2], "other", "agent"), backend.url, "synthetic-provider-key"
        )
        assert token != relay.token(identity, backend.url, "different-credential")
        assert token != relay.token(
            identity, "http://127.0.0.1:1/v1", "synthetic-provider-key"
        )
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            headers = {"Authorization": "Bearer " + token, "X-Session-Id": "untrusted"}
            url = relay.url + "/responses"
            assert (await client.post(url, headers=headers, json={})).status_code == 401
            for cap in (256, 128):
                relay.register(token, turn(backend, body={"max_output_tokens": cap}))
                result = await client.post(
                    url,
                    headers=headers,
                    json={
                        "model": "synthetic",
                        "max_output_tokens": 99999,
                        "tools": [],
                    },
                )
                assert result.json()["output"] == "synthetic-answer"
                await relay.close_turn(token)
            assert (await client.post(url, headers=headers, json={})).status_code == 401
        assert [body["max_output_tokens"] for body, _ in seen] == [256, 128]
        assert all(
            h["authorization"] == "Bearer synthetic-provider-key"
            and "x-session-id" not in h
            for _, h in seen
        )


@pytest.mark.asyncio
async def test_sse_is_incremental_and_unregister_closes_upstream():
    release = asyncio.Event()
    closed = asyncio.Event()

    async def provider(request: Request):
        async def chunks():
            try:
                yield b"data: first\n\n"
                await release.wait()
                yield b"data: last\n\n"
            finally:
                closed.set()

        return StreamingResponse(chunks(), media_type="text/event-stream")

    async with servers(provider) as (backend, relay):
        relay.register("synthetic-session", turn(backend))
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            async with client.stream(
                "POST",
                relay.url + "/responses",
                headers={"Authorization": "Bearer synthetic-session"},
                json={},
            ) as response:
                iterator = response.aiter_bytes()
                assert (
                    await asyncio.wait_for(iterator.__anext__(), 1)
                    == b"data: first\n\n"
                )
                assert not release.is_set()
                await relay.close_turn("synthetic-session")
                await asyncio.wait_for(closed.wait(), 1)
        assert not relay._turns


@pytest.mark.asyncio
async def test_trickling_stream_cannot_reset_total_deadline():
    closed = asyncio.Event()

    async def provider(request: Request):
        async def chunks():
            try:
                while True:
                    yield b"data: tick\n\n"
                    await asyncio.sleep(0.01)
            finally:
                closed.set()

        return StreamingResponse(chunks(), media_type="text/event-stream")

    async with servers(provider) as (backend, relay):
        state = turn(backend, deadline=asyncio.get_running_loop().time() + 0.25)
        relay.register("synthetic-session", state)
        async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
            with pytest.raises(httpx.RemoteProtocolError):
                await client.post(
                    relay.url + "/responses",
                    headers={"Authorization": "Bearer synthetic-session"},
                    json={},
                )
        await asyncio.wait_for(closed.wait(), 1)
        assert isinstance(state.error, TimeoutError)
        assert not state.tasks


@pytest.mark.asyncio
async def test_quota_failure_is_before_network_and_does_not_retry():
    calls = []

    async def provider(request: Request):
        calls.append(1)
        return JSONResponse({})

    def exhausted():
        raise ValueError("synthetic quota exhausted")

    async with servers(provider) as (backend, relay):
        state = turn(backend, on_model_call=exhausted)
        relay.register("synthetic-session", state)
        async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
            response = await client.post(
                relay.url + "/responses",
                headers={"Authorization": "Bearer synthetic-session"},
                json={},
            )
        assert response.status_code == 502 and not calls
        assert isinstance(state.error, ValueError)


@pytest.mark.asyncio
async def test_controlled_catalog_filters_native_resources_and_removed_tools():
    seen = []

    async def provider(request: Request):
        seen.append(await request.json())
        return JSONResponse({})

    catalog = [
        {"type": "function", "name": "list_mcp_resources"},
        {"type": "function", "name": "exec_command"},
        {
            "type": "namespace",
            "name": "mcp__other",
            "tools": [{"type": "function", "name": "lookup"}],
        },
        {
            "type": "namespace",
            "name": "mcp__veadk",
            "tools": [
                {"type": "function", "name": "lookup"},
                {"type": "function", "name": "removed"},
            ],
        },
    ]
    async with servers(provider) as (backend, relay):
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            for allowed in (frozenset({"lookup"}), frozenset()):
                relay.register("test", turn(backend, allowed_tools=allowed))
                response = await client.post(
                    relay.url + "/responses",
                    headers={"Authorization": "Bearer test"},
                    json={"tools": catalog},
                )
                assert response.status_code == 200
                await relay.close_turn("test")
    assert seen[0]["tools"] == [
        {
            "type": "namespace",
            "name": "mcp__veadk",
            "tools": [{"type": "function", "name": "lookup"}],
        }
    ]
    assert seen[1]["tools"] == []
    assert len(catalog) == 4 and len(catalog[-1]["tools"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("extra_headers", [None, {}, {"X-Request-Source": "fixture"}])
async def test_default_optional_headers_reach_provider(extra_headers):
    from types import SimpleNamespace
    from veadk.runtime.codex.runtime import _model_extra_headers

    seen = []

    async def provider(request: Request):
        seen.append(dict(request.headers))
        return JSONResponse({"output": "actual-upstream-response"})

    agent = SimpleNamespace(model_extra_config={"extra_headers": extra_headers})
    async with servers(provider) as (backend, relay):
        state = turn(backend, headers=_model_extra_headers(agent))
        relay.register("test", state)
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            response = await client.post(
                relay.url + "/responses",
                headers={"Authorization": "Bearer test"},
                json={},
            )
        assert response.json() == {"output": "actual-upstream-response"}
        assert state.error is None and len(seen) == 1
        assert seen[0]["authorization"] == "Bearer synthetic-provider-key"
        assert "x-session-id" not in seen[0]
        if extra_headers:
            assert seen[0]["x-request-source"] == "fixture"


@pytest.mark.asyncio
@pytest.mark.parametrize("thinking", [None, "disabled", "enabled"])
async def test_explicit_thinking_controls_native_reasoning_defaults(thinking):
    seen = []

    async def provider(request: Request):
        body = await request.json()
        seen.append(body)
        if body.get("thinking") == {"type": "disabled"} and "reasoning" in body:
            return JSONResponse({"error": "incompatible reasoning"}, status_code=400)
        return JSONResponse({"output": "response"})

    extra = {"max_output_tokens": 256}
    if thinking:
        extra["thinking"] = {"type": thinking}
    async with servers(provider) as (backend, relay):
        relay.register("test", turn(backend, body=extra))
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            response = await client.post(
                relay.url + "/responses",
                headers={"Authorization": "Bearer test"},
                json={"reasoning": {"effort": "medium"}, "model": "synthetic"},
            )
        assert response.json() == {"output": "response"}
        assert len(seen) == 1
        assert seen[0]["max_output_tokens"] == 256
        if thinking == "disabled":
            assert "reasoning" not in seen[0]
        else:
            assert seen[0]["reasoning"] == {"effort": "medium"}
