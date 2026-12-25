"""Recovery cutoff safety and the actual native client consumer."""

import asyncio
import json
import os

import httpx
import pytest
from google.genai import types


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [PermissionError, TimeoutError, asyncio.CancelledError]
)
async def test_recovery_does_not_convert_auth_failure_or_cancel_to_evidence(failure):
    from test_codex_runtime import _ctx
    from google.adk.agents.llm_agent import LlmAgent
    from veadk.runtime.codex.tools_bridge import _resume_before_query_deadline

    ctx = _ctx(LlmAgent(name="fixture", model="synthetic"))
    calls = []

    async def prepare():
        raise failure("synthetic")

    async def execute():
        calls.append(1)

    with pytest.raises(failure):
        await _resume_before_query_deadline(
            ctx,
            [types.FunctionCall(id="pending", name="lookup", args={})],
            execute,
            prepare=prepare,
            query_deadline=asyncio.get_running_loop().time() + 5,
        )
    assert calls == []


@pytest.mark.asyncio
async def test_auth_preparation_cutoff_never_starts_tool():
    from test_codex_runtime import _ctx
    from google.adk.agents.llm_agent import LlmAgent
    from veadk.runtime.codex.tools_bridge import _resume_before_query_deadline

    ctx = _ctx(LlmAgent(name="fixture", model="synthetic"))
    calls = []
    cancelled = []

    async def prepare():
        try:
            await asyncio.sleep(10)
        finally:
            cancelled.append(True)

    async def execute():
        calls.append(1)

    result = await _resume_before_query_deadline(
        ctx,
        [types.FunctionCall(id="pending", name="lookup", args={})],
        execute,
        prepare=prepare,
        query_deadline=asyncio.get_running_loop().time() + 0.02,
    )
    assert calls == []
    assert cancelled == [True]
    response = result.get_function_responses()[0]
    assert response.id == "pending"
    assert response.response["execution_status"] == "not_executed"


@pytest.mark.codex_smoke
@pytest.mark.asyncio
async def test_native_setup_cutoff_still_answers_and_continues_same_history(
    monkeypatch,
):
    """Real CLI/SDK/HTTP/Harness; synthetic model, no business network I/O."""
    from test_codex_runtime_smoke import _StubResponsesBackend, _skip_reason

    if os.getenv("CODEX_RUN_SMOKE") != "1":
        pytest.skip("set CODEX_RUN_SMOKE=1 for installed native client")
    reason = _skip_reason()
    if reason:
        pytest.skip(reason)
    # Harness imports its default agent eagerly. Isolate that import before it
    # can attempt normal cloud credential discovery, just like other smokes.
    monkeypatch.setenv("MODEL_AGENT_API_KEY", "synthetic")
    monkeypatch.setenv("MODEL_AGENT_NAME", "synthetic-model")
    monkeypatch.setenv("MODEL_AGENT_API_BASE", "http://127.0.0.1:1/v1")
    from examples.codex_ops_assistant.harness_app import build_agent
    from veadk.cloud.harness_app.app import HarnessApp
    from veadk.memory.short_term_memory import ShortTermMemory
    from veadk.runtime.codex import runtime as runtime_module

    answer = "CPU95 is user-provided; no profile was obtained and cause is unknown."
    followup = (
        "The previous CPU95 observation is preserved; a profile is still missing."
    )

    class Backend(_StubResponsesBackend):
        @property
        def native_requests(self):
            return [
                request
                for request in self.requests
                if not request.get("instructions", "").startswith(
                    "Review the proposed answer"
                )
            ]

        def _script(self, body):
            if body.get("instructions", "").startswith("Review the proposed answer"):
                return self._response(body, [self._message("ACCEPT")])
            text = answer if len(self.native_requests) == 1 else followup
            return self._response(body, [self._message(text)])

    backend = Backend()
    base = await backend.start()
    monkeypatch.setenv("MODEL_AGENT_API_BASE", base + "/v1")
    original_build = runtime_module.build_executable_tools

    async def setup(*args, **kwargs):
        result = await original_build(*args, **kwargs)
        await asyncio.sleep(1.1)
        return result

    monkeypatch.setattr(runtime_module, "build_executable_tools", setup)
    try:
        agent = build_agent()
        agent.tools = []
        agent.codex_runtime_config = {
            "model_transport": "direct",
            "native_tools_enabled": False,
            "thread_mode": "ephemeral",
            "turn_timeout_seconds": 20,
            "finalization_reserve_seconds": 19,
        }
        harness = HarnessApp(
            agent,
            ShortTermMemory(backend="local"),
            harness_name="setup",
            max_llm_calls=2,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=harness.app),
            base_url="http://harness",
            timeout=30,
        ) as client:
            sessions = "/apps/setup/users/fixture/sessions"
            assert (await client.post(sessions, json={"id": "same"})).status_code == 200
            for question, expected in [
                ("The user reports CPU95. What is known?", answer),
                ("Continue from the previous observation.", followup),
            ]:
                async with asyncio.timeout(30):
                    response = await client.post(
                        "/run_sse",
                        json={
                            "app_name": "setup",
                            "user_id": "fixture",
                            "session_id": "same",
                            "new_message": {
                                "role": "user",
                                "parts": [{"text": question}],
                            },
                            "streaming": True,
                        },
                    )
                assert response.status_code == 200
                events = [
                    json.loads(line[6:])
                    for line in response.text.splitlines()
                    if line.startswith("data: ")
                ]
                assert any(
                    not event.get("partial", False)
                    and any(
                        p.get("text") == expected
                        for p in (event.get("content") or {}).get("parts", [])
                    )
                    for event in events
                )
            history = (await client.get(sessions + "/same")).json()
        assert answer in json.dumps(history)
        assert followup in json.dumps(history)
        assert len(backend.native_requests) == 2
        assert all(
            body.get("tools") == [] and body.get("tool_choice") == "none"
            for body in backend.requests
        )
        reviews = [
            body for body in backend.requests if body not in backend.native_requests
        ]
        assert len(reviews) == 2
        assert all(
            body["tools"] == [] and body["tool_choice"] == "none" for body in reviews
        )
        assert all(body["max_output_tokens"] == 4096 for body in backend.requests)
        assert answer in json.dumps(backend.native_requests[1]["input"])
    finally:
        await runtime_module.shutdown_codex_runtime()
        await backend.stop()
