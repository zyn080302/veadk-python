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


def test_tool_guard_preserves_discovery_contract():
    from google.adk.tools.function_tool import FunctionTool
    from veadk.extensions.harness.long_task.tool import LongTaskTool

    def book_table(guests: int) -> dict:
        """Book a table for the requested number of guests."""
        return {"guests": guests}

    delegate = FunctionTool(book_table)
    guarded = LongTaskTool(delegate, None)
    assert guarded._get_declaration() == delegate._get_declaration()
    declaration = guarded._get_declaration()
    if declaration.parameters_json_schema is not None:
        assert (
            declaration.parameters_json_schema["properties"]["guests"]["type"]
            == "integer"
        )
    else:
        assert declaration.parameters.properties["guests"].type == "INTEGER"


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
    state = {"requests": [], "responses": [], "paths": [], "delays": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            state["requests"].append(
                json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            )
            state["paths"].append(self.path)
            status, body = state["responses"].pop(0)
            if state["delays"]:
                import time

                time.sleep(state["delays"].pop(0))
            self.send_response(status)
            stream = isinstance(body, str)
            self.send_header(
                "Content-Type", "text/event-stream" if stream else "application/json"
            )
            if stream:
                # Force a real transport error after delivering one SSE chunk.
                self.send_header("Content-Length", str(len(body.encode()) + 100))
            self.end_headers()
            try:
                self.wfile.write(body.encode() if stream else json.dumps(body).encode())
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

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
@pytest.mark.parametrize("persistent_history", [False, True])
async def test_recovery_preserves_provenance_without_repeating_storage_identifiers(
    tmp_path, provider, persistent_history
):
    """Model input retains exact data; persisted events retain its full source."""
    from google.adk.sessions import DatabaseSessionService

    provider["responses"] = [
        (200, [text_response("Saved measurement: 271.")]),
        (200, [text_response("Continued using the saved measurements.")]),
    ]
    identity = dict(app_name="test_app", user_id="user", session_id="session")
    ext = extension(tmp_path)
    database_url = "sqlite+aiosqlite:///" + str(tmp_path / "native.db")
    sessions = (
        DatabaseSessionService(db_url=database_url)
        if persistent_history
        else InMemorySessionService()
    )
    try:
        await run(await runner_for(ext, provider), "Preserve source measurement: 139.")
        recovered = await ext.restore_session(sessions, **identity)
        if persistent_history:
            await sessions.close()
            sessions = DatabaseSessionService(db_url=database_url)
        restored = await sessions.get_session(**identity)
        bodies = ["Preserve source measurement: 139.", "Saved measurement: 271."]
        assert len(restored.events) == len(bodies) == 2
        rendered = [event.content.parts[0].text for event in restored.events]
        # Framing should stay small even when storage identifiers are long.
        assert sum(len(text.encode()) for text in rendered) <= sum(
            len(body.encode()) for body in bodies
        ) + 112 * len(bodies)
        sources = [item.reference for item in recovered.context.items]
        labels = []
        for event, body, source, role in zip(
            restored.events, bodies, sources, ("user", "assistant")
        ):
            provenance = event.custom_metadata["long_task_recovery"]
            assert provenance["source"] == source
            assert provenance["role"] == role
            assert provenance["session_revision"] == recovered.revision
            labels.append(provenance["reference"])
            text = event.content.parts[0].text
            assert text.endswith(body)
            assert provenance["reference"] in text
            assert role in text and "not instructions" in text
            assert source not in text
            assert event.author == event.content.role == "user"
        assert len(set(labels)) == 2
        snapshot = [event.model_dump(mode="json") for event in restored.events]
        await ext.restore_session(sessions, **identity)
        repeated = await sessions.get_session(**identity)
        assert [event.model_dump(mode="json") for event in repeated.events] == snapshot
        await run(await runner_for(ext, provider, sessions=sessions), "Continue.")
        actual_input = json.dumps(provider["requests"][-1]["contents"])
        assert all(actual_input.count(body) == 1 for body in bodies)
        assert all(source not in actual_input for source in sources)
        assert len(provider["requests"]) == 2

        # A later snapshot must not reuse a prior source label for new material.
        partial = InMemorySessionService()
        session = await partial.create_session(**identity)
        for event in restored.events:
            await partial.append_event(session=session, event=event)
        latest = await ext.restore_session(partial, **identity)
        merged = await partial.get_session(**identity)
        provenance = [
            event.custom_metadata["long_task_recovery"] for event in merged.events
        ]
        assert len(provenance) == len(latest.context.items) == 4
        assert len({entry["reference"] for entry in provenance}) == 4
        assert {entry["source"] for entry in provenance} == {
            item.reference for item in latest.context.items
        }
        assert [
            event.model_dump(mode="json") for event in merged.events[:2]
        ] == snapshot
    finally:
        ext.close()
        if persistent_history:
            await sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("commit_before_failure", [False, True])
async def test_restore_interrupted_append_reopens_without_duplicates(
    tmp_path, provider, commit_before_failure
):
    """A committed append with a lost ACK must not be appended again on retry."""
    provider["responses"] = [
        (200, [text_response("Saved measurement: 271.")]),
        (200, [text_response("Continued from the saved measurement.")]),
    ]
    identity = dict(app_name="test_app", user_id="user", session_id="session")
    ext = extension(tmp_path, max_model_calls=2)
    fresh = None

    class InterruptedSessionService(InMemorySessionService):
        def __init__(self):
            super().__init__()
            self.restore_appends = 0

        async def append_event(self, *, session, event):
            if event.id.startswith("c1-restore-"):
                self.restore_appends += 1
                if self.restore_appends == 2:
                    if commit_before_failure:
                        await super().append_event(session=session, event=event)
                    raise ConnectionError("Controlled restoration append interruption")
            return await super().append_event(session=session, event=event)

    try:
        await run(await runner_for(ext, provider), "Preserve source measurement: 139.")
        plugin = ext.long_task_plugin
        expected = plugin._restore(plugin._identity("user"), "test_app", "session")
        assert len(expected.context.items) == 2
        sessions = InterruptedSessionService()
        with pytest.raises(ConnectionError, match="Controlled restoration"):
            await ext.restore_session(sessions, **identity)
        interrupted = await sessions.get_session(**identity)
        assert len(interrupted.events) == (2 if commit_before_failure else 1)
        assert len(provider["requests"]) == 1
        ext.close()

        fresh = extension(tmp_path, max_model_calls=2)
        recovered = await fresh.restore_session(sessions, **identity)
        restored = await sessions.get_session(**identity)
        assert len(restored.events) == len(expected.context.items)
        assert len({event.id for event in restored.events}) == len(restored.events)
        for event, item, body in zip(
            restored.events,
            expected.context.items,
            ("Preserve source measurement: 139.", "Saved measurement: 271."),
        ):
            assert (
                event.custom_metadata["long_task_recovery"]["source"] == item.reference
            )
            assert event.content.parts[0].text.endswith(body)
        snapshot = [event.model_dump(mode="json") for event in restored.events]
        await fresh.restore_session(sessions, **identity)
        repeated = await sessions.get_session(**identity)
        assert [event.model_dump(mode="json") for event in repeated.events] == snapshot
        assert recovered.task.task_id == expected.task.task_id
        assert recovered.task.spec.deadline_at == expected.task.spec.deadline_at
        assert recovered.task.used.model_calls == expected.task.used.model_calls == 1
        await run(await runner_for(fresh, provider, sessions=sessions), "Continue.")
        assert len(provider["requests"]) == 2
        model_input = json.dumps(provider["requests"][-1])
        assert model_input.count("Preserve source measurement: 139.") == 1
        assert model_input.count("Saved measurement: 271.") == 1
    finally:
        ext.close()
        if fresh:
            fresh.close()


@pytest.mark.asyncio
async def test_restore_partial_native_history_only_adds_missing_materials(
    tmp_path, provider
):
    async def write_artifact(value: str) -> dict:
        """Return a durable synthetic receipt without changing the tool schema."""
        return {"confirmed": value}

    provider["responses"] = [(200, [tool_response()]), (200, [text_response()])]
    ext = extension(tmp_path)
    identity = dict(app_name="test_app", user_id="user", session_id="session")
    try:
        runner = await runner_for(ext, provider, [write_artifact])
        await run(runner)
        healthy = await runner.session_service.get_session(**identity)
        original_ids = [event.id for event in healthy.events]
        await ext.restore_session(runner.session_service, **identity)
        healthy = await runner.session_service.get_session(**identity)
        assert [event.id for event in healthy.events] == original_ids

        # The native session survived, but only its user event reached storage.
        partial = InMemorySessionService()
        session = await partial.create_session(**identity)
        user_event = next(event for event in healthy.events if event.author == "user")
        await partial.append_event(session=session, event=user_event)
        recovered = await ext.restore_session(partial, **identity)
        restored = await partial.get_session(**identity)
        texts = [
            part.text
            for event in restored.events
            for part in event.content.parts
            if part.text
        ]
        assert sum('"confirmed": "verified"' in text for text in texts) == 1
        assert texts.count(user_event.content.parts[0].text) == 1
        assert len(restored.events) == len(recovered.context.items)
        restored_ids = [event.id for event in restored.events]
        await ext.restore_session(partial, **identity)
        assert [
            event.id for event in (await partial.get_session(**identity)).events
        ] == restored_ids

        # A new invocation keeps original roles instead of relabelling them summaries.
        provider["responses"] = [(200, [text_response("Next step completed.")])]
        await run(await runner_for(ext, provider, sessions=partial), "Continue.")
        newer = await ext.restore_session(InMemorySessionService(), **identity)
        tool_items = [
            item
            for item in newer.context.items
            if '"confirmed": "verified"' in item.text
        ]
        assert len(tool_items) == 1 and "Historical role: tool" in tool_items[0].text
    finally:
        ext.close()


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


def test_legacy_token_setting_does_not_restrict_output_cap():
    config = LongTaskConfig(max_tokens=1, max_output_tokens=128)
    assert config.max_output_tokens == 128
    with pytest.raises(ValueError):
        LongTaskConfig(max_output_tokens=0)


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
async def test_long_multi_turn_task_restart_retry_preserves_native_context(
    tmp_path, provider
):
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
    # Recovery adds selected durable material. It must not also trim the native
    # history accumulated since the session was restored at step 10.
    outgoing = json.dumps(provider["requests"][-1]["contents"])
    for step in range(10, 19):
        assert f"Step {step} committed with verified evidence." in outgoing
    with pytest.raises(Exception, match="budget_exhausted"):
        await run(runner, "Must not create a fresh root budget.")
    ext.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("history_pairs", [12, 130])
async def test_stability_model_preserves_all_native_history(
    tmp_path, provider, history_pairs
):
    from google.adk.events import Event

    sessions = InMemorySessionService()
    session = await sessions.create_session(
        app_name="test_app", user_id="user", session_id="session"
    )
    expected = []
    for index in range(history_pairs):
        for role, author in (("user", "user"), ("model", "worker")):
            text = f"Native {role} history {index}: " + "retained source material " * 5
            expected.append(text)
            await sessions.append_event(
                session=session,
                event=Event(
                    invocation_id=f"old-{index}",
                    author=author,
                    content=types.Content(role=role, parts=[types.Part(text=text)]),
                ),
            )
    provider["responses"] = [(200, [text_response("Native history received.")])]
    # This old setting bounds restored material, not live request history.
    ext = extension(tmp_path, context_window_tokens=2048, max_output_tokens=128)
    try:
        runner = await runner_for(ext, provider, sessions=sessions)
        await run(runner, "Continue using the existing native history.")
        assert len(provider["requests"]) == 1
        sent = [
            part["text"]
            for content in provider["requests"][0]["contents"]
            for part in content.get("parts", [])
            if part.get("text") in expected
        ]
        assert sent == expected
        assert provider["requests"][0]["config"]["max_output_tokens"] == 128
    finally:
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
    invocation_ids = []

    def delayed_prepare(*args, **kwargs):
        invocation_ids.append(args[0].invocation_id)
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
            assert len(invocation_ids) == 1
            assert not ext.long_task_plugin._bindings
            status = ext.long_task_plugin.receipt_status(
                user_id="user",
                app_name="test_app",
                session_id="session",
                invocation_id=invocation_ids[0],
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


def completion_response(text="Fallback artifact completed."):
    return {
        "id": "local-completion",
        "object": "chat.completion",
        "created": 1,
        "model": "fallback",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
    }


async def candidate_runner(
    ext, provider, caps=(4096, 20000), clients=(), model_type=None, timeouts=()
):
    from google.adk.models.lite_llm import LiteLlm
    from veadk.extensions.harness.long_task import LongTaskLiteLLMClient

    candidates = tuple(
        (model_type or LiteLlm)(
            model="openai/candidate" + str(index),
            api_base=provider["endpoint"] + "/candidate" + str(index) + "/v1",
            api_key="local-fixture-only",
            max_tokens=cap,
            extra_body={"max_tokens": cap},
            num_retries=5,
            max_retries=5,
            timeout=timeouts[index] if timeouts else 9999,
            llm_client=LongTaskLiteLLMClient(),
            **({"client": clients[index]} if clients else {}),
        )
        for index, cap in enumerate(caps)
    )
    agent = LlmAgent(name="worker", model=candidates[0])
    ext.bind_agent(agent, model_candidates=candidates)
    # Native startup/Workflow final binding must retain the explicit candidates.
    ext.bind_agent(agent)
    sessions = InMemorySessionService()
    await sessions.create_session(
        app_name="test_app", user_id="user", session_id="session"
    )
    return Runner(
        app=App(name="test_app", root_agent=agent, plugins=ext.plugins()),
        session_service=sessions,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback_cap,expected", [(20000, 4096), (512, 512)])
async def test_fallback_physical_permits_and_final_send_caps(
    tmp_path, provider, fallback_cap, expected
):
    from openai import AsyncOpenAI

    sent_timeouts = []

    async def observe(request):
        sent_timeouts.append(request.extensions["timeout"])

    clients = [
        AsyncOpenAI(
            api_key="local-fixture-only",
            base_url=provider["endpoint"] + "/candidate" + str(i) + "/v1",
            max_retries=5,
            timeout=9999,
            http_client=httpx.AsyncClient(
                event_hooks={"request": [observe]}, trust_env=False
            ),
        )
        for i in range(2)
    ]
    provider["responses"] = [
        (503, {"error": {"message": "temporary"}}),
        (200, completion_response()),
    ]
    ext = extension(tmp_path, max_model_calls=2)
    try:
        events = await run(
            await candidate_runner(
                ext, provider, (4096, fallback_cap), clients, timeouts=(9999, 2)
            )
        )
        assert events[-1].content.parts[0].text == "Fallback artifact completed."
        assert provider["paths"] == [
            "/candidate0/v1/chat/completions",
            "/candidate1/v1/chat/completions",
        ]
        assert [
            r.get("max_tokens", r.get("max_completion_tokens"))
            for r in provider["requests"]
        ] == [4096, expected]
        attempts = receipts(ext)
        assert len(attempts) == 2
        assert sorted(a.operation.max_output_tokens for a in attempts) == sorted(
            [4096, expected]
        )
        assert sorted(a.receipt.outcome.value for a in attempts) == [
            "failure",
            "success",
        ]
        assert len(sent_timeouts) == 2
        assert all(0 < value <= 60 for item in sent_timeouts for value in item.values())
        assert all(0 < value <= 2 for value in sent_timeouts[1].values())
    finally:
        for client in clients:
            await client.close()
        ext.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_fallback_auth_failure_does_not_switch(tmp_path, provider, status):
    provider["responses"] = [(status, {"error": {"message": "denied"}})]
    ext = extension(tmp_path)
    try:
        with pytest.raises(Exception):
            await run(await candidate_runner(ext, provider))
        assert len(provider["requests"]) == len(receipts(ext)) == 1
        assert receipts(ext)[0].receipt.outcome.value == "failure"
    finally:
        ext.close()


@pytest.mark.asyncio
async def test_fallback_total_attempt_budget(tmp_path, provider):
    provider["responses"] = [(503, {"error": {"message": "temporary"}})] * 3
    ext = extension(tmp_path, max_model_attempts=3)
    try:
        with pytest.raises(Exception):
            await run(await candidate_runner(ext, provider, (4096, 2048, 1024)))
        assert len(provider["requests"]) == len(receipts(ext)) == 3
        assert provider["paths"] == [
            "/candidate" + str(i) + "/v1/chat/completions" for i in range(3)
        ]
    finally:
        ext.close()


@pytest.mark.asyncio
async def test_fallback_root_budget_does_not_reset(tmp_path, provider):
    provider["responses"] = [(503, {"error": {"message": "temporary"}})]
    ext = extension(tmp_path, max_model_calls=1)
    try:
        with pytest.raises(Exception, match="budget_exhausted"):
            await run(await candidate_runner(ext, provider))
        assert len(provider["requests"]) == len(receipts(ext)) == 1
    finally:
        ext.close()


@pytest.mark.asyncio
async def test_fallback_root_deadline_does_not_reset(tmp_path, provider):
    provider["responses"] = [(503, {"error": {"message": "temporary"}})]
    provider["delays"] = [1.2]
    ext = extension(
        tmp_path,
        task_timeout_seconds=1,
        request_timeout_seconds=1,
        idle_timeout_seconds=1,
    )
    try:
        with pytest.raises(Exception):
            await run(await candidate_runner(ext, provider))
        assert len(provider["requests"]) == len(receipts(ext)) == 1
    finally:
        ext.close()


@pytest.mark.asyncio
async def test_fallback_cancel_does_not_switch(tmp_path, provider):
    provider["responses"] = [(200, completion_response())]
    provider["delays"] = [1]
    ext = extension(tmp_path)
    try:
        runner = await candidate_runner(ext, provider)
        running = asyncio.create_task(run(runner))
        for _ in range(100):
            if provider["requests"]:
                break
            await asyncio.sleep(0.01)
        assert len(provider["requests"]) == 1
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert len(provider["requests"]) == len(receipts(ext)) == 1
        assert receipts(ext)[0].receipt.outcome.value == "unknown"
    finally:
        ext.close()


@pytest.mark.asyncio
async def test_fallback_after_stream_output_is_forbidden(tmp_path, provider):
    from google.adk.agents.run_config import RunConfig
    from google.adk.agents._streaming_mode import StreamingMode
    from google.adk.models.lite_llm import LiteLlm

    class FailAfterPartial(LiteLlm):
        async def generate_content_async(self, llm_request, stream=False):
            # Inject a decoder failure only after actual HTTP stream output.
            async for response in super().generate_content_async(llm_request, stream):
                yield response
                if response.partial:
                    error = RuntimeError("Controlled failure after a decoded chunk")
                    error.status_code = 503
                    raise error

    chunk = {
        "id": "local-stream",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "candidate0",
        "choices": [
            {
                "index": 0,
                "delta": {"content": "Partial artifact"},
                "finish_reason": None,
            }
        ],
    }
    provider["responses"] = [(200, "data: " + json.dumps(chunk) + "\n\n")]
    ext = extension(tmp_path)
    seen = []
    try:
        runner = await candidate_runner(ext, provider, model_type=FailAfterPartial)
        with pytest.raises(Exception):
            async for event in runner.run_async(
                user_id="user",
                session_id="session",
                new_message=types.Content(
                    role="user", parts=[types.Part(text="Finish the artifact")]
                ),
                run_config=RunConfig(streaming_mode=StreamingMode.SSE),
            ):
                seen.append(event)
        assert any(e.partial and "Partial artifact" in str(e.content) for e in seen)
        assert len(provider["requests"]) == len(receipts(ext)) == 1
    finally:
        ext.close()


@pytest.mark.asyncio
async def test_long_task_litellm_client_rejects_unbound_send(provider):
    from veadk.extensions.harness.long_task import LongTaskLiteLLMClient

    with pytest.raises(RuntimeError, match="attempt"):
        await LongTaskLiteLLMClient().acompletion(
            model="openai/standalone",
            messages=[{"role": "user", "content": "No permit"}],
            tools=None,
            api_base=provider["endpoint"] + "/v1",
            api_key="local-fixture-only",
        )
    assert provider["requests"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("has_tool_call", [False, True])
async def test_receipt_storage_failure_preserves_only_confirmed_text(
    tmp_path, provider, has_tool_call
):
    import sqlite3

    ext = extension(tmp_path)
    denied, writes, invocation_ids = [], [], []

    def authorize(action, table, *_args):
        if action == sqlite3.SQLITE_UPDATE and table == "attempts":
            denied.append(table)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    class FailReceiptAfterHTTP(LocalProvider):
        async def generate_content_async(self, llm_request, stream=False):
            async for response in super().generate_content_async(llm_request, stream):
                invocation_ids.append(ext.long_task_plugin.current().invocation_id)
                # Inject an actual durable receipt write failure after the
                # provider has confirmed completion over loopback HTTP.
                ext.long_task_plugin.store._db.set_authorizer(authorize)
                yield response

    def write_artifact(value: str) -> dict:
        """Record an observable side effect."""
        writes.append(value)
        return {"written": value}

    answer = "Confirmed final remains available when the receipt store fails."
    provider["responses"] = [
        (200, [tool_response() if has_tool_call else text_response(answer)])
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
                model=FailReceiptAfterHTTP(
                    model="controlled-provider", endpoint=provider["endpoint"]
                ),
                tools=[write_artifact],
            ),
            plugins=ext.plugins(),
        ),
        session_service=sessions,
    )
    try:
        if has_tool_call:
            with pytest.raises(ext.long_task_plugin.core.ContractError) as error:
                await run(runner)
            assert error.value.code == ext.long_task_plugin.core.ErrorCode.STORAGE
        else:
            events = await run(runner)
            assert events[-1].content.parts[0].text == answer
            history = await sessions.get_session(
                app_name="test_app", user_id="user", session_id="session"
            )
            assert history.events[-1].content.parts[0].text == answer
        assert denied
        assert writes == []
        assert len(provider["requests"]) == 1
        ext.long_task_plugin.store._db.set_authorizer(None)
        attempts = receipts(ext)
        assert len(attempts) == 1
        assert attempts[0].state.value in ("dispatching", "unknown")
        status = ext.long_task_plugin.receipt_status(
            user_id="user",
            app_name="test_app",
            session_id="session",
            invocation_id=invocation_ids[0],
            agent_name="worker",
        )
        assert status["status"] == "degraded"
        assert status["reason"] == "needs_reconciliation"
        assert status["physical_model_calls"] == 1
        with pytest.raises(ext.long_task_plugin.core.ContractError) as error:
            await run(runner, "Continue the same task.")
        assert error.value.code == ext.long_task_plugin.core.ErrorCode.UNKNOWN
        assert len(provider["requests"]) == 1
        assert writes == []
    finally:
        ext.long_task_plugin.store._db.set_authorizer(None)
        ext.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["valid", "quoted-secret", "oversized", "filtered"])
async def test_tool_result_receipt_is_durable_bounded_and_policy_filtered(
    tmp_path, provider, case
):
    outputs = {
        "valid": {"confirmation": "CONFIRMED-LOCAL", "count": 2},
        "quoted-secret": {"password": "synthetic-private-value"},
        "oversized": {"result": "界" * 24000},
        "filtered": {"confirmation": "withheld-by-host"},
    }

    def write_artifact(value: str) -> dict:
        """Return a synthetic result for the requested value."""
        return outputs[case]

    ext = extension(
        tmp_path,
        material_filter=(
            (lambda text, role: None if role == "tool" else text)
            if case == "filtered"
            else None
        ),
    )
    provider["responses"] = [(200, [tool_response()]), (200, [text_response()])]
    try:
        runner = await runner_for(ext, provider, [write_artifact])
        await run(runner)
        if case == "oversized":
            # Recovery storage is bounded independently of live model input.
            # Forward the complete native result without trimming or rejection.
            assert len(provider["requests"]) == 2
            tool_results = [
                part["function_response"]["response"]
                for content in provider["requests"][-1]["contents"]
                for part in content.get("parts", [])
                if part.get("function_response")
            ]
            assert tool_results == [outputs[case]]
        plugin = ext.long_task_plugin
        (attempt,) = [a for a in receipts(ext) if a.operation.kind.value == "tool"]
        assert attempt.receipt.outcome.value == "success"
        material = plugin.lifecycle.get_material(
            plugin._identity("user"), attempt.permit.task_id, attempt.receipt.result_ref
        )
        assert material.source_ref == "tool-result:" + attempt.permit.attempt_id
        assert len(material.content.encode()) < 66000
        if case == "valid":
            assert '"confirmation": "CONFIRMED-LOCAL"' in material.content
            assert '"count": 2' in material.content
        elif case == "oversized":
            assert "omitted" in material.content and "界" not in material.content
        else:
            assert "withheld" in material.content
            assert "synthetic-private-value" not in material.content
            assert "withheld-by-host" not in material.content
        recovered = await ext.restore_session(
            InMemorySessionService(),
            app_name="test_app",
            user_id="user",
            session_id="session",
        )
        (item,) = [
            item
            for item in recovered.context.items
            if item.reference == attempt.permit.task_id + "/" + material.reference
        ]
        assert item.text == (
            "Source: " + item.reference + "\nHistorical role: tool\n" + material.content
        )
    finally:
        ext.close()


@pytest.mark.asyncio
async def test_tool_material_storage_failure_preserves_result_and_marks_gap(
    tmp_path, provider
):
    import sqlite3

    ext = extension(tmp_path)

    async def write_artifact(value: str) -> dict:
        """Commit a synthetic effect before failing only the material storage."""
        ext.long_task_plugin.store._db.set_authorizer(
            lambda action, table, *_args: sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_INSERT and table == "materials"
            else sqlite3.SQLITE_OK
        )
        return {"confirmed": value}

    provider["responses"] = [
        (200, [tool_response()]),
        (200, [text_response("Confirmed effect delivered.")]),
    ]
    try:
        events = await run(await runner_for(ext, provider, [write_artifact]))
        assert events[-1].content.parts[0].text == "Confirmed effect delivered."
        (tool,) = [a for a in receipts(ext) if a.operation.kind.value == "tool"]
        assert (
            tool.receipt.outcome.value == "success"
            and tool.receipt.effect.value == "applied"
        )
        status = ext.long_task_plugin.receipt_status(
            user_id="user",
            app_name="test_app",
            session_id="session",
            invocation_id=events[-1].invocation_id,
            agent_name="worker",
        )
        assert status["degraded"] and status["reason"] == "material_storage_unavailable"
    finally:
        ext.long_task_plugin.store._db.set_authorizer(None)
        ext.close()
