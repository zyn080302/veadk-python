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

"""Typed child termination must survive AgentTool's string conversion."""

import pytest
from google.adk.agents import BaseAgent
from google.adk.events import Event
from google.adk.tools import AgentTool
from google.genai import types
import test_long_task_e2e as peers

from test_long_task_e2e import extension, receipts, run, text_response
from test_long_task_delegation import leaf, runner, call_response

provider = peers.provider


class EventChild(BaseAgent):
    """Controlled child: a real file effect precedes a typed failure event."""

    mode_under_test: str
    effect_file: str

    async def _run_async_impl(self, ctx):
        from pathlib import Path

        path = Path(self.effect_file)
        with path.open("a") as stream:
            stream.write("effect\n")
        if self.mode_under_test in ("error", "partial_error", "error_code"):
            if self.mode_under_test == "partial_error":
                yield Event(
                    author=self.name,
                    invocation_id=ctx.invocation_id,
                    content=types.Content(
                        role="model", parts=[types.Part(text="partial result")]
                    ),
                )
            yield Event(
                author=self.name,
                invocation_id=ctx.invocation_id,
                error_code="REMOTE_RESPONSE_LOST",
                error_message=None
                if self.mode_under_test == "error_code"
                else "controlled reply loss",
            )
        elif self.mode_under_test in ("pending", "resolved"):
            yield Event(
                author=self.name,
                invocation_id=ctx.invocation_id,
                long_running_tool_ids={"pending-1"},
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                id="pending-1", name="pending_tool", args={}
                            )
                        )
                    ],
                ),
            )
            if self.mode_under_test == "resolved":
                yield Event(
                    author=self.name,
                    invocation_id=ctx.invocation_id,
                    content=types.Content(
                        role="user",
                        parts=[
                            types.Part(
                                function_response=types.FunctionResponse(
                                    id="pending-1",
                                    name="pending_tool",
                                    response={"ok": True},
                                )
                            )
                        ],
                    ),
                )
        else:
            yield Event(
                author=self.name,
                invocation_id=ctx.invocation_id,
                content=types.Content(
                    role="model",
                    parts=[types.Part(text="Error: a quoted word in a normal answer")],
                ),
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("include_plugins", [False, True])
@pytest.mark.parametrize(
    "mode", ["normal", "error", "error_code", "partial_error", "pending", "resolved"]
)
async def test_typed_child_termination_is_not_a_successful_tool_receipt(
    tmp_path, provider, include_plugins, mode
):
    ext = extension(tmp_path, max_model_calls=8)
    path = tmp_path / "effects.txt"
    root = leaf("root", provider)
    root.tools = [
        AgentTool(
            EventChild(name="child", mode_under_test=mode, effect_file=str(path)),
            include_plugins=include_plugins,
        )
    ]
    provider["responses"] = [
        (
            200,
            [
                call_response(
                    "child", {"request": "perform the local operation"}, "delegate-1"
                )
            ],
        ),
        (200, [text_response("done")]),
    ]
    try:
        execution = await runner(root, ext)
        if mode in ("normal", "resolved"):
            await run(execution)
            assert len(provider["requests"]) == 2
        else:
            with pytest.raises(
                ext.long_task_plugin.core.ContractError, match="needs_reconciliation"
            ):
                await run(execution)
            before = len(provider["requests"])
            with pytest.raises(
                ext.long_task_plugin.core.ContractError, match="needs_reconciliation"
            ):
                await run(execution)
            assert len(provider["requests"]) == before == 1
        tools = [a for a in receipts(ext) if a.operation.kind.value == "tool"]
        assert len(tools) == 1
        assert tools[0].receipt.outcome.value == (
            "success" if mode in ("normal", "resolved") else "unknown"
        )
        assert path.read_text() == "effect\n"
        assert not ext.long_task_plugin._bindings
    finally:
        ext.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("include_plugins", [False, True])
async def test_child_observer_preserves_plugin_choices_and_shared_tool(
    tmp_path, provider, include_plugins
):
    from google.adk.plugins.base_plugin import BasePlugin

    class Probe(BasePlugin):
        def __init__(self):
            super().__init__(name="application_probe")
            self.authors = []
            self.closes = 0

        async def on_event_callback(self, *, invocation_context, event):
            self.authors.append(event.author)

        async def close(self):
            self.closes += 1

    ext = extension(tmp_path)
    probe = Probe()
    try:
        root = leaf("root", provider)
        child = EventChild(
            name="child",
            mode_under_test="normal",
            effect_file=str(tmp_path / "effect.txt"),
        )
        delegate = AgentTool(child, include_plugins=include_plugins)
        declaration = delegate._get_declaration()
        root.tools = [delegate]
        provider["responses"] = [
            (
                200,
                [
                    call_response(
                        "child",
                        {"request": "perform the local operation"},
                        "delegate-1",
                    )
                ],
            ),
            (200, [text_response("done")]),
        ]
        execution = await runner(root, ext)
        execution.plugin_manager.register_plugin(probe)
        plugins = list(execution.plugin_manager.plugins)
        await run(execution)
        assert ("child" in probe.authors) is include_plugins
        assert probe.closes == 0
        assert delegate.include_plugins is include_plugins
        assert delegate.agent is child
        assert root.tools[0].delegate is delegate
        assert execution.plugin_manager.plugins == plugins
        assert delegate._get_declaration() == declaration
        assert len(provider["requests"]) == 2
    finally:
        ext.close()
