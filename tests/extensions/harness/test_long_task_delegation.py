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

"""One delegation mechanism with native ADK, local provider and durable limits."""

import pytest
from google.adk.agents import LlmAgent, SequentialAgent, ParallelAgent
from google.adk.apps import App
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.tools import AgentTool
from google.genai import types
import test_long_task_e2e as peers

from test_long_task_e2e import LocalProvider, extension, text_response, run, receipts

provider = peers.provider


class NativeLocalProvider(LocalProvider):
    async def generate_content_async(self, llm_request, stream=False):
        # Native requests need no Harness HTTP options; keep this test peer
        # usable in both arms without changing the agent's request.
        request = llm_request.model_copy()
        request.config = (
            request.config.model_copy(deep=True) if request.config else None
        )
        request.config = request.config or types.GenerateContentConfig()
        request.config.http_options = request.config.http_options or types.HttpOptions(
            timeout=10000
        )
        async for response in super().generate_content_async(request, stream):
            yield response


def leaf(name, provider):
    return LlmAgent(
        name=name,
        model=NativeLocalProvider(
            model="controlled-provider", endpoint=provider["endpoint"]
        ),
    )


async def runner(root, ext):
    sessions = InMemorySessionService()
    await sessions.create_session(
        app_name="test_app", user_id="user", session_id="session"
    )
    return Runner(
        app=App(name="test_app", root_agent=root, plugins=ext.plugins()),
        session_service=sessions,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", [3, 2])
async def test_nested_sub_agents_share_one_root(tmp_path, provider, budget):
    ext = extension(tmp_path, max_model_calls=budget)
    try:
        provider["responses"] = [
            (200, [text_response(name)]) for name in ("a", "b", "c")
        ]
        root = SequentialAgent(
            name="root",
            sub_agents=[
                ParallelAgent(
                    name="nested", sub_agents=[leaf("a", provider), leaf("b", provider)]
                ),
                leaf("c", provider),
            ],
        )
        execution = await runner(root, ext)
        if budget == 3:
            await run(execution)
        else:
            with pytest.raises(Exception, match="budget"):
                await run(execution)
        attempts = receipts(ext)
        assert len(provider["requests"]) == budget
        assert len(attempts) == budget
        assert len({a.permit.task_id for a in attempts}) == 1
        assert len({a.operation.branch_id for a in attempts}) == budget
        assert all(a.receipt.outcome.value == "success" for a in attempts)
    finally:
        ext.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("include_plugins", [False, True])
@pytest.mark.parametrize("budget", [1, 3])
async def test_agent_tool_does_not_escape_parent_limit(
    tmp_path, provider, include_plugins, budget
):
    ext = extension(tmp_path, max_model_calls=budget)
    try:
        child = leaf("child", provider)
        root = leaf("root", provider)
        root.tools = [AgentTool(child, include_plugins=include_plugins)]
        provider["responses"] = [
            (
                200,
                [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {
                                    "function_call": {
                                        "id": "delegate-1",
                                        "name": "child",
                                        "args": {
                                            "request": "read the supplied local data"
                                        },
                                    }
                                }
                            ],
                        },
                        "partial": False,
                        "finish_reason": "STOP",
                        "usage_metadata": {"total_token_count": 20},
                    }
                ],
            ),
            (200, [text_response("child done")]),
            (200, [text_response("root done")]),
        ]
        execution = await runner(root, ext)
        if budget == 1:
            with pytest.raises(Exception, match="budget"):
                await run(execution)
        else:
            await run(execution)
        assert len(provider["requests"]) == budget, (
            "child dispatch escaped the shared root limit"
        )
        assert sum(a.operation.kind.value == "model" for a in receipts(ext)) == budget
    finally:
        ext.close()


def call_response(name, args, call_id):
    return {
        "content": {
            "role": "model",
            "parts": [{"function_call": {"id": call_id, "name": name, "args": args}}],
        },
        "partial": False,
        "finish_reason": "STOP",
        "usage_metadata": {"total_token_count": 20},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("include_plugins", [False, True])
@pytest.mark.parametrize("lost_reply", [False, True])
async def test_child_tool_effect_is_recorded_once_and_unknown_is_not_replayed(
    tmp_path, provider, include_plugins, lost_reply
):
    ext = extension(tmp_path, max_model_calls=8)
    path = tmp_path / "effect.txt"
    calls = []

    async def write_once(value: str) -> dict:
        """Persist the requested local value."""
        calls.append(value)
        path.write_text(value)
        if lost_reply:
            raise ConnectionError("injected lost effect acknowledgement")
        return {"written": True}

    try:
        child, root = leaf("child", provider), leaf("root", provider)
        child.tools = [write_once]
        root.tools = [AgentTool(child, include_plugins=include_plugins)]
        provider["responses"] = [
            (
                200,
                [
                    call_response(
                        "child", {"request": "write the supplied value"}, "delegate-1"
                    )
                ],
            ),
            (200, [call_response("write_once", {"value": "confirmed"}, "write-1")]),
            (200, [text_response("child done")]),
            (200, [text_response("root done")]),
        ]
        execution = await runner(root, ext)
        if lost_reply:
            with pytest.raises(Exception, match="lost effect acknowledgement"):
                await run(execution)
            before = len(provider["requests"])
            with pytest.raises(Exception, match="needs_reconciliation"):
                await run(execution)
            assert len(provider["requests"]) == before == 2
        else:
            await run(execution)
            assert len(provider["requests"]) == 4
        attempts = receipts(ext)
        assert sum(a.operation.kind.value == "model" for a in attempts) == (
            2 if lost_reply else 4
        )
        tools = [a for a in attempts if a.operation.kind.value == "tool"]
        assert len(tools) == 2
        assert all(
            a.receipt.outcome.value == ("unknown" if lost_reply else "success")
            for a in tools
        )
        assert calls == ["confirmed"] and path.read_text() == "confirmed"
        all_attempts = ext.long_task_plugin.store.list_identity_attempts(
            ext.long_task_plugin._identity("user")
        )
        assert len({a.permit.task_id for a in all_attempts}) == 1
        assert not ext.long_task_plugin._bindings
    finally:
        ext.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("include_plugins", [False, True])
@pytest.mark.parametrize("budget", [3, 5])
async def test_two_agent_tool_levels_preserve_root_allowance(
    tmp_path, provider, include_plugins, budget
):
    ext = extension(tmp_path, max_model_calls=budget)
    try:
        root, child, worker = (leaf(n, provider) for n in ("root", "child", "worker"))
        root.tools = [AgentTool(child, include_plugins=include_plugins)]
        child.tools = [AgentTool(worker, include_plugins=include_plugins)]
        provider["responses"] = [
            (
                200,
                [
                    call_response(
                        "child", {"request": "delegate local check"}, "delegate-1"
                    )
                ],
            ),
            (
                200,
                [
                    call_response(
                        "worker", {"request": "perform local check"}, "delegate-2"
                    )
                ],
            ),
            (200, [text_response("worker done")]),
            (200, [text_response("child done")]),
            (200, [text_response("root done")]),
        ]
        execution = await runner(root, ext)
        if budget == 3:
            with pytest.raises(Exception, match="budget"):
                await run(execution)
        else:
            await run(execution)
        assert len(provider["requests"]) == budget
        attempts = receipts(ext)
        assert sum(a.operation.kind.value == "model" for a in attempts) == budget
        assert not ext.long_task_plugin._bindings
    finally:
        ext.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("include_plugins", [False, True])
@pytest.mark.parametrize("stop_kind", ["cancel", "deadline"])
async def test_child_inflight_preserves_cancel_and_original_deadline(
    tmp_path, provider, include_plugins, stop_kind
):
    import asyncio
    import time

    ext = extension(tmp_path, max_model_calls=8, task_timeout_seconds=2)
    entered = asyncio.Event()
    release = asyncio.Event()
    writes = []
    execution_task = None

    async def wait_then_write(value: str) -> dict:
        """Wait for a local operation to be released."""
        entered.set()
        await release.wait()
        writes.append(value)
        return {"written": True}

    try:
        root, child = leaf("root", provider), leaf("child", provider)
        child.tools = [wait_then_write]
        root.tools = [AgentTool(child, include_plugins=include_plugins)]
        provider["responses"] = [
            (
                200,
                [
                    call_response(
                        "child", {"request": "write when released"}, "delegate-1"
                    )
                ],
            ),
            (200, [call_response("wait_then_write", {"value": "once"}, "write-1")]),
            (200, [text_response("child done")]),
            (200, [text_response("root done")]),
        ]
        execution = await runner(root, ext)
        execution_task = asyncio.create_task(run(execution))
        await asyncio.wait_for(entered.wait(), 1.5)
        identity = ext.long_task_plugin._identity("user")
        original = ext.long_task_plugin._task(identity, "test_app", "session")
        if stop_kind == "cancel":
            execution_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await execution_task
        else:
            with pytest.raises((TimeoutError, ext.long_task_plugin.core.ContractError)):
                await asyncio.wait_for(execution_task, 3)
            assert time.time() >= original.spec.deadline_at
        await asyncio.sleep(0.02)
        current = ext.long_task_plugin._task(identity, "test_app", "session")
        assert current.task_id == original.task_id
        assert current.spec.deadline_at == original.spec.deadline_at
        if stop_kind == "cancel":
            assert current.cancel_requested
        assert len(provider["requests"]) == 2
        with pytest.raises(Exception):
            await run(execution)
        assert len(provider["requests"]) == 2
        assert writes == []
        assert not ext.long_task_plugin._bindings
    finally:
        if execution_task is not None and not execution_task.done():
            execution_task.cancel()
            await asyncio.gather(execution_task, return_exceptions=True)
        release.set()
        ext.close()


def test_closed_delegation_cannot_authorize_late_send(tmp_path, provider):
    from contextvars import copy_context
    from types import SimpleNamespace

    ext = extension(tmp_path)
    try:
        plugin = ext.long_task_plugin
        ctx = SimpleNamespace(
            user_id="user",
            invocation_id="parent-invocation",
            session=SimpleNamespace(app_name="test_app", id="session"),
        )
        binding = plugin._ensure_binding(ctx)
        with plugin.delegate_agent(binding, leaf("child", provider)):
            copied = copy_context()
        with pytest.raises(plugin.core.ContractError) as error:
            copied.run(
                plugin.prepare,
                binding,
                kind="model",
                name="local",
                payload={},
                reserve=plugin.core.Budget(model_calls=1, tokens=8192),
            )
        assert error.value.code == plugin.core.ErrorCode.STOPPED
        assert not receipts(ext)
    finally:
        ext.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_kind", ["cancel", "deadline"])
async def test_rejected_user_message_does_not_leave_live_binding(
    tmp_path, provider, stop_kind
):
    from types import SimpleNamespace

    ext = extension(tmp_path)
    try:
        plugin = ext.long_task_plugin
        ctx = SimpleNamespace(
            user_id="user",
            invocation_id="initial",
            session=SimpleNamespace(app_name="test_app", id="session"),
        )
        binding = plugin._ensure_binding(ctx)
        await plugin.after_run_callback(invocation_context=ctx)
        if stop_kind == "cancel":
            ext.forget_session(
                app_name="test_app", user_id="user", session_id="session"
            )
        else:
            # Advance the real store's injected clock, avoiding framework import
            # time as part of a one-second task deadline.
            plugin.store.clock = lambda: binding.task.spec.deadline_at + 1
        ctx.invocation_id = "rejected"
        with pytest.raises(
            plugin.core.ContractError, match="stopped|deadline_exceeded"
        ):
            await plugin.on_user_message_callback(
                invocation_context=ctx,
                user_message=types.Content(
                    role="user", parts=[types.Part(text="Continue")]
                ),
            )
        assert not plugin._bindings
        execution = await runner(leaf("root", provider), ext)
        with pytest.raises(
            (plugin.core.ContractError, RuntimeError), match="stopped|deadline_exceeded"
        ):
            await run(execution)
        assert not provider["requests"]
        assert not plugin._bindings
    finally:
        ext.close()


@pytest.mark.asyncio
async def test_late_event_cannot_reopen_failed_invocation(tmp_path, provider):
    from types import SimpleNamespace
    from google.adk.events import Event

    ext = extension(tmp_path)
    try:
        plugin = ext.long_task_plugin
        ctx = SimpleNamespace(
            user_id="user",
            invocation_id="failed",
            session=SimpleNamespace(app_name="test_app", id="session"),
        )
        binding = plugin._ensure_binding(ctx)
        await plugin.on_run_error_callback(invocation_context=ctx, error=TimeoutError())
        event = Event(
            invocation_id="failed",
            author="root",
            content=types.Content(role="model", parts=[types.Part(text="late")]),
        )
        await plugin.on_event_callback(invocation_context=ctx, event=event)
        assert not plugin._bindings
        with pytest.raises(RuntimeError, match="authenticated"):
            plugin.binding_for_tool(ctx)
        assert plugin.refresh(binding).used.model_calls == 0
        assert not provider["requests"]
    finally:
        ext.close()
