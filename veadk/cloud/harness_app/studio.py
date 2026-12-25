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

"""Translate Studio's resolved single-agent envelope at the request boundary.

Credentials remain request-scoped; the public Harness/session configuration never
contains the model connection. Unsupported capabilities fail before execution.
"""

from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SecretStr,
    model_validator,
)

from veadk.cloud.harness_app.types import HarnessOverrides
from veadk.cloud.harness_app.studio_budget import context_budget
from veadk.cloud.harness_app.studio_resources import (
    SkillSnapshot,
    StudioResources,
    StudioSkillToolset,
    StudioKnowledgeTool,
    snapshot_tools,
)
from veadk.cloud.harness_app.studio_tools import (
    StudioDeferredTool,
    StudioToolDeclaration,
)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class StudioModelConnection(_StrictModel):
    provider: Literal["openai", "ark", "volcengine"]
    api_base: str
    api_key: SecretStr = Field(repr=False)


class StudioMcpServer(_StrictModel):
    id: str = ""
    url: str
    api_key: SecretStr = Field(default=SecretStr(""), repr=False)


class StudioModelTokenLimits(_StrictModel):
    max_input_tokens: int | None = Field(default=None, gt=0)
    max_output_tokens: int | None = Field(default=None, gt=0)


class StudioAgentConfig(_StrictModel):
    name: str
    runtime: Literal["codex"]
    description: str = ""
    instruction: str
    model_name: str
    model_token_limits: StudioModelTokenLimits | None = None
    model_connection: StudioModelConnection = Field(repr=False)
    model_extra_config: dict[str, Any] = Field(default_factory=dict, repr=False)
    mcp_servers: list[StudioMcpServer] = Field(default_factory=list, repr=False)
    resource_capabilities: StudioResources = Field(default_factory=StudioResources)
    optimizations: dict[str, bool] = Field(default_factory=dict)
    model_fallbacks: list[Any] = Field(default_factory=list, max_length=0)
    hook_server_url: Literal[""] | None = ""

    @model_validator(mode="after")
    def validate_supported(self):
        if any(self.optimizations.values()):
            raise ValueError(
                "Studio optimizations are not supported by this Codex adapter"
            )
        allowed = {
            "max_tokens",
            "max_output_tokens",
            "temperature",
            "top_p",
            "presence_penalty",
            "frequency_penalty",
            "extra_body",
        }
        if {"max_tokens", "max_output_tokens"} <= self.model_extra_config.keys():
            raise ValueError("Specify one output token cap")
        if self.model_extra_config.keys() - allowed:
            raise ValueError("Unsupported Studio model parameters")
        extra = self.model_extra_config.get("extra_body", {})
        if not isinstance(extra, dict) or extra.keys() - {"thinking"}:
            raise ValueError("Unsupported Studio extra_body")
        thinking = extra.get("thinking", {})
        if thinking and thinking not in ({"type": "enabled"}, {"type": "disabled"}):
            raise ValueError("Unsupported Studio thinking configuration")
        from types import SimpleNamespace
        from veadk.runtime.codex.sampling import model_body

        sampling = {
            ("max_output_tokens" if k == "max_tokens" else k): v
            for k, v in self.model_extra_config.items()
            if k != "extra_body"
        }
        model_body(SimpleNamespace(generate_content_config=SimpleNamespace(**sampling)))
        return self


class StudioRunConfig(_StrictModel):
    skills: list[SkillSnapshot] = Field(default_factory=list, max_length=32, repr=False)
    studio_context: dict[str, Any] | None = Field(default_factory=dict, repr=False)
    deadline_unix_ms: int | None = Field(default=None, gt=0)
    finalization_reserve_seconds: float | None = Field(
        default=None, gt=0, allow_inf_nan=False
    )

    @model_validator(mode="after")
    def no_unhandled_context_skills(self):
        budget = context_budget(self.studio_context)
        if budget is not None:
            for field in ("deadline_unix_ms", "finalization_reserve_seconds"):
                value = getattr(budget, field)
                existing = getattr(self, field)
                if existing is not None and existing != value:
                    raise ValueError("Conflicting Studio execution budget")
                setattr(self, field, value)
        if (self.deadline_unix_ms is None) != (
            self.finalization_reserve_seconds is None
        ):
            raise ValueError("Studio deadline and finalization reserve must be paired")
        context = (self.studio_context or {}).get("skills")
        if context is not None:
            if not isinstance(context, list) or len(context) > 32:
                raise ValueError("Invalid Studio context skills")
            snapshots = [SkillSnapshot.model_validate(item) for item in context]
            if "skills" in self.model_fields_set and self.skills != snapshots:
                raise ValueError("Conflicting Studio skills")
            if "skills" not in self.model_fields_set:
                self.skills = snapshots
        if len({s.name for s in self.skills}) != len(self.skills):
            raise ValueError("Duplicate Studio skills")
        return self

    thinking: Literal["enabled", "disabled"] | None = None


class StudioHarnessConfig(_StrictModel):
    _reject_skill_scripts: bool = PrivateAttr(default=False)
    agent_config: StudioAgentConfig = Field(repr=False)
    studio_tools: list[StudioToolDeclaration] = Field(
        default_factory=list, max_length=64
    )
    run_config: StudioRunConfig = Field(default_factory=StudioRunConfig)

    @model_validator(mode="after")
    def unique_tools(self):
        if len({tool.name for tool in self.studio_tools}) != len(self.studio_tools):
            raise ValueError("Duplicate Studio tool names")
        if any(tool.name == "spawn_agent" for tool in self.studio_tools):
            if context_budget(self.run_config.studio_context) is None:
                raise ValueError("Studio sub-agent requires an execution budget")
            if any(
                tool.name == "spawn_agent" and tool.executor_revision != "2"
                for tool in self.studio_tools
            ):
                raise ValueError("Unsupported Studio spawn_agent revision")
        return self

    def overrides(self) -> HarnessOverrides:
        config = self.agent_config
        sampling = {
            ("max_tokens" if k == "max_output_tokens" else k): v
            for k, v in config.model_extra_config.items()
            if k != "extra_body"
        }
        if config.model_token_limits is not None:
            from veadk.runtime.codex.sampling import DEFAULT_MAX_OUTPUT_TOKENS

            sampling["max_tokens"] = min(
                sampling.get("max_tokens", DEFAULT_MAX_OUTPUT_TOKENS),
                config.model_token_limits.max_output_tokens
                or DEFAULT_MAX_OUTPUT_TOKENS,
                DEFAULT_MAX_OUTPUT_TOKENS,
            )
        return HarnessOverrides.model_validate(
            {
                "runtime": config.runtime,
                "model_name": config.model_name,
                "system_prompt": config.instruction,
                "mcp": [
                    {
                        "name": m.id,
                        "server_url": m.url,
                        "bear_token": m.api_key.get_secret_value(),
                    }
                    for m in config.mcp_servers
                ],
                "selected_skills": [],
                "knowledgebase": None,
                **sampling,
            }
        )

    def configure_agent(self, agent):
        config = self.agent_config
        connection = config.model_connection
        extra = dict(config.model_extra_config.get("extra_body", {}))
        if self.run_config.thinking is not None:
            extra["thinking"] = {"type": self.run_config.thinking}
        runtime_update = {}
        if (
            self.run_config.deadline_unix_ms is not None
            or config.model_token_limits is not None
        ):
            from veadk.runtime.codex.config import CodexRuntimeConfig

            runtime = CodexRuntimeConfig.from_agent(agent)
            values = {
                **runtime.model_dump(),
                "provider_factory": runtime.provider_factory,
            }
            if self.run_config.deadline_unix_ms is not None:
                if not runtime.finalization_reserve_seconds:
                    raise ValueError("Studio deadline requires controlled finalization")
                values.update(
                    deadline_unix_ms=min(
                        runtime.deadline_unix_ms or self.run_config.deadline_unix_ms,
                        self.run_config.deadline_unix_ms,
                    ),
                    finalization_reserve_seconds=min(
                        runtime.finalization_reserve_seconds,
                        self.run_config.finalization_reserve_seconds,
                    ),
                )
            if (
                config.model_token_limits is not None
                and config.model_token_limits.max_input_tokens is not None
            ):
                limit = config.model_token_limits.max_input_tokens
                values["auto_compact_token_limit"] = min(
                    runtime.auto_compact_token_limit or limit, limit
                )
            runtime_update["codex_runtime_config"] = CodexRuntimeConfig.model_validate(
                values
            )
        # clone updates attributes without mutating the deployed/base Agent.
        scope = object()
        clone = agent.clone(
            update={
                **runtime_update,
                "model_provider": connection.provider,
                "model_api_base": connection.api_base,
                "model_api_key": connection.api_key.get_secret_value(),
                "model_api_key_name": "",
                "model_extra_config": {"extra_body": extra} if extra else {},
                "tools": [
                    tool
                    for tool in agent.tools
                    if not isinstance(
                        tool,
                        (StudioDeferredTool, StudioSkillToolset, StudioKnowledgeTool),
                    )
                ]
                + [StudioDeferredTool(tool) for tool in self.studio_tools],
            }
        )
        clone._studio_resource_scope = scope
        clone.tools.extend(snapshot_tools(self.run_config.skills, scope))
        if config.resource_capabilities.knowledgebase is not None:
            clone.tools.append(
                StudioKnowledgeTool(config.resource_capabilities.knowledgebase, scope)
            )
        return clone
