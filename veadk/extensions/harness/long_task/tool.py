"""Tool execution adapter: uncertain side effects never become retry permission."""

from __future__ import annotations

import asyncio
import inspect
import time

from google.adk.tools.base_tool import BaseTool
from google.adk.tools.base_toolset import BaseToolset


class LongTaskTool(BaseTool):
    def __init__(self, delegate, plugin):
        super().__init__(
            name=delegate.name,
            description=delegate.description,
            is_long_running=delegate.is_long_running,
        )
        self.delegate, self.plugin = delegate, plugin

    async def process_llm_request(self, *, tool_context, llm_request):
        await self.delegate.process_llm_request(
            tool_context=tool_context, llm_request=llm_request
        )
        if self.name in llm_request.tools_dict:
            llm_request.tools_dict[self.name] = self

    async def run_async(self, *, args, tool_context):
        plugin = self.plugin
        binding = plugin._bindings.get(tool_context.invocation_id)
        if binding is None:
            raise RuntimeError(
                "Tool used outside an authenticated long-task invocation"
            )
        c = plugin.core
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
            plugin.config.request_timeout_seconds, task.spec.deadline_at - time.time()
        )
        try:
            if remaining <= 0:
                raise TimeoutError("Task deadline exceeded before tool execution")
            func = getattr(self.delegate, "func", None)
            if func is not None and not inspect.iscoroutinefunction(func):
                # A cancelled worker thread can still finish a side effect;
                # the UNKNOWN receipt deliberately prevents automatic replay.
                call = asyncio.to_thread(
                    lambda: asyncio.run(
                        self.delegate.run_async(args=args, tool_context=tool_context)
                    )
                )
            else:
                call = self.delegate.run_async(args=args, tool_context=tool_context)
            result = await asyncio.wait_for(call, remaining)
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
            plugin.report(
                binding,
                operation,
                permit,
                outcome=c.Outcome.SUCCESS,
                effect=c.Effect.APPLIED,
                usage=c.Budget(tool_calls=1),
                result_ref="tool-result:" + permit.attempt_id,
            )
        return result


class LongTaskToolset(BaseToolset):
    """Keep dynamic tool discovery while wrapping the resolved public tools."""

    def __init__(self, delegate, plugin):
        super().__init__()
        self.delegate, self.plugin = delegate, plugin

    async def get_tools(self, readonly_context=None):
        remaining = self.plugin.config.request_timeout_seconds
        tools = await asyncio.wait_for(
            self.delegate.get_tools_with_prefix(readonly_context), remaining
        )
        return [LongTaskTool(tool, self.plugin) for tool in tools]

    async def close(self):
        await asyncio.wait_for(self.delegate.close(), 5)
