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

"""Keep typed child failures observable across AgentTool's text conversion."""

from __future__ import annotations

from copy import copy
import uuid

from google.adk.plugins.base_plugin import BasePlugin
from google.adk.plugins.plugin_manager import PluginManager


class _DelegationOutcome(BasePlugin):
    def __init__(self):
        super().__init__(name="long_task_delegation_" + uuid.uuid4().hex)
        self.failed = False
        self.pending = set()

    async def on_event_callback(self, *, invocation_context, event):
        # A remote transport error may be an Event rather than an exception.
        # Do not inspect answer text, and do not retain remote error contents.
        self.failed |= bool(event.error_code or event.error_message)
        invocation = invocation_context.invocation_id
        self.pending.update(
            (invocation, call_id) for call_id in (event.long_running_tool_ids or ())
        )
        self.pending.difference_update(
            (invocation, response.id)
            for response in event.get_function_responses()
            if response.id
        )


async def run_agent_tool(delegate, *, args, tool_context, plugin):
    """Observe only this invocation, preserving the caller's plugin choices.

    AgentTool creates its own Runner and can return error or pending events as
    ordinary text. Install a lightweight observer via that Runner's native
    plugin path, including when application plugins are intentionally omitted.
    Copies retain the native state/actions and never mutate a shared AgentTool,
    its agent, the parent context, or the parent's plugin list.
    """
    outcome = _DelegationOutcome()
    context = copy(tool_context)
    invocation = copy(tool_context._invocation_context)
    inherited = (
        list(invocation.plugin_manager.plugins) if delegate.include_plugins else []
    )
    invocation.plugin_manager = PluginManager([outcome, *inherited])
    context._invocation_context = invocation
    scoped_tool = copy(delegate)
    scoped_tool.include_plugins = True
    result = await scoped_tool.run_async(args=args, tool_context=context)
    if outcome.failed or outcome.pending:
        # A typed error does not establish whether the remote effect happened.
        # The enclosing tool boundary records UNKNOWN and prevents replay.
        raise plugin.core.ContractError(plugin.core.ErrorCode.UNKNOWN)
    return result
