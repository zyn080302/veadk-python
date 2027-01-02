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

"""Tool execution adapter: uncertain side effects never become retry permission."""

from __future__ import annotations

import asyncio
import inspect
import time

from google.adk.tools.base_tool import BaseTool
from google.adk.tools.base_toolset import BaseToolset
from google.adk.tools.agent_tool import AgentTool

from .model import _bounded


class LongTaskTool(BaseTool):
    def __init__(self, delegate, plugin):
        super().__init__(
            name=delegate.name,
            description=delegate.description,
            is_long_running=delegate.is_long_running,
        )
        self.delegate, self.plugin = delegate, plugin

    def _get_declaration(self):
        # The Codex MCP bridge discovers tools before process_llm_request.
        # Preserve the delegate schema while keeping execution on this guard.
        return self.delegate._get_declaration()

    async def process_llm_request(self, *, tool_context, llm_request):
        await self.delegate.process_llm_request(
            tool_context=tool_context, llm_request=llm_request
        )
        if self.name in llm_request.tools_dict:
            llm_request.tools_dict[self.name] = self

    async def run_async(self, *, args, tool_context):
        plugin = self.plugin
        # AgentTool may omit callbacks in its scratch Runner. Authentication
        # still comes from the explicitly scoped in-process delegation.
        binding = plugin.binding_for_tool(tool_context)
        c = plugin.core
        end = time.monotonic() + plugin.config.request_timeout_seconds
        operation_id = "tool-" + str(tool_context.function_call_id)
        operation, permit = plugin.prepare(
            binding,
            kind="tool",
            name=self.name,
            payload=args,
            reserve=c.Budget(tool_calls=1),
            operation_id=operation_id,
            agent_name=tool_context.agent_name,
        )
        task = plugin.refresh(binding)
        remaining = min(
            end - time.monotonic(),
            task.spec.deadline_at - time.time(),
            permit.expires_at - time.time(),
        )
        if remaining <= 0:
            plugin.report(
                binding,
                operation,
                permit,
                outcome=c.Outcome.FAILURE,
                effect=c.Effect.NONE,
                usage=permit.reserve,
                result_ref="not-dispatched:" + permit.attempt_id,
            )
            raise TimeoutError(
                "Task or request deadline exceeded before tool execution"
            )
        try:
            func = getattr(self.delegate, "func", None)
            if isinstance(self.delegate, AgentTool):
                from .delegation import run_agent_tool

                with plugin.delegate_agent(binding, self.delegate.agent):
                    result = await _bounded(
                        run_agent_tool(
                            self.delegate,
                            args=args,
                            tool_context=tool_context,
                            plugin=plugin,
                        ),
                        remaining,
                        plugin,
                    )
            elif func is not None and not inspect.iscoroutinefunction(func):
                # A cancelled worker thread can still finish a side effect;
                # the UNKNOWN receipt deliberately prevents automatic replay.
                call = asyncio.to_thread(
                    lambda: asyncio.run(
                        self.delegate.run_async(args=args, tool_context=tool_context)
                    )
                )
                result = await _bounded(call, remaining, plugin)
            else:
                call = self.delegate.run_async(args=args, tool_context=tool_context)
                result = await _bounded(call, remaining, plugin)
        except BaseException as error:
            plugin.report(
                binding,
                operation,
                permit,
                outcome=c.Outcome.UNKNOWN,
                effect=c.Effect.UNKNOWN,
            )
            if isinstance(error, asyncio.CancelledError):
                plugin.cancel(binding)
            raise
        if self.is_long_running:
            plugin.report(
                binding,
                operation,
                permit,
                outcome=c.Outcome.UNKNOWN,
                effect=c.Effect.UNKNOWN,
            )
        else:
            result_ref = "tool-result:" + permit.attempt_id
            try:
                result_ref = plugin.save_tool_result(binding, result, permit.attempt_id)
            except c.ContractError as error:
                if error.code != c.ErrorCode.STORAGE:
                    raise
                # The business effect is known. Preserve that receipt and let
                # the native result reach the caller; report the recovery gap.
                plugin._material_failures.add(
                    (
                        binding.identity,
                        binding.app,
                        binding.session,
                        binding.invocation_id,
                    )
                )
            plugin.report(
                binding,
                operation,
                permit,
                outcome=c.Outcome.SUCCESS,
                effect=c.Effect.APPLIED,
                usage=c.Budget(tool_calls=1),
                result_ref=result_ref,
            )
        return result


class LongTaskToolset(BaseToolset):
    """Keep dynamic tool discovery while wrapping the resolved public tools."""

    def __init__(self, delegate, plugin):
        super().__init__()
        self.delegate, self.plugin = delegate, plugin

    async def get_tools(self, readonly_context=None):
        end = time.monotonic() + self.plugin.config.request_timeout_seconds
        binding = self.plugin.current()
        task = self.plugin.refresh(binding)
        if task.cancel_requested:
            raise self.plugin.core.ContractError(self.plugin.core.ErrorCode.STOPPED)
        remaining = min(end - time.monotonic(), task.spec.deadline_at - time.time())
        if remaining <= 0:
            raise TimeoutError("Task deadline exceeded before tool discovery")
        tools = await _bounded(
            self.delegate.get_tools_with_prefix(readonly_context),
            remaining,
            self.plugin,
        )
        return [LongTaskTool(tool, self.plugin) for tool in tools]

    async def close(self):
        await _bounded(self.delegate.close(), 5, self.plugin)
