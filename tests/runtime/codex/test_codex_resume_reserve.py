"""Tool recovery must not consume or disable the finalization window."""

import asyncio
import json

import pytest
from google.adk.events.event import Event
from google.adk.tools.function_tool import FunctionTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["none", "confirmation", "authentication"])
@pytest.mark.parametrize("timing", ["expired", "inflight"])
async def test_recovery_deadline_preserves_answer_and_tool_execution_state(
    monkeypatch, mode, timing
):
    """Actual Runner/relay/recovery/history; synthetic SDK and HTTP provider."""
    from test_codex_turn_contract import Round, _run_direct_turn
    from veadk.runtime.codex import runtime as runtime_module

    calls = []
    cancelled = []
    contexts = []
    resumed_events = []
    original_build = runtime_module.build_executable_tools
    auth_config = None
    if mode == "authentication":
        from fastapi.openapi.models import APIKey, APIKeyIn
        from google.adk.auth.auth_credential import AuthCredential, AuthCredentialTypes
        from google.adk.auth.auth_tool import AuthConfig

        auth_config = AuthConfig(
            auth_scheme=APIKey.model_validate(
                {"name": "x-api-key", "in": APIKeyIn.header, "type": "apiKey"}
            ),
            credential_key="synthetic-reserve",
        )

    async def lookup(tool_context: ToolContext) -> dict:
        """Read an isolated synthetic profile."""
        if (
            auth_config is not None
            and tool_context.get_auth_response(auth_config) is None
        ):
            tool_context.request_credential(auth_config)
            return {"status": "authentication_required"}
        calls.append("executed")
        try:
            await asyncio.sleep(20)
            return {"profile": "must-not-arrive"}
        finally:
            cancelled.append(True)

    tool = FunctionTool(lookup, require_confirmation=mode == "confirmation")

    async def setup(agent, ctx, **kwargs):
        contexts.append(ctx)
        bundle = await original_build(agent, ctx, **kwargs)
        if mode != "none":
            initial_events = []

            async def sink(event):
                initial_events.append(event)

            initial_bundle = await original_build(agent, ctx, event_sink=sink)
            await initial_bundle.executors["lookup"]({}, "original-call")
            request_name = (
                "adk_request_confirmation"
                if mode == "confirmation"
                else "adk_request_credential"
            )
            request = next(
                call
                for event in initial_events
                for call in event.get_function_calls()
                if call.name == request_name
            )
            response = {"confirmed": True}
            if mode == "authentication":
                response = AuthConfig(
                    auth_scheme=auth_config.auth_scheme,
                    exchanged_auth_credential=AuthCredential(
                        auth_type=AuthCredentialTypes.API_KEY,
                        api_key="synthetic-only",
                    ),
                ).model_dump(exclude_none=True, by_alias=True)
            ctx.session.events.extend(
                [
                    *initial_events,
                    Event(
                        invocation_id=ctx.invocation_id,
                        author="user",
                        content=types.Content(
                            role="user",
                            parts=[
                                types.Part(
                                    function_response=types.FunctionResponse(
                                        id=request.id,
                                        name=request_name,
                                        response=response,
                                    )
                                )
                            ],
                        ),
                    ),
                ]
            )
        if timing == "expired":
            await asyncio.sleep(0.6)
        return bundle

    monkeypatch.setattr(runtime_module, "build_executable_tools", setup)
    answer = "CPU95 is user-provided. The profile is unavailable; cause is unknown."
    events, session, backend, error = await _run_direct_turn(
        monkeypatch,
        plan=(Round(text=answer),),
        agent_kwargs={
            "tools": [tool] if mode != "none" else [],
            "codex_runtime_config": {
                "model_transport": "direct",
                "native_tools_enabled": False,
                "turn_timeout_seconds": 5,
                "finalization_reserve_seconds": 4.5,
            },
        },
    )
    assert error is None, type(error).__name__
    assert len(backend.calls) == 1
    assert any(
        event.is_final_response()
        and event.content
        and any(part.text == answer for part in event.content.parts or [])
        for event in session.events
    )
    assert calls == (["executed"] if mode != "none" and timing == "inflight" else [])
    assert cancelled == ([True] if calls else [])
    if mode == "none":
        return
    resumed_events = [
        event
        for event in events
        if any(r.id == "original-call" for r in event.get_function_responses())
    ]
    assert len(resumed_events) == 1
    response = resumed_events[0].get_function_responses()[0].response
    expected = "not_executed" if timing == "expired" else "unknown"
    assert response["execution_status"] == expected
    assert response["status"] == "query_deadline_reached"
    assert "must-not-arrive" not in json.dumps(response)
    # A later recovery attempt may not replay an unknown side effect or the
    # original approved call after its terminal response was persisted.
    contexts[0].session.events.extend(resumed_events)
    bundle = await original_build(contexts[0].agent, contexts[0])
    resume = (
        runtime_module.resume_confirmed_tools
        if mode == "confirmation"
        else runtime_module.resume_authenticated_tools
    )
    assert await resume(bundle, contexts[0]) == []
    assert len(calls) == (1 if timing == "inflight" else 0)
