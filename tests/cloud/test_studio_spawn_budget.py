# Copyright (c) 2026 Beijing Volcano Engine Technology Co., Ltd. and/or its affiliates.
# SPDX-License-Identifier: Apache-2.0
"""BFF execution budgets reach the installed Codex adapter without reset."""

import time

import pytest


def budget():
    return {
        "version": 1,
        "deadline_unix_ms": int((time.time() + 450) * 1000),
        "finalization_reserve_seconds": 60,
    }


def test_context_budget_is_consumed_and_survives_revalidation():
    from veadk.cloud.harness_app.studio import StudioRunConfig

    contract = budget()
    selected = StudioRunConfig(studio_context={"execution_budget": contract})
    assert selected.deadline_unix_ms == contract["deadline_unix_ms"]
    assert selected.finalization_reserve_seconds == 60
    again = StudioRunConfig.model_validate(selected.model_dump())
    assert again.deadline_unix_ms == selected.deadline_unix_ms


@pytest.mark.parametrize(
    "field,value",
    [
        ("version", 2),
        ("version", True),
        ("deadline_unix_ms", True),
        ("deadline_unix_ms", "123"),
        ("deadline_unix_ms", 0),
        ("finalization_reserve_seconds", 0),
        ("finalization_reserve_seconds", float("inf")),
        ("extra", 1),
    ],
)
def test_invalid_budget_rejected_before_execution(field, value):
    from pydantic import ValidationError
    from veadk.cloud.harness_app.studio import StudioRunConfig

    contract = budget()
    contract[field] = value
    with pytest.raises(ValidationError):
        StudioRunConfig(studio_context={"execution_budget": contract})


def test_conflicting_legacy_deadline_is_rejected():
    from pydantic import ValidationError
    from veadk.cloud.harness_app.studio import StudioRunConfig

    with pytest.raises(ValidationError):
        StudioRunConfig(
            studio_context={"execution_budget": budget()},
            deadline_unix_ms=1,
            finalization_reserve_seconds=60,
        )


def declaration(revision="2"):
    from veadk.cloud.harness_app.studio_tools import StudioToolDeclaration

    return StudioToolDeclaration(
        name="spawn_agent",
        description="Delegate",
        executor_revision=revision,
        input_schema={"type": "object"},
    )


def test_only_exact_spawn_revision_is_a_trusted_optional_subagent():
    from agentkit_aiops.runtime.v11_policy import trusted_source, check_tool
    from agentkit_aiops.runtime.optional_capabilities import OptionalCapabilities
    from veadk.cloud.harness_app.studio_tools import StudioDeferredTool

    tool = StudioDeferredTool(declaration())
    assert trusted_source(tool) == "a2a"
    assert check_tool(tool, OptionalCapabilities(sub_agents=True)) is None
    assert check_tool(tool, OptionalCapabilities(sub_agents=False)) == "sub_agents"
    for revision in ("1", "3", "saved-sub-agent-v1"):
        with pytest.raises(ValueError):
            trusted_source(StudioDeferredTool(declaration(revision)))


def test_spawn_requires_budget_at_harness_configuration_boundary():
    from pydantic import ValidationError
    from veadk.cloud.harness_app.studio import StudioHarnessConfig

    cfg = {
        "agent_config": {
            "name": "fixture",
            "runtime": "codex",
            "instruction": "Evidence only",
            "model_name": "fixture",
            "model_connection": {
                "provider": "openai",
                "api_base": "http://127.0.0.1:1/v1",
                "api_key": "synthetic",
            },
        },
        "studio_tools": [declaration().model_dump()],
    }
    with pytest.raises(ValidationError):
        StudioHarnessConfig.model_validate(cfg)
    cfg["run_config"] = {"studio_context": {"execution_budget": budget()}}
    assert (
        StudioHarnessConfig.model_validate(cfg).run_config.deadline_unix_ms is not None
    )


def test_runtime_cloning_only_tightens_deadline_and_keeps_delivery_window():
    from veadk import Agent
    from veadk.runtime.codex.config import CodexRuntimeConfig
    from veadk.cloud.harness_app.studio import StudioHarnessConfig

    contract = budget()
    original = Agent(
        name="fixture",
        runtime="codex",
        model_name="fixture",
        model_api_key="synthetic",
        model_api_key_name="",
        model_api_base="http://127.0.0.1:1/v1",
        codex_runtime_config=CodexRuntimeConfig(
            model_transport="direct",
            native_tools_enabled=False,
            turn_timeout_seconds=1800,
            finalization_reserve_seconds=300,
            delivery_timeout_seconds=120,
        ),
    )
    cfg = StudioHarnessConfig.model_validate(
        {
            "agent_config": {
                "name": "fixture",
                "runtime": "codex",
                "instruction": "Evidence only",
                "model_name": "fixture",
                "model_connection": {
                    "provider": "openai",
                    "api_base": "http://127.0.0.1:1/v1",
                    "api_key": "synthetic",
                },
            },
            "run_config": {"studio_context": {"execution_budget": contract}},
        }
    )
    selected = cfg.configure_agent(original)
    assert (
        selected.codex_runtime_config.deadline_unix_ms == contract["deadline_unix_ms"]
    )
    assert selected.codex_runtime_config.finalization_reserve_seconds == 60
    assert selected.codex_runtime_config.delivery_timeout_seconds == 120
    assert original.codex_runtime_config.deadline_unix_ms is None
    tighter = selected.codex_runtime_config.model_copy(
        update={"deadline_unix_ms": contract["deadline_unix_ms"] - 1000}
    )
    selected.codex_runtime_config = tighter
    assert (
        cfg.configure_agent(selected).codex_runtime_config.deadline_unix_ms
        == tighter.deadline_unix_ms
    )
