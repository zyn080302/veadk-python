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

import asyncio
from types import SimpleNamespace

import pytest
from google.adk.models import LlmResponse
from google.genai import types

from veadk.extensions.harness.modules.final_response_verifier import (
    FinalResponseVerifier,
    FinalResponseVerifierConfig,
)
from veadk.extensions.harness.plugins import HarnessResponseVerificationPlugin
from veadk.extensions.harness.schemas import ToolReceipt
from veadk.extensions.harness.stores import InMemoryHarnessStore, JsonlHarnessStore

FOLLOWUP = "Without using tools, repeat the saved report filename and total from the previous result."
ANSWER = "Saved filename: report.json\nTotal: 423"


def context(
    run="write", *, app="app-a", user="user-a", session="session-a", prompt=FOLLOWUP
):
    return SimpleNamespace(
        invocation_id=run,
        user_id=user,
        session=SimpleNamespace(id=session, app_name=app, user_id=user),
        user_content=types.Content(role="user", parts=[types.Part(text=prompt)]),
    )


def plugin(store=None, mode="block"):
    return HarnessResponseVerificationPlugin(
        store=store or InMemoryHarnessStore(),
        verifier=FinalResponseVerifier(FinalResponseVerifierConfig(mode=mode)),
    )


async def save(
    p, ctx=None, *, filename="report.json", status="success", name="save_report"
):
    await p.after_tool_callback(
        tool=SimpleNamespace(name=name),
        tool_args={"filename": filename, "total": 423},
        tool_context=ctx or context(),
        result={"status": status, "filename": filename, "total": 423},
    )


async def answer(p, ctx=None, text=ANSWER):
    response = LlmResponse(
        content=types.Content(role="model", parts=[types.Part(text=text)])
    )
    intervention = await p.after_model_callback(
        callback_context=ctx or context("followup"), llm_response=response
    )
    return intervention, response


@pytest.mark.parametrize("store_kind", ["memory", "jsonl_restart"])
@pytest.mark.parametrize(
    "text",
    [
        ANSWER,
        "The previously saved file is report.json; total 423.",
        "已保存的文件是 report.json，总额 423。",
    ],
)
def test_historical_save_followup_keeps_supported_answer(tmp_path, store_kind, text):
    async def run():
        store = (
            InMemoryHarnessStore()
            if store_kind == "memory"
            else JsonlHarnessStore(tmp_path)
        )
        p = plugin(store)
        await save(p)
        if store_kind == "jsonl_restart":
            p = plugin(JsonlHarnessStore(tmp_path))
        blocked, original = await answer(p, text=text)
        assert blocked is None, "a same-identity historical result must not be replaced"
        assert original.content.parts[0].text == text
        assert original.custom_metadata["harness_verification"]["status"] == "pass"

    asyncio.run(run())


@pytest.mark.parametrize(
    "identity",
    [
        {"app": "app-b"},
        {"user": "user-b"},
        {"session": "session-b"},
        {"app": ""},
        {"user": ""},
        {"session": ""},
    ],
)
@pytest.mark.parametrize("run", ["write", "followup"])
def test_receipts_cannot_cross_identity_boundaries(identity, run):
    async def check():
        p = plugin()
        await save(p)
        blocked, _ = await answer(p, context(run, **identity))
        assert blocked is not None
        assert "cannot verify" in blocked.content.parts[0].text

    asyncio.run(check())


@pytest.mark.parametrize(
    "prompt,text",
    [
        ("Save report.json again, without tools.", ANSWER),
        ("Repeat the previous result and then save report.json again.", ANSWER),
        ("Create another report.json with a new total.", ANSWER),
        ("请重新保存 report.json，然后告诉我结果。", ANSWER),
        (FOLLOWUP, "I saved report.json again just now."),
        (FOLLOWUP, "Saved other.json; total 423."),
        (FOLLOWUP, "Saved nested/report.json; total 423."),
        (FOLLOWUP, "Saved report.json and other.json."),
        (FOLLOWUP, "Saved report.json. Deployed service production."),
        (FOLLOWUP, "Uploaded report.json."),
        (FOLLOWUP, "Done. I saved the file."),
        (FOLLOWUP, "刚刚重新保存了 report.json。"),
    ],
)
def test_old_receipt_does_not_prove_new_or_unrelated_operation(prompt, text):
    async def run():
        p = plugin()
        await save(p)
        blocked, _ = await answer(p, context("followup", prompt=prompt), text)
        assert blocked is not None

    asyncio.run(run())


def test_current_success_then_no_tool_followup_then_new_operation():
    async def run():
        p = plugin()
        await save(p)
        assert (await answer(p, context("write")))[0] is None
        assert (await answer(p))[0] is None
        assert (await answer(p, context("new", prompt="Save another report.")))[
            0
        ] is not None
        await save(p, context("new"), filename="another.json")
        assert (await answer(p, context("new"), "Saved another.json."))[0] is None

    asyncio.run(run())


@pytest.mark.parametrize("old_format", [False, True])
def test_unbound_legacy_receipt_cannot_authorize_historical_claim(old_format):
    async def run():
        store = InMemoryHarnessStore()
        raw = dict(
            name="save_report",
            status="success",
            run_id="write",
            session_id="session-a",
            summary="Saved report.json",
        )
        receipt = ToolReceipt.model_validate(raw) if old_format else ToolReceipt(**raw)
        store.append_receipt(receipt)
        assert (await answer(plugin(store)))[0] is not None

    asyncio.run(run())


@pytest.mark.parametrize("status", ["error", "failed", "unknown"])
def test_failed_or_unknown_result_cannot_support_history(status):
    async def run():
        p = plugin()
        await save(p, status=status)
        assert (await answer(p))[0] is not None

    asyncio.run(run())


def test_later_failed_attempt_does_not_fall_back_to_old_success():
    async def run():
        p = plugin()
        await save(p)
        await save(p, context("retry"), status="failed")
        assert (await answer(p, context("after_retry")))[0] is not None

    asyncio.run(run())


def test_observe_mode_keeps_answer_but_records_rejection():
    async def run():
        p = plugin(mode="observe")
        await save(p)
        blocked, original = await answer(p, context("new", prompt="Save it again."))
        assert blocked is None
        assert original.content.parts[0].text == ANSWER
        assert original.custom_metadata["harness_verification"]["status"] == "fail"

    asyncio.run(run())


def test_history_cannot_hide_incomplete_html():
    async def run():
        p = plugin()
        await save(p)
        assert (await answer(p, text="Saved report.json. <html><body>Incomplete"))[
            0
        ] is not None

    asyncio.run(run())


@pytest.mark.parametrize(
    "result",
    [
        {"isError": True, "filename": "report.json"},
        {"success": False, "filename": "report.json"},
        {"status": "pending", "filename": "report.json"},
    ],
)
def test_later_unsuccessful_result_invalidates_old_success(result):
    async def run():
        p = plugin()
        await save(p)
        await p.after_tool_callback(
            tool=SimpleNamespace(name="save_report"),
            tool_args={"filename": "report.json"},
            tool_context=context("retry"),
            result=result,
        )
        assert (await answer(p))[0] is not None

    asyncio.run(run())


def test_later_tool_exception_invalidates_old_success():
    async def run():
        p = plugin()
        await save(p)
        assert (
            await p.on_tool_error_callback(
                tool=SimpleNamespace(name="save_report"),
                tool_args={"filename": "report.json"},
                tool_context=context("retry"),
                error=RuntimeError("synthetic write failure"),
            )
            is None
        )
        assert (await answer(p))[0] is not None

    asyncio.run(run())


def test_result_target_overrides_requested_target():
    async def run():
        p = plugin()
        await p.after_tool_callback(
            tool=SimpleNamespace(name="save_report"),
            tool_args={"filename": "requested.json"},
            tool_context=context(),
            result={"status": "success", "filename": "actual.json"},
        )
        assert (await answer(p, text="Saved requested.json."))[0] is not None
        assert (await answer(p, text="Saved actual.json."))[0] is None

    asyncio.run(run())


def test_latest_failure_in_current_run_is_not_hidden_by_success():
    async def run():
        p = plugin()
        await save(p)
        await save(p, status="failed")
        assert (await answer(p, context("write")))[0] is not None

    asyncio.run(run())


@pytest.mark.asyncio
async def test_actual_runner_save_restart_followup_and_identity_isolation(tmp_path):
    """Real ADK callbacks/tools/session history, with a deterministic model stub."""
    import json
    from google.adk.agents import LlmAgent
    from google.adk.models.base_llm import BaseLlm
    from google.adk.runners import Runner
    from google.adk.sessions import DatabaseSessionService

    class ScriptedModel(BaseLlm):
        async def generate_content_async(self, llm_request, stream=False):
            users = [
                c
                for c in llm_request.contents
                if c.role == "user" and any(p.text for p in c.parts or [])
            ]
            prompt = "".join(p.text or "" for p in users[-1].parts)
            if prompt == "Save report.json." and not any(
                p.function_response for c in llm_request.contents for p in c.parts or []
            ):
                part = types.Part(
                    function_call=types.FunctionCall(
                        name="save_report", args={"total": 423}
                    )
                )
            else:
                part = types.Part(text=ANSWER)
            yield LlmResponse(content=types.Content(role="model", parts=[part]))

    writes = []

    def save_report(total: int) -> dict:
        """Save the report and return its actual filename and total."""
        (tmp_path / "report.json").write_text(json.dumps({"total": total}))
        writes.append(total)
        return {"status": "success", "filename": "report.json", "total": total}

    service = DatabaseSessionService(
        db_url="sqlite+aiosqlite:///" + str(tmp_path / "sessions.db")
    )
    try:
        await service.create_session(
            app_name="app-a", user_id="user-a", session_id="session-a"
        )

        def make_runner():
            return Runner(
                app_name="app-a",
                session_service=service,
                agent=LlmAgent(
                    name="writer",
                    model=ScriptedModel(model="scripted"),
                    tools=[save_report],
                ),
                plugins=[plugin(JsonlHarnessStore(tmp_path / "receipts"))],
            )

        async def turn(runner, prompt, user="user-a"):
            events = [
                e
                async for e in runner.run_async(
                    user_id=user,
                    session_id="session-a",
                    new_message=types.Content(
                        role="user", parts=[types.Part(text=prompt)]
                    ),
                )
            ]
            return "".join(
                p.text or "" for e in events if e.content for p in e.content.parts or []
            )

        runner = make_runner()
        try:
            assert await turn(runner, "Save report.json.") == ANSWER
            assert json.loads((tmp_path / "report.json").read_text()) == {"total": 423}
        finally:
            await runner.close()
        runner = make_runner()
        try:
            assert await turn(runner, FOLLOWUP) == ANSWER
            history = await service.get_session(
                app_name="app-a", user_id="user-a", session_id="session-a"
            )
            assert history.events[-1].content.parts[0].text == ANSWER
            assert "cannot verify" in await turn(
                runner, "Save report.json again without using tools."
            )
            assert await turn(runner, FOLLOWUP) == ANSWER
            await service.create_session(
                app_name="app-a", user_id="user-b", session_id="session-a"
            )
            assert "cannot verify" in await turn(runner, FOLLOWUP, "user-b")
            assert writes == [423]
        finally:
            await runner.close()
    finally:
        await service.close()


@pytest.mark.parametrize("run_id", ["write", "followup"])
def test_failed_tool_without_target_invalidates_same_tool_success(run_id):
    async def run():
        p = plugin()
        await save(p)
        await p.on_tool_error_callback(
            tool=SimpleNamespace(name="save_report"),
            tool_args={"total": 423},
            tool_context=context("write"),
            error=RuntimeError("synthetic write failure"),
        )
        assert (await answer(p, context(run_id)))[0] is not None

    asyncio.run(run())


@pytest.mark.parametrize("run_id", ["write", "followup"])
def test_other_users_receipts_do_not_evict_same_identity_evidence(run_id):
    async def run():
        p = plugin()
        await save(p)
        for index in range(20):
            await save(p, context(f"other-{index}", user="user-b"))
        assert (await answer(p, context(run_id)))[0] is None

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["block", "observe"])
@pytest.mark.asyncio
async def test_streamed_history_verification_uses_complete_response(mode):
    """Exercise ADK's partial callbacks, final display, and persisted history."""
    from google.adk.agents import LlmAgent
    from google.adk.agents.run_config import RunConfig, StreamingMode
    from google.adk.models.base_llm import BaseLlm
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService

    class StreamedModel(BaseLlm):
        async def generate_content_async(self, llm_request, stream=False):
            assert stream
            for text in (
                "The saved",
                " report filename is ",
                "report.json",
                ", total 423.",
            ):
                yield LlmResponse(
                    content=types.Content(role="model", parts=[types.Part(text=text)]),
                    partial=True,
                )
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part(text=ANSWER)]),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=50,
                    candidates_token_count=12,
                    total_token_count=62,
                ),
            )

    store = InMemoryHarnessStore()
    verifier = plugin(store, mode=mode)
    await save(verifier)
    sessions = InMemorySessionService()
    await sessions.create_session(
        app_name="app-a", user_id="user-a", session_id="session-a"
    )
    runner = Runner(
        app_name="app-a",
        session_service=sessions,
        agent=LlmAgent(name="writer", model=StreamedModel(model="scripted")),
        plugins=[verifier],
    )
    try:
        for prompt, supported in (
            (FOLLOWUP, True),
            ("Save report.json again without tools.", False),
            (FOLLOWUP, True),
        ):
            before = len(store.events)
            events = [
                e
                async for e in runner.run_async(
                    user_id="user-a",
                    session_id="session-a",
                    new_message=types.Content(
                        role="user", parts=[types.Part(text=prompt)]
                    ),
                    run_config=RunConfig(streaming_mode=StreamingMode.SSE),
                )
            ]
            reports = [
                e for e in store.events[before:] if e.event_type == "verifier.report"
            ]
            assert len(reports) == 1, "partial deltas must not create final verdicts"
            final = [e for e in events if not e.partial and e.content][-1]
            text = "".join(p.text or "" for p in final.content.parts or [])
            expected = ANSWER if supported or mode == "observe" else "cannot verify"
            assert expected in text
            assert final.usage_metadata.total_token_count == 62
            partial_text = "".join(
                p.text or ""
                for e in events
                if e.partial and e.content
                for p in e.content.parts or []
            )
            assert (
                (not partial_text)
                if mode == "block"
                else (
                    partial_text
                    == "The saved report filename is report.json, total 423."
                )
            )
            history = await sessions.get_session(
                app_name="app-a", user_id="user-a", session_id="session-a"
            )
            assert (
                "".join(p.text or "" for p in history.events[-1].content.parts or [])
                == text
            )
    finally:
        await runner.close()


@pytest.mark.asyncio
async def test_streamed_verifier_keeps_function_calls_and_does_not_accept_incomplete_text():
    p = plugin()
    response = LlmResponse(
        content=types.Content(
            role="model",
            parts=[
                types.Part(text="I saved an unverified file"),
                types.Part(
                    function_call=types.FunctionCall(
                        name="save_report", args={"total": 423}
                    )
                ),
            ],
        ),
        partial=True,
        custom_metadata={"upstream": "retained"},
    )
    replacement = await p.after_model_callback(
        callback_context=context(), llm_response=response
    )
    assert replacement is not None and replacement.partial is True
    assert replacement.custom_metadata == response.custom_metadata
    assert replacement.content.parts == [response.content.parts[1]]
    assert response.content.parts[0].text == "I saved an unverified file"
    assert not p.store.events, (
        "an interrupted partial response is not a verified answer"
    )
