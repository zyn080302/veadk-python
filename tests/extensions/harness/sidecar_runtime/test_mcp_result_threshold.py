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

import pytest
from veadk.extensions.harness.sidecar_runtime.sidecar_config import (
    HarnessSidecarConfig,
    sidecar_config_to_env,
)


def test_omitted_and_null_do_not_add_fields_to_old_wire_format():
    for raw in ({}, {"max_context_result_bytes": None}):
        config = HarnessSidecarConfig(profile="ops", mcp_gateway=raw)
        assert "max_context_result_bytes" not in config.runtime_payload()["mcp_gateway"]
        assert "HARNESS_MCP_MAX_CONTEXT_RESULT_BYTES" not in sidecar_config_to_env(
            config
        )


def test_threshold_survives_public_config_payload_env_roundtrip():
    config = HarnessSidecarConfig(
        profile="ops", mcp_gateway={"max_context_result_bytes": 96000}
    )
    assert config.runtime_payload()["mcp_gateway"]["max_context_result_bytes"] == 96000
    env = sidecar_config_to_env(config)
    assert env["HARNESS_MCP_MAX_CONTEXT_RESULT_BYTES"] == "96000"
    restored = HarnessSidecarConfig.from_env(env)
    assert restored.mcp_gateway.max_context_result_bytes == 96000
    assert (
        restored.runtime_payload()["mcp_gateway"]["max_context_result_bytes"] == 96000
    )


@pytest.mark.parametrize("value", [0, -1, 1023, 16777217, True, 1.5, "48000"])
def test_public_config_rejects_invalid_threshold(value):
    with pytest.raises(ValueError, match="max_context_result_bytes"):
        HarnessSidecarConfig(
            profile="ops", mcp_gateway={"max_context_result_bytes": value}
        )


@pytest.mark.parametrize(
    "value", ["", "0", "-1", "1023", "16777217", "1.5", "true", "none"]
)
def test_environment_rejects_invalid_threshold(value):
    with pytest.raises(ValueError):
        HarnessSidecarConfig.from_env({"HARNESS_MCP_MAX_CONTEXT_RESULT_BYTES": value})


@pytest.mark.parametrize("value", [1024, 48000, 96000, 16777216])
def test_range_endpoints_and_explicit_default_roundtrip(value):
    config = HarnessSidecarConfig.from_env(
        {"HARNESS_MCP_MAX_CONTEXT_RESULT_BYTES": str(value)}
    )
    assert config.mcp_gateway.max_context_result_bytes == value


@pytest.mark.parametrize("ack", [None, 16000, True, 96000])
def test_runtime_acknowledgement_and_no_silent_fail_open(tmp_path, ack):
    import json
    import os
    import sys
    from veadk.extensions.harness.sidecar import ManagedHarnessSidecar
    from veadk.extensions.harness.sidecar_runtime.sidecar import (
        HarnessSidecarConfigurationError,
    )

    pid_path = tmp_path / "runtime.pid"
    runtime = tmp_path / "runtime.py"
    runtime.write_text(
        "import os, pathlib, signal, time\n"
        + "pathlib.Path("
        + repr(str(pid_path))
        + ").write_text(str(os.getpid()))\n"
        + "signal.signal(signal.SIGTERM, lambda *_: exit(0))\n"
        + "print("
        + repr(
            json.dumps(
                {
                    "status": "ok",
                    "mcp_gateway": {
                        "running": True,
                        "urls": [],
                        "effective_max_context_result_bytes": ack,
                    },
                }
            )
        )
        + ", flush=True)\n"
        + "while True: time.sleep(0.1)\n"
    )
    managed = ManagedHarnessSidecar(
        {
            "profile": "ops",
            "fail_open": True,
            "runtime_command": [sys.executable, str(runtime)],
            "model_proxy": {"enabled": False},
            "mcp_gateway": {"max_context_result_bytes": 96000},
        },
        profile="ops",
        process_env=dict(os.environ),
        binding_env={},
    )
    try:
        if ack == 96000:
            assert managed.start() is not None
        else:
            with pytest.raises(
                HarnessSidecarConfigurationError, match="did not confirm"
            ):
                managed.start()
            assert managed.binding is None
            with pytest.raises(ProcessLookupError):
                os.kill(int(pid_path.read_text()), 0)
            # A second startup attempt must not bypass the failed setting either.
            with pytest.raises(HarnessSidecarConfigurationError):
                managed.start()
    finally:
        managed.close()
