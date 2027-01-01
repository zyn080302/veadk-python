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

"""Trusted host configuration for the optional independent long-task package."""

from __future__ import annotations

from collections.abc import Callable

from pydantic import BaseModel, ConfigDict, Field, model_validator


class LongTaskConfig(BaseModel):
    """A task key is a host-issued boundary, never a model-provided value."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    enabled: bool = False
    tenant_id: str = ""
    task_key: str = "default"
    selected_agent_names: tuple[str, ...] = ()
    material_filter: Callable[[str, str], str | None] | None = Field(
        default=None, exclude=True, repr=False
    )
    sqlite_path: str = ".codex/long-task/tasks.sqlite3"
    codex_recovery_directory: str | None = ".codex/long-task/codex-owners"
    postgres_dsn_env: str | None = None
    postgres_schema: str = "long_task_core"
    postgres_connect_timeout_seconds: int = Field(default=5, gt=0, le=30)
    postgres_io_timeout_seconds: int = Field(default=5, gt=0, le=30)
    postgres_transaction_timeout_seconds: int = Field(default=10, gt=0, le=60)
    postgres_lock_timeout_seconds: int = Field(default=2, gt=0, le=30)
    max_model_calls: int = Field(default=64, gt=0, le=10000)
    max_tool_calls: int = Field(default=128, gt=0, le=10000)
    # Retained for existing serialized configuration; usage is observation only.
    max_tokens: int = Field(default=262144, gt=0)
    max_output_tokens: int = Field(default=4096, gt=0, le=1000000)
    task_timeout_seconds: int = Field(default=3600, gt=0, le=86400)
    request_timeout_seconds: int = Field(default=60, gt=0, le=3600)
    idle_timeout_seconds: int = Field(default=20, gt=0, le=3600)
    max_model_attempts: int = Field(default=2, gt=0, le=20)
    # Capacity for loading saved recovery material; never trims live history.
    context_window_tokens: int = Field(default=32768, gt=0)

    @model_validator(mode="after")
    def validate_contract(self):
        for value in (self.tenant_id, self.task_key, *self.selected_agent_names):
            if len(value) > 512 or any(ord(c) < 32 for c in value):
                raise ValueError(
                    "identity and task labels must be bounded printable strings"
                )
        if self.enabled and not self.tenant_id.strip():
            raise ValueError("long-task mode requires a trusted tenant_id")
        if not self.task_key.strip() or not self.sqlite_path:
            raise ValueError("task_key and sqlite_path cannot be empty")
        if (
            self.codex_recovery_directory is not None
            and not self.codex_recovery_directory.strip()
        ):
            raise ValueError("codex_recovery_directory must be a path or None")
        if self.idle_timeout_seconds > self.request_timeout_seconds:
            raise ValueError("idle timeout cannot exceed request timeout")
        if self.max_output_tokens >= self.context_window_tokens:
            raise ValueError("recovery material window must reserve room for input")
        if (
            not self.postgres_lock_timeout_seconds
            <= self.postgres_io_timeout_seconds
            <= self.postgres_transaction_timeout_seconds
        ):
            raise ValueError(
                "PostgreSQL timeouts must satisfy lock <= IO <= transaction"
            )
        return self
