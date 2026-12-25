# Copyright (c) 2025 Beijing Volcano Engine Technology Co., Ltd. and/or its affiliates.
# SPDX-License-Identifier: Apache-2.0
"""Consume an injected, verified Studio protocol without a business dependency."""

from copy import deepcopy
from typing import Any


def normalize_run_request(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    result = value.copy()
    for key in (
        "app_name",
        "user_id",
        "session_id",
        "new_message",
        "harness_config",
        "state_delta",
        "function_call_event_id",
        "invocation_id",
        "custom_metadata",
        "service_tier",
    ):
        first, *rest = key.split("_")
        alias = first + "".join(part.title() for part in rest)
        if alias in result:
            if key in result:
                raise ValueError("Ambiguous run request field")
            result[key] = result.pop(alias)
    return result


def is_protocol_request(value: Any) -> bool:
    config = value.get("harness_config") if isinstance(value, dict) else None
    return isinstance(config, dict) and bool(
        {"protocol_version", "resolved"} & config.keys()
    )


class StudioProtocolAdapter:
    """Validate the raw envelope before converting to the supported Codex DTO.

    The application supplies the artifact validator and trusted declaration;
    request fields never select or replace either of them.
    """

    def __init__(self, validator: Any, declaration: dict[str, Any]):
        validator.validate_declaration(
            declaration["capabilities"], declaration.get("constraints")
        )
        self.validator = validator
        self.declaration = deepcopy(declaration)

    def adapt_request(self, value: dict[str, Any]) -> dict[str, Any]:
        value = normalize_run_request(value)
        self.validator.validate_run_request(value)
        config = value["harness_config"]
        definition = config["agent_config"]
        if (
            config["protocol_version"] not in self.declaration["supported_protocols"]
            or definition["apiVersion"] not in self.declaration["supported_definitions"]
        ):
            raise ValueError("Unsupported Harness protocol or definition")
        self.validator.validate_capabilities(value, self.declaration["capabilities"])
        self.validator.validate_constraints(value, self.declaration.get("constraints"))
        if definition["kind"] != "Agent":
            raise ValueError("This adapter supports a single Agent")
        # The MR schema does not carry V11's inherited parent deadline. The
        # application must decline v2 delegation until that contract is versioned.
        if not self.declaration["capabilities"]["a2a"] and any(
            t["name"].startswith(("a2a_", "delegate_saved_agent_", "studio_a2a_"))
            for t in config["studio_tools"]
        ):
            raise ValueError(
                "Subagent deadline contract is unavailable in this protocol"
            )
        agent = definition["agent"]
        resolved = config["resolved"]
        advanced = agent.get("advanced", {})
        result = {
            k: deepcopy(v)
            for k, v in resolved.items()
            if k not in {"model_api", "instruction_mode"}
        }
        result.update(
            {k: agent[k] for k in ("name", "instruction", "description") if k in agent}
        )
        result.update(advanced)
        result["runtime"] = "codex"
        run = deepcopy(config["run_config"])
        context = run.get("studio_context") or {}
        snapshots = run.get("skills", context.get("skills", []))
        if not isinstance(snapshots, list):
            raise ValueError("Invalid Studio skills")
        if not self.declaration["capabilities"]["skill_scripts"]:
            for group in (snapshots, context.get("skills", [])):
                if not isinstance(group, list) or any(
                    not isinstance(s, dict) or s.get("scripts") for s in group
                ):
                    raise ValueError("Skill scripts are unsupported")
        limit = self.declaration.get("constraints", {}).get("max_skills", 32)
        if (
            len(snapshots)
            + len(resolved.get("resource_capabilities", {}).get("skills", []))
            > limit
        ):
            raise ValueError("Effective Skill selection exceeds limit")
        return {
            **value,
            "harness_config": {
                "agent_config": result,
                "studio_tools": deepcopy(config["studio_tools"]),
                "run_config": run,
            },
        }
