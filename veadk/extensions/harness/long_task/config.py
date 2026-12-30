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
    postgres_dsn_env: str | None = None
    postgres_schema: str = "long_task_core"
    postgres_connect_timeout_seconds: int = Field(default=5, gt=0, le=30)
    postgres_io_timeout_seconds: int = Field(default=5, gt=0, le=30)
    postgres_transaction_timeout_seconds: int = Field(default=10, gt=0, le=60)
    postgres_lock_timeout_seconds: int = Field(default=2, gt=0, le=30)
    max_model_calls: int = Field(default=64, gt=0, le=10000)
    max_tool_calls: int = Field(default=128, gt=0, le=10000)
    max_tokens: int = Field(default=262144, gt=0)
    max_output_tokens: int = Field(default=4096, gt=0, le=1000000)
    task_timeout_seconds: int = Field(default=3600, gt=0, le=86400)
    request_timeout_seconds: int = Field(default=60, gt=0, le=3600)
    idle_timeout_seconds: int = Field(default=20, gt=0, le=3600)
    max_model_attempts: int = Field(default=2, gt=0, le=20)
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
        if self.idle_timeout_seconds > self.request_timeout_seconds:
            raise ValueError("idle timeout cannot exceed request timeout")
        if self.max_output_tokens >= self.context_window_tokens:
            raise ValueError("context window must reserve room for input")
        if self.max_output_tokens > self.max_tokens:
            raise ValueError("single output cap cannot exceed task token budget")
        if (
            not self.postgres_lock_timeout_seconds
            <= self.postgres_io_timeout_seconds
            <= self.postgres_transaction_timeout_seconds
        ):
            raise ValueError(
                "PostgreSQL timeouts must satisfy lock <= IO <= transaction"
            )
        return self
