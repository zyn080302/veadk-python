"""Studio reverse tools use the public ADK pending/result protocol."""

import copy

import pytest
from pydantic import ValidationError


def configuration():
    return {
        "agent_config": {
            "name": "AI_OPS",
            "runtime": "codex",
            "instruction": "Investigate the supplied synthetic facts.",
            "model_name": "synthetic",
            "model_connection": {
                "provider": "openai",
                "api_base": "http://127.0.0.1:1/v1",
                "api_key": "synthetic",
            },
            "model_extra_config": {"max_output_tokens": 256},
        },
        "studio_tools": [
            {
                "name": "delegate_diagnostics",
                "description": "Ask the authorized diagnostics child agent.",
                "input_schema": {
                    "type": "object",
                    "properties": {"prompt": {"type": "string", "maxLength": 128}},
                    "required": ["prompt"],
                    "additionalProperties": False,
                },
                "executor_revision": "1",
                "idempotent": False,
                "risk_level": "low",
            }
        ],
    }


def base_agent():
    from veadk import Agent

    return Agent(
        name="aiops",
        runtime="codex",
        model_name="synthetic",
        model_api_base="http://127.0.0.1:1/v1",
        model_api_key="synthetic",
        model_api_key_name="",
        tools=[],
        codex_runtime_config={"native_tools_enabled": False},
    )


def test_studio_tool_catalog_is_per_turn_and_preserves_schema():
    from veadk.cloud.harness_app.studio import StudioHarnessConfig
    from veadk.cloud.harness_app.utils import spawn_harness_run_agent

    config = StudioHarnessConfig.model_validate(configuration())
    base = base_agent()
    first = spawn_harness_run_agent(
        config.configure_agent(base), "question", config.overrides()
    )
    assert len(first.tools) == 1
    tool = first.tools[0]
    assert tool.name == "delegate_diagnostics" and tool.is_long_running
    assert (
        tool._get_declaration().parameters_json_schema
        == configuration()["studio_tools"][0]["input_schema"]
    )
    removed = configuration()
    removed["studio_tools"] = []
    second = StudioHarnessConfig.model_validate(removed).configure_agent(first)
    assert second.tools == []
    assert len(first.tools) == 1 and base.tools == []


@pytest.mark.asyncio
async def test_studio_tool_defers_execution_and_rejects_invalid_arguments():
    from veadk.cloud.harness_app.studio import StudioHarnessConfig

    tool = (
        StudioHarnessConfig.model_validate(configuration())
        .configure_agent(base_agent())
        .tools[0]
    )
    assert (
        await tool.run_async(args={"prompt": "synthetic CPU sample"}, tool_context=None)
        is None
    )
    for args in ({}, {"prompt": 42}, {"prompt": "x", "endpoint": "untrusted"}):
        with pytest.raises(ValueError, match="arguments"):
            await tool.run_async(args=args, tool_context=None)


@pytest.mark.parametrize(
    "invalid", ["duplicate", "external-ref", "schema", "name", "count"]
)
def test_studio_tool_catalog_rejects_invalid_declarations(invalid):
    from veadk.cloud.harness_app.studio import StudioHarnessConfig

    config = configuration()
    tool = config["studio_tools"][0]
    if invalid == "duplicate":
        config["studio_tools"].append(copy.deepcopy(tool))
    elif invalid == "external-ref":
        tool["input_schema"]["properties"]["prompt"] = {
            "$ref": "https://untrusted.invalid/schema"
        }
    elif invalid == "schema":
        tool["input_schema"]["required"] = 42
    elif invalid == "name":
        tool["name"] = "invalid/name"
    else:
        config["studio_tools"] = [dict(tool, name=f"tool_{i}") for i in range(65)]
    with pytest.raises(ValidationError):
        StudioHarnessConfig.model_validate(config)


@pytest.mark.parametrize("remaining", [600, 30, -10])
def test_studio_deadline_is_absolute_and_does_not_mutate_base(remaining):
    import time
    from veadk.cloud.harness_app.studio import StudioHarnessConfig
    from veadk.runtime.codex.config import CodexRuntimeConfig

    base = base_agent()
    base.codex_runtime_config = CodexRuntimeConfig(
        native_tools_enabled=False,
        model_transport="direct",
        turn_timeout_seconds=1800,
        finalization_reserve_seconds=300,
    )
    config = configuration()
    deadline = int((time.time() + remaining) * 1000)
    config["run_config"] = {
        "deadline_unix_ms": deadline,
        "finalization_reserve_seconds": 60,
    }
    current = StudioHarnessConfig.model_validate(config).configure_agent(base)
    runtime = CodexRuntimeConfig.from_agent(current)
    assert runtime.deadline_unix_ms == deadline
    assert runtime.finalization_reserve_seconds == 60
    assert runtime.turn_timeout_seconds == 1800
    assert base.codex_runtime_config.deadline_unix_ms is None
    assert base.codex_runtime_config.finalization_reserve_seconds == 300


@pytest.mark.parametrize(
    "updates",
    [
        {"deadline_unix_ms": True},
        {"deadline_unix_ms": "123"},
        {"deadline_unix_ms": 0},
        {"deadline_unix_ms": -1},
        {"finalization_reserve_seconds": 60},
        {"deadline_unix_ms": 123, "finalization_reserve_seconds": 0},
        {"deadline_unix_ms": 123, "finalization_reserve_seconds": float("inf")},
    ],
)
def test_studio_deadline_invalid_or_unpaired_fields_fail(updates):
    from veadk.cloud.harness_app.studio import StudioHarnessConfig

    config = configuration()
    config["run_config"] = updates
    with pytest.raises(ValidationError):
        StudioHarnessConfig.model_validate(config)
