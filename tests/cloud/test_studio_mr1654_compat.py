# Copyright (c) 2025 Beijing Volcano Engine Technology Co., Ltd. and/or its affiliates.
# SPDX-License-Identifier: Apache-2.0
"""MR1654 nullable fields and both HTTP boundaries must retain V11 controls."""

import pytest
from fastapi.testclient import TestClient

from test_studio_codex_contract import payload, request_type
from test_studio_codex_contract import synthetic_environment as synthetic_environment


@pytest.mark.parametrize(
    "limits",
    [
        {},
        {"max_input_tokens": 8000},
        {"max_output_tokens": 128},
        {"max_input_tokens": None, "max_output_tokens": None},
    ],
)
def test_optional_catalog_limits_preserve_finite_output(limits):
    body = payload()
    body["harness_config"]["agent_config"]["model_token_limits"] = limits
    request = request_type().model_validate(body)
    assert request.harness.max_tokens == min(
        limits.get("max_output_tokens") or 256, 256
    )


def test_nullable_studio_context_and_hook():
    body = payload()
    body["harness_config"]["run_config"]["studio_context"] = None
    body["harness_config"]["agent_config"]["hook_server_url"] = None
    request = request_type().model_validate(body)
    assert request.harness_config.run_config.skills == []
    assert request.harness.system_prompt == "current-policy"


@pytest.mark.parametrize("route", ["/run", "/run_sse"])
def test_both_routes_reject_ambiguous_configuration_without_echo(route):
    from veadk.cloud.harness_app.app import app

    body = payload()
    body["harness"] = {"model_name": "conflicting-model"}
    with TestClient(app) as client:
        response = client.post(route, json=body)
    assert response.status_code == 422
    assert "synthetic-secret" not in response.text
    assert "input" not in response.json()["detail"][0]


def protocol_payload():
    from pathlib import Path
    import json
    import agentkit_aiops

    root = Path(agentkit_aiops.__file__).parent / "protocol"
    return json.loads((root / "contract-cases.json").read_text())["fixtures"]["run"]


def test_locked_protocol_maps_definition_and_preserves_cap():
    from agentkit_aiops.runtime.harness_protocol import protocol_adapter

    body = protocol_payload()
    body["harness_config"]["resolved"]["model_token_limits"] = {
        "max_output_tokens": 128
    }
    req = request_type().model_validate(
        body, context={"protocol_adapter": protocol_adapter()}
    )
    assert req.harness.system_prompt == "Check the logs"
    assert req.harness.max_tokens == 128
    assert req.harness_config.agent_config.runtime == "codex"
    assert "server-only" not in req.model_dump_json()


@pytest.mark.parametrize(
    "change",
    [
        "unknown",
        "replace",
        "workflow",
        "kernel",
        "deadline",
        "partial",
        "script",
        "subagent",
    ],
)
def test_protocol_rejects_unsupported_raw_configuration(change):
    from agentkit_aiops.runtime.harness_protocol import protocol_adapter
    from pydantic import ValidationError

    body = protocol_payload()
    cfg = body["harness_config"]
    if change == "unknown":
        cfg["resolved"]["unhandled"] = True
    elif change == "replace":
        cfg["resolved"]["instruction_mode"] = "replace"
    elif change == "workflow":
        cfg["agent_config"]["kind"] = "Workflow"
    elif change == "kernel":
        cfg["agent_config"]["agent"]["advanced"] = {"runtime": "codex"}
    elif change == "deadline":
        cfg["run_config"]["deadline_unix_ms"] = 1000
    elif change == "partial":
        del cfg["protocol_version"]
    elif change == "script":
        cfg["run_config"]["studio_context"] = {"skills": [{"scripts": ["execute"]}]}
    else:
        cfg["studio_tools"] = [
            {
                "name": "delegate_saved_agent_example",
                "description": "Example",
                "executor_revision": "test-v1",
                "input_schema": {"type": "object"},
            }
        ]
    with pytest.raises(ValidationError):
        request_type().model_validate(
            body, context={"protocol_adapter": protocol_adapter()}
        )


@pytest.mark.parametrize("timeout_ms", [None, 2000])
def test_tool_manifest_retains_executor_timeout(timeout_ms):
    from agentkit_aiops.runtime.harness_protocol import protocol_adapter

    body = protocol_payload()
    body["harness_config"]["studio_tools"] = [
        {
            "name": "get_status",
            "description": "Read synthetic status",
            "input_schema": {"type": "object"},
            "executor_revision": "test-v1",
            "timeout_ms": timeout_ms,
            "idempotent": True,
            "risk_level": "low",
            "long_running": None,
        }
    ]
    req = request_type().model_validate(
        body, context={"protocol_adapter": protocol_adapter()}
    )
    assert req.harness_config.studio_tools[0].timeout_ms == timeout_ms


@pytest.mark.parametrize("route", ["/run", "/run_sse"])
@pytest.mark.parametrize(
    "change", ["unknown", "duplicate_alias", "unsupported_protocol", "script"]
)
def test_protocol_http_rejects_before_session_or_model(route, change):
    from agentkit_aiops.runtime.harness_protocol import protocol_adapter
    from veadk import Agent
    from veadk.cloud.harness_app.app import HarnessApp
    from veadk.memory.short_term_memory import ShortTermMemory

    body = protocol_payload()
    cfg = body["harness_config"]
    if change == "unknown":
        cfg["resolved"]["unhandled"] = "server-only"
    elif change == "duplicate_alias":
        body["appName"] = body["app_name"]
    elif change == "unsupported_protocol":
        cfg["protocol_version"] = "studio-harness/v9"
    else:
        cfg["run_config"]["studio_context"] = {
            "skills": [{"scripts": {"run.sh": "invalid"}}]
        }
    app = HarnessApp(
        Agent(
            name="fixture",
            model_name="synthetic",
            model_api_key="synthetic",
            model_api_base="http://127.0.0.1:1/v1",
        ),
        ShortTermMemory(backend="local"),
        protocol_adapter=protocol_adapter(),
    ).app
    with TestClient(app) as client:
        response = client.post(route, json=body)
        assert response.status_code == 422
        assert "server-only" not in response.text
        assert client.get("/apps/studio/users/u/sessions/s").status_code == 404


@pytest.mark.parametrize("timeout_ms", [0, -1, True, "2000"])
def test_tool_manifest_rejects_invalid_executor_timeout(timeout_ms):
    from pydantic import ValidationError
    from veadk.cloud.harness_app.studio_tools import StudioToolDeclaration

    with pytest.raises(ValidationError):
        StudioToolDeclaration(
            name="get_status",
            description="Synthetic status",
            input_schema={"type": "object"},
            executor_revision="test-v1",
            timeout_ms=timeout_ms,
        )


def test_installed_protocol_passes_all_shared_contract_cases():
    import json
    from pathlib import Path
    import agentkit_aiops
    from agentkit_aiops.runtime.harness_protocol import protocol_adapter

    adapter = protocol_adapter()
    suite = json.loads(
        (
            Path(agentkit_aiops.__file__).parent / "protocol" / "contract-cases.json"
        ).read_text()
    )
    assert len(suite["cases"]) == 26
    adapter.validator.run_contract_cases(suite)
    assert adapter.declaration["capabilities"]["agent_loop_selectable"] is False
    assert adapter.declaration["capabilities"]["workflow"] is False
    assert adapter.declaration["capabilities"]["a2a"] is False
    assert adapter.declaration["constraints"]["instruction_mode"] == "append"
