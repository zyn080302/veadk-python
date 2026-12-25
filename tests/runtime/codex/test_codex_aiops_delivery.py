"""Exercise the shipped AI OPS callbacks through real CLI/HTTP/history.

Provider decisions and operational evidence are synthetic. These cases verify
execution and isolation, not real-model diagnostic quality.
"""

import asyncio
import json
import os

import httpx
import pytest

from test_codex_runtime_smoke import _StubResponsesBackend, _skip_reason


@pytest.mark.codex_smoke
@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["REPLACE", "REJECT"])
async def test_aiops_reviews_actual_answer_before_history(
    monkeypatch, tmp_path, decision
):
    if os.getenv("CODEX_RUN_SMOKE") != "1":
        pytest.skip("set CODEX_RUN_SMOKE=1")
    reason = _skip_reason()
    if reason:
        pytest.skip(reason)
    question = "CPU is 94%; the SQL profile has not been provided. Is SQL the cause?"
    incorrect = "SQL is confirmed as the root cause; there are no slow-query records."
    corrected = "CPU is reported as 94%. The SQL profile has not been provided or queried, so SQL causality is unconfirmed."

    class Backend(_StubResponsesBackend):
        def _script(self, body):
            review = (
                body.get("text", {}).get("format", {}).get("name") == "aiops_review"
            )
            text = (
                json.dumps(
                    {
                        "decision": decision,
                        "answer": corrected if decision == "REPLACE" else "",
                    }
                )
                if review
                else incorrect
            )
            return self._response(body, [self._message(text)])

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
        app = create_app()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://harness",
            timeout=40,
        ) as client:
            path = "/apps/aiops/users/fixture/sessions/reviewed"
            created = await client.post(
                "/apps/aiops/users/fixture/sessions", json={"id": "reviewed"}
            )
            assert created.status_code == 200
            async with asyncio.timeout(40):
                response = await client.post(
                    "/run_sse",
                    json={
                        "app_name": "aiops",
                        "user_id": "fixture",
                        "session_id": "reviewed",
                        "streaming": True,
                        "new_message": {"role": "user", "parts": [{"text": question}]},
                    },
                )
            events = [
                json.loads(line[6:])
                for line in response.text.splitlines()
                if line.startswith("data: ")
            ]
            answers = [
                part["text"]
                for event in events
                if not event.get("partial") and event.get("author") != "user"
                for part in (event.get("content") or {}).get("parts", [])
                if part.get("text") and not part.get("thought")
            ]
            assert len(answers) == 1
            assert incorrect not in response.text
            assert "94%" in answers[0] and "SQL" in answers[0]
            if decision == "REPLACE":
                assert answers == [corrected]
            else:
                assert "SQL profile has not been provided" in answers[0]
            final = next(
                event
                for event in events
                if any(
                    part.get("text") == answers[0]
                    for part in (event.get("content") or {}).get("parts", [])
                )
            )
            receipt = final["actions"]["stateDelta"]["aiops:last_delivery"]
            assert receipt["outcome"] == (
                "corrected" if decision == "REPLACE" else "evidence_only"
            )
            assert receipt["calls"] == 1
            assert receipt["invocation_id"] == final["invocationId"]
            assert receipt["review_started"] is True
            assert "synthetic" not in json.dumps(receipt)
            history = await client.get(path)
            assert incorrect not in history.text
            persisted = [
                part.get("text")
                for event in history.json().get("events", [])
                if event.get("author") != "user"
                for part in (event.get("content") or {}).get("parts", [])
            ]
            assert answers[0] in persisted
            assert history.json()["state"]["aiops:last_delivery"] == receipt
        assert len(backend.requests) == 2
        review = backend.requests[-1]
        assert review["tools"] == [] and review["tool_choice"] == "none"
        assert review["model"] == "synthetic-model"
        assert 0 < review["max_output_tokens"] <= 4096
        assert incorrect in json.dumps(review) and question in json.dumps(review)
    finally:
        await shutdown_codex_runtime()
        await backend.stop()
