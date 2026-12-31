"""Real service IPC and process recovery, enabled with a separately installed runtime."""

import os
import importlib.util
import json
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import time

import pytest

from veadk.extensions.harness.sidecar_runtime import (
    HarnessSidecarConfig,
    start_harness_sidecar,
)
from veadk.extensions.harness.sidecar_runtime.component_catalog import (
    PRODUCT_COMPONENT_ORDER,
)


def eventually(check):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.02)
    pytest.fail("process recovery did not reach its expected state")


@pytest.fixture
def binding():
    command = os.environ.get("VEADK_TEST_SIDECAR_COMMAND")
    if not command:
        pytest.skip("requires an independently installed sidecar runtime")
    config = HarnessSidecarConfig(
        fail_open=False,
        runtime_command=shlex.split(command),
        component_overrides={name: False for name in PRODUCT_COMPONENT_ORDER},
        model_proxy={"enabled": False},
        mcp_gateway={"enabled": False},
        process_supervisor={"enabled": True},
    )
    with start_harness_sidecar(config, process_env={"PATH": os.defpath}) as value:
        yield value


def spec(tmp_path, **options):
    return {
        "process_id": "integration-worker",
        "argv": [sys.executable, "-c", "import time; time.sleep(30)"],
        "cwd": str(tmp_path),
        "max_restarts": 2,
        "max_runtime_seconds": 10,
        "backoff_seconds": 0.05,
        **options,
    }


def test_installed_runtime_restarts_host_and_preserves_checkpoint_once(
    binding, tmp_path
):
    worker = tmp_path / "worker.py"
    worker.write_text(
        "from pathlib import Path\nimport time\n"
        "checkpoint = Path('checkpoint.txt')\n"
        "if not checkpoint.exists():\n"
        "    checkpoint.write_text('committed-once')\n"
        "    time.sleep(30)\n"
        "else:\n"
        "    assert checkpoint.read_text() == 'committed-once'\n"
        "    Path('result.txt').write_text('resumed-without-replay')\n"
    )
    client = binding.process_supervisor
    launch = spec(tmp_path, argv=[sys.executable, str(worker)])
    first = client.register(launch)
    eventually(lambda: (tmp_path / "checkpoint.txt").exists())
    os.kill(first["pid"], signal.SIGKILL)
    final = eventually(
        lambda: (
            s
            if (s := client.status(launch["process_id"]))["state"] == "completed"
            else None
        )
    )
    assert final["generation"] == 2 and final["restarts"] == 1
    assert final["remaining_seconds"] < first["remaining_seconds"]
    assert (tmp_path / "result.txt").read_text() == "resumed-without-replay"
    assert (tmp_path / "checkpoint.txt").read_text() == "committed-once"
    assert client.register(launch)["state"] == "completed"


def test_installed_runtime_unregister_cancels_without_restart(binding, tmp_path):
    client = binding.process_supervisor
    launch = spec(tmp_path)
    first = client.register(launch)
    assert client.unregister(launch["process_id"])["state"] == "cancelled"
    assert client.register(launch)["state"] == "cancelled"
    with pytest.raises(ProcessLookupError):
        os.kill(first["pid"], 0)


def test_installed_runtime_budget_is_shared_across_process_generations(
    binding, tmp_path
):
    client = binding.process_supervisor
    launch = spec(tmp_path, max_runtime_seconds=0.4)
    first = client.register(launch)
    os.kill(first["pid"], signal.SIGKILL)
    final = eventually(
        lambda: (
            s
            if (s := client.status(launch["process_id"]))["state"] == "expired"
            else None
        )
    )
    assert final["restarts"] == 1
    assert client.register(launch)["state"] == "expired"


@pytest.mark.codex_smoke
def test_installed_runtime_restores_real_codex_host_session(binding, tmp_path):
    """Sidecar relaunches the host; VeADK restores its durable Codex session.

    The Responses fixture is deterministic. This verifies process/SDK/storage
    integration, not real-model recovery quality or arbitrary business replay.
    """
    if os.getenv("CODEX_RUN_SMOKE") != "1":
        pytest.skip("requires the real Codex SDK smoke opt-in")
    pytest.importorskip("openai_codex")
    fixture_path = (
        Path(__file__).resolve().parents[3]
        / "runtime/codex/test_codex_crash_recovery_smoke.py"
    )
    module_spec = importlib.util.spec_from_file_location(
        "supervised_codex_fixture", fixture_path
    )
    fixture = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(fixture)
    backend = fixture._Backend()
    db, bookings = tmp_path / "sessions.db", tmp_path / "bookings.txt"
    result_path = tmp_path / "resumed.json"
    child = tmp_path / "host.py"
    # This is the registered host's startup policy. The test only kills the
    # first generation; it never starts the successor or sends its next turn.
    source = (
        fixture._CHILD.replace(
            "import asyncio, json, sys", "import asyncio, json, os, sys"
        )
        .replace(
            "db, url, session_id, text, bookings = sys.argv[1:6]",
            "db, url, session_id, text, bookings = sys.argv[1:6]\n"
            "generation = int(os.environ.get('HARNESS_PROCESS_GENERATION', '0'))\n"
            "if generation > 1:\n"
            "    text = 'Continue the interrupted request from its saved results. "
            "Do not repeat completed effects.'",
        )
        .replace(
            'print(json.dumps({"thread_id": record.thread_id if record else None}))',
            "from pathlib import Path\n"
            "    result = {'thread_id': record.thread_id if record else None, "
            "'generation': generation}\n"
            f"    Path({str(result_path)!r}).write_text(json.dumps(result))",
        )
    )
    child.write_text(source)

    def command(message):
        return [
            sys.executable,
            str(child),
            str(db),
            backend.url,
            "supervised-session",
            message,
            str(bookings),
        ]

    client = binding.process_supervisor
    process_id = "codex-session-host"
    try:
        # Seed a saved native thread before the interrupted invocation.
        seed = subprocess.run(
            command("remember the word PAPAYA"),
            env={"PATH": os.defpath},
            capture_output=True,
            timeout=90,
        )
        assert seed.returncode == 0, "seed host failed"
        first_thread = json.loads(result_path.read_text())["thread_id"]
        assert first_thread
        result_path.unlink()
        backend.mode = "book_then_wait"
        launch = spec(
            tmp_path,
            process_id=process_id,
            argv=command("book a table for two"),
            max_runtime_seconds=100,
            backoff_seconds=0.1,
            env_names=["PATH"],
        )
        first = client.register(launch)
        assert backend.waiting.wait(60), "host never reached the fault boundary"
        deadline = time.monotonic() + 10
        while not fixture._db_contains(db, fixture._TOOL_RESULT):
            assert time.monotonic() < deadline, "tool result was not durable"
            time.sleep(0.05)
        # Change only the deterministic response fixture before killing. The
        # registered host obtains the persisted state on its own next start.
        backend.mode = "answer"
        resumed_from = len(backend.bodies)
        killed_at = time.monotonic()
        os.kill(first["pid"], signal.SIGKILL)
        deadline = killed_at + 45
        while True:
            final = client.status(process_id)
            if final["state"] not in {"starting", "running", "backoff"}:
                break
            assert time.monotonic() < deadline, "supervised host did not finish"
            time.sleep(0.05)
        assert final["state"] == "completed", final
        assert final["generation"] == 2 and final["restarts"] == 1
        assert final["remaining_seconds"] < first["remaining_seconds"]
        result = json.loads(result_path.read_text())
        assert result == {"thread_id": first_thread, "generation": 2}
        assert bookings.read_text().splitlines() == ["booked 2"]
        assert backend.tool_calls == 1
        resumed_input = "\n".join(backend.bodies[resumed_from:])
        assert "remember the word PAPAYA" in resumed_input
        assert "book a table for two" in resumed_input
        assert fixture._TOOL_RESULT in resumed_input
        assert client.register(launch)["state"] == "completed"
    finally:
        try:
            client.unregister(process_id)
        except Exception:
            pass  # The lifecycle fixture still owns and closes the sidecar.
        backend.server.shutdown()
        backend.server.server_close()
