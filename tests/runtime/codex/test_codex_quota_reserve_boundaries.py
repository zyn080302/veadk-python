"""Quota compatibility and real Codex/Harness/history finalization."""

import asyncio
import json
import os
from types import SimpleNamespace

import httpx
import pytest


def test_shared_adk_cost_adapter_does_not_replace_or_reset_counter():
    from google.adk.agents.llm_agent import LlmAgent
    from google.adk.agents.run_config import RunConfig
    from test_codex_runtime import _ctx
    from veadk.utils.adk_compat import remaining_llm_calls

    ctx = _ctx(LlmAgent(name="fixture", model="synthetic"))
    ctx.run_config = RunConfig(max_llm_calls=2)
    assert remaining_llm_calls(ctx) == 2
    ctx.increment_llm_call_count()
    assert remaining_llm_calls(ctx) == 1
    ctx.increment_llm_call_count()
    assert remaining_llm_calls(ctx) == 0
    assert ctx._invocation_cost_manager._number_of_llm_calls == 2


@pytest.mark.parametrize("limit", [0, -1])
def test_unlimited_adk_quota_needs_no_private_counter(limit):
    from veadk.utils.adk_compat import remaining_llm_calls

    assert (
        remaining_llm_calls(
            SimpleNamespace(run_config=SimpleNamespace(max_llm_calls=limit))
        )
        is None
    )


@pytest.mark.parametrize("count", [None, True, -1, "2", 1.2])
def test_unsupported_adk_counter_fails_closed(count):
    from veadk.utils.adk_compat import remaining_llm_calls

    ctx = SimpleNamespace(
        run_config=SimpleNamespace(max_llm_calls=2),
        _invocation_cost_manager=SimpleNamespace(_number_of_llm_calls=count),
    )
    with pytest.raises(RuntimeError, match="ADK"):
        remaining_llm_calls(ctx)


@pytest.mark.codex_smoke
@pytest.mark.asyncio
@pytest.mark.parametrize("quota", ["model", "tools"])
async def test_native_quota_final_answer_and_reopened_history(
    monkeypatch, tmp_path, quota
):
    """Real SDK/CLI/HTTP/MCP/SQLite; the model and facts are synthetic."""
    from test_codex_runtime_smoke import _StubResponsesBackend, _skip_reason

    if os.getenv("CODEX_RUN_SMOKE") != "1":
        pytest.skip("set CODEX_RUN_SMOKE=1 for installed native client")
    reason = _skip_reason()
    if reason:
        pytest.skip(reason)
    monkeypatch.setenv("MODEL_AGENT_API_KEY", "synthetic")
    monkeypatch.setenv("MODEL_AGENT_NAME", "synthetic-model")
    monkeypatch.setenv("MODEL_AGENT_API_BASE", "http://127.0.0.1:1/v1")
    from examples.codex_ops_assistant.harness_app import build_agent
    from veadk.cloud.harness_app.app import HarnessApp
    from veadk.memory.short_term_memory import ShortTermMemory
    from veadk.runtime.codex.runtime import shutdown_codex_runtime

    executions = []

    async def lookup() -> dict:
        """Read a synthetic local profile."""
        executions.append(1)
        return {"cpu": 95, "source": "synthetic-profile"}

    answer = (
        "The profile reports CPU95; no query profile was obtained, so cause is unknown."
    )
    followup = "CPU95 was observed earlier. A query profile is still needed to identify the cause."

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
            if len(self.native_requests) == 1:
                tools = [
                    (child, tool.get("name"))
                    for tool in body.get("tools", [])
                    for child in (
                        tool.get("tools", [])
                        if tool.get("type") == "namespace"
                        else [tool]
                    )
                    if child.get("name", "").endswith("lookup")
                ]
                assert len(tools) == 1
                tool, namespace = tools[0]
                calls = []
                for _ in range(2 if quota == "tools" else 1):
                    call = self._function_call(tool["name"], {})
                    if namespace != tool["name"]:
                        call["namespace"] = namespace
                    calls.append(call)
                return self._response(body, calls)
            return self._response(
                body,
                [self._message(answer if len(self.native_requests) == 2 else followup)],
            )

    backend = Backend()
    base = await backend.start()
    monkeypatch.setenv("MODEL_AGENT_API_BASE", base + "/v1")

    def create_harness():
        agent = build_agent()
        agent.tools = [lookup]
        agent.codex_runtime_config = {
            "native_tools_enabled": False,
            "thread_mode": "ephemeral",
            "model_transport": "direct",
            "turn_timeout_seconds": 20,
            "finalization_reserve_seconds": 5,
            "max_tool_iterations": 1 if quota == "tools" else 32,
        }
        return HarnessApp(
            agent,
            ShortTermMemory(
                backend="sqlite", local_database_path=str(tmp_path / "sessions.db")
            ),
            harness_name="quota",
            max_llm_calls=2 if quota == "model" else 4,
        )

    sessions = "/apps/quota/users/fixture/sessions"
    try:
        for index, (question, expected) in enumerate(
            [
                (
                    "User reports CPU95. Query the profile and explain what remains unknown.",
                    answer,
                ),
                ("Continue the same CPU95 investigation after refresh.", followup),
            ]
        ):
            harness = create_harness()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=harness.app),
                base_url="http://harness",
                timeout=30,
            ) as client:
                if index == 0:
                    assert (
                        await client.post(sessions, json={"id": "same"})
                    ).status_code == 200
                else:
                    assert answer in (await client.get(sessions + "/same")).text
                async with asyncio.timeout(30):
                    response = await client.post(
                        "/run_sse",
                        json={
                            "app_name": "quota",
                            "user_id": "fixture",
                            "session_id": "same",
                            "streaming": True,
                            "new_message": {
                                "role": "user",
                                "parts": [{"text": question}],
                            },
                        },
                    )
                events = [
                    json.loads(line[6:])
                    for line in response.text.splitlines()
                    if line.startswith("data: ")
                ]
                finals = [
                    part["text"]
                    for event in events
                    if not event.get("partial")
                    for part in (event.get("content") or {}).get("parts", [])
                    if part.get("text") and not part.get("thought")
                ]
                assert finals == [expected]
                assert expected in (await client.get(sessions + "/same")).text
            await shutdown_codex_runtime()
        assert executions == [1]
        assert len(backend.native_requests) == 3
        finalization = backend.native_requests[1]
        assert finalization["tools"] == [] and finalization["tool_choice"] == "none"
        assert "synthetic-profile" in json.dumps(finalization["input"])
        if quota == "tools":
            assert "not executed" in json.dumps(finalization["input"]).lower()
        assert backend.native_requests[2]["tools"]
        assert answer in json.dumps(backend.native_requests[2]["input"])
        reviews = [
            body for body in backend.requests if body not in backend.native_requests
        ]
        assert len(reviews) == 2
        assert all(
            body["tools"] == [] and body["tool_choice"] == "none" for body in reviews
        )
        assert "synthetic-profile" in json.dumps(reviews[0]["input"])
        assert all(request["max_output_tokens"] == 4096 for request in backend.requests)
    finally:
        await shutdown_codex_runtime()
        await backend.stop()
