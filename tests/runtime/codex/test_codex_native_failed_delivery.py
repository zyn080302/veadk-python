"""Native terminal failure must select error recovery, never normal review."""

import asyncio
from types import SimpleNamespace

import pytest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from openai_codex.generated.v2_all import TurnCompletedNotification

from test_codex_completed_delivery import _CompletedThenBrokenCodex, _answers
from test_codex_turn_contract import _run_turn
from scripted_backend import Round


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "interrupted", "missing", "completed"])
async def test_native_terminal_selects_review_recovery_or_cancel(monkeypatch, status):
    calls = []

    class Terminal(_CompletedThenBrokenCodex):
        tail_error = None
        completion_status = "completed"

        async def thread_start(self, **kwargs):
            inner = await super().thread_start(**kwargs)

            async def turn(input_items, **turn_kwargs):
                handle = await inner.turn(input_items, **turn_kwargs)

                async def stream():
                    async for note in handle.stream():
                        if getattr(note, "method", None) != "turn/completed":
                            yield note
                        elif status != "missing":
                            yield SimpleNamespace(
                                method="turn/completed",
                                payload=TurnCompletedNotification.model_validate(
                                    {
                                        "threadId": "delivery-thread",
                                        "turn": {
                                            "id": handle.id,
                                            "items": [],
                                            "status": status,
                                            "error": {
                                                "message": "synthetic failure",
                                                "codexErrorInfo": {
                                                    "httpConnectionFailed": {
                                                        "httpStatusCode": 503
                                                    }
                                                },
                                            }
                                            if status == "failed"
                                            else None,
                                        },
                                    }
                                ),
                            )

                return SimpleNamespace(
                    id=handle.id, stream=stream, interrupt=handle.interrupt
                )

            return SimpleNamespace(turn=turn)

    def review(callback_context, llm_response):
        calls.append("review")
        return llm_response

    def recover(callback_context, llm_request, error):
        assert not isinstance(error, asyncio.CancelledError)
        calls.append("recovery")
        return LlmResponse(
            content=types.Content(
                role="model", parts=[types.Part(text="Evidence-based recovery")]
            )
        )

    events, session, _, error = await _run_turn(
        monkeypatch,
        plan=(Round(text="Native draft", usage=(10, 4)),),
        agent_kwargs={
            "after_model_callback": review,
            "on_model_error_callback": recover,
        },
        codex_class=Terminal,
    )
    assert error is None
    if status == "completed":
        assert calls == ["review"]
        assert _answers(events) == ["Native draft"]
    elif status == "interrupted":
        assert calls == []
        assert _answers(events) == []
    else:
        assert calls == ["recovery"]
        assert _answers(events) == ["Evidence-based recovery"]
        final = next(e for e in events if e.content and e.is_final_response())
        assert final.custom_metadata["codex_run_status"] == "failed"
    assert _answers(session.events) == _answers(events)
