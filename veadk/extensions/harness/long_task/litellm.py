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

"""One physical LiteLLM send per trusted, expiring long-task attempt."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
import math
import time

import httpx
from google.adk.models.lite_llm import LiteLlm, LiteLLMClient
from openai import AsyncOpenAI

from veadk.models.timed_lite_llm import TimedLiteLLMClient

_CAPS = ("max_tokens", "max_completion_tokens", "max_output_tokens")
_FALLBACKS = (
    "fallbacks",
    "context_window_fallback_dict",
    "context_window_fallbacks",
    "content_policy_fallbacks",
)
_CURRENT = ContextVar("veadk_long_task_send_attempt", default=None)


@dataclass
class SendAttempt:
    client: object
    cap: int
    deadline: float
    active: bool = True
    consumed: bool = False


async def advance(iterator, attempt):
    token = _CURRENT.set(attempt)
    try:
        return await anext(iterator)
    finally:
        _CURRENT.reset(token)


def _cap(values, maximum):
    for key in _CAPS:
        value = values.get(key)
        if value is not None:
            if type(value) is not int or value <= 0:
                raise ValueError("Model output cap must be a positive integer")
            maximum = min(maximum, value)
    extra = values.get("extra_body")
    if isinstance(extra, dict):
        maximum = _cap(extra, maximum)
    return maximum


def timeout_bound(value, maximum):
    values = value.as_dict().values() if isinstance(value, httpx.Timeout) else (value,)
    for item in values:
        if item is not None:
            if (
                isinstance(item, bool)
                or not isinstance(item, (int, float))
                or not math.isfinite(item)
                or item <= 0
            ):
                raise ValueError("Model timeout must be finite and positive")
            maximum = min(maximum, item)
    return maximum


def candidate_limits(candidate, cap, timeout):
    if isinstance(candidate, LiteLlm):
        # Central compatibility seam for ADK 2.11/2.14 constructor options.
        options = candidate._additional_args
        cap = _cap(options, cap)
        timeout = timeout_bound(options.get("timeout"), timeout)
    return cap, timeout


def prepare_candidate(candidate):
    from google.adk.models.base_llm import BaseLlm

    if not isinstance(candidate, BaseLlm):
        raise TypeError("model_candidates must contain trusted BaseLlm instances")
    if not isinstance(candidate, LiteLlm):
        return candidate
    if any(candidate._additional_args.get(key) for key in _FALLBACKS):
        raise ValueError(
            "Use explicit model_candidates without internal LiteLLM fallbacks"
        )
    if isinstance(candidate.llm_client, LongTaskLiteLLMClient):
        return candidate
    if type(candidate.llm_client) not in (LiteLLMClient, TimedLiteLLMClient):
        raise ValueError("Use LongTaskLiteLLMClient for a long-task LiteLlm candidate")
    candidate = candidate.model_copy()
    candidate.llm_client = LongTaskLiteLLMClient()
    return candidate


class LongTaskLiteLLMClient(TimedLiteLLMClient):
    """Preserve native telemetry while enforcing the bound attempt at send."""

    async def acompletion(self, model, messages, tools, **kwargs):
        attempt = _CURRENT.get()
        if (
            attempt is None
            or not attempt.active
            or attempt.client is not self
            or attempt.consumed
        ):
            raise RuntimeError(
                "A single active long-task attempt is required for model dispatch"
            )
        remaining = attempt.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Long-task attempt expired before physical dispatch")
        if any(kwargs.get(key) for key in _FALLBACKS):
            raise ValueError(
                "Internal fallbacks cannot bypass explicit model_candidates"
            )
        kwargs = dict(kwargs)
        cap = _cap(kwargs, attempt.cap)
        for key in _CAPS:
            if key in kwargs:
                kwargs[key] = cap
        if not any(key in kwargs for key in _CAPS):
            kwargs["max_tokens"] = cap
        extra = kwargs.get("extra_body")
        if isinstance(extra, dict):
            kwargs["extra_body"] = dict(extra)
            for key in _CAPS:
                if key in extra:
                    kwargs["extra_body"][key] = cap
        timeout = timeout_bound(kwargs.get("timeout"), remaining)
        kwargs["timeout"] = timeout
        kwargs["stream_timeout"] = timeout_bound(kwargs.get("stream_timeout"), timeout)
        kwargs["num_retries"] = 0
        kwargs["max_retries"] = 0
        client = kwargs.get("client")
        if client is not None:
            if not isinstance(client, AsyncOpenAI):
                raise ValueError(
                    "Long-task explicit clients must support public AsyncOpenAI.with_options"
                )
            kwargs["client"] = client.with_options(max_retries=0, timeout=timeout)
        attempt.consumed = True
        return await super().acompletion(model, messages, tools, **kwargs)
