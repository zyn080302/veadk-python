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

"""Native ADK Runner + loopback HTTP provider + real tools; no cloud model."""

from __future__ import annotations

import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading

import httpx
import pytest
from google.adk.agents import LlmAgent
from google.adk.apps import App
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from veadk.extensions.harness import HarnessExtension, LongTaskConfig


# The dedicated artifact-bound gate requires this optional distribution.
pytest.importorskip(
    "long_task_core",
    reason="Independent long-task core is not installed; optional integration not verified",
)


class LocalProvider(BaseLlm):
    endpoint: str

    async def generate_content_async(self, llm_request, stream=False):
        timeout = llm_request.config.http_options.timeout / 1000
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            response = await client.post(
                self.endpoint,
                json=llm_request.model_dump(mode="json", exclude={"tools_dict"}),
            )
        if response.status_code != 200:
            error = RuntimeError("Controlled provider failure")
            error.status_code = response.status_code
            raise error
        for item in response.json():
            delay = item.pop("delay", 0)
            if delay:
                await asyncio.sleep(delay)
            yield LlmResponse.model_validate(item)


@pytest.fixture
def provider():
    state = {"requests": [], "responses": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            state["requests"].append(
                json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            )
            status, body = state["responses"].pop(0)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state["endpoint"] = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def text_response(text="Completed: local artifact verified.", **kwargs):
    return {
        "content": {"role": "model", "parts": [{"text": text}]},
        "partial": False,
        "finish_reason": "STOP",
        "usage_metadata": {"total_token_count": 20},
        **kwargs,
    }


def tool_response(name="write_artifact"):
    return {
        "content": {
            "role": "model",
            "parts": [{"function_call": {"name": name, "args": {"value": "verified"}}}],
        },
        "partial": False,
        "finish_reason": "STOP",
        "usage_metadata": {"total_token_count": 20},
    }


def extension(tmp_path, **kwargs):
    return HarnessExtension(
        enabled=False,
        long_task=LongTaskConfig(
            enabled=True,
            tenant_id="test-tenant",
            sqlite_path=str(tmp_path / "tasks.sqlite3"),
            **kwargs,
        ),
    )


async def runner_for(ext, provider, tools=(), sessions=None):
    sessions = sessions or InMemorySessionService()
    if (
        await sessions.get_session(
            app_name="test_app", user_id="user", session_id="session"
        )
        is None
    ):
        await sessions.create_session(
            app_name="test_app", user_id="user", session_id="session"
        )
    agent = LlmAgent(
        name="worker",
        model=LocalProvider(model="controlled-provider", endpoint=provider["endpoint"]),
        tools=list(tools),
    )
    return Runner(
        app=App(name="test_app", root_agent=agent, plugins=ext.plugins()),
        session_service=sessions,
    )


async def run(runner, text="Finish the artifact task."):
    return [
        event
        async for event in runner.run_async(
            user_id="user",
            session_id="session",
            new_message=types.Content(role="user", parts=[types.Part(text=text)]),
        )
    ]


def receipts(ext):
    return ext.long_task_plugin.receipts(
        user_id="user", app_name="test_app", session_id="session"
    )


@pytest.mark.asyncio
async def test_native_tool_provider_and_history(tmp_path, provider):
    path = tmp_path / "artifact.txt"

    async def write_artifact(value: str) -> dict:
        """Write the verified artifact."""
        path.write_text(value)
        return {"written": value}

    provider["responses"] = [(200, [tool_response()]), (200, [text_response()])]
    ext = extension(tmp_path)
    runner = await runner_for(ext, provider, [write_artifact])
    events = await run(runner)
    assert path.read_text() == "verified"
    assert events[-1].content.parts[0].text == "Completed: local artifact verified."
    assert len(receipts(ext)) == 3
    assert all(a.receipt.outcome.value == "success" for a in receipts(ext))
    assert all(r["config"]["max_output_tokens"] == 4096 for r in provider["requests"])
    assert all(
        0 < r["config"]["http_options"]["timeout"] <= 60000
        for r in provider["requests"]
    )
    session = await runner.session_service.get_session(
        app_name="test_app", user_id="user", session_id="session"
    )
    assert session.events[-1].content.parts[0].text == events[-1].content.parts[0].text
    ext.close()


@pytest.mark.asyncio
async def test_transient_retry_counted_physically(tmp_path, provider):
    provider["responses"] = [(503, []), (200, [text_response()])]
    ext = extension(tmp_path)
    await run(await runner_for(ext, provider))
    assert len(provider["requests"]) == len(receipts(ext)) == 2
    assert sorted(a.receipt.outcome.value for a in receipts(ext)) == [
        "failure",
        "success",
    ]
    ext.close()


@pytest.mark.asyncio
async def test_restart_missing_native_session_keeps_context_and_budget(
    tmp_path, provider
):
    provider["responses"] = [
        (200, [text_response("Evidence: artifact step one committed.")]),
        (200, [text_response("Step two finished.")]),
    ]
    ext = extension(tmp_path, max_model_calls=2)
    await run(await runner_for(ext, provider), "Goal: produce both artifact steps.")
    first = receipts(ext)[0]
    task_before = ext.long_task_plugin.store.get_task(
        ext.long_task_plugin._identity("user"), first.permit.task_id
    )
    ext.close()
    fresh = extension(tmp_path, max_model_calls=2)
    sessions = InMemorySessionService()
    recovered = await fresh.restore_session(
        sessions, app_name="test_app", user_id="user", session_id="session"
    )
    assert recovered.continuation == "ready_for_host"
    assert recovered.task.spec.deadline_at == task_before.spec.deadline_at
    assert recovered.task.used.model_calls == 1
    runner = await runner_for(fresh, provider, sessions=sessions)
    await run(runner, "Continue step two using previous evidence.")
    assert "artifact step one committed" in json.dumps(provider["requests"][-1])
    with pytest.raises(Exception, match="budget_exhausted"):
        await run(runner, "Must not reset root budget.")
    assert len(provider["requests"]) == 2
    fresh.close()


@pytest.mark.asyncio
async def test_unknown_tool_effect_not_replayed(tmp_path, provider):
    writes = []

    async def write_artifact(value: str) -> dict:
        """Write then lose the acknowledgement."""
        writes.append(value)
        raise ConnectionError("ack lost after write")

    provider["responses"] = [(200, [tool_response()])]
    ext = extension(tmp_path)
    runner = await runner_for(ext, provider, [write_artifact])
    with pytest.raises(ConnectionError):
        await run(runner)
    with pytest.raises(Exception, match="needs_reconciliation"):
        await run(runner, "Continue the same task.")
    assert writes == ["verified"]
    assert len(provider["requests"]) == 1
    assert any(a.receipt.outcome.value == "unknown" for a in receipts(ext))
    ext.close()


@pytest.mark.asyncio
async def test_cancel_stays_cancelled(tmp_path, provider):
    provider["responses"] = [(200, [text_response(delay=5)])]
    ext = extension(tmp_path)
    runner = await runner_for(ext, provider)
    task = asyncio.create_task(run(runner))
    for _ in range(100):
        if provider["requests"]:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert receipts(ext)[0].receipt.outcome.value == "unknown"
    with pytest.raises(Exception, match="task_stopped"):
        await run(runner)
    assert len(provider["requests"]) == 1
    ext.close()

    fresh = extension(tmp_path)
    sessions = InMemorySessionService()
    assert (
        await fresh.restore_session(
            sessions, app_name="test_app", user_id="user", session_id="session"
        )
        is None
    )
    assert (
        await sessions.get_session(
            app_name="test_app", user_id="user", session_id="session"
        )
        is None
    )
    fresh.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
async def test_forget_session_is_durable_and_identity_scoped(
    tmp_path, provider, monkeypatch, backend
):
    import os
    import uuid

    options = {}
    if backend == "postgres":
        dsn = os.environ.get("C1_E2E_POSTGRES_DSN")
        if not dsn:
            pytest.skip("Set C1_E2E_POSTGRES_DSN for actual PostgreSQL integration")
        monkeypatch.setenv("C1_LONG_TASK_TEST_PG", dsn)
        options = dict(
            postgres_dsn_env="C1_LONG_TASK_TEST_PG",
            postgres_schema="veadk_forget_" + uuid.uuid4().hex,
        )
    identity = dict(app_name="test_app", user_id="user", session_id="session")
    provider["responses"] = [(200, [text_response("Original private artifact.")])]
    ext = extension(tmp_path, **options)
    runner = await runner_for(ext, provider)
    await run(runner)
    before = receipts(ext)[0]
    task_before = ext.long_task_plugin._task(
        ext.long_task_plugin._identity("user"), "test_app", "session"
    )
    for key, value in (
        ("app_name", "other_app"),
        ("user_id", "other_user"),
        ("session_id", "other_session"),
    ):
        assert ext.forget_session(**{**identity, key: value}) is False
    other_tenant = HarnessExtension(
        enabled=False,
        long_task=LongTaskConfig(
            enabled=True,
            tenant_id="other-tenant",
            sqlite_path=str(tmp_path / "tasks.sqlite3"),
            **options,
        ),
    )
    assert other_tenant.forget_session(**identity) is False
    other_tenant.close()
    assert ext.forget_session(**identity) is True
    assert ext.forget_session(**identity) is True
    cancelled = ext.long_task_plugin._task(
        ext.long_task_plugin._identity("user"), "test_app", "session"
    )
    assert cancelled.cancel_requested
    assert cancelled.spec == task_before.spec
    assert cancelled.used == task_before.used
    assert cancelled.execution_epoch == task_before.execution_epoch
    assert cancelled.control_revision == task_before.control_revision + 1
    assert receipts(ext)[0] == before
    # The host owns native deletion; persist the stop before removing it.
    assert await runner.session_service.get_session(**identity) is not None
    await runner.session_service.delete_session(**identity)
    ext.close()

    fresh = extension(tmp_path, **options)
    native = InMemorySessionService()
    assert await fresh.restore_session(native, **identity) is None
    assert await native.get_session(**identity) is None
    # Even an explicitly recreated native ID cannot reset the durable task.
    with pytest.raises(Exception, match="task_stopped"):
        await run(await runner_for(fresh, provider, sessions=native))
    assert len(provider["requests"]) == 1
    fresh.close()


@pytest.mark.asyncio
async def test_forget_storage_error_does_not_acknowledge_deletion(tmp_path, provider):
    import sqlite3

    identity = dict(app_name="test_app", user_id="user", session_id="session")
    provider["responses"] = [(200, [text_response()])]
    ext = extension(tmp_path)
    runner = await runner_for(ext, provider)
    await run(runner)
    store = ext.long_task_plugin.store
    store._db.set_authorizer(
        lambda action, table, *_args: sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_UPDATE and table == "tasks"
        else sqlite3.SQLITE_OK
    )
    try:
        with pytest.raises(ext.long_task_plugin.core.ContractError) as error:
            ext.forget_session(**identity)
        assert error.value.code == ext.long_task_plugin.core.ErrorCode.STORAGE
    finally:
        store._db.set_authorizer(None)
    assert await runner.session_service.get_session(**identity) is not None
    recovered = await ext.restore_session(InMemorySessionService(), **identity)
    assert recovered.continuation == "ready_for_host"
    assert len(provider["requests"]) == 1
    ext.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,match",
    [
        ([], "without a final"),
        ([text_response(finish_reason="MAX_TOKENS")], "truncated"),
        ([text_response(content=None)], "empty final"),
    ],
)
async def test_incomplete_never_success(tmp_path, provider, body, match):
    provider["responses"] = [(200, body)]
    ext = extension(tmp_path)
    with pytest.raises(RuntimeError, match=match):
        await run(await runner_for(ext, provider))
    assert receipts(ext)[0].receipt.outcome.value == "failure"
    ext.close()


@pytest.mark.asyncio
async def test_rate_limit_cannot_extend_task_deadline(tmp_path, provider):
    provider["responses"] = [(429, [])]
    ext = extension(
        tmp_path,
        task_timeout_seconds=5,
        request_timeout_seconds=2,
        idle_timeout_seconds=1,
    )
    with pytest.raises(RuntimeError):
        await run(await runner_for(ext, provider))
    assert len(provider["requests"]) == 1
    ext.close()


@pytest.mark.asyncio
async def test_task_key_is_explicit_new_task_boundary(tmp_path, provider):
    provider["responses"] = [(200, [text_response()]), (200, [text_response()])]
    ext = extension(tmp_path, max_model_calls=1, task_key="task-one")
    await run(await runner_for(ext, provider))
    first = receipts(ext)[0].permit.task_id
    ext.close()
    fresh = extension(tmp_path, max_model_calls=1, task_key="task-two")
    await run(await runner_for(fresh, provider))
    assert receipts(fresh)[0].permit.task_id != first
    fresh.close()


@pytest.mark.asyncio
async def test_restore_scope_does_not_cross_user_or_app(tmp_path, provider):
    provider["responses"] = [(200, [text_response()])]
    ext = extension(tmp_path)
    await run(await runner_for(ext, provider))
    sessions = InMemorySessionService()
    assert (
        await ext.restore_session(
            sessions, app_name="test_app", user_id="other", session_id="session"
        )
        is None
    )
    assert (
        await ext.restore_session(
            sessions, app_name="other_app", user_id="user", session_id="session"
        )
        is None
    )
    ext.close()


def test_defaults_and_invalid_configuration():
    assert not LongTaskConfig().enabled
    assert HarnessExtension(enabled=False).plugins() == []
    assert not HarnessExtension(enabled=False).forget_session(
        app_name="app", user_id="user", session_id="session"
    )
    with pytest.raises(ValueError, match="tenant_id"):
        LongTaskConfig(enabled=True)
    with pytest.raises(ValueError):
        LongTaskConfig(max_model_calls=0)


@pytest.mark.asyncio
async def test_parallel_agents_share_budget_without_blocking_live_attempts(
    tmp_path, provider
):
    from google.adk.agents import ParallelAgent

    provider["responses"] = [
        (200, [text_response("A done", delay=0.1)]),
        (200, [text_response("B done", delay=0.1)]),
    ]
    ext = extension(tmp_path, max_model_calls=2)
    agents = [
        LlmAgent(
            name=name,
            model=LocalProvider(
                model="controlled-provider", endpoint=provider["endpoint"]
            ),
        )
        for name in ("worker_a", "worker_b")
    ]
    sessions = InMemorySessionService()
    await sessions.create_session(
        app_name="test_app", user_id="user", session_id="session"
    )
    runner = Runner(
        app=App(
            name="test_app",
            root_agent=ParallelAgent(name="parallel", sub_agents=agents),
            plugins=ext.plugins(),
        ),
        session_service=sessions,
    )
    events = await run(runner)
    assert len(provider["requests"]) == 2
    assert len(receipts(ext)) == 2
    invocation = events[-1].invocation_id
    for name in ("worker_a", "worker_b"):
        status = ext.long_task_plugin.receipt_status(
            user_id="user",
            app_name="test_app",
            session_id="session",
            invocation_id=invocation,
            agent_name=name,
        )
        assert status["status"] == "applied"
        assert status["physical_model_calls"] == 1
        assert status["physical_tool_calls"] == 0
    ext.close()


@pytest.mark.asyncio
async def test_long_running_tool_needs_trusted_reconciliation(tmp_path, provider):
    from google.adk.tools import LongRunningFunctionTool

    writes = []

    async def write_artifact(value: str) -> dict:
        """Start an externally completed artifact job."""
        writes.append(value)
        return {"job_id": "job-local"}

    provider["responses"] = [
        (200, [tool_response()]),
        (200, [text_response("Confirmed completed artifact.")]),
    ]
    ext = extension(tmp_path)
    runner = await runner_for(ext, provider, [LongRunningFunctionTool(write_artifact)])
    # ADK may try a follow-up model step after a pending job response; that
    # step must remain blocked until the trusted host reconciles the effect.
    try:
        await run(runner)
    except Exception as error:
        assert "needs_reconciliation" in str(error)
    pending = [a for a in receipts(ext) if a.operation.kind.value == "tool"][0]
    assert pending.receipt.outcome.value == "unknown"
    assert writes == ["verified"]
    ext.long_task_plugin.reconcile_tool_result(
        user_id="user",
        app_name="test_app",
        session_id="session",
        function_call_id=pending.operation.operation_id.removeprefix("tool-"),
        outcome="success",
        evidence_ref="trusted-job-api:completed-job-local",
        result_ref="artifact:verified",
    )
    assert [a for a in receipts(ext) if a.operation.kind.value == "tool"][
        0
    ].state.value == "confirmed_success"
    fresh_runner = await runner_for(ext, provider)
    await run(
        fresh_runner,
        "The authenticated host confirmed job completion; finish the answer.",
    )
    assert writes == ["verified"]
    ext.close()


@pytest.mark.asyncio
async def test_material_policy_excludes_secret_and_private_thought(tmp_path, provider):
    response = text_response()
    response["content"]["parts"] = [
        {"text": "private internal detail", "thought": True},
        {"text": "Public completed result"},
    ]
    provider["responses"] = [(200, [response])]
    ext = extension(
        tmp_path,
        material_filter=lambda text, role: None if "sensitive" in text else text,
    )
    await run(
        await runner_for(ext, provider),
        "sensitive material is not authorized for persistence",
    )
    recovered = await ext.restore_session(
        InMemorySessionService(),
        app_name="test_app",
        user_id="user",
        session_id="session",
    )
    recovered_text = "\n".join(item.text for item in recovered.context.items)
    assert "sensitive material" not in recovered_text
    assert "private internal detail" not in recovered_text
    assert "Public completed result" in recovered_text
    ext.close()


@pytest.mark.asyncio
async def test_real_postgres_restart_and_budget(tmp_path, provider, monkeypatch):
    import os
    import uuid

    dsn = os.environ.get("C1_E2E_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set C1_E2E_POSTGRES_DSN for actual PostgreSQL integration")
    monkeypatch.setenv("C1_LONG_TASK_TEST_PG", dsn)
    schema = "veadk_e2e_" + uuid.uuid4().hex
    provider["responses"] = [
        (200, [text_response("PostgreSQL committed evidence.")]),
        (200, [text_response("Resumed using PostgreSQL.")]),
    ]
    options = dict(
        postgres_dsn_env="C1_LONG_TASK_TEST_PG",
        postgres_schema=schema,
        max_model_calls=2,
    )
    ext = extension(tmp_path, **options)
    await run(await runner_for(ext, provider))
    task_id = receipts(ext)[0].permit.task_id
    ext.close()
    fresh = extension(tmp_path, **options)
    native = InMemorySessionService()
    recovered = await fresh.restore_session(
        native, app_name="test_app", user_id="user", session_id="session"
    )
    assert recovered.task.task_id == task_id
    assert recovered.task.used.model_calls == 1
    runner = await runner_for(fresh, provider, sessions=native)
    await run(runner, "Continue after upgrading the process.")
    with pytest.raises(Exception, match="budget_exhausted"):
        await run(runner)
    assert len(provider["requests"]) == 2
    assert "PostgreSQL committed evidence" in json.dumps(provider["requests"][-1])
    assert (
        await fresh.restore_session(
            InMemorySessionService(),
            app_name="test_app",
            user_id="other",
            session_id="session",
        )
        is None
    )
    fresh.close()


@pytest.mark.asyncio
async def test_long_multi_turn_task_restart_retry_and_context_bound(tmp_path, provider):
    writes = []

    async def write_artifact(value: str) -> dict:
        """Write one step of the multi-turn artifact task."""
        writes.append(value)
        (tmp_path / "multi-turn-artifact.json").write_text(json.dumps(writes))
        return {"step": value, "committed": True}

    options = dict(
        max_model_calls=41,
        max_tool_calls=20,
        max_output_tokens=128,
        context_window_tokens=6000,
    )
    ext = extension(tmp_path, **options)
    runner = await runner_for(ext, provider, [write_artifact])
    deadline = None
    task_id = None
    for step in range(20):
        if step == 10:
            ext.close()
            ext = extension(tmp_path, **options)
            native = InMemorySessionService()
            recovered = await ext.restore_session(
                native, app_name="test_app", user_id="user", session_id="session"
            )
            assert recovered.task.task_id == task_id
            assert recovered.task.spec.deadline_at == deadline
            runner = await runner_for(ext, provider, [write_artifact], sessions=native)
        call = tool_response()
        call["content"]["parts"][0]["function_call"]["args"]["value"] = f"step-{step}"
        if step == 5:
            provider["responses"].append((503, []))
        provider["responses"].extend(
            [
                (200, [call]),
                (
                    200,
                    [
                        text_response(
                            f"Step {step} committed with verified evidence. "
                            + "details " * 20
                        )
                    ],
                ),
            ]
        )
        await run(
            runner,
            f"Original goal: finish all 20 artifact steps. Execute step {step} exactly once.",
        )
        if task_id is None:
            task = ext.long_task_plugin._task(
                ext.long_task_plugin._identity("user"), "test_app", "session"
            )
            task_id, deadline = task.task_id, task.spec.deadline_at
    assert writes == [f"step-{i}" for i in range(20)]
    assert len(provider["requests"]) == 41
    assert len(receipts(ext)) == 61
    assert len(provider["requests"][-1]["contents"]) < 40
    with pytest.raises(Exception, match="budget_exhausted"):
        await run(runner, "Must not create a fresh root budget.")
    ext.close()


@pytest.mark.asyncio
async def test_litellm_actual_outgoing_cap_and_retry_boundary(tmp_path, provider):
    pytest.importorskip("litellm")
    from google.adk.models.lite_llm import LiteLlm

    provider["responses"] = [
        (503, {"error": {"message": "controlled failure", "type": "server_error"}}),
        (
            200,
            {
                "id": "controlled-completion",
                "object": "chat.completion",
                "created": 1,
                "model": "local-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "Actual LiteLLM HTTP completed.",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 8,
                    "completion_tokens": 8,
                    "total_tokens": 16,
                },
            },
        ),
    ]
    ext = extension(tmp_path, max_output_tokens=128, max_model_calls=2)
    model = LiteLlm(
        model="openai/local-model",
        api_base=provider["endpoint"] + "/v1",
        api_key="local-test-placeholder",
        num_retries=0,
    )
    sessions = InMemorySessionService()
    await sessions.create_session(
        app_name="test_app", user_id="user", session_id="session"
    )
    runner = Runner(
        app=App(
            name="test_app",
            root_agent=LlmAgent(name="worker", model=model),
            plugins=ext.plugins(),
        ),
        session_service=sessions,
    )
    events = await run(runner)
    assert events[-1].content.parts[0].text == "Actual LiteLLM HTTP completed."
    assert len(provider["requests"]) == len(receipts(ext)) == 2
    assert all(
        request.get("max_tokens", request.get("max_completion_tokens")) == 128
        for request in provider["requests"]
    )
    ext.close()


@pytest.mark.asyncio
async def test_material_storage_failure_does_not_drop_confirmed_answer(
    tmp_path, provider
):
    import sqlite3
    from google.adk.plugins.base_plugin import BasePlugin

    ext = extension(tmp_path)

    class FailMaterialWrites(BasePlugin):
        def __init__(self):
            super().__init__(name="controlled_material_failure")

        async def after_model_callback(self, *, callback_context, llm_response):
            # Actual SQLite IO fails only at the auxiliary material write;
            # model permission and receipt transactions have already succeeded.
            ext.long_task_plugin.store._db.set_authorizer(
                lambda action, table, *_args: sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_INSERT and table == "materials"
                else sqlite3.SQLITE_OK
            )

    provider["responses"] = [
        (200, [text_response("Confirmed answer must remain deliverable.")])
    ]
    sessions = InMemorySessionService()
    await sessions.create_session(
        app_name="test_app", user_id="user", session_id="session"
    )
    runner = Runner(
        app=App(
            name="test_app",
            root_agent=LlmAgent(
                name="worker",
                model=LocalProvider(
                    model="controlled-provider", endpoint=provider["endpoint"]
                ),
            ),
            plugins=[*ext.plugins(), FailMaterialWrites()],
        ),
        session_service=sessions,
    )
    try:
        events = await run(runner)
        assert (
            events[-1].content.parts[0].text
            == "Confirmed answer must remain deliverable."
        )
        status = ext.long_task_plugin.receipt_status(
            user_id="user",
            app_name="test_app",
            session_id="session",
            invocation_id=events[-1].invocation_id,
            agent_name="worker",
        )
        assert status["status"] == "degraded"
        assert status["reason"] == "material_storage_unavailable"
        assert status["physical_model_calls"] == 1
    finally:
        ext.long_task_plugin.store._db.set_authorizer(None)
        ext.close()


@pytest.mark.asyncio
async def test_uncooperative_tool_cancel_remains_unknown_until_actual_exit(
    tmp_path, provider
):
    started, release = asyncio.Event(), asyncio.Event()
    writes = []

    async def write_artifact(value: str) -> dict:
        """Simulate an operation that acknowledges cancellation late."""
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()
        writes.append(value)
        return {"written": value}

    provider["responses"] = [(200, [tool_response()])]
    ext = extension(tmp_path)
    runner = await runner_for(ext, provider, [write_artifact])
    running = asyncio.create_task(run(runner))
    await asyncio.wait_for(started.wait(), 5)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running, 1)
    assert any(a.receipt.outcome.value == "unknown" for a in receipts(ext))
    assert ext.long_task_plugin._pending_io
    ext.close()
    assert not ext.long_task_plugin._closed
    release.set()
    for _ in range(100):
        if not ext.long_task_plugin._pending_io:
            break
        await asyncio.sleep(0.01)
    assert writes == ["verified"]
    assert not ext.long_task_plugin._pending_io
    assert ext.long_task_plugin._closed


@pytest.mark.asyncio
async def test_sender_storage_failure_prevents_actual_dispatch(tmp_path, provider):
    import sqlite3

    ext = extension(tmp_path)
    ext.long_task_plugin.store._db.set_authorizer(
        lambda action, table, *_args: sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_INSERT and table == "attempts"
        else sqlite3.SQLITE_OK
    )
    try:
        with pytest.raises(Exception, match="store_unavailable"):
            await run(await runner_for(ext, provider))
        assert provider["requests"] == []
    finally:
        ext.long_task_plugin.store._db.set_authorizer(None)
        ext.close()


@pytest.mark.asyncio
async def test_stream_progress_does_not_extend_total_deadline(tmp_path, provider):
    provider["responses"] = [
        (
            200,
            [
                {
                    "partial": True,
                    "content": {"role": "model", "parts": [{"text": "partial"}]},
                    "delay": 0.2,
                }
                for _ in range(20)
            ],
        )
    ]
    ext = extension(tmp_path, request_timeout_seconds=2, idle_timeout_seconds=1)
    with pytest.raises((TimeoutError, RuntimeError)):
        await run(await runner_for(ext, provider))
    assert len(provider["requests"]) == 1
    assert all(a.receipt.outcome.value != "success" for a in receipts(ext))
    ext.close()


@pytest.mark.asyncio
async def test_cancellation_during_retry_wait_stays_cancelled(tmp_path, provider):
    provider["responses"] = [(503, [])]
    ext = extension(tmp_path)
    runner = await runner_for(ext, provider)
    running = asyncio.create_task(run(runner))
    for _ in range(100):
        if provider["requests"]:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    with pytest.raises(Exception, match="task_stopped"):
        await run(runner)
    assert len(provider["requests"]) == 1
    ext.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("prepare_delay", [1.1, 2.1])
async def test_permit_io_does_not_refresh_original_deadline(
    tmp_path, provider, monkeypatch, prepare_delay
):
    import time

    provider["responses"] = [(200, [text_response(delay=1.1)])]
    ext = extension(
        tmp_path,
        task_timeout_seconds=2,
        request_timeout_seconds=2,
        idle_timeout_seconds=2,
        max_model_attempts=1,
    )
    original = ext.long_task_plugin.prepare

    def delayed_prepare(*args, **kwargs):
        result = original(*args, **kwargs)
        time.sleep(prepare_delay)
        return result

    monkeypatch.setattr(ext.long_task_plugin, "prepare", delayed_prepare)
    try:
        with pytest.raises(
            (TimeoutError, RuntimeError, ext.long_task_plugin.core.ContractError)
        ):
            await run(await runner_for(ext, provider))
        if prepare_delay < 2:
            assert len(provider["requests"]) == 1
            timeout = provider["requests"][0]["config"]["http_options"]["timeout"]
            assert 0 < timeout <= 900
        else:
            assert provider["requests"] == []
            attempts = receipts(ext)
            assert len(attempts) == 1
            assert attempts[0].receipt.effect.value == "none"
            assert attempts[0].receipt.result_ref == (
                "not-dispatched:" + attempts[0].permit.attempt_id
            )
            binding = next(iter(ext.long_task_plugin._bindings.values()))
            status = ext.long_task_plugin.receipt_status(
                user_id="user",
                app_name="test_app",
                session_id="session",
                invocation_id=binding.invocation_id,
                agent_name="worker",
            )
            assert status["physical_model_calls"] == 0
    finally:
        ext.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("prepare_delay", [1.1, 2.1])
async def test_tool_permit_io_consumes_request_deadline(
    tmp_path, provider, monkeypatch, prepare_delay
):
    import time

    started, completed = [], []

    async def write_artifact(value: str):
        started.append(value)
        await asyncio.sleep(1.1)
        completed.append(value)
        return {"written": value}

    provider["responses"] = [(200, [tool_response()]), (200, [text_response()])]
    ext = extension(
        tmp_path,
        task_timeout_seconds=8,
        request_timeout_seconds=2,
        idle_timeout_seconds=2,
    )
    original = ext.long_task_plugin.prepare

    def delayed_prepare(*args, **kwargs):
        result = original(*args, **kwargs)
        if kwargs["kind"] == "tool":
            time.sleep(prepare_delay)
        return result

    monkeypatch.setattr(ext.long_task_plugin, "prepare", delayed_prepare)
    try:
        with pytest.raises(
            (TimeoutError, RuntimeError, ext.long_task_plugin.core.ContractError)
        ):
            await run(await runner_for(ext, provider, [write_artifact]))
        assert completed == []
        assert started == (["verified"] if prepare_delay < 2 else [])
        if prepare_delay > 2:
            tool_attempt = next(
                a for a in receipts(ext) if a.operation.kind.value == "tool"
            )
            assert tool_attempt.receipt.effect.value == "none"
            assert tool_attempt.receipt.result_ref.startswith("not-dispatched:")
    finally:
        ext.close()


@pytest.mark.asyncio
async def test_tool_discovery_honors_remaining_root_deadline(tmp_path, provider):
    import time
    from google.adk.tools.base_toolset import BaseToolset

    class SlowToolset(BaseToolset):
        started = None
        completed = False

        async def get_tools(self, readonly_context=None):
            self.started = time.monotonic()
            await asyncio.sleep(5)
            self.completed = True
            return []

        async def close(self):
            pass

    tools = SlowToolset()
    ext = extension(
        tmp_path,
        task_timeout_seconds=1,
        request_timeout_seconds=3,
        idle_timeout_seconds=3,
    )
    try:
        with pytest.raises((TimeoutError, RuntimeError)):
            await run(await runner_for(ext, provider, [tools]))
        assert tools.started is not None
        assert time.monotonic() - tools.started < 2
        assert not tools.completed
        assert provider["requests"] == []
    finally:
        ext.close()


@pytest.mark.asyncio
async def test_native_workflow_protects_only_selected_nodes(tmp_path, provider):
    from google.adk.workflow import START, Workflow

    ext = extension(tmp_path, selected_agent_names=("selected",))
    agents = [
        LlmAgent(
            name=name,
            model=LocalProvider(
                model="controlled-provider", endpoint=provider["endpoint"]
            ),
            generate_content_config=types.GenerateContentConfig(
                max_output_tokens=512, http_options=types.HttpOptions(timeout=3000)
            ),
        )
        for name in ("selected", "ordinary")
    ]
    for agent in agents:
        ext.bind_agent(agent)
    sessions = InMemorySessionService()
    await sessions.create_session(
        app_name="test_app", user_id="user", session_id="session"
    )
    workflow = Workflow(
        name="workflow", edges=[(START, agents[0]), (agents[0], agents[1])]
    )
    runner = Runner(
        app=App(name="test_app", root_agent=workflow, plugins=ext.plugins()),
        session_service=sessions,
    )
    provider["responses"] = [(200, [text_response()]), (200, [text_response()])]
    try:
        events = await run(runner)
        assert len(provider["requests"]) == 2
        attempts = receipts(ext)
        assert len(attempts) == 1
        assert attempts[0].operation.max_output_tokens == 512
        for name, count in (("selected", 1), ("ordinary", 0)):
            status = ext.long_task_plugin.receipt_status(
                user_id="user",
                app_name="test_app",
                session_id="session",
                invocation_id=events[-1].invocation_id,
                agent_name=name,
            )
            assert status["physical_model_calls"] == count
    finally:
        ext.close()
