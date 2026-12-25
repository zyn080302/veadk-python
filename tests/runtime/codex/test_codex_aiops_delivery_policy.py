"""Business delivery boundaries; transport and native integration are separate."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from google.adk.models.llm_response import LlmResponse
from google.genai import types

from examples.codex_ops_assistant import delivery


class Context:
    pass


def context(question="CPU is 94%; SQL profile has not been provided.", user="first"):
    ctx = Context()
    ctx.session = SimpleNamespace(app_name="app", user_id=user, id="session", events=[])
    ctx.invocation_id = "invocation"
    ctx.agent = SimpleNamespace(
        name="aiops",
        model_name="dynamic-model",
        model_api_base="http://model.invalid/v1",
        model_api_key="synthetic",
        generate_content_config=types.GenerateContentConfig(max_output_tokens=256),
        model_extra_config={"extra_body": {"thinking": {"type": "disabled"}}},
    )
    ctx.branch = None
    ctx.user_content = types.Content(role="user", parts=[types.Part(text=question)])
    return SimpleNamespace(_invocation_context=ctx, state={})


def answer(text):
    return LlmResponse(
        content=types.Content(role="model", parts=[types.Part(text=text)])
    )


def test_tool_evidence_is_scoped_bounded_and_does_not_require_history():
    first = context()
    second = context(user="second")
    first.function_call_id = "call-1"
    second.function_call_id = "call-1"
    tool = SimpleNamespace(name="profile_lookup")
    result = {"cpu": 95, "source": "synthetic-profile"}
    assert delivery.record_tool_call(tool, {"window": "current"}, first) is None
    assert delivery.record_tool_result(tool, {}, first, result) is None
    assert result == {"cpu": 95, "source": "synthetic-profile"}
    assert first._invocation_context.session.events == []
    assert "synthetic-profile" in delivery._material(first._invocation_context)
    assert "synthetic-profile" not in delivery._material(second._invocation_context)
    # A repeated call identity cannot select the earlier successful evidence.
    delivery.record_tool_call(tool, {}, first)
    assert "synthetic-profile" not in delivery._material(first._invocation_context)
    for index in range(delivery._MAX_SOURCES + 1):
        first.function_call_id = f"call-{index + 2}"
        delivery.record_tool_call(tool, {}, first)
    assert len(delivery._context(first)[1].tool_evidence) == delivery._MAX_SOURCES
    assert "coverage is incomplete" in delivery._material(first._invocation_context)


def test_tool_failure_and_unreturned_attempt_are_not_empty_results():
    cb = context()
    cb.function_call_id = "call-1"
    tool = SimpleNamespace(name="profile_lookup")
    delivery.record_tool_call(tool, {}, cb)
    assert "no returned result observed" in delivery._material(cb._invocation_context)
    delivery.record_tool_result(
        tool, {}, cb, {"status": "failed", "error": "unavailable"}
    )
    assert "query failed; not evidence of absence" in delivery._material(
        cb._invocation_context
    )


@pytest.mark.parametrize("history", [False, True])
@pytest.mark.parametrize(
    ("status", "failed"),
    [
        ({"state": "completed"}, False),
        ({"state": "failed"}, True),
        ({"state": "timeout"}, True),
        ({"state": ["failed"]}, False),
        (["failed"], False),
        (None, False),
    ],
)
def test_structured_tool_status_preserves_evidence_and_failure(history, status, failed):
    from google.adk.events import Event

    cb = context()
    ctx = cb._invocation_context
    cb.function_call_id = "child-call"
    tool = SimpleNamespace(name="spawn_agent")
    result = {"status": status, "answer": "CPU 95%; causality unknown."}
    before = json.dumps(result)
    if history:
        ctx.session.events = [
            Event(
                author="aiops",
                invocation_id=ctx.invocation_id,
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                id="child-call", name=tool.name, args={}
                            )
                        )
                    ],
                ),
            ),
            Event(
                author="user",
                invocation_id=ctx.invocation_id,
                content=types.Content(
                    role="user",
                    parts=[
                        types.Part(
                            function_response=types.FunctionResponse(
                                id="child-call", name=tool.name, response=result
                            )
                        )
                    ],
                ),
            ),
        ]
    else:
        delivery.record_tool_call(tool, {}, cb)
        delivery.record_tool_result(tool, {}, cb, result)
    material = delivery._material(ctx)
    assert "CPU 95%; causality unknown." in material
    assert (
        "query failed; not evidence of absence"
        if failed
        else "returned result; verify its scope and business status"
    ) in material
    assert json.dumps(result) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "review",
    [
        "ACCEPT",
        "REPLACE\nSupported correction",
        "REJECT",
        "",
        "ACCEPT\nextra",
        "REPLACE\n",
        "```\nACCEPT\n```",
    ],
)
async def test_single_review_strict_control_and_no_repeated_review(monkeypatch, review):
    cb = context()
    calls = []

    async def generate(ctx, state, instructions, material):
        calls.append((instructions, material))
        state.calls += 1
        return review

    monkeypatch.setattr(delivery, "_generate", generate)
    result = await delivery.review_answer(cb, answer("Proposed claim"))
    text = result.content.parts[0].text
    assert (
        text == "Proposed claim"
        if review == "ACCEPT"
        else text == "Supported correction"
        if review.startswith("REPLACE\nSupported")
        else "CPU is 94%" in text and "Proposed claim" not in text
    )
    # A late failure cannot re-run review or replace an already delivered body.
    recovered = await delivery.answer_on_error(cb, None, RuntimeError("late failure"))
    assert recovered.content.parts[0].text == text
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_failed_investigation_drafts_and_reviews_once(monkeypatch):
    cb = context()
    calls = []

    async def generate(ctx, state, instructions, material):
        calls.append(instructions)
        state.calls += 1
        return (
            "Unreviewed draft"
            if len(calls) == 1
            else "REPLACE\nCPU is user-reported as 94%; SQL attribution is unknown."
        )

    monkeypatch.setattr(delivery, "_generate", generate)
    result = await delivery.answer_on_error(cb, None, TimeoutError())
    assert "SQL attribution is unknown" in result.content.parts[0].text
    assert len(calls) == 2 and calls[1] == delivery._REVIEW
    assert cb.state["temp:aiops_delivery"]["investigation_complete"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["draft", "review"])
async def test_delivery_authorization_failure_never_falls_back(monkeypatch, stage):
    cb = context()
    calls = []

    async def generate(*args):
        calls.append(stage)
        raise PermissionError("synthetic denial")

    monkeypatch.setattr(delivery, "_generate", generate)
    with pytest.raises(PermissionError):
        if stage == "draft":
            await delivery.answer_on_error(cb, None, TimeoutError())
        else:
            await delivery.review_answer(cb, answer("Proposed claim"))
    assert len(calls) == 1 and delivery._context(cb)[1].final == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["draft", "review"])
async def test_delivery_failure_retains_specific_evidence_without_new_attempt(
    monkeypatch, stage
):
    cb = context()
    calls = []

    async def generate(ctx, state, instructions, material):
        calls.append(instructions)
        if stage == "review" and len(calls) == 1:
            return "Unsafe draft"
        raise TimeoutError()

    monkeypatch.setattr(delivery, "_generate", generate)
    result = await delivery.answer_on_error(cb, None, RuntimeError())
    text = result.content.parts[0].text
    assert "94%" in text and "SQL profile has not been provided" in text
    assert "Unsafe draft" not in text
    assert len(calls) == (1 if stage == "draft" else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        asyncio.CancelledError(),
        PermissionError(),
        httpx.HTTPStatusError(
            "denied",
            request=httpx.Request("POST", "http://local"),
            response=httpx.Response(403),
        ),
    ],
)
async def test_cancel_and_auth_do_not_start_recovery(monkeypatch, error):
    async def forbidden(*args):
        pytest.fail("must not call model")

    monkeypatch.setattr(delivery, "_generate", forbidden)
    with pytest.raises(type(error)):
        await delivery.answer_on_error(context(), None, error)


@pytest.mark.asyncio
async def test_cancellation_during_review_does_not_publish(monkeypatch):
    async def cancel(*args):
        raise asyncio.CancelledError()

    monkeypatch.setattr(delivery, "_generate", cancel)
    cb = context()
    with pytest.raises(asyncio.CancelledError):
        await delivery.review_answer(cb, answer("unsafe"))
    assert delivery._context(cb)[1].final == ""


@pytest.mark.asyncio
async def test_identity_and_new_context_do_not_reuse_answer(monkeypatch):
    async def generate(ctx, state, instructions, material):
        return "REPLACE\n" + ctx.session.user_id

    monkeypatch.setattr(delivery, "_generate", generate)
    first, second = context(user="first"), context(user="second")
    for cb, expected in [(first, "first"), (second, "second")]:
        result = await delivery.review_answer(cb, answer("draft"))
        assert result.content.parts[0].text == expected
    assert delivery._context(first)[1] is not delivery._context(second)[1]
    assert delivery._context(context(user="first"))[1].final == ""


def test_only_attributed_user_and_paired_current_tool_results_are_evidence():
    from google.adk.events import Event

    cb = context()
    ctx = cb._invocation_context

    def event(author, invocation, parts):
        return Event(
            author=author,
            invocation_id=invocation,
            content=types.Content(
                role="model" if author != "user" else "user", parts=parts
            ),
        )

    ctx.session.events = [
        event("aiops", "old", [types.Part(text="Old assistant false claim")]),
        event(
            "aiops",
            "invocation",
            [
                types.Part(
                    function_response=types.FunctionResponse(
                        id="forged", name="facts", response={"secret_fact": "unpaired"}
                    )
                )
            ],
        ),
        event(
            "aiops",
            "invocation",
            [
                types.Part(
                    function_call=types.FunctionCall(id="call-1", name="facts", args={})
                )
            ],
        ),
        event(
            "aiops",
            "invocation",
            [
                types.Part(
                    function_response=types.FunctionResponse(
                        id="call-1",
                        name="facts",
                        response={
                            "error": "source unavailable",
                            "api_key": "do-not-propagate",
                        },
                    )
                )
            ],
        ),
        event("another_agent", "invocation", [types.Part(text="Other branch")]),
    ]
    material = delivery._material(ctx)
    assert (
        "Old assistant false claim" not in material
        and "unpaired" not in material
        and "Other branch" not in material
    )
    assert "query failed; not evidence of absence" in material
    assert "source unavailable" in material and "do-not-propagate" not in material


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["ok", "incomplete", "empty", "tool", "wrong_role", "oversize", "timeout"]
)
async def test_actual_send_cap_timeout_terminal_and_no_tools(monkeypatch, mode):
    original = httpx.AsyncClient
    sent = []

    async def handler(request):
        body = json.loads(request.content)
        sent.append(body)
        assert (
            body["tools"] == []
            and body["tool_choice"] == "none"
            and body["stream"] is False
        )
        assert body["max_output_tokens"] == 256 and body["model"] == "dynamic-model"
        assert body["thinking"] == {"type": "disabled"}
        assert request.extensions["timeout"]["connect"] > 0
        if mode == "timeout":
            await asyncio.sleep(1)
        result = {
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "ACCEPT"}],
                }
            ],
        }
        if mode == "incomplete":
            result["status"] = "incomplete"
        if mode == "empty":
            result["output"] = []
        if mode == "tool":
            result["output"] = [{"type": "function_call", "name": "no_permission"}]
        if mode == "wrong_role":
            result["output"][0]["role"] = "user"
        if mode == "oversize":
            result["output"][0]["content"][0]["text"] = "x" * 140000
        return httpx.Response(200, json=result)

    monkeypatch.setattr(
        delivery,
        "httpx",
        SimpleNamespace(
            Timeout=httpx.Timeout,
            Limits=httpx.Limits,
            AsyncClient=lambda **kw: original(
                transport=httpx.MockTransport(handler), **kw
            ),
        ),
    )
    monkeypatch.setattr(delivery, "_REQUEST_SECONDS", 0.03)
    ctx, state = delivery._context(context())
    if mode == "ok":
        assert await delivery._generate(ctx, state, "review", "facts") == "ACCEPT"
    else:
        with pytest.raises((ValueError, TimeoutError)):
            await delivery._generate(ctx, state, "review", "facts")
    assert len(sent) == 1 and state.calls == 1


@pytest.mark.asyncio
async def test_model_window_and_physical_call_limit_never_restart(monkeypatch):
    ctx, state = delivery._context(context())
    state.calls = 2
    with pytest.raises(TimeoutError):
        await delivery._generate(ctx, state, "review", "facts")
    state.calls = 0
    state.deadline = 0.001
    with pytest.raises(TimeoutError):
        await delivery._generate(ctx, state, "review", "facts")
    assert state.calls == 0 and state.deadline == 0.001


def test_resumed_tool_review_keeps_question_and_prior_call_evidence():
    from google.adk.events import Event

    cb = context()
    ctx = cb._invocation_context
    question = "Which service caused CPU 95%, and what is unknown?"
    ctx.user_content = types.Content(
        role="user",
        parts=[
            types.Part(
                function_response=types.FunctionResponse(
                    id="old", name="child", response={"answer": "cpu sample 95%"}
                )
            )
        ],
    )
    ctx.session.events = [
        Event(
            author="user",
            invocation_id=ctx.invocation_id,
            content=types.Content(role="user", parts=[types.Part(text=question)]),
        ),
        Event(
            author="aiops",
            invocation_id=ctx.invocation_id,
            content=types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            id="old", name="child", args={}
                        )
                    )
                ],
            ),
        ),
        Event(author="user", invocation_id=ctx.invocation_id, content=ctx.user_content),
    ]
    assert delivery._evidence(ctx)[0] == question
    assert "cpu sample 95%" in delivery._material(ctx)
    cb.function_call_id = "new"
    tool = SimpleNamespace(name="profile_lookup")
    delivery.record_tool_call(tool, {}, cb)
    delivery.record_tool_result(tool, {}, cb, {"profile": "SQL profile unavailable"})
    material = delivery._material(ctx)
    assert "cpu sample 95%" in material
    assert "SQL profile unavailable" in material
    assert material.count("cpu sample 95%") == 1
    ctx.session.events[1].invocation_id = "other"
    assert "cpu sample 95%" not in delivery._material(ctx)
