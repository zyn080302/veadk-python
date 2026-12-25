"""Reserve existing model allowance for delivery, including shared ADK costs."""

import json

import pytest
from google.adk.agents.invocation_context import LlmCallsLimitExceededError
from google.adk.agents.run_config import RunConfig


@pytest.mark.asyncio
@pytest.mark.parametrize("prior_calls", [0, 2])
async def test_last_shared_model_allowance_is_answer_only(monkeypatch, prior_calls):
    from test_codex_turn_contract import Round, _run_direct_turn
    from veadk.runtime.codex import runtime as runtime_module

    contexts = []
    original_build = runtime_module.build_executable_tools

    async def build(agent, ctx, **kwargs):
        contexts.append(ctx)
        for _ in range(prior_calls):
            ctx.increment_llm_call_count()
        return await original_build(agent, ctx, **kwargs)

    monkeypatch.setattr(runtime_module, "build_executable_tools", build)

    async def lookup() -> dict:
        """Read an isolated synthetic profile."""
        pytest.fail("no queries may use the final model allowance")

    answer = "CPU95 is reported by the user; the cause needs query and thread data."
    _, session, backend, error = await _run_direct_turn(
        monkeypatch,
        plan=(Round(text=answer),),
        agent_kwargs=_config(lookup),
        run_config=RunConfig(max_llm_calls=prior_calls + 1),
    )
    assert error is None, type(error).__name__
    assert len(backend.raw_requests) == 1
    request = backend.raw_requests[0]
    assert request["tools"] == []
    assert request["tool_choice"] == "none"
    assert request["max_output_tokens"] == 4096
    assert "current question" in request["instructions"]
    assert contexts[0]._invocation_cost_manager._number_of_llm_calls == prior_calls + 1
    assert answer in _finals(session.events)


def _config(tool, *, tool_limit=32, reserve=5):
    return {
        "tools": [tool],
        "codex_runtime_config": {
            "native_tools_enabled": False,
            "model_transport": "direct",
            "turn_timeout_seconds": 20,
            "finalization_reserve_seconds": reserve,
            "max_tool_iterations": tool_limit,
        },
    }


def _finals(events):
    return [
        part.text
        for event in events
        if event.is_final_response() and event.content
        for part in event.content.parts or []
        if part.text and not part.thought
    ]


@pytest.mark.asyncio
async def test_tool_allowance_stops_new_execution_but_reaches_answer(monkeypatch):
    from test_codex_turn_contract import Round, _run_direct_turn

    executions = []

    async def lookup(label: str) -> dict:
        """Read a synthetic profile."""
        executions.append(label)
        return {"cpu": 95, "source": "synthetic-profile"}

    answer = (
        "The profile reports CPU95. A second query was not performed; cause is unknown."
    )
    _, session, backend, error = await _run_direct_turn(
        monkeypatch,
        plan=(
            Round(
                tool_calls=(
                    ("lookup", {"label": "first"}),
                    ("lookup", {"label": "second"}),
                )
            ),
            Round(text=answer),
        ),
        agent_kwargs=_config(lookup, tool_limit=1),
        run_config=RunConfig(max_llm_calls=4),
    )
    assert error is None, type(error).__name__
    assert executions == ["first"]
    assert len(backend.raw_requests) == 2
    request = backend.raw_requests[1]
    assert request["tools"] == [] and request["tool_choice"] == "none"
    assert "synthetic-profile" in json.dumps(request["input"])
    assert "not executed" in json.dumps(request["input"]).lower()
    assert answer in _finals(session.events)


@pytest.mark.asyncio
async def test_provider_ignoring_answer_only_cannot_execute_or_get_extra_call(
    monkeypatch,
):
    from test_codex_turn_contract import Round, _run_direct_turn

    executions = []

    async def lookup() -> dict:
        """A synthetic tool that must not execute."""
        executions.append(1)
        return {"unexpected": True}

    _, session, backend, error = await _run_direct_turn(
        monkeypatch,
        plan=(Round(tool_calls=(("lookup", {}),)), Round(text="must not appear")),
        agent_kwargs=_config(lookup),
        run_config=RunConfig(max_llm_calls=1),
    )
    assert isinstance(error, LlmCallsLimitExceededError)
    assert executions == []
    assert len(backend.raw_requests) == 1
    assert "must not appear" not in _finals(session.events)


@pytest.mark.asyncio
async def test_disabled_reserve_keeps_existing_quota_error(monkeypatch):
    from test_codex_turn_contract import Round, _run_direct_turn

    executions = []

    async def lookup() -> dict:
        """A synthetic tool for the default contract."""
        executions.append(1)
        return {"cpu": 95}

    _, _, backend, error = await _run_direct_turn(
        monkeypatch,
        plan=(Round(tool_calls=(("lookup", {}),)), Round(text="must not appear")),
        agent_kwargs=_config(lookup, reserve=0),
        run_config=RunConfig(max_llm_calls=1),
    )
    assert isinstance(error, LlmCallsLimitExceededError)
    assert executions == [1] and len(backend.raw_requests) == 1
