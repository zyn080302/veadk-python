"""V11 composition on the installed Core/SDK; external responses are fixtures."""

import asyncio
import hashlib
import json
import os
from contextlib import asynccontextmanager
from types import SimpleNamespace

import aiohttp
from aiohttp import web
import httpx
import pytest

from test_codex_aiops_incident_report import REPORT
from test_codex_runtime_smoke import _StubResponsesBackend, _skip_reason
from test_codex_studio_tools import configuration
from test_studio_readonly_resources import envelope, snapshot


@pytest.fixture
def agent(monkeypatch):
    monkeypatch.setenv("MODEL_AGENT_NAME", "synthetic-model")
    monkeypatch.setenv("MODEL_AGENT_API_BASE", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("MODEL_AGENT_API_KEY", "synthetic")
    from examples.codex_ops_assistant.harness_app import build_agent

    return build_agent()


def context(agent):
    return SimpleNamespace(
        agent=agent,
        invocation_id="composition-fixture",
        session=SimpleNamespace(state={}),
    )


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def test_fixed_core_additions_and_v11_delivery_contract(agent, tmp_path):
    from agentkit_aiops.private_prompt import core_instructions
    from agentkit_aiops.runtime.mainline_provider import RequestPolicy
    from agentkit_aiops.runtime.v11_policy import protect_delivery
    from veadk.cloud.harness_app.studio import StudioHarnessConfig
    from veadk.cloud.harness_app.utils import spawn_harness_agent

    expected = digest(core_instructions(agent._aiops_config))
    initial = agent.instruction
    for addition in (
        "Current business instruction A",
        "Current business instruction B",
        "",
    ):
        body = envelope()
        body["agent_config"]["instruction"] = addition
        config = StudioHarnessConfig.model_validate(body)
        selected = spawn_harness_agent(
            config.configure_agent(agent), config.overrides(), tmp_path
        )
        assert selected.instruction == addition
        request = {
            "instructions": selected.instruction,
            "input": [{"role": "user", "content": "question"}],
            "max_output_tokens": 256,
        }
        prepared = RequestPolicy(selected, context(selected)).prepare(request)
        assert (
            prepared["instructions"].startswith(
                core_instructions(selected._aiops_config)
            )
            is True
        )
        assert digest(core_instructions(selected._aiops_config)) == expected
        assert prepared["max_output_tokens"] == 256
        assert prepared["input"][-1] == request["input"][-1]
        if addition:
            assert {
                "type": "message",
                "role": "developer",
                "content": addition,
            } in prepared["input"]
        for reviewing in (False, True):
            delivery = protect_delivery(selected, request, reviewing=reviewing)
            assert (
                delivery["instructions"].startswith(
                    core_instructions(selected._aiops_config)
                )
                is True
            )
        runtime = selected.codex_runtime_config
        assert (
            runtime.thread_mode,
            runtime.turn_timeout_seconds,
            runtime.finalization_reserve_seconds,
            runtime.delivery_timeout_seconds,
            runtime.max_tool_iterations,
        ) == ("ephemeral", 1800, 300, 120, 32)
        assert runtime.native_tools_enabled is False and callable(
            runtime.provider_factory
        )
    assert agent.instruction == initial


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name,capability",
    [("task_plan", "task_planning"), ("delegate_saved_agent_0", "sub_agents")],
)
async def test_tool_switches_control_declaration_and_execution(agent, name, capability):
    from agentkit_aiops.runtime.optional_capabilities import OptionalCapabilities
    from agentkit_aiops.runtime.v11_policy import enforce_before_tool
    from veadk.cloud.harness_app.studio import StudioHarnessConfig

    body = configuration()
    body["studio_tools"][0].update(name=name, executor_revision="saved-sub-agent-v1")
    selected = StudioHarnessConfig.model_validate(body).configure_agent(agent)
    tool = selected.tools[-1]
    for enabled in (False, True, False):
        selected._aiops_optional_capabilities = OptionalCapabilities(
            **{capability: enabled}
        )
        tools = await selected.canonical_tools()
        assert (name in {item.name for item in tools}) is enabled
        result = enforce_before_tool(
            tool, {}, SimpleNamespace(_invocation_context=context(selected))
        )
        assert (result is None) is enabled
        if not enabled:
            assert result["capability"] == capability
    assert agent._aiops_optional_capabilities.sub_agents is True


@pytest.mark.asyncio
async def test_local_function_cannot_spoof_allowed_source(agent):
    from google.adk.tools.function_tool import FunctionTool

    def get_current_time():
        return "must not run"

    tool = FunctionTool(get_current_time)
    tool.manifest = SimpleNamespace(source="studio")
    agent.tools = [tool]
    with pytest.raises(ValueError, match="trusted tool source"):
        await agent.canonical_tools()


@asynccontextmanager
async def upstream(handler):
    app = web.Application()
    app.router.add_post("/v1/responses", handler)
    app.router.add_post("/v1/responses/compact", handler)
    runner = web.AppRunner(
        app, access_log=None, shutdown_timeout=1, handler_cancellation=True
    )
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    try:
        yield f"http://127.0.0.1:{runner.addresses[0][1]}/v1"
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind", ["normal", "empty", "reasoning", "action", "incomplete", "dsml"]
)
async def test_v11_real_transport_output_and_compact_validation(agent, kind):
    from agentkit_aiops.runtime.mainline_provider import provider_factory

    requests = []
    output = [
        {
            "type": "message",
            "role": "assistant",
            "content": [
                {
                    "type": "output_text",
                    "text": "Retain the user-reported CPU and unknown SQL cause.",
                }
            ],
        }
    ]
    if kind == "empty":
        output = []
    elif kind == "reasoning":
        output = [{"type": "reasoning"}]
    elif kind == "action":
        output += [{"type": "function_call", "name": "query", "arguments": "{}"}]
    elif kind == "dsml":
        output[0]["content"][0]["text"] = "<｜｜DSML｜｜ calls>hidden command"

    async def respond(request):
        requests.append(await request.json())
        return web.json_response(
            {
                "status": "incomplete" if kind == "incomplete" else "completed",
                "output": output,
            }
        )

    async with upstream(respond) as base:
        agent.model_api_base = base
        async with provider_factory(agent, context(agent)) as endpoint:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=5)
            ) as client:
                async with client.post(
                    endpoint.api_base
                    + ("/responses" if kind == "dsml" else "/responses/compact"),
                    headers={"Authorization": "Bearer " + endpoint.api_key},
                    json={
                        "input": [
                            {"role": "user", "content": "Keep the original observation"}
                        ],
                        "max_output_tokens": 128,
                    },
                ) as result:
                    assert result.status == (200 if kind == "normal" else 502)
                    received = await result.text()
                    assert "DSML" not in received and "hidden command" not in received
    assert len(requests) == 1
    assert requests[0]["tools"] == [] and requests[0]["tool_choice"] == "none"
    assert requests[0]["max_output_tokens"] == 128


@pytest.mark.codex_smoke
@pytest.mark.asyncio
async def test_native_skill_observation_report_history_and_removal(
    monkeypatch, tmp_path
):
    if os.getenv("CODEX_RUN_SMOKE") != "1":
        pytest.skip("set CODEX_RUN_SMOKE=1")
    if reason := _skip_reason():
        pytest.skip(reason)

    class Backend(_StubResponsesBackend):
        round = 1
        called = False

        def _script(self, body):
            body["_round"] = self.round
            if body.get("text", {}).get("format", {}).get("name") == "aiops_review":
                return self._response(
                    body,
                    [self._message(json.dumps({"decision": "ACCEPT", "answer": ""}))],
                )
            if self.round == 1 and not self.called:
                self.called = True
                tools = [
                    (child, parent.get("name"))
                    for parent in body.get("tools", [])
                    for child in parent.get("tools", [parent])
                    if child.get("name", "").endswith("studio_load_skill")
                ]
                assert len(tools) == 1
                tool, namespace = tools[0]
                call = self._function_call(tool["name"], {"skill_name": "query-method"})
                call["namespace"] = namespace
                return self._response(body, [call])
            return self._response(body, [self._message(REPORT)])

    backend = Backend()
    base = await backend.start()
    monkeypatch.setenv("MODEL_AGENT_NAME", "synthetic")
    monkeypatch.setenv("MODEL_AGENT_API_BASE", base + "/v1")
    monkeypatch.setenv("MODEL_AGENT_API_KEY", "synthetic")
    monkeypatch.setenv("SHORT_TERM_MEMORY_TYPE", "local")
    monkeypatch.setenv("AIOPS_STATE_DIR", str(tmp_path))
    from examples.codex_ops_assistant.harness_app import create_app
    from veadk.runtime.codex.runtime import shutdown_codex_runtime

    try:
        for number in (1, 2):
            backend.round = number
            config = envelope()
            config["agent_config"]["model_connection"]["api_base"] = base + "/v1"
            config["run_config"] = {"skills": [snapshot()] if number == 1 else []}
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_app()),
                base_url="http://harness",
                timeout=45,
            ) as client:
                async with asyncio.timeout(45):
                    response = await client.post(
                        "/run_sse",
                        json={
                            "app_name": "aiops",
                            "user_id": "fixture",
                            "session_id": "skill-composition",
                            "new_message": {
                                "role": "user",
                                "parts": [
                                    {
                                        "text": "Use the selected incident method."
                                        if number == 1
                                        else "Continue without the removed Skill."
                                    }
                                ],
                            },
                            "harness_config": config,
                        },
                    )
                assert response.status_code == 200
                events = [
                    json.loads(line[6:])
                    for line in response.text.splitlines()
                    if line.startswith("data: ")
                ]
                texts = [
                    part["text"]
                    for event in events
                    if not event.get("partial") and event.get("author") != "user"
                    for part in (event.get("content") or {}).get("parts", [])
                    if part.get("text") and not part.get("thought")
                ]
                assert texts == [REPORT]
                history = (
                    await client.get(
                        "/apps/aiops/users/fixture/sessions/skill-composition"
                    )
                ).json()
                assert REPORT in json.dumps(history, ensure_ascii=False).replace(
                    "\\n", "\n"
                )
            await shutdown_codex_runtime()
        first = [
            b
            for b in backend.requests
            if b["_round"] == 1 and b.get("stream") is not False
        ]
        assert len(first) == 2
        assert "same service and time window" in json.dumps(first[-1]["input"])
        assert "REGISTRY_ERROR" not in json.dumps(first[-1]["input"])
        for body in backend.requests:
            if body["_round"] == 2:
                assert "studio_load_skill" not in json.dumps(body.get("tools", []))
            assert 0 < body["max_output_tokens"] <= 4096
    finally:
        await shutdown_codex_runtime()
        await backend.stop()


@pytest.mark.asyncio
async def test_spawn_catalog_uses_exact_executor_and_optional_policy(agent):
    from agentkit_aiops.runtime.v11_policy import trusted_source
    from agentkit_aiops.runtime.optional_capabilities import OptionalCapabilities
    from veadk.cloud.harness_app.studio_tools import (
        StudioDeferredTool,
        StudioToolDeclaration,
    )

    tool = StudioDeferredTool(
        StudioToolDeclaration(
            name="spawn_agent",
            description="Delegate",
            input_schema={"type": "object"},
            executor_revision="2",
        )
    )
    assert trusted_source(tool) == "a2a"
    agent.tools = [tool]
    agent._aiops_optional_capabilities = OptionalCapabilities(sub_agents=False)
    assert not await agent.canonical_tools()
    agent._aiops_optional_capabilities = OptionalCapabilities(sub_agents=True)
    assert [x.name for x in await agent.canonical_tools()] == ["spawn_agent"]
    wrong = StudioDeferredTool(
        StudioToolDeclaration(
            name="spawn_agent",
            description="Delegate",
            input_schema={"type": "object"},
            executor_revision="unknown",
        )
    )
    with pytest.raises(ValueError):
        trusted_source(wrong)
