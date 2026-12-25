"""Validated per-invocation model options at the Responses send boundary."""

from __future__ import annotations

import math
from typing import Any

SAMPLING_FIELDS = frozenset(
    {
        "max_output_tokens",
        "temperature",
        "top_p",
        "presence_penalty",
        "frequency_penalty",
    }
)
DEFAULT_MAX_OUTPUT_TOKENS = 4096


def model_body(agent: Any) -> dict[str, Any]:
    """Merge public Harness generation options over provider extra body.

    Generation options are current-turn values. Control/transcript fields
    cannot be replaced using an extra body; this adapter owns only sampling.
    """
    from veadk.runtime.codex.proxy import _split_model_extra_config

    _, body = _split_model_extra_config(getattr(agent, "model_extra_config", None))
    forbidden = {
        "input",
        "instructions",
        "model",
        "tools",
        "tool_choice",
        "stream",
        "previous_response_id",
    }.intersection(body)
    if forbidden:
        raise ValueError(
            "Codex extra_body cannot replace request control fields: "
            + ", ".join(sorted(forbidden))
        )
    config = getattr(agent, "generate_content_config", None)
    for name in SAMPLING_FIELDS:
        value = getattr(config, name, None)
        if value is not None:
            body[name] = value
    cap = body.setdefault("max_output_tokens", DEFAULT_MAX_OUTPUT_TOKENS)
    if type(cap) is not int or cap <= 0:
        raise ValueError("max_output_tokens must be a positive integer")
    for name, maximum, minimum in (
        ("temperature", 2, 0),
        ("top_p", 1, 0),
        ("presence_penalty", 2, -2),
        ("frequency_penalty", 2, -2),
    ):
        if name not in body:
            continue
        value = body[name]
        if (
            isinstance(value, bool)
            or not isinstance(value, (float, int))
            or not math.isfinite(value)
            or not minimum <= value <= maximum
        ):
            raise ValueError(f"{name} must be finite and within [{minimum}, {maximum}]")
    return body
