"""Investigation admission and finalization on the actual native client."""

import asyncio
import json
import os

import httpx
import pytest

from veadk.runtime.codex.config import CodexRuntimeConfig


@pytest.mark.parametrize(
    "overrides",
    [
        {"finalization_reserve_seconds": -1},
        {"finalization_reserve_seconds": float("inf")},
        {"finalization_reserve_seconds": float("nan")},
        {"turn_timeout_seconds": None},
        {"turn_timeout_seconds": float("inf")},
        {"turn_timeout_seconds": 300},
        {"turn_timeout_seconds": 200},
        {"native_tools_enabled": True},
        {"model_transport": "auto"},
        {"model_transport": "shim"},
    ],
)
def test_invalid_reserve_configuration_rejected(overrides):
    from pydantic import ValidationError

    config = dict(
        native_tools_enabled=False,
        model_transport="direct",
        turn_timeout_seconds=1800,
        finalization_reserve_seconds=300,
    )
    with pytest.raises(ValidationError):
        CodexRuntimeConfig(**{**config, **overrides})


def test_default_reserve_preserves_existing_runtime_contract():
    assert CodexRuntimeConfig().finalization_reserve_seconds == 0
    config = CodexRuntimeConfig(
        native_tools_enabled=False,
        model_transport="direct",
        finalization_reserve_seconds=300,
    )
    assert config.turn_timeout_seconds == 1800
    assert config.delivery_timeout_seconds == 120


@pytest.mark.codex_smoke
@pytest.mark.asyncio
async def test_native_query_cutoff_final_answer_history_and_next_turn(monkeypatch):
    """Real SDK/CLI/HTTP/MCP; synthetic model and operational facts."""
    from test_codex_runtime_smoke import _StubResponsesBackend, _skip_reason

    if os.getenv("CODEX_RUN_SMOKE") != "1":
        pytest.skip("set CODEX_RUN_SMOKE=1 for installed native client")
    reason = _skip_reason()
    if reason:
        pytest.skip(reason)
    monkeypatch.setenv("MODEL_AGENT_API_KEY", "synthetic")
    monkeypatch.setenv("MODEL_AGENT_NAME", "synthetic-model")
    from examples.codex_ops_assistant.harness_app import build_agent
    from veadk.cloud.harness_app.app import HarnessApp
    from veadk.memory.short_term_memory import ShortTermMemory
    from veadk.runtime.codex.runtime import shutdown_codex_runtime

    tool_calls = []
    tool_cancelled = asyncio.Event()

    async def slow_lookup() -> dict:
        """Read an isolated synthetic query; never contact a business service."""
        tool_calls.append(1)
        try:
            await asyncio.sleep(60)
            return {"profile": "late-result-must-not-arrive"}
        finally:
            tool_cancelled.set()

    first_answer = "User reports CPU95. The query did not finish; cause is unknown."
    second_answer = (
        "CPU95 remains user-provided; a failed query is not an empty result."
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
            if len(self.native_requests) == 1:
                tools = [
                    (child, tool.get("name"))
                    for tool in body.get("tools", [])
                    for child in (
                        tool.get("tools", [])
                        if tool.get("type") == "namespace"
                        else [tool]
                    )
                    if child.get("name", "").endswith("slow_lookup")
                ]
                assert len(tools) == 1
                tool, namespace = tools[0]
                call = self._function_call(tool["name"], {})
                if namespace != tool["name"]:
                    call["namespace"] = namespace
                return self._response(body, [call])
            answer = first_answer if len(self.native_requests) == 2 else second_answer
            return self._response(body, [self._message(answer)])

    backend = Backend()
    base = await backend.start()
    monkeypatch.setenv("MODEL_AGENT_API_BASE", base + "/v1")
    try:
        agent = build_agent()
        agent.tools = [slow_lookup]
        agent.codex_runtime_config = CodexRuntimeConfig(
            native_tools_enabled=False,
            thread_mode="ephemeral",
            model_transport="direct",
            turn_timeout_seconds=20,
            finalization_reserve_seconds=10,
            tool_timeout_seconds=30,
        )
        harness = HarnessApp(
            agent,
            ShortTermMemory(backend="local"),
            harness_name="reserve",
            max_llm_calls=4,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=harness.app),
            base_url="http://harness",
            timeout=30,
        ) as client:
            sessions = "/apps/reserve/users/fixture/sessions"
            assert (await client.post(sessions, json={"id": "same"})).status_code == 200
            for question, answer in [
                ("User observes CPU95; query the current profile.", first_answer),
                (
                    "Continue: distinguish missing data from an empty query.",
                    second_answer,
                ),
            ]:
                async with asyncio.timeout(30):
                    response = await client.post(
                        "/run_sse",
                        json={
                            "app_name": "reserve",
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
                assert finals == [answer]
                history = await client.get(sessions + "/same")
                assert answer in history.text
        assert tool_calls == [1] and tool_cancelled.is_set()
        assert len(backend.native_requests) == 3
        finalization = backend.native_requests[1]
        assert finalization["tools"] == [] and finalization["tool_choice"] == "none"
        assert "unknown" in json.dumps(finalization["input"])
        assert "late-result-must-not-arrive" not in json.dumps(finalization["input"])
        assert "current question" in finalization["instructions"]
        reviews = [
            body for body in backend.requests if body not in backend.native_requests
        ]
        assert len(reviews) == 2
        assert all(
            body["tools"] == [] and body["tool_choice"] == "none" for body in reviews
        )
        assert all(request["max_output_tokens"] == 4096 for request in backend.requests)
        assert backend.native_requests[2]["tools"]
        assert first_answer in json.dumps(backend.native_requests[2])
    finally:
        await shutdown_codex_runtime()
        await backend.stop()
