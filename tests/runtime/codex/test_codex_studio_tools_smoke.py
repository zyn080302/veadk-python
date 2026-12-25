"""Real native client, Studio HTTP handoff, reviewed result and history.

Loopback model/tool facts are synthetic. This is protocol integration, not a
claim that the Studio page or a deployed child agent has been accepted.
"""

import asyncio
import copy
import json
import os

import httpx
import pytest
from test_codex_runtime_smoke import _skip_reason, _StubResponsesBackend
from test_codex_studio_tools import configuration as generic_configuration


def configuration():
    """Use the current Studio saved-child contract with the same resume cases."""
    result = generic_configuration()
    result["studio_tools"][0].update(
        name="delegate_saved_agent_0", executor_revision="saved-sub-agent-v1"
    )
    return result


def events(response):
    assert response.status_code == 200
    result = [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]
    assert not any(item.get("error") for item in result), result
    return result


def answers(items):
    return [
        part["text"]
        for item in items
        if not item.get("partial")
        for part in (item.get("content") or {}).get("parts", [])
        if part.get("text") and not part.get("thought")
    ]


@pytest.mark.codex_smoke
@pytest.mark.asyncio
@pytest.mark.parametrize("tool_failed", [False, True])
@pytest.mark.parametrize("structured_status", [False, True])
async def test_studio_http_deferred_tool_resume_history_and_removal(
    monkeypatch, tmp_path, tool_failed, structured_status
):
    if os.getenv("CODEX_RUN_SMOKE") != "1":
        pytest.skip("set CODEX_RUN_SMOKE=1")
    reason = _skip_reason()
    if reason:
        pytest.skip(reason)

    class Backend(_StubResponsesBackend):
        requested = False
        followup = False

        def _script(self, body):
            if body.get("text", {}).get("format", {}).get("name") == "aiops_review":
                return self._response(
                    body,
                    [self._message(json.dumps({"decision": "ACCEPT", "answer": ""}))],
                )
            if not self.requested:
                self.requested = True
                tools = [
                    (child, tool.get("name"))
                    for tool in body.get("tools", [])
                    for child in (
                        tool.get("tools", [])
                        if tool.get("type") == "namespace"
                        else [tool]
                    )
                    if child.get("name", "").endswith("delegate_saved_agent_0")
                ]
                assert len(tools) == 1
                tool, namespace = tools[0]
                call = self._function_call(
                    tool["name"], {"prompt": "Inspect the synthetic CPU sample."}
                )
                if namespace != tool["name"]:
                    call["namespace"] = namespace
                return self._response(body, [call])
            text = (
                "Diagnostics query failed; the CPU cause remains unknown."
                if tool_failed
                else "The child reports CPU 95%; SQL attribution remains unknown."
            )
            if self.followup:
                text = (
                    "Earlier diagnosis remains uncertain; no new evidence was queried."
                )
            return self._response(body, [self._message(text)])

    backend = Backend()
    base = await backend.start()
    monkeypatch.setenv("MODEL_AGENT_NAME", "synthetic")
    monkeypatch.setenv("MODEL_AGENT_API_BASE", base + "/v1")
    monkeypatch.setenv("MODEL_AGENT_API_KEY", "synthetic")
    monkeypatch.setenv("MODEL_NAME", "synthetic")
    monkeypatch.setenv("SHORT_TERM_MEMORY_TYPE", "local")
    from examples.codex_ops_assistant.harness_app import build_agent
    from veadk.cloud.harness_app.app import HarnessApp
    from veadk.memory.short_term_memory import ShortTermMemory
    from veadk.runtime.codex.runtime import shutdown_codex_runtime

    memory = ShortTermMemory(
        backend="local", local_db_path=str(tmp_path / "history.sqlite")
    )
    harness = HarnessApp(build_agent(), memory, harness_name="aiops", max_llm_calls=4)
    config = configuration()
    config["agent_config"]["model_connection"]["api_base"] = base + "/v1"
    body = {
        "app_name": "aiops",
        "user_id": "fixture",
        "session_id": "same",
        "streaming": True,
        "new_message": {
            "role": "user",
            "parts": [{"text": "Ask the diagnostics child."}],
        },
        "harness_config": config,
    }
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=harness.app),
            base_url="http://harness",
            timeout=45,
        ) as client:
            async with asyncio.timeout(45):
                first = events(await client.post("/run_sse", json=body))
            calls = [
                (item, part["functionCall"])
                for item in first
                for part in (item.get("content") or {}).get("parts", [])
                if part.get("functionCall")
            ]
            assert len(calls) == 1 and answers(first) == []
            event, call = calls[0]
            assert call["id"] in event["longRunningToolIds"]
            assert call["name"] == "delegate_saved_agent_0"
            assert len(backend.requests) == 1

            result = (
                {"status": "failed", "error": "synthetic diagnostics unavailable"}
                if tool_failed
                else {
                    "status": "completed",
                    "answer": "CPU 95%; SQL execution profile unavailable.",
                    "child_execution": "synthetic-child-run",
                }
            )
            if structured_status:
                # MR1654 spawn_agent uses an A2A-shaped status object.
                result["status"] = {"state": result["status"]}
                if "error" in result:
                    result["message"] = result.pop("error")
            continuation = copy.deepcopy(body)
            continuation["invocation_id"] = event["invocationId"]
            continuation["new_message"] = {
                "role": "user",
                "parts": [
                    {
                        "functionResponse": {
                            "id": call["id"],
                            "name": call["name"],
                            "response": result,
                        }
                    }
                ],
            }
            # Invalid receipts must fail before model work or history mutation.
            for invalid in (
                "call",
                "name",
                "invocation",
                "user",
                "session",
                "app",
                "missing-invocation",
            ):
                rejected = copy.deepcopy(continuation)
                receipt = rejected["new_message"]["parts"][0]["functionResponse"]
                if invalid in {"call", "name"}:
                    receipt["id" if invalid == "call" else "name"] = "unrelated"
                elif invalid == "missing-invocation":
                    rejected.pop("invocation_id")
                else:
                    rejected[
                        {
                            "invocation": "invocation_id",
                            "user": "user_id",
                            "session": "session_id",
                            "app": "app_name",
                        }[invalid]
                    ] = "unrelated"
                before = (
                    await client.get("/apps/aiops/users/fixture/sessions/same")
                ).json()
                denied = await client.post("/run_sse", json=rejected)
                assert denied.status_code == 409, invalid
                assert len(backend.requests) == 1, invalid
                after = (
                    await client.get("/apps/aiops/users/fixture/sessions/same")
                ).json()
                assert before == after, invalid
            async with asyncio.timeout(45):
                second = events(await client.post("/run_sse", json=continuation))
            assert len(answers(second)) == 1
            assert ("failed" if tool_failed else "CPU 95%") in answers(second)[0]
            assert len(backend.requests) == 3
            review_material = json.dumps(backend.requests[-1])
            assert (
                "query failed; not evidence of absence"
                if tool_failed
                else "returned result; verify its scope and business status"
            ) in review_material
            assert (
                "synthetic diagnostics unavailable"
                if tool_failed
                else "synthetic-child-run"
            ) in json.dumps(backend.requests[1])
            assert not any(
                part.get("functionCall")
                for item in second
                for part in (item.get("content") or {}).get("parts", [])
            )
            history = (
                await client.get("/apps/aiops/users/fixture/sessions/same")
            ).json()
            assert answers(second)[0] in json.dumps(history)
            duplicate = await client.post("/run_sse", json=continuation)
            assert duplicate.status_code == 409
            assert len(backend.requests) == 3

        # Recreate the Harness against the same store, remove the tool, and
        # prove that valid history is present but execution permission is gone.
        await shutdown_codex_runtime()
        harness = HarnessApp(
            build_agent(), memory, harness_name="aiops", max_llm_calls=4
        )
        backend.followup = True
        followup = copy.deepcopy(body)
        followup["harness_config"]["studio_tools"] = []
        followup["new_message"] = {
            "role": "user",
            "parts": [{"text": "What remains uncertain?"}],
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=harness.app),
            base_url="http://harness",
            timeout=45,
        ) as client:
            async with asyncio.timeout(45):
                third = events(await client.post("/run_sse", json=followup))
            assert answers(third) == [
                "Earlier diagnosis remains uncertain; no new evidence was queried."
            ]
        request = backend.requests[-2]
        assert answers(second)[0] in json.dumps(request)
        assert "delegate_saved_agent_0" not in json.dumps(request.get("tools", []))
        assert len(backend.requests) == 5
        assert all(
            isinstance(req.get("max_output_tokens"), int)
            and req["max_output_tokens"] > 0
            for req in backend.requests
        )
    finally:
        await shutdown_codex_runtime()
        await backend.stop()


@pytest.mark.codex_smoke
@pytest.mark.asyncio
async def test_expired_studio_deadline_delivers_without_investigation(
    monkeypatch, tmp_path
):
    import time

    if os.getenv("CODEX_RUN_SMOKE") != "1":
        pytest.skip("set CODEX_RUN_SMOKE=1")
    reason = _skip_reason()
    if reason:
        pytest.skip(reason)

    class Backend(_StubResponsesBackend):
        def _script(self, body):
            assert body.get("stream") is False
            assert not body.get("tools")
            text = (
                json.dumps({"decision": "ACCEPT", "answer": ""})
                if body.get("text", {}).get("format", {}).get("name") == "aiops_review"
                else "CPU is user-reported as 95%; the SQL profile is missing, so the cause is unknown."
            )
            return self._response(body, [self._message(text)])

    backend = Backend()
    base = await backend.start()
    monkeypatch.setenv("MODEL_AGENT_NAME", "synthetic")
    monkeypatch.setenv("MODEL_AGENT_API_BASE", base + "/v1")
    monkeypatch.setenv("MODEL_AGENT_API_KEY", "synthetic")
    monkeypatch.setenv("MODEL_NAME", "synthetic")
    monkeypatch.setenv("SHORT_TERM_MEMORY_TYPE", "local")
    from examples.codex_ops_assistant.harness_app import build_agent
    from veadk.cloud.harness_app.app import HarnessApp
    from veadk.memory.short_term_memory import ShortTermMemory
    from veadk.runtime.codex.runtime import shutdown_codex_runtime

    memory = ShortTermMemory(
        backend="local", local_db_path=str(tmp_path / "expired.sqlite")
    )
    harness = HarnessApp(build_agent(), memory, harness_name="aiops", max_llm_calls=4)
    config = configuration()
    config["agent_config"]["model_connection"]["api_base"] = base + "/v1"
    config["run_config"] = {
        "deadline_unix_ms": int((time.time() - 10) * 1000),
        "finalization_reserve_seconds": 60,
    }
    body = {
        "app_name": "aiops",
        "user_id": "fixture",
        "session_id": "expired",
        "streaming": True,
        "new_message": {
            "role": "user",
            "parts": [{"text": "CPU is 95%; SQL profile missing. What caused it?"}],
        },
        "harness_config": config,
    }
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=harness.app),
            base_url="http://harness",
            timeout=45,
        ) as client:
            async with asyncio.timeout(45):
                received = events(await client.post("/run_sse", json=body))
            assert len(answers(received)) == 1
            assert "SQL profile is missing" in answers(received)[0]
            assert len(backend.requests) == 2
            history = (
                await client.get("/apps/aiops/users/fixture/sessions/expired")
            ).json()
            assert answers(received)[0] in json.dumps(history)
            assert received[-1]["customMetadata"]["codex_run_status"] == "failed"
            assert all(req["max_output_tokens"] > 0 for req in backend.requests)
    finally:
        await shutdown_codex_runtime()
        await backend.stop()
