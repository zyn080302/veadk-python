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

"""A completed native answer must survive a subsequent transport failure."""

import asyncio

import pytest
from types import SimpleNamespace
from openai_codex.generated.v2_all import TurnCompletedNotification


from test_codex_turn_contract import _run_turn
from scripted_backend import Round
import fake_codex_sdk


class _CompletedThenBrokenCodex(fake_codex_sdk.ShimDrivingCodex):
    completion_status = "completed"
    tail_error = RuntimeError

    async def thread_start(self, **kwargs):
        inner = await super().thread_start(**kwargs)

        async def turn(input_items, **turn_kwargs):
            handle = await inner.turn(input_items, **turn_kwargs)

            async def stream():
                async for note in handle.stream():
                    if type(note.payload).__name__ == "TurnCompletedNotification":
                        # Strict actual SDK validation: the older shared double
                        # omits method/threadId/items and silently uses a stub.
                        if self.completion_status is None:
                            continue
                        yield SimpleNamespace(
                            method="turn/completed",
                            payload=TurnCompletedNotification.model_validate(
                                {
                                    "threadId": "delivery-thread",
                                    "turn": {
                                        "id": handle.id,
                                        "items": [],
                                        "status": self.completion_status,
                                        "error": None,
                                    },
                                }
                            ),
                        )
                    else:
                        yield note
                if self.tail_error is not None:
                    raise self.tail_error("codex stream dropped after completion")

            return SimpleNamespace(
                id=handle.id, stream=stream, interrupt=handle.interrupt
            )

        return SimpleNamespace(turn=turn)


def _answers(events):
    return [
        p.text
        for e in events
        if e.author != "user" and e.is_final_response() and e.content
        for p in e.content.parts or []
        if p.text and not p.thought
    ]


@pytest.mark.asyncio
async def test_completed_answer_is_reviewed_and_persisted_before_transport_error(
    monkeypatch,
):
    reviews = []

    def review(callback_context, llm_response):
        reviews.append(llm_response.content.parts[0].text)
        llm_response.content.parts[
            0
        ].text = "CPU is 94%; SQL attribution is unavailable."

    events, session, backend, error = await _run_turn(
        monkeypatch,
        plan=(
            Round(text="CPU is 94%; SQL is definitely the root cause.", usage=(10, 4)),
        ),
        agent_kwargs={"after_model_callback": review},
        codex_class=_CompletedThenBrokenCodex,
    )
    assert isinstance(error, RuntimeError)
    assert len(backend.calls) == 1
    assert reviews == ["CPU is 94%; SQL is definitely the root cause."]
    assert _answers(events) == ["CPU is 94%; SQL attribution is unavailable."]
    assert _answers(session.events) == _answers(events)


@pytest.mark.asyncio
async def test_failed_review_never_releases_raw_completed_answer(monkeypatch):
    reviews = []

    def review(callback_context, llm_response):
        reviews.append(True)
        raise ValueError("review rejected")

    events, session, _, error = await _run_turn(
        monkeypatch,
        plan=(Round(text="Unreviewed diagnosis", usage=(10, 4)),),
        agent_kwargs={"after_model_callback": review},
        codex_class=_CompletedThenBrokenCodex,
    )
    assert isinstance(error, ValueError)
    assert str(error) == "review rejected"
    assert reviews == [True]
    assert _answers(events) == []
    assert _answers(session.events) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,error_type",
    [
        (None, RuntimeError),
        ("failed", RuntimeError),
        ("interrupted", RuntimeError),
        ("completed", asyncio.CancelledError),
    ],
)
async def test_unfinished_or_cancelled_turn_does_not_release_draft(
    monkeypatch, status, error_type
):
    reviews = []

    class Interrupted(_CompletedThenBrokenCodex):
        completion_status = status
        tail_error = error_type

    def review(callback_context, llm_response):
        reviews.append(True)

    events, session, _, error = await _run_turn(
        monkeypatch,
        plan=(Round(text="Draft diagnosis", usage=(10, 4)),),
        agent_kwargs={"after_model_callback": review},
        codex_class=Interrupted,
    )
    # ADK Runner consumes cancellation; the runtime must still emit no answer.
    assert (
        error is None
        if error_type is asyncio.CancelledError
        else isinstance(error, error_type)
    )
    assert reviews == []
    assert _answers(events) == _answers(session.events) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_failure", [False, True])
async def test_reviewed_answer_survives_cleanup_and_is_not_replaced(
    monkeypatch, cleanup_failure
):
    reviews, fallbacks = [], []

    class Completed(_CompletedThenBrokenCodex):
        tail_error = None

        async def __aexit__(self, *exc):
            if cleanup_failure:
                raise RuntimeError("cleanup failed")

    def review(callback_context, llm_response):
        reviews.append(True)
        llm_response.content.parts[0].text = "Reviewed: CPU is 94%."

    def fallback(callback_context, llm_request, error):
        from google.adk.models.llm_response import LlmResponse
        from google.genai import types

        fallbacks.append(True)
        return LlmResponse(
            content=types.Content(role="model", parts=[types.Part(text="fallback")])
        )

    events, session, _, error = await _run_turn(
        monkeypatch,
        plan=(Round(text="CPU is 94%.", usage=(10, 4)),),
        agent_kwargs={
            "after_model_callback": review,
            "on_model_error_callback": fallback,
        },
        codex_class=Completed,
    )
    # CodexLease closes the process best-effort; cleanup failure is logged.
    assert error is None
    assert reviews == [True]
    assert fallbacks == []
    assert _answers(events) == _answers(session.events) == ["Reviewed: CPU is 94%."]


@pytest.mark.asyncio
@pytest.mark.parametrize("broken_tail", [False, True])
async def test_delivery_review_has_its_own_finite_window(monkeypatch, broken_tail):
    reviews, cancelled = [], []

    class Completed(_CompletedThenBrokenCodex):
        tail_error = RuntimeError if broken_tail else None

    async def review(callback_context, llm_response):
        reviews.append(True)
        try:
            await asyncio.sleep(0.15)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    events, session, _, error = await _run_turn(
        monkeypatch,
        plan=(Round(text="CPU is 94%.", usage=(10, 4)),),
        agent_kwargs={
            "after_model_callback": review,
            "codex_runtime_config": {"delivery_timeout_seconds": 0.02},
        },
        codex_class=Completed,
    )
    assert isinstance(error, asyncio.TimeoutError)
    assert reviews == cancelled == [True]
    assert _answers(events) == _answers(session.events) == []


@pytest.mark.parametrize("value", [None, 0, -1, float("inf"), float("nan")])
def test_invalid_delivery_window_rejected(value):
    from pydantic import ValidationError
    from veadk.runtime.codex.config import CodexRuntimeConfig

    with pytest.raises(ValidationError):
        CodexRuntimeConfig(delivery_timeout_seconds=value)


def _partial_answer(text):
    from google.adk.models.llm_response import LlmResponse
    from google.genai import types

    return LlmResponse(
        content=types.Content(role="model", parts=[types.Part(text=text)])
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("timed_out", [False, True])
async def test_error_answer_keeps_execution_failure_and_persists(
    monkeypatch, timed_out
):
    from veadk.runtime.codex import metrics
    from veadk.runtime.codex.turn_control import CodexTurnTimeout

    error_type = CodexTurnTimeout if timed_out else RuntimeError
    expected_status = "timeout" if timed_out else "failed"
    recorded_status, fallbacks = [], []

    class Failed(_CompletedThenBrokenCodex):
        completion_status = "failed"
        tail_error = (
            staticmethod(
                lambda _message: CodexTurnTimeout("delivery-turn", 0.01, "interrupted")
            )
            if timed_out
            else RuntimeError
        )

    def fallback(callback_context, llm_request, error):
        fallbacks.append(type(error))
        return _partial_answer("CPU is 94%; SQL attribution is unavailable.")

    monkeypatch.setattr(
        metrics,
        "record_turn",
        lambda status, *args: recorded_status.append(status),
    )
    events, session, backend, error = await _run_turn(
        monkeypatch,
        plan=(Round(text="Unreviewed diagnosis", usage=(10, 4)),),
        agent_kwargs={"on_model_error_callback": fallback},
        codex_class=Failed,
    )
    # The callback's existing recovery contract returns a response. That does
    # not turn the failed native execution into a successful one.
    assert error is None
    assert len(backend.calls) == 1
    assert fallbacks == [error_type]
    assert (
        _answers(events)
        == _answers(session.events)
        == ["CPU is 94%; SQL attribution is unavailable."]
    )
    assert recorded_status == [expected_status]
    for source in (events, session.events):
        final = next(e for e in source if e.author != "user" and e.is_final_response())
        assert final.custom_metadata["codex_run_status"] == expected_status
        assert final.custom_metadata["codex_reply_emitted"] is True
        assert final.custom_metadata["codex_error_type"] == error_type.__name__


@pytest.mark.asyncio
async def test_error_answer_callback_has_finite_delivery_window(monkeypatch):
    entered, cancelled = [], []

    class Failed(_CompletedThenBrokenCodex):
        completion_status = "failed"

    async def fallback(callback_context, llm_request, error):
        entered.append(True)
        try:
            await asyncio.sleep(0.15)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return _partial_answer("Late answer must not be published.")

    events, session, backend, error = await _run_turn(
        monkeypatch,
        plan=(Round(text="Unreviewed diagnosis", usage=(10, 4)),),
        agent_kwargs={
            "on_model_error_callback": fallback,
            "codex_runtime_config": {"delivery_timeout_seconds": 0.02},
        },
        codex_class=Failed,
    )
    assert isinstance(error, asyncio.TimeoutError)
    assert entered == cancelled == [True]
    assert len(backend.calls) == 1
    assert _answers(events) == _answers(session.events) == []


@pytest.mark.asyncio
async def test_review_and_error_answer_share_one_delivery_window(monkeypatch):
    reviews, fallbacks, windows = [], [], []
    original_wait_for = asyncio.wait_for

    class Completed(_CompletedThenBrokenCodex):
        tail_error = None

    async def observe_wait_for(awaitable, timeout):
        code = getattr(awaitable, "cr_code", None)
        if code and code.co_name in {
            "run_after_model_callbacks",
            "run_on_model_error_callbacks",
        }:
            windows.append(timeout)
        return await original_wait_for(awaitable, timeout=timeout)

    async def review(callback_context, llm_response):
        reviews.append(True)
        await asyncio.sleep(0.04)
        raise ValueError("review rejected")

    def fallback(callback_context, llm_request, error):
        fallbacks.append(type(error))
        return _partial_answer("CPU is 94%; SQL attribution is unavailable.")

    monkeypatch.setattr(asyncio, "wait_for", observe_wait_for)
    events, session, backend, error = await _run_turn(
        monkeypatch,
        plan=(Round(text="Unreviewed diagnosis", usage=(10, 4)),),
        agent_kwargs={
            "after_model_callback": review,
            "on_model_error_callback": fallback,
            "codex_runtime_config": {"delivery_timeout_seconds": 1.0},
        },
        codex_class=Completed,
    )
    assert error is None
    assert reviews == [True]
    assert fallbacks == [ValueError]
    assert len(backend.calls) == 1
    assert (
        _answers(events)
        == _answers(session.events)
        == ["CPU is 94%; SQL attribution is unavailable."]
    )
    assert len(windows) == 2
    assert 0 < windows[1] < windows[0] - 0.02 <= 1.0


@pytest.mark.asyncio
async def test_cancel_during_error_callback_stays_cancelled(monkeypatch):
    from veadk.runtime.codex import metrics

    recorded_status, entered = [], []

    class Failed(_CompletedThenBrokenCodex):
        completion_status = "failed"

    async def fallback(callback_context, llm_request, error):
        entered.append(True)
        asyncio.current_task().cancel()
        await asyncio.sleep(0)
        return _partial_answer("Cancelled answer must not be published.")

    monkeypatch.setattr(
        metrics,
        "record_turn",
        lambda status, *args: recorded_status.append(status),
    )
    events, session, backend, error = await _run_turn(
        monkeypatch,
        plan=(Round(text="Unreviewed diagnosis", usage=(10, 4)),),
        agent_kwargs={"on_model_error_callback": fallback},
        codex_class=Failed,
    )
    # ADK Runner consumes cancellation, but must not persist the draft or
    # classify a genuine cancellation as successful error recovery.
    assert error is None or isinstance(error, asyncio.CancelledError)
    assert entered == [True]
    assert len(backend.calls) == 1
    assert _answers(events) == _answers(session.events) == []
    assert recorded_status == ["cancelled"]
