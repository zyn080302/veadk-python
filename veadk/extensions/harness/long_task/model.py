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

"""Bounded public BaseLlm adapter with one retry owner."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from google.adk.models.base_llm import BaseLlm
from google.genai import types

from .litellm import LongTaskLiteLLMClient, SendAttempt, advance, candidate_limits


async def _bounded(awaitable, timeout, plugin):
    """Bound waiting without claiming a cancelled sender has stopped."""
    future = asyncio.ensure_future(awaitable)
    plugin._pending_io.add(future)

    def finished(task):
        plugin._pending_io.discard(task)
        if not task.cancelled():
            task.exception()  # Retrieve late errors without logging payloads.
        if plugin._close_requested:
            plugin.close_store()

    future.add_done_callback(finished)
    try:
        done, _ = await asyncio.wait({future}, timeout=max(0, timeout))
    except asyncio.CancelledError:
        future.cancel()
        raise
    if not done:
        future.cancel()
        raise TimeoutError("Sender wait expired; underlying completion is unconfirmed")
    return future.result()


def _copy_request(request):
    copied = request.model_copy()
    copied.contents = [content.model_copy(deep=True) for content in request.contents]
    copied.config = request.config.model_copy(deep=True) if request.config else None
    copied.tools_dict = dict(request.tools_dict)
    return copied


def _bound_context(plugin, request):
    """Map native content groups to the core's bounded selection policy."""
    groups, current, pending = [], [], set()
    for content in request.contents:
        current.append(content)
        for part in content.parts or []:
            if part.function_call:
                call = part.function_call
                pending.add(call.id or call.name)
            if part.function_response:
                response = part.function_response
                pending.discard(response.id or response.name)
        if not pending:
            groups.append(current)
            current = []
    if current:
        groups.append(current)
    if not groups:
        return
    # Group trimming is only over whole historical request/response groups.
    # Keep the root goal and recent material within the public core cap.
    if len(groups) > 128:
        groups = groups[:1] + groups[-127:]
    last_user = max(
        (
            i
            for i, group in enumerate(groups)
            if any(
                content.role == "user" and any(p.text for p in content.parts or [])
                for content in group
            )
        ),
        default=0,
    )
    items = tuple(
        plugin.core.ContextItem(
            str(i),
            json.dumps(
                [
                    content.model_dump(mode="json", exclude_none=True)
                    for content in group
                ]
            ),
            str(i),
            priority=i,
            required=i in (0, last_user, len(groups) - 1),
        )
        for i, group in enumerate(groups)
    )
    overhead = len(request.model_dump_json(exclude={"tools_dict", "contents"}).encode())
    selection = plugin.core.select_context(
        items,
        token_counter=lambda text: len(text.encode()),
        window_tokens=plugin.config.context_window_tokens,
        output_reserve=request.config.max_output_tokens,
        instruction_tokens=overhead,
    )
    request.contents = [
        content for item in selection.items for content in groups[int(item.reference)]
    ]


class LongTaskModel(BaseLlm):
    delegate: BaseLlm
    candidates: tuple[BaseLlm, ...] = ()
    plugin: Any

    @property
    def capabilities(self):
        return self.delegate.capabilities

    async def generate_content_async(self, llm_request, stream=False):
        plugin = self.plugin
        binding = plugin.current()
        c, config = plugin.core, plugin.config
        request = _copy_request(llm_request)
        request.config = request.config or types.GenerateContentConfig()
        requested_cap = request.config.max_output_tokens
        maximum = min(
            requested_cap or config.max_output_tokens, config.max_output_tokens
        )
        if maximum <= 0:
            raise ValueError("Model output cap must be positive")
        candidates = self.candidates or (self.delegate,)
        retry = c.RetryPolicy(max_attempts=config.max_model_attempts)
        for number in range(1, config.max_model_attempts + 1):
            delegate = candidates[min(number - 1, len(candidates) - 1)]
            cap, request_seconds = candidate_limits(
                delegate, maximum, config.request_timeout_seconds
            )
            task = plugin.refresh(binding)
            remaining = min(request_seconds, task.spec.deadline_at - time.time())
            if remaining <= 0:
                raise c.ContractError(c.ErrorCode.DEADLINE)
            end = time.monotonic() + remaining
            attempt_request = _copy_request(request)
            attempt_request.model = delegate.model
            attempt_request.config.max_output_tokens = cap
            _bound_context(plugin, attempt_request)
            input_bytes = len(
                attempt_request.model_dump_json(exclude={"tools_dict"}).encode()
            )
            reserve = c.Budget(model_calls=1, tokens=input_bytes + cap)
            # ADK LiteLLM consumes these public HTTP options at its actual
            # completion boundary. Native GenAI counts the initial attempt.
            is_lite = any(t.__name__ == "LiteLlm" for t in type(delegate).__mro__)
            options = attempt_request.config.http_options or types.HttpOptions()
            options.timeout = max(1, int(remaining * 1000))
            options.retry_options = types.HttpRetryOptions(attempts=0 if is_lite else 1)
            attempt_request.config.http_options = options
            operation, permit = plugin.prepare(
                binding,
                kind="model",
                name=delegate.model,
                payload=attempt_request.model_dump(mode="json", exclude={"tools_dict"}),
                reserve=reserve,
                max_output_tokens=cap,
            )
            # Durable permission I/O consumes the same original deadline.
            # Recheck after consumption, before creating the physical sender.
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
                    usage=reserve,
                    result_ref="not-dispatched:" + permit.attempt_id,
                )
                raise c.ContractError(c.ErrorCode.DEADLINE)
            options.timeout = max(1, int(remaining * 1000))
            end = min(end, time.monotonic() + remaining)
            client = getattr(delegate, "llm_client", None)
            send_attempt = (
                SendAttempt(client, cap, end)
                if isinstance(client, LongTaskLiteLLMClient)
                else None
            )
            if (type(delegate).__module__, type(delegate).__name__) == (
                "veadk.models.retrying_lite_llm",
                "RetryingLiteLlm",
            ):
                from google.adk.models.lite_llm import LiteLlm

                # Explicit compatibility for VeADK's own extra 429 loop only.
                # Custom BaseLlm/LiteLlm overrides retain their public behavior.
                iterator = LiteLlm.generate_content_async(
                    delegate, attempt_request, stream=stream
                )
            else:
                iterator = delegate.generate_content_async(
                    attempt_request, stream=stream
                )
            emitted = False
            final = None
            settled = False
            try:
                while True:
                    timeout = min(config.idle_timeout_seconds, end - time.monotonic())
                    if timeout <= 0:
                        raise TimeoutError("Model request total deadline exceeded")
                    try:
                        response = await _bounded(
                            advance(iterator, send_attempt), timeout, plugin
                        )
                    except StopAsyncIteration:
                        break
                    emitted = True
                    if response.error_code:
                        raise RuntimeError("Provider reported model failure")
                    if not response.partial:
                        final = response
                        reason = str(response.finish_reason or "").upper()
                        if "MAX_TOKEN" in reason or "LENGTH" in reason:
                            raise RuntimeError("Provider output was truncated")
                        if not response.content or not response.content.parts:
                            raise RuntimeError(
                                "Provider returned an empty final response"
                            )
                        # Close the actual sender before settlement or exposing
                        # function calls. Unconfirmed cleanup cannot be success.
                        await _bounded(iterator.aclose(), 1, plugin)
                        usage = getattr(
                            response.usage_metadata, "total_token_count", None
                        )
                        tokens = (
                            usage
                            if type(usage) is int and usage > 0
                            else reserve.tokens
                        )
                        try:
                            plugin.report(
                                binding,
                                operation,
                                permit,
                                outcome=c.Outcome.SUCCESS,
                                effect=c.Effect.NONE,
                                usage=c.Budget(model_calls=1, tokens=tokens),
                                result_ref="model-response:" + permit.attempt_id,
                            )
                        except c.ContractError as error:
                            if error.code != c.ErrorCode.STORAGE:
                                raise
                            # Do not try to overwrite an uncertain settlement.
                            # The durable DISPATCHING attempt blocks later sends.
                            settled = True
                            if not all(
                                part.text
                                and not part.thought
                                and set(part.model_dump(exclude_none=True))
                                <= {"text", "thought", "thought_signature"}
                                for part in response.content.parts
                            ):
                                raise  # Never expose unaccounted executable parts.
                            yield response
                            return
                        settled = True
                    yield response
                    if settled:
                        return
                if final is None:
                    raise RuntimeError("Provider stream ended without a final response")
                return
            except BaseException as error:
                if settled:
                    raise
                try:
                    await _bounded(iterator.aclose(), 1, plugin)
                except (asyncio.TimeoutError, RuntimeError):
                    plugin.report(
                        binding,
                        operation,
                        permit,
                        outcome=c.Outcome.UNKNOWN,
                        effect=c.Effect.UNKNOWN,
                    )
                    if isinstance(error, asyncio.CancelledError):
                        plugin.cancel(binding)
                        raise error
                    raise RuntimeError(
                        "Model sender cleanup is unconfirmed; retry is blocked"
                    ) from None
                if isinstance(error, (asyncio.CancelledError, GeneratorExit)):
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
                plugin.report(
                    binding,
                    operation,
                    permit,
                    outcome=c.Outcome.FAILURE,
                    effect=c.Effect.NONE,
                    usage=reserve,
                    result_ref="not-dispatched:" + permit.attempt_id
                    if send_attempt is not None and not send_attempt.consumed
                    else "",
                )
                status = getattr(error, "status_code", None)
                category = (
                    "rate_limit"
                    if status == 429
                    else "authentication"
                    if status == 401
                    else "permission"
                    if status == 403
                    else "transient"
                    if status in (500, 502, 503, 504)
                    else "timeout"
                    if isinstance(error, TimeoutError)
                    else "connection"
                    if isinstance(error, ConnectionError)
                    else "invalid"
                )
                delay = (
                    None
                    if emitted
                    else retry.delay(
                        attempt=number,
                        error=category,
                        effect=c.Effect.NONE,
                        now=time.time(),
                        deadline=task.spec.deadline_at,
                        request_seconds=config.request_timeout_seconds,
                    )
                )
                if delay is None:
                    raise
                try:
                    await asyncio.sleep(delay)
                except asyncio.CancelledError:
                    plugin.cancel(binding)
                    raise
            finally:
                if send_attempt is not None:
                    send_attempt.active = False
