"""Public IPC contracts; the private runtime integration runs separately."""

import json
import os
import socket
import sys
import tempfile
import threading
import time
from contextlib import contextmanager

import pytest

from veadk.extensions.harness.sidecar_runtime import (
    HarnessSidecarConfig,
    HarnessSidecarError,
    PRODUCT_COMPONENT_ORDER,
    ProcessControlError,
    ProcessControlUnknown,
    ProcessSupervisorClient,
    ProcessSupervisorConfig,
    sidecar_config_to_env,
    start_harness_sidecar,
)


@contextmanager
def endpoint(tmp_path, reply):
    # macOS socket names are bounded independently of pytest test-id length.
    with tempfile.TemporaryDirectory(prefix="vps-", dir="/tmp") as directory:
        path = os.path.join(directory, "control.sock")
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(path)
        os.chmod(path, 0o600)
        server.listen(1)
        server.settimeout(2)
        requests = []

        def serve():
            try:
                with server.accept()[0] as client:
                    client.settimeout(1)
                    data = bytearray()
                    while not data.endswith(b"\n"):
                        data.extend(client.recv(4096))
                    requests.append(json.loads(data))
                    if reply is None:
                        time.sleep(0.2)
                    else:
                        client.sendall(reply)
            except (OSError, ValueError):
                pass

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        try:
            yield path, requests
        finally:
            server.close()
            worker.join(timeout=3)
            assert not worker.is_alive()


def test_control_registration_is_single_request_and_returns_process_state(tmp_path):
    response = b'{"ok":true,"process":{"state":"running","generation":1}}\n'
    with endpoint(tmp_path, response) as (path, requests):
        result = ProcessSupervisorClient(path).register({"process_id": "worker-1"})
    assert result == {"state": "running", "generation": 1}
    assert requests == [
        {"version": 1, "action": "register", "spec": {"process_id": "worker-1"}}
    ]


@pytest.mark.parametrize(
    "response", [None, b"invalid\n", b'{"ok":true}\n', b"x" * 65537 + b"\n"]
)
def test_lost_or_invalid_response_is_unknown_and_never_replayed(tmp_path, response):
    with endpoint(tmp_path, response) as (path, requests):
        start = time.monotonic()
        with pytest.raises(ProcessControlUnknown):
            ProcessSupervisorClient(path, timeout_seconds=0.1).register(
                {"process_id": "worker-1"}
            )
        assert time.monotonic() - start < 0.5
    assert len(requests) == 1


def test_rejection_never_echoes_remote_text(tmp_path):
    with endpoint(tmp_path, b'{"ok":false,"error":"untrusted-launch-material"}\n') as (
        path,
        _,
    ):
        with pytest.raises(ProcessControlError, match="^control_request_rejected$"):
            ProcessSupervisorClient(path).status("worker-1")


@pytest.mark.parametrize(
    "action,extra",
    [("status", {}), ("unregister", {}), ("heartbeat", {"generation": 2, "pid": 123})],
)
def test_control_actions_use_original_process_identity(tmp_path, action, extra):
    with endpoint(tmp_path, b'{"ok":true,"process":{"state":"running"}}\n') as (
        path,
        requests,
    ):
        getattr(ProcessSupervisorClient(path), action)("worker-1", **extra)
    assert requests == [
        {"version": 1, "action": action, "process_id": "worker-1", **extra}
    ]


def test_missing_socket_is_definitely_not_sent(tmp_path):
    with pytest.raises(ProcessControlError) as raised:
        ProcessSupervisorClient(str(tmp_path / "missing")).status("worker-1")
    assert not isinstance(raised.value, ProcessControlUnknown)


@pytest.mark.parametrize("timeout", [0, -1, True, float("nan"), float("inf"), 31])
def test_invalid_timeout_rejected_before_io(tmp_path, timeout):
    with pytest.raises(ValueError):
        ProcessSupervisorClient(str(tmp_path / "control.sock"), timeout_seconds=timeout)


def test_non_socket_or_permissive_endpoint_rejected(tmp_path):
    path = tmp_path / "control.sock"
    path.write_text("not a socket")
    with pytest.raises(ProcessControlError, match="unsafe_control_socket"):
        ProcessSupervisorClient(str(path)).status("worker-1")


def test_supervisor_config_roundtrips_public_env_and_runtime_payload():
    config = HarnessSidecarConfig(
        process_supervisor={"enabled": True, "max_registrations": 4}
    )
    exported = sidecar_config_to_env(config)
    restored = HarnessSidecarConfig.from_env(exported)
    assert restored.process_supervisor == config.process_supervisor
    assert restored.runtime_payload()["process_supervisor"]["max_registrations"] == 4
    assert "process_supervisor" not in HarnessSidecarConfig().runtime_payload()


def test_durable_registry_config_reaches_runtime_and_environment(tmp_path):
    directory = str(tmp_path / "process-state")
    config = HarnessSidecarConfig(
        process_supervisor={"enabled": True, "state_directory": directory}
    )
    restored = HarnessSidecarConfig.from_env(sidecar_config_to_env(config))
    assert (
        restored.runtime_payload()["process_supervisor"]["state_directory"] == directory
    )
    # The opt-in extension must not send an unknown null field to old services.
    legacy = HarnessSidecarConfig(process_supervisor={"enabled": True})
    assert "state_directory" not in legacy.runtime_payload()["process_supervisor"]
    roundtrip = HarnessSidecarConfig.from_env(sidecar_config_to_env(legacy))
    assert "state_directory" not in roundtrip.runtime_payload()["process_supervisor"]


def test_reconnect_option_reaches_runtime_and_env_without_changing_legacy_payload(
    tmp_path,
):
    config = HarnessSidecarConfig(
        process_supervisor={
            "enabled": True,
            "state_directory": str(tmp_path / "process-state"),
            "reconnectable_processes": True,
        }
    )
    restored = HarnessSidecarConfig.from_env(sidecar_config_to_env(config))
    assert (
        restored.runtime_payload()["process_supervisor"]["reconnectable_processes"]
        is True
    )
    for values in (
        {"enabled": True},
        {"enabled": True, "reconnectable_processes": False},
    ):
        legacy = HarnessSidecarConfig(process_supervisor=values)
        assert (
            "reconnectable_processes"
            not in legacy.runtime_payload()["process_supervisor"]
        )
        wire = json.loads(
            sidecar_config_to_env(legacy)["HARNESS_PROCESS_SUPERVISOR_CONFIG"]
        )
        assert "reconnectable_processes" not in wire
        assert (
            HarnessSidecarConfig.from_env(
                sidecar_config_to_env(legacy)
            ).process_supervisor
            == legacy.process_supervisor
        )


@pytest.mark.parametrize(
    "values",
    [
        {"enabled": True, "reconnectable_processes": True},
        {"enabled": False, "reconnectable_processes": True},
        {
            "enabled": True,
            "state_directory": "/tmp/process-state",
            "reconnectable_processes": 1,
        },
        {
            "enabled": True,
            "state_directory": "/tmp/process-state",
            "reconnectable_processes": "true",
        },
    ],
)
def test_reconnect_requires_enabled_durable_registry_and_boolean(values):
    with pytest.raises(ValueError):
        ProcessSupervisorConfig(**values)


@pytest.mark.parametrize(
    "capabilities",
    [
        {},
        {"durable_registration": True},
        {"durable_registration": True, "reconnectable_processes": False},
        {"durable_registration": True, "reconnectable_processes": 1},
        {"durable_registration": False, "reconnectable_processes": True},
    ],
)
def test_runtime_must_confirm_requested_reconnection(tmp_path, capabilities):
    discovery = {
        "status": "ok",
        "env": {"HARNESS_PROCESS_SUPERVISOR_SOCKET": "/tmp/fixture/control.sock"},
        "process_supervisor": {
            "running": True,
            "socket_path": "/tmp/fixture/control.sock",
            **capabilities,
        },
    }
    runtime = tmp_path / "runtime.py"
    runtime.write_text(
        "import time\nprint("
        + repr(json.dumps(discovery))
        + ", flush=True)\ntime.sleep(5)\n"
    )
    config = HarnessSidecarConfig(
        fail_open=False,
        runtime_command=[sys.executable, str(runtime)],
        component_overrides={name: False for name in PRODUCT_COMPONENT_ORDER},
        model_proxy={"enabled": False},
        mcp_gateway={"enabled": False},
        process_supervisor={
            "enabled": True,
            "state_directory": str(tmp_path / "registry"),
            "reconnectable_processes": True,
        },
    )
    with pytest.raises(HarnessSidecarError, match="capability"):
        with start_harness_sidecar(config, process_env={"PATH": os.defpath}):
            pass


@pytest.mark.parametrize(
    "values",
    [
        {"enabled": True, "state_directory": "relative"},
        {"enabled": True, "state_directory": "/tmp/invalid\x00path"},
        {"enabled": False, "state_directory": "/tmp/disabled-state"},
    ],
)
def test_invalid_durable_registry_config_rejected(values):
    with pytest.raises(ValueError):
        ProcessSupervisorConfig(**values)


@pytest.mark.parametrize(
    "values",
    [
        {"enabled": "yes"},
        {"max_registrations": True},
        {"allowed_env_names": ["not-a-name"]},
        {"unknown": True},
    ],
)
def test_invalid_supervisor_configuration_rejected(values):
    with pytest.raises(ValueError):
        ProcessSupervisorConfig(**values)
