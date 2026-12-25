# Copyright (c) 2026 Beijing Volcano Engine Technology Co., Ltd. and/or its affiliates.
# SPDX-License-Identifier: Apache-2.0
"""Versioned, request-scoped deadlines carried by the Studio BFF."""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class StudioExecutionBudget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    version: int = Field(ge=1, le=1)
    deadline_unix_ms: int = Field(gt=0)
    finalization_reserve_seconds: float = Field(gt=0, allow_inf_nan=False)


class StudioParentCall(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    invocation_id: str = Field(min_length=1)
    call_id: str = Field(min_length=1)


def context_budget(context: dict[str, Any] | None) -> StudioExecutionBudget | None:
    context = context or {}
    if "parent_call" in context:
        StudioParentCall.model_validate(context["parent_call"])
        if "execution_budget" not in context:
            raise ValueError("Studio child call requires an execution budget")
    if "execution_budget" not in context:
        return None
    return StudioExecutionBudget.model_validate(context["execution_budget"])
