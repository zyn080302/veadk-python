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

"""Public configuration must not silently enable native investigation tools."""

from types import SimpleNamespace
import tomllib

import pytest
from pydantic import ValidationError

from veadk.runtime.codex.config import CodexRuntimeConfig
from veadk.runtime.codex.model_provider import shim_route
from veadk.runtime.codex.runtime import _prepare_codex_home


@pytest.mark.parametrize(
    "name",
    ["provider_factory", "integration_mode", "shell_enabled", "turn_timout_seconds"],
)
def test_unsupported_or_misspelt_control_is_rejected(name):
    with pytest.raises(ValidationError):
        CodexRuntimeConfig.from_agent(
            SimpleNamespace(codex_runtime_config={name: False})
        )


def test_controlled_tools_config_reaches_native_home(tmp_path):
    config = CodexRuntimeConfig(
        native_tools_enabled=False, tool_output_token_limit=65536
    )
    home = tmp_path / "home"
    home.mkdir()
    _prepare_codex_home(
        shim_route("http://127.0.0.1:1", "synthetic"),
        "test-model",
        config,
        workspace=str(tmp_path / "workspace"),
        codex_home=str(home),
    )
    data = tomllib.loads((home / "config.toml").read_text())
    assert data["tool_output_token_limit"] == 65536
    assert data["web_search"] == "disabled"
    for name in (
        "shell_tool",
        "unified_exec",
        "apply_patch_freeform",
        "js_repl",
        "code_mode",
        "code_mode_host",
        "browser_use",
        "computer_use",
        "multi_agent",
        "multi_agent_mode",
        "apps",
        "plugins",
    ):
        assert data["features"][name] is False
    assert data["features"]["skip_host_skill_discovery"] is True


@pytest.mark.parametrize("value", [0, -1, True, "65536"])
def test_tool_output_budget_rejects_invalid_values(value):
    with pytest.raises(ValidationError):
        CodexRuntimeConfig(tool_output_token_limit=value)
