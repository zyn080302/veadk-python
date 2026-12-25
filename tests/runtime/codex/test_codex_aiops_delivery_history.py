"""Actual native recovery and reviewed history across recreated Harness apps."""

import asyncio
import json
import os

import httpx
import pytest
from fastapi import HTTPException
from test_codex_runtime_smoke import _skip_reason, _StubResponsesBackend


@pytest.mark.codex_smoke
@pytest.mark.asyncio
@pytest.mark.parametrize("native_failure", [False, True, "length"])
async def test_corrected_answer_is_the_only_assistant_history_on_followup(
    monkeypatch, tmp_path, native_failure
):
    if os.getenv("CODEX_RUN_SMOKE") != "1":
        pytest.skip("set CODEX_RUN_SMOKE=1")
    reason = _skip_reason()
    if reason:
        pytest.skip(reason)
    raw = "Unreviewed claim: SQL is definitely the cause."
    reviewed = "CPU is reported as 94%; the SQL profile is unavailable, so attribution remains unknown."

    class Backend(_StubResponsesBackend):
        round = 1

        def _script(self, body):
            body["_round"] = self.round
            if body.get("text", {}).get("format", {}).get("name") == "aiops_review":
                return self._response(
                    body,
                    [
                        self._message(
                            json.dumps({"decision": "REPLACE", "answer": reviewed})
                        )
                    ],
                )
            if body.get("stream") is False:
                return self._response(body, [self._message(raw)])
            if native_failure == "length" and self.round == 1:
                return {
                    **self._response(body, []),
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_output_tokens"},
                }
            if native_failure and self.round == 1:
                raise HTTPException(status_code=503, detail="synthetic unavailable")
            return self._response(body, [self._message(raw)])

    backend = Backend()
    base = await backend.start()
    monkeypatch.setenv("MODEL_AGENT_NAME", "synthetic-model")
    monkeypatch.setenv("MODEL_AGENT_API_BASE", base + "/v1")
    monkeypatch.setenv("MODEL_AGENT_API_KEY", "synthetic")
    monkeypatch.setenv("SHORT_TERM_MEMORY_TYPE", "local")
    monkeypatch.setenv("AIOPS_STATE_DIR", str(tmp_path))
    from examples.codex_ops_assistant.harness_app import create_app
    from veadk.runtime.codex.runtime import shutdown_codex_runtime

    try:
        for number in (1, 2):
            backend.round = number
            app = create_app()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://harness",
                timeout=45,
            ) as client:
                root = "/apps/aiops/users/fixture/sessions"
                if number == 1:
                    assert (
                        await client.post(root, json={"id": "persist"})
                    ).status_code == 200
                else:
                    restored = (await client.get(root + "/persist")).text
                    assert raw not in restored and reviewed in restored
                async with asyncio.timeout(45):
                    result = await client.post(
                        "/run_sse",
                        json={
                            "app_name": "aiops",
                            "user_id": "fixture",
                            "session_id": "persist",
                            "streaming": True,
                            "new_message": {
                                "role": "user",
                                "parts": [
                                    {
                                        "text": "CPU is 94%; SQL profile unavailable. What can be concluded?"
                                        if number == 1
                                        else "Does the earlier evidence confirm SQL causality?"
                                    }
                                ],
                            },
                        },
                    )
                events = [
                    json.loads(line[6:])
                    for line in result.text.splitlines()
                    if line.startswith("data: ")
                ]
                answers = [
                    p["text"]
                    for e in events
                    if e.get("author") != "user" and not e.get("partial")
                    for p in (e.get("content") or {}).get("parts", [])
                    if p.get("text") and not p.get("thought")
                ]
                assert answers == [reviewed]
                assert raw not in result.text
                if native_failure and number == 1:
                    final = next(
                        e for e in events if e.get("content") and not e.get("partial")
                    )
                    assert final["customMetadata"]["codex_run_status"] == "failed"
                    assert final["customMetadata"]["codex_reply_emitted"] is True
                    if native_failure == "length":
                        assert any(e.get("errorCode") for e in events)
            await shutdown_codex_runtime()
        native_second = [
            body
            for body in backend.requests
            if body["_round"] == 2 and body.get("stream") is not False
        ]
        assert len(native_second) == 1
        assert reviewed in json.dumps(native_second[0])
        assert raw not in json.dumps(native_second[0])
        recovery = [
            body
            for body in backend.requests
            if body.get("stream") is False
            and body.get("text", {}).get("format", {}).get("name") != "aiops_review"
        ]
        assert len(recovery) == int(bool(native_failure))
        reviews = [
            body
            for body in backend.requests
            if body.get("text", {}).get("format", {}).get("name") == "aiops_review"
        ]
        assert len(reviews) == 2
        for body in recovery + reviews:
            assert body["tools"] == [] and body["tool_choice"] == "none"
            assert 0 < body["max_output_tokens"] <= 4096
    finally:
        await shutdown_codex_runtime()
        await backend.stop()


@pytest.mark.codex_smoke
@pytest.mark.asyncio
@pytest.mark.parametrize("http_status", [401, 403])
async def test_native_auth_failure_does_not_start_delivery(monkeypatch, http_status):
    if os.getenv("CODEX_RUN_SMOKE") != "1":
        pytest.skip("set CODEX_RUN_SMOKE=1")
    reason = _skip_reason()
    if reason:
        pytest.skip(reason)
    from examples.codex_ops_assistant.harness_app import build_agent
    from google.adk.runners import Runner
    from google.adk.sessions.in_memory_session_service import InMemorySessionService
    from google.genai import types
    from veadk.runtime.codex.runtime import shutdown_codex_runtime

    class Backend(_StubResponsesBackend):
        def _script(self, body):
            raise HTTPException(status_code=http_status, detail="synthetic denial")

    backend = Backend()
    base = await backend.start()
    monkeypatch.setenv("MODEL_AGENT_NAME", "synthetic-model")
    monkeypatch.setenv("MODEL_AGENT_API_BASE", base + "/v1")
    monkeypatch.setenv("MODEL_AGENT_API_KEY", "synthetic")
    session_service = InMemorySessionService()
    await session_service.create_session(
        app_name="aiops", user_id="fixture", session_id="denied"
    )
    runner = Runner(
        app_name="aiops", agent=build_agent(), session_service=session_service
    )
    events = []
    try:
        with pytest.raises(Exception) as failure:
            async for event in runner.run_async(
                user_id="fixture",
                session_id="denied",
                new_message=types.Content(
                    role="user", parts=[types.Part(text="CPU is 94%; investigate.")]
                ),
            ):
                events.append(event)
        assert getattr(failure.value, "http_status_code", None) == http_status
        assert len(backend.requests) == 1
        assert not any(e.content for e in events if not e.partial)
    finally:
        await shutdown_codex_runtime()
        await backend.stop()
