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

"""Studio's current envelope must configure the real per-turn Codex agent."""

import sys

import pytest
from pydantic import ValidationError


@pytest.fixture(autouse=True)
def synthetic_environment(monkeypatch):
    names = ("veadk.cloud.harness_app.app", "veadk.cloud.harness_app.agent")
    previous = {name: sys.modules.get(name) for name in names}
    monkeypatch.setenv("MODEL_AGENT_API_KEY", "synthetic-secret")
    monkeypatch.setenv("MODEL_NAME", "synthetic-model")
    monkeypatch.setenv("SHORT_TERM_MEMORY_TYPE", "local")
    yield
    # Import-time default app must not leak this fixture into adjacent HTTP tests.
    for name, module in previous.items():
        if module is None:
            sys.modules.pop(name, None)


def payload():
    return {
        "appName": "studio_debug",
        "userId": "synthetic-user",
        "sessionId": "one",
        "newMessage": {"role": "user", "parts": [{"text": "synthetic question"}]},
        "harness_config": {
            "agent_config": {
                "name": "AI OPS Test",
                "runtime": "codex",
                "instruction": "current-policy",
                "model_name": "synthetic-model",
                "model_connection": {
                    "provider": "openai",
                    "api_base": "http://127.0.0.1:1/v1",
                    "api_key": "synthetic-secret",
                },
                "model_extra_config": {"max_output_tokens": 256},
                "mcp_servers": [],
                "resource_capabilities": {"knowledgebase": None, "skills": []},
            },
            "studio_tools": [],
            "run_config": {
                "thinking": "disabled",
                "skills": [],
                "studio_context": {"skills": []},
            },
        },
    }


def request_type():
    from veadk.cloud.harness_app.app import HarnessRunAgentRequest

    return HarnessRunAgentRequest


def test_studio_envelope_becomes_current_turn_override():
    req = request_type().model_validate(payload())
    assert req.harness is not None
    assert req.harness.model_name == "synthetic-model"
    assert req.harness.system_prompt == "current-policy"
    assert req.harness.mcp == [] and "mcp" in req.harness.model_fields_set
    assert "synthetic-secret" not in repr(req)


@pytest.mark.parametrize(
    "change",
    ["ambiguous", "unknown", "workflow", "active-optimization", "unhandled-tools"],
)
def test_unsupported_studio_config_is_rejected_before_execution(change):
    body = payload()
    if change == "ambiguous":
        body["harness"] = {"model_name": "other"}
    elif change == "unknown":
        body["harness_config"]["agent_config"]["model_nam"] = "typo"
    elif change == "workflow":
        body["harness_config"]["agent_config"] = {"kind": "Workflow"}
    elif change == "active-optimization":
        body["harness_config"]["agent_config"]["optimizations"] = {"verifier": True}
    else:
        body["harness_config"]["studio_tools"] = [{"name": "unhandled"}]
    with pytest.raises(ValidationError):
        request_type().model_validate(body)


def test_connection_and_sampling_are_current_turn_only():
    from veadk import Agent
    from veadk.cloud.harness_app.utils import spawn_harness_run_agent
    from veadk.runtime.codex.sampling import model_body
    from veadk.runtime.codex.config import CodexRuntimeConfig

    base = Agent(
        name="base",
        runtime="codex",
        model_name="old-model",
        model_api_base="http://127.0.0.1:2/v1",
        model_api_key="old-synthetic",
        model_api_key_name="",
        instruction="old-policy",
        tools=[],
        codex_runtime_config=CodexRuntimeConfig(native_tools_enabled=False),
    )
    req = request_type().model_validate(payload())
    configured = req.harness_config.configure_agent(base)
    current = spawn_harness_run_agent(configured, "question", req.harness)
    assert current.model_name == "synthetic-model"
    assert current.model_api_base == "http://127.0.0.1:1/v1"
    assert current.model_api_key == "synthetic-secret"
    assert current.instruction == "current-policy"
    assert model_body(current) == {
        "max_output_tokens": 256,
        "thinking": {"type": "disabled"},
    }
    assert base.model_name == "old-model" and base.instruction == "old-policy"
    assert base.model_api_key == "old-synthetic"
    assert "model_connection" not in req.model_dump_json()


def test_invalid_studio_request_does_not_echo_credentials():
    from fastapi.testclient import TestClient
    from veadk.cloud.harness_app.app import app

    body = payload()
    body["harness"] = {"model_name": "ambiguous"}
    with TestClient(app) as client:
        result = client.post("/run_sse", json=body)
    assert result.status_code == 422
    assert "synthetic-secret" not in result.text
    assert "input" not in result.json()["detail"][0]


@pytest.mark.parametrize("cap", [0, -1, True, "256", 1.5])
def test_studio_invalid_caps_rejected_before_execution(cap):
    body = payload()
    body["harness_config"]["agent_config"]["model_extra_config"][
        "max_output_tokens"
    ] = cap
    with pytest.raises(ValidationError):
        request_type().model_validate(body)


@pytest.mark.parametrize("output_limit, expected", [(128, 128), (8192, 256)])
def test_studio_catalog_limits_tighten_current_turn_only(output_limit, expected):
    from veadk import Agent
    from veadk.cloud.harness_app.utils import spawn_harness_run_agent
    from veadk.runtime.codex.config import CodexRuntimeConfig
    from veadk.runtime.codex.sampling import model_body

    body = payload()
    body["harness_config"]["agent_config"]["model_token_limits"] = {
        "max_input_tokens": 8000,
        "max_output_tokens": output_limit,
    }
    base = Agent(
        name="base",
        runtime="codex",
        tools=[],
        codex_runtime_config=CodexRuntimeConfig(auto_compact_token_limit=6000),
    )
    req = request_type().model_validate(body)
    current = spawn_harness_run_agent(
        req.harness_config.configure_agent(base), "question", req.harness
    )
    assert model_body(current)["max_output_tokens"] == expected
    assert current.codex_runtime_config.auto_compact_token_limit == 6000
    assert base.codex_runtime_config.auto_compact_token_limit == 6000
    body["harness_config"]["agent_config"]["model_token_limits"]["max_input_tokens"] = (
        4000
    )
    smaller = request_type().model_validate(body).harness_config.configure_agent(base)
    assert smaller.codex_runtime_config.auto_compact_token_limit == 4000


@pytest.mark.parametrize("value", [0, -1, True, "8000", 1.5])
def test_invalid_catalog_limit_rejected(value):
    body = payload()
    body["harness_config"]["agent_config"]["model_token_limits"] = {
        "max_input_tokens": value,
        "max_output_tokens": 256,
    }
    with pytest.raises(ValidationError):
        request_type().model_validate(body)


@pytest.mark.parametrize("requested", [None, 100000])
def test_catalog_output_limit_does_not_enlarge_default(requested):
    body = payload()
    config = body["harness_config"]["agent_config"]
    config["model_token_limits"] = {
        "max_input_tokens": 80000,
        "max_output_tokens": 32768,
    }
    config["model_extra_config"] = (
        {} if requested is None else {"max_tokens": requested}
    )
    assert request_type().model_validate(body).harness.max_tokens == 4096


@pytest.mark.parametrize("envelope_kind", ["legacy", "v2"])
def test_context_execution_budget_reaches_runtime(envelope_kind):
    from veadk import Agent
    from veadk.runtime.codex.config import CodexRuntimeConfig
    from agentkit_aiops.runtime.harness_protocol import protocol_adapter
    from test_studio_mr1654_compat import protocol_payload

    body = payload() if envelope_kind == "legacy" else protocol_payload()
    body["harness_config"]["run_config"]["studio_context"] = {
        "execution_budget": {
            "version": 1,
            "deadline_unix_ms": 2000000000000,
            "finalization_reserve_seconds": 90,
        }
    }
    req = request_type().model_validate(
        body, context={"protocol_adapter": protocol_adapter()}
    )
    base = Agent(
        name="base",
        runtime="codex",
        tools=[],
        codex_runtime_config=CodexRuntimeConfig(
            model_transport="direct",
            native_tools_enabled=False,
            finalization_reserve_seconds=300,
            turn_timeout_seconds=1800,
        ),
    )
    selected = req.harness_config.configure_agent(base)
    assert selected.codex_runtime_config.deadline_unix_ms == 2000000000000
    assert selected.codex_runtime_config.finalization_reserve_seconds == 90
    assert base.codex_runtime_config.deadline_unix_ms is None


@pytest.mark.parametrize(
    "budget",
    [
        None,
        {},
        {"version": 2, "deadline_unix_ms": 123, "finalization_reserve_seconds": 90},
        {"version": 1, "deadline_unix_ms": True, "finalization_reserve_seconds": 90},
        {"version": 1, "deadline_unix_ms": 123, "finalization_reserve_seconds": 0},
        {
            "version": 1,
            "deadline_unix_ms": 123,
            "finalization_reserve_seconds": float("inf"),
        },
    ],
)
def test_spawn_requires_valid_context_budget_before_execution(budget):
    body = payload()
    body["harness_config"]["studio_tools"] = [
        {
            "name": "spawn_agent",
            "executor_revision": "2",
            "description": "Delegate",
            "input_schema": {"type": "object"},
        }
    ]
    body["harness_config"]["run_config"]["studio_context"] = {
        "execution_budget": budget
    }
    with pytest.raises(ValidationError):
        request_type().model_validate(body)


def test_budget_sources_cannot_conflict():
    body = payload()
    body["harness_config"]["run_config"].update(
        deadline_unix_ms=123,
        finalization_reserve_seconds=90,
        studio_context={
            "execution_budget": {
                "version": 1,
                "deadline_unix_ms": 456,
                "finalization_reserve_seconds": 90,
            }
        },
    )
    with pytest.raises(ValidationError):
        request_type().model_validate(body)
