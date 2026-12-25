# Copyright (c) 2025 Beijing Volcano Engine Technology Co., Ltd. and/or its affiliates.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Actual Studio HTTP envelope through installed Codex and real local MCP.

The model and operational facts are synthetic; this is not production acceptance.
"""

import asyncio
import contextlib
import json
import os
import socket

import httpx
import pytest
import uvicorn

from test_codex_runtime_smoke import _StubResponsesBackend, _skip_reason
from test_codex_aiops_incident_report import REPORT


def report(marker):
    return REPORT + "\n\n" + marker


def is_review(body):
    return body.get("text", {}).get("format", {}).get("name") == "aiops_review"


@pytest.mark.codex_smoke
@pytest.mark.asyncio
@pytest.mark.parametrize("protocol_route", ["legacy", "/run", "/run_sse"])
async def test_studio_http_mcp_removal_and_model_change(monkeypatch, protocol_route):
    if os.getenv("CODEX_RUN_SMOKE") != "1":
        pytest.skip("set CODEX_RUN_SMOKE=1 for installed native client")
    reason = _skip_reason()
    if reason:
        pytest.skip(reason)
    monkeypatch.setenv("MODEL_AGENT_API_KEY", "synthetic")
    monkeypatch.setenv("MODEL_NAME", "synthetic")
    monkeypatch.setenv("SHORT_TERM_MEMORY_TYPE", "local")
    from mcp.server.fastmcp import FastMCP
    from examples.codex_ops_assistant.harness_app import INSTRUCTION, build_agent
    from veadk.cloud.harness_app.app import HarnessApp
    from veadk.memory.short_term_memory import ShortTermMemory
    from veadk.runtime.codex.runtime import shutdown_codex_runtime
    from veadk.cloud.harness_app import utils as harness_utils

    created_toolsets = []
    build_toolset = harness_utils._build_mcp_toolset

    def capture_toolset(server):
        toolset = build_toolset(server)
        created_toolsets.append(toolset)
        return toolset

    monkeypatch.setattr(harness_utils, "_build_mcp_toolset", capture_toolset)

    observed = []
    mcp = FastMCP("synthetic-facts", stateless_http=True)

    @mcp.tool()
    def studio_sample():
        """Return only the synthetic CPU sample."""
        observed.append("sample")
        return {"cpu_percent": 95, "sql_profile": "unavailable"}

    class Backend(_StubResponsesBackend):
        round = 1
        sent = False

        def _script(self, body):
            body["_round"] = self.round
            if is_review(body):
                return self._response(
                    body,
                    [self._message(json.dumps({"decision": "ACCEPT", "answer": ""}))],
                )
            if self.round == 1 and not self.sent:
                self.sent = True
                entries = [
                    (child, tool.get("name"))
                    for tool in body.get("tools", [])
                    for child in (
                        tool.get("tools", [])
                        if tool.get("type") == "namespace"
                        else [tool]
                    )
                    if child.get("name", "").endswith("studio_sample")
                ]
                if not entries:
                    return self._response(body, [self._message("missing tool")])
                tool, namespace = entries[0]
                call = self._function_call(tool["name"], {})
                if namespace != tool["name"]:
                    call["namespace"] = namespace
                return self._response(body, [call])
            return self._response(
                body, [self._message(report(f"CPU95-SQL-unknown-round-{self.round}"))]
            )

    backend = Backend()
    base = await backend.start()
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(32)
    sock.setblocking(False)
    mcp_url = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
    server = uvicorn.Server(
        uvicorn.Config(
            mcp.streamable_http_app(), log_level="critical", access_log=False
        )
    )
    server_task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(5):
            while not server.started:
                await asyncio.sleep(0.01)
        monkeypatch.setenv("MODEL_AGENT_NAME", "base-model")
        monkeypatch.setenv("MODEL_AGENT_API_BASE", base + "/v1")
        agent = build_agent()
        from agentkit_aiops.runtime.harness_protocol import protocol_adapter

        harness = HarnessApp(
            agent,
            ShortTermMemory(backend="local"),
            harness_name="studio_ops",
            max_llm_calls=4,
            protocol_adapter=protocol_adapter(),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=harness.app),
            base_url="http://harness",
            timeout=40,
        ) as client:
            for number in (1, 2):
                backend.round = number
                body = {
                    "app_name": "studio_ops",
                    "user_id": "fixture",
                    "session_id": "same-session",
                    "streaming": True,
                    "new_message": {
                        "role": "user",
                        "parts": [{"text": f"round {number}"}],
                    },
                    "harness_config": {
                        "agent_config": {
                            "name": "AI OPS fixture",
                            "runtime": "codex",
                            "instruction": f"policy-{number}",
                            "model_name": f"model-{number}",
                            "model_connection": {
                                "provider": "openai",
                                "api_base": base + "/v1",
                                "api_key": "synthetic",
                            },
                            "model_extra_config": {"max_output_tokens": 256},
                            "model_token_limits": {
                                "max_input_tokens": 80000,
                                "max_output_tokens": 256 // number,
                            },
                            "mcp_servers": [
                                {"id": "sample", "url": mcp_url, "api_key": ""}
                            ]
                            if number == 1
                            else [],
                            "resource_capabilities": {
                                "knowledgebase": None,
                                "skills": [],
                            },
                        },
                        "studio_tools": [],
                        "run_config": {
                            "thinking": "disabled" if number == 1 else "enabled",
                            "skills": [],
                            "studio_context": {"skills": []},
                        },
                    },
                }
                if protocol_route != "legacy":
                    config = body["harness_config"]
                    flat = config["agent_config"]
                    config["protocol_version"] = "studio-harness/v2.0"
                    config["agent_config"] = {
                        "apiVersion": "agentkit/v1",
                        "kind": "Agent",
                        "cloud": {
                            "provider": "volcengine",
                            "region": "cn-beijing",
                            "project": "default",
                        },
                        "agent": {
                            "name": "aiops_fixture",
                            "instruction": flat["instruction"],
                            "models": {"model": flat["model_name"]},
                        },
                    }
                    config["resolved"] = {
                        k: v
                        for k, v in flat.items()
                        if k not in {"name", "runtime", "instruction"}
                    }
                    config["resolved"].update(
                        model_api="responses", instruction_mode="append"
                    )
                async with asyncio.timeout(40):
                    result = await client.post(
                        "/run_sse" if protocol_route == "legacy" else protocol_route,
                        json=body,
                    )
                assert result.status_code == 200
                events = [
                    json.loads(line[6:])
                    for line in result.text.splitlines()
                    if line.startswith("data: ")
                ]
                if protocol_route == "/run":
                    events = result.json()
                finals = [
                    part["text"]
                    for event in events
                    if not event.get("partial")
                    for part in (event.get("content") or {}).get("parts", [])
                    if part.get("text") and not part.get("thought")
                ]
                assert finals == [report(f"CPU95-SQL-unknown-round-{number}")]
                assert len(created_toolsets) == 1
                toolset = created_toolsets[0]
                assert not toolset._mcp_session_manager._sessions
                params = toolset._connection_params
                assert {"timeout", "sse_read_timeout"} <= params.model_fields_set
                assert params.timeout == 5.0 and params.sse_read_timeout == 300.0
            history = (
                await client.get("/apps/studio_ops/users/fixture/sessions/same-session")
            ).json()
            assert all(
                f"CPU95-SQL-unknown-round-{n}" in json.dumps(history) for n in (1, 2)
            )
        assert observed == ["sample"]
        assert len(backend.requests) == 5
        native_requests = [r for r in backend.requests if not is_review(r)]
        review_requests = [r for r in backend.requests if r not in native_requests]
        assert len(native_requests) == 3 and len(review_requests) == 2
        assert all(
            r["tools"] == [] and r["tool_choice"] == "none" for r in review_requests
        )
        for request in review_requests:
            number = request["_round"]
            assert f"policy-{number}" in json.dumps(request["input"])
            assert f"policy-{3 - number}" not in json.dumps(request["input"])
            assert request["max_output_tokens"] == 256 // number
        assert all(
            request["model"] == f"model-{request['_round']}"
            for request in backend.requests
        )
        last = native_requests[-1]
        assert last["tools"] == [] and last["max_output_tokens"] == 128
        assert all("reasoning" not in body for body in native_requests[:-1])
        assert last["thinking"] == {"type": "enabled"}
        assert last["reasoning"]["effort"] == "medium"
        assert "policy-2" in json.dumps(
            last
        ) and "CPU95-SQL-unknown-round-1" in json.dumps(last)
        assert "policy-1" not in json.dumps(last)
        assert agent.instruction == INSTRUCTION and agent.tools == []
    finally:
        await shutdown_codex_runtime()
        await backend.stop()
        server.should_exit = True
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(server_task, 5)
        sock.close()


@pytest.mark.codex_smoke
@pytest.mark.asyncio
async def test_aiops_factory_reopens_history_after_runtime_shutdown(
    monkeypatch, tmp_path
):
    """The shipped factory must recover facts from its actual SQLite store."""
    if os.getenv("CODEX_RUN_SMOKE") != "1":
        pytest.skip("set CODEX_RUN_SMOKE=1 for installed native client")
    reason = _skip_reason()
    if reason:
        pytest.skip(reason)
    monkeypatch.setenv("MODEL_AGENT_API_KEY", "synthetic")
    monkeypatch.setenv("MODEL_AGENT_NAME", "synthetic-model")
    monkeypatch.setenv("SHORT_TERM_MEMORY_TYPE", "local")
    monkeypatch.setenv("AIOPS_STATE_DIR", str(tmp_path))
    from examples.codex_ops_assistant.harness_app import INSTRUCTION, create_app
    from veadk.runtime.codex.runtime import shutdown_codex_runtime

    class Backend(_StubResponsesBackend):
        def _script(self, body):
            if is_review(body):
                return self._response(
                    body,
                    [self._message(json.dumps({"decision": "ACCEPT", "answer": ""}))],
                )
            number = sum(not is_review(r) for r in self.requests)
            return self._response(body, [self._message(report(f"saved-fact-{number}"))])

    backend = Backend()
    base = await backend.start()
    monkeypatch.setenv("MODEL_AGENT_API_BASE", base + "/v1")
    try:
        for number in (1, 2):
            # Recreate the real entry and its store; no in-memory transcript
            # is passed to the second application or native client process.
            app = create_app()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://harness",
                timeout=40,
            ) as client:
                sessions = "/apps/aiops/users/fixture/sessions"
                if number == 1:
                    created = await client.post(
                        sessions, json={"id": "persisted-session"}
                    )
                    assert created.status_code == 200
                else:
                    restored = await client.get(sessions + "/persisted-session")
                    assert restored.status_code == 200
                    assert "saved-fact-1" in restored.text
                async with asyncio.timeout(40):
                    response = await client.post(
                        "/run_sse",
                        json={
                            "app_name": "aiops",
                            "user_id": "fixture",
                            "session_id": "persisted-session",
                            "streaming": True,
                            "new_message": {
                                "role": "user",
                                "parts": [{"text": f"question-{number}"}],
                            },
                        },
                    )
                assert response.status_code == 200
                events = [
                    json.loads(line[6:])
                    for line in response.text.splitlines()
                    if line.startswith("data: ")
                ]
                assert not any(event.get("error") for event in events)
                finals = [
                    part["text"]
                    for event in events
                    if not event.get("partial")
                    for part in (event.get("content") or {}).get("parts", [])
                    if part.get("text") and not part.get("thought")
                ]
                assert finals == [report(f"saved-fact-{number}")]
                history = await client.get(
                    "/apps/aiops/users/fixture/sessions/persisted-session"
                )
                for previous in range(1, number + 1):
                    assert f"saved-fact-{previous}" in history.text
            await shutdown_codex_runtime()
        assert len(backend.requests) == 4
        native_requests = [r for r in backend.requests if not is_review(r)]
        assert len(native_requests) == 2
        second = json.dumps(native_requests[-1])
        assert "question-1" in second and "saved-fact-1" in second
        assert all(request["max_output_tokens"] == 4096 for request in backend.requests)
        assert all(request["tools"] == [] for request in backend.requests)
        for request in native_requests:
            # Compare decoded developer text, not JSON-escaped wire bytes.
            # The full policy must survive both initial and restored threads;
            # a matching fragment elsewhere in history is insufficient.
            instructions = [request.get("instructions") or ""]
            for item in request.get("input", []):
                if item.get("role") != "developer":
                    continue
                content = item.get("content", [])
                if isinstance(content, str):
                    instructions.append(content)
                else:
                    instructions.extend(part.get("text", "") for part in content)
            assert " ".join(INSTRUCTION.split()) in " ".join(
                " ".join(instructions).split()
            )
    finally:
        await shutdown_codex_runtime()
        await backend.stop()
