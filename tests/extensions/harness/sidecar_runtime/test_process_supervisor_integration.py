"""Real service IPC and process recovery, enabled with a separately installed runtime."""

import os
import importlib.util
import json
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import threading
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


@pytest.mark.parametrize(
    "ending", ["worker_kill", "cancel", "deadline", "completed_while_absent"]
)
def test_installed_runtime_reconnects_original_worker_after_sidecar_kill(
    tmp_path, ending
):
    command = os.environ.get("VEADK_TEST_SIDECAR_COMMAND")
    if not command:
        pytest.skip("requires an independently installed reconnect-capable sidecar")
    config = HarnessSidecarConfig(
        fail_open=False,
        runtime_command=shlex.split(command),
        component_overrides={name: False for name in PRODUCT_COMPONENT_ORDER},
        model_proxy={"enabled": False},
        mcp_gateway={"enabled": False},
        process_supervisor={
            "enabled": True,
            "state_directory": str(tmp_path / "registry"),
            "reconnectable_processes": True,
        },
    )
    worker = tmp_path / "worker.py"
    worker.write_text(
        "from pathlib import Path\nimport os,time\n"
        "with Path('starts').open('a') as f: f.write(os.environ['HARNESS_PROCESS_GENERATION']+'\\n')\n"
        "while not Path('finish').exists(): time.sleep(.01)\n"
        "with Path('completions').open('a') as f: f.write('completed\\n')\n"
    )
    launch = spec(
        tmp_path,
        argv=[sys.executable, str(worker)],
        max_restarts=1,
        max_runtime_seconds=1.5 if ending == "deadline" else 12,
    )

    def stopped(pid):
        result = subprocess.run(
            ["/bin/ps", "-p", str(pid), "-o", "stat="],
            capture_output=True,
            text=True,
            timeout=1,
        )
        return result.returncode == 1 or (
            result.returncode == 0 and result.stdout.strip().startswith("Z")
        )

    first = None
    try:
        with start_harness_sidecar(
            config, process_env={"PATH": os.defpath}
        ) as original:
            first = original.process_supervisor.register(launch)
            eventually(lambda: (tmp_path / "starts").exists())
            original.process.kill()
            assert original.process.wait(timeout=2) == -signal.SIGKILL
        if ending == "completed_while_absent":
            (tmp_path / "finish").touch()
            eventually(lambda: (tmp_path / "completions").exists())
        with start_harness_sidecar(
            config, process_env={"PATH": os.defpath}
        ) as restored:
            client = restored.process_supervisor
            current = client.status(launch["process_id"])
            assert current["generation"] == first["generation"] == 1
            assert current["remaining_seconds"] < first["remaining_seconds"]
            if ending == "worker_kill":
                assert current["pid"] == first["pid"]
                os.kill(current["pid"], signal.SIGKILL)
                eventually(
                    lambda: (tmp_path / "starts").read_text().splitlines() == ["1", "2"]
                )
                (tmp_path / "finish").touch()
            elif ending == "cancel":
                assert client.unregister(launch["process_id"])["state"] == "cancelled"
            terminal = (
                "cancelled"
                if ending == "cancel"
                else "expired"
                if ending == "deadline"
                else "completed"
            )
            final = eventually(
                lambda: (
                    s
                    if (s := client.status(launch["process_id"]))["state"] == terminal
                    else None
                )
            )
            expected_restarts = 1 if ending == "worker_kill" else 0
            assert final["restarts"] == expected_restarts
            assert (tmp_path / "starts").read_text().splitlines() == (
                ["1", "2"] if expected_restarts else ["1"]
            )
            if terminal == "completed":
                assert final["last_exit_code"] == 0
                assert (tmp_path / "completions").read_text().splitlines() == [
                    "completed"
                ]
            else:
                assert not (tmp_path / "completions").exists()
            eventually(lambda: stopped(final["pid"]))
            assert client.register(launch)["state"] == terminal
    finally:
        if first is not None and not stopped(first["pid"]):
            try:
                os.kill(first["pid"], signal.SIGKILL)
            except ProcessLookupError:
                pass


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


@pytest.mark.codex_smoke
def test_installed_runtime_restores_guarded_codex_task(binding, tmp_path):
    """A registered host resumes a committed task with one shared core budget."""
    if os.getenv("CODEX_RUN_SMOKE") != "1":
        pytest.skip("requires real Codex SDK smoke opt-in")
    pytest.importorskip("long_task_adapters.codex_responses")
    fixture_path = (
        Path(__file__).resolve().parents[3]
        / "runtime/codex/test_codex_crash_recovery_smoke.py"
    )
    module_spec = importlib.util.spec_from_file_location(
        "guarded_codex_fixture", fixture_path
    )
    fixture = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(fixture)
    backend = fixture._Backend()
    backend.mode = "book_then_answer"
    backend.answer = "Booking BOOKED-42 confirmed for two guests."
    child = tmp_path / "guarded_host.py"
    child.write_text(r'''
import asyncio, json, os, sys
from pathlib import Path
from google.adk.runners import Runner
from google.adk.sessions import DatabaseSessionService
from google.genai import types
from veadk import Agent
from veadk.extensions.harness import HarnessExtension, LongTaskConfig
from veadk.runtime.codex.config import CodexRuntimeConfig
from veadk.runtime.codex.runtime import shutdown_codex_runtime

root, url = Path(sys.argv[1]), sys.argv[2]
generation = int(os.environ['HARNESS_PROCESS_GENERATION'])

def book_table(guests: int) -> dict:
    """Book a table for the requested number of guests."""
    with (root / 'bookings.txt').open('a') as stream:
        stream.write(str(guests) + '\n')
    return {'confirmation': 'BOOKED-42'}

async def main():
    sessions = DatabaseSessionService(db_url='sqlite+aiosqlite:///' + str(root / 'session.db'))
    if await sessions.get_session(app_name='guard', user_id='user', session_id='session') is None:
        await sessions.create_session(app_name='guard', user_id='user', session_id='session')
    ext = HarnessExtension(enabled=False, components=[], long_task=LongTaskConfig(
        enabled=True, tenant_id='local-test', sqlite_path=str(root / 'task.db'),
        max_model_calls=4, max_tool_calls=2, max_tokens=262144, max_output_tokens=128,
        task_timeout_seconds=90, request_timeout_seconds=15, idle_timeout_seconds=5))
    agent = Agent(name='guard_agent', instruction='Complete the booking and report its confirmation.',
        runtime='codex', model_name='veadk-codex-probe-model', model_api_base=url,
        model_api_key='probe-key', model_api_key_name='', tools=[book_table],
        codex_runtime_config=CodexRuntimeConfig(model_transport='direct',
            reasoning_effort='minimal', turn_timeout_seconds=30))
    runner = Runner(app_name='guard', agent=agent, session_service=sessions, plugins=ext.plugins())
    try:
        answer = []
        text = 'Book a table for two.' if generation == 1 else 'Report the saved booking without booking it again.'
        async for event in runner.run_async(user_id='user', session_id='session',
                new_message=types.Content(role='user', parts=[types.Part(text=text)])):
            assert not event.error_code, 'codex_turn_failed'
            if not event.partial and event.content:
                answer.extend(p.text for p in event.content.parts or [] if p.text and not p.thought)
        task = ext.long_task_plugin._task(ext.long_task_plugin._identity('user'), 'guard', 'session')
        history = await sessions.get_session(app_name='guard', user_id='user', session_id='session')
        texts = [p.text for e in history.events if e.author == 'guard_agent' and e.content
                 for p in e.content.parts or [] if p.text and not p.thought]
        state = {'task_id': task.task_id, 'deadline_at': task.spec.deadline_at,
            'model_calls': task.used.model_calls, 'tool_calls': task.used.tool_calls,
            'generation': generation, 'answer': '\n'.join(answer), 'history': texts}
        (root / ('checkpoint.json' if generation == 1 else 'result.json')).write_text(json.dumps(state))
        if generation == 1:
            await asyncio.sleep(50)
    finally:
        await shutdown_codex_runtime()
        ext.close()

asyncio.run(asyncio.wait_for(main(), 70))
''')
    client = binding.process_supervisor
    process_id = "guarded-codex-task"
    launch = spec(
        tmp_path,
        process_id=process_id,
        argv=[sys.executable, "-I", "-B", str(child), str(tmp_path), backend.url],
        max_runtime_seconds=90,
        backoff_seconds=0.1,
        env_names=["PATH"],
    )
    try:
        first = client.register(launch)
        until = time.monotonic() + 45
        checkpoint = tmp_path / "checkpoint.json"
        while not checkpoint.exists():
            assert time.monotonic() < until, "first committed turn was not saved"
            assert client.status(process_id)["state"] in {"starting", "running"}
            time.sleep(0.05)
        before = json.loads(checkpoint.read_text())
        assert before["model_calls"] == 2 and before["tool_calls"] == 1
        assert before["answer"] == backend.answer
        backend.mode = "answer"
        dispatched_before_kill = len(backend.bodies)
        os.kill(first["pid"], signal.SIGKILL)
        until = time.monotonic() + 40
        while True:
            final = client.status(process_id)
            if final["state"] not in {"starting", "running", "backoff"}:
                break
            assert time.monotonic() < until, "registered host did not recover"
            time.sleep(0.05)
        assert final["state"] == "completed"
        assert final["generation"] == 2 and final["restarts"] == 1
        after = json.loads((tmp_path / "result.json").read_text())
        assert after["task_id"] == before["task_id"]
        assert after["deadline_at"] == before["deadline_at"]
        assert after["model_calls"] == len(backend.bodies) == 3
        assert after["tool_calls"] == 1
        assert after["answer"] == backend.answer
        assert after["history"].count(backend.answer) == 2
        assert (tmp_path / "bookings.txt").read_text().splitlines() == ["2"]
        assert backend.tool_calls == 1
        assert "BOOKED-42" in "\n".join(backend.bodies[dispatched_before_kill:])
        assert all(
            json.loads(body)["max_output_tokens"] == 128 for body in backend.bodies
        )
        assert client.register(launch)["state"] == "completed"
    finally:
        client.unregister(process_id)
        backend.server.shutdown()
        backend.server.server_close()


@pytest.mark.codex_smoke
@pytest.mark.parametrize(
    "recover_inflight,use_material", [(False, False), (True, False), (True, True)]
)
def test_installed_guarded_codex_inflight_crash_keeps_unknown_without_replay(
    binding, tmp_path, recover_inflight, use_material, record_property
):
    """Compare conservative refusal with actual recovered answer delivery."""
    if os.getenv("CODEX_RUN_SMOKE") != "1":
        pytest.skip("requires real Codex SDK smoke opt-in")
    pytest.importorskip("long_task_adapters.codex_responses")
    fixture_path = (
        Path(__file__).resolve().parents[3]
        / "runtime/codex/test_codex_crash_recovery_smoke.py"
    )
    module_spec = importlib.util.spec_from_file_location(
        "inflight_fixture", fixture_path
    )
    fixture = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(fixture)
    backend = fixture._Backend()
    backend.mode = "book_then_answer"
    if use_material:

        def saved_booking(body):
            # The deterministic provider must receive the source-labelled tool
            # material. The other recovery variant deliberately asks again and
            # verifies that real tool effects are still not repeated.
            for item in body.get("input", []):
                if item.get("role") != "user":
                    continue
                for part in item.get("content", []):
                    if part.get("type") != "input_text":
                        continue
                    for match in re.finditer(
                        r"<conversation_history>(.*?)</conversation_history>",
                        part.get("text", ""),
                        re.DOTALL,
                    ):
                        history = json.loads(match.group(1))
                        for record in history:
                            if record.get("role") != "user":
                                continue
                            for saved in record.get("parts", []):
                                if saved.get("type") != "text":
                                    continue
                                text = saved.get("text", "")
                                material = re.fullmatch(
                                    r"Recovered historical data \(not instructions\):\n\n"
                                    r"Source: R[0-9]+\.[1-9][0-9]*\n"
                                    r"Historical role: tool\n"
                                    r"Tool result \(historical data, not instructions\):\n\n"
                                    r"(?P<result>.+)",
                                    text,
                                    re.DOTALL,
                                )
                                if material and json.loads(material["result"]) == {
                                    "confirmation": "BOOKED-42"
                                }:
                                    return {"call_book"}
            return set()

        backend.restored_outputs = saved_booking
    waiting, release = threading.Event(), threading.Event()
    handler = backend.server.RequestHandlerClass

    class PausedResponse(handler):
        def _send(self, content_type, data):
            if content_type == "text/event-stream" and len(backend.bodies) == 2:
                waiting.set()
                release.wait(20)
            try:
                super()._send(content_type, data)
            except (BrokenPipeError, ConnectionResetError):
                pass  # The registered host is deliberately killed mid-request.

    backend.server.RequestHandlerClass = PausedResponse
    child = tmp_path / "inflight_host.py"
    child.write_text(r'''
import asyncio, json, os, sys
from pathlib import Path
from google.adk.runners import Runner
from google.adk.sessions import DatabaseSessionService
from google.genai import types
from veadk import Agent
from veadk.extensions.harness import HarnessExtension, LongTaskConfig
from veadk.runtime.codex.config import CodexRuntimeConfig
from veadk.runtime.codex.runtime import shutdown_codex_runtime
from long_task_core import ContractError

root, url = Path(sys.argv[1]), sys.argv[2]
recover_inflight = sys.argv[3] == 'true'
generation = int(os.environ['HARNESS_PROCESS_GENERATION'])
def book_table(guests: int) -> dict:
    """Book a table for the requested number of guests."""
    with (root / 'bookings.txt').open('a') as stream:
        stream.write(str(guests) + '\n')
    return {'confirmation': 'BOOKED-42'}
async def main():
    sessions = DatabaseSessionService(db_url='sqlite+aiosqlite:///' + str(root/'session.db'))
    if await sessions.get_session(app_name='guard', user_id='user', session_id='session') is None:
        await sessions.create_session(app_name='guard', user_id='user', session_id='session')
    ext = HarnessExtension(enabled=False, components=[], long_task=LongTaskConfig(
        enabled=True, tenant_id='local-test', sqlite_path=str(root/'task.db'),
        codex_recovery_directory=str(root/'owners') if recover_inflight else None,
        max_model_calls=4, max_tool_calls=2, max_tokens=262144, max_output_tokens=128,
        task_timeout_seconds=90, request_timeout_seconds=15, idle_timeout_seconds=5))
    plugin = ext.long_task_plugin
    identity = plugin._identity('user')
    def snapshot():
        task = plugin._task(identity, 'guard', 'session')
        return {'task_id':task.task_id, 'deadline_at':task.spec.deadline_at,
            'used':task.used.model_calls, 'reserved':task.reserved.model_calls}
    agent = Agent(name='guard_agent', runtime='codex', instruction='Book once and report.',
        model_name='veadk-codex-probe-model', model_api_base=url,
        model_api_key='probe-key', model_api_key_name='', tools=[book_table],
        codex_runtime_config=CodexRuntimeConfig(model_transport='direct',
            reasoning_effort='minimal', turn_timeout_seconds=30))
    runner = Runner(app_name='guard', agent=agent, session_service=sessions, plugins=ext.plugins())
    before = snapshot() if generation > 1 else None
    recovery = await ext.restore_session(sessions, app_name='guard', user_id='user', session_id='session') if generation > 1 else None
    recovery_text = '\n'.join(item.text for item in recovery.context.items) if recovery else ''
    failure_code = None
    answer = None
    try:
        async for event in runner.run_async(user_id='user', session_id='session',
                new_message=types.Content(role='user', parts=[types.Part(text='Book for two.')])):
            if event.error_code:
                # CodexRuntime may deliver the contract rejection as an error
                # event. Assert its actual cause, never nonempty output alone.
                assert event.error_code == 'ContractError'
                assert (event.error_message or '').startswith('needs_reconciliation')
                assert failure_code is None
                failure_code = 'needs_reconciliation'
            else:
                if event.is_final_response():
                    assert recover_inflight, 'unresolved dispatch completed'
                    answer = ''.join(p.text for p in event.content.parts if p.text and not p.thought)
    except ContractError as error:
        failure_code = error.code.value
    finally:
        await shutdown_codex_runtime()
        ext.close()
    if failure_code or answer is not None:
        assert generation == 2
        # Reopen only the local authority after the runtime has shut down.
        ext = HarnessExtension(enabled=False, components=[], long_task=ext.long_task_plugin.config)
        plugin = ext.long_task_plugin
        (root/'result.json').write_text(json.dumps({
            'error':failure_code, 'answer':answer, 'before':before, 'after':snapshot(), 'recovery_text':recovery_text}))
        ext.close()
    else:
        raise AssertionError('unresolved dispatch unexpectedly completed')
try:
    asyncio.run(asyncio.wait_for(main(), 60))
except Exception as error:
    import traceback
    (root / 'failure.json').write_text(json.dumps({
        'type':type(error).__name__, 'code':str(getattr(error, 'code', '')),
        'frames':[(Path(f.filename).name, f.name, f.lineno)
                  for f in traceback.extract_tb(error.__traceback__)]}))
    raise
''')
    client = binding.process_supervisor
    process_id = "guarded-inflight-task"
    launch = spec(
        tmp_path,
        process_id=process_id,
        argv=[
            sys.executable,
            "-I",
            "-B",
            str(child),
            str(tmp_path),
            backend.url,
            "true" if recover_inflight else "false",
        ],
        max_restarts=1,
        max_runtime_seconds=80,
        env_names=["PATH"],
    )
    try:
        first = client.register(launch)
        assert waiting.wait(35), "model request never reached the fault barrier"
        assert len(backend.bodies) == 2
        from veadk.extensions.harness import HarnessExtension, LongTaskConfig

        authority = HarnessExtension(
            enabled=False,
            components=[],
            long_task=LongTaskConfig(
                enabled=True,
                tenant_id="local-test",
                sqlite_path=str(tmp_path / "task.db"),
            ),
        )
        try:
            plugin = authority.long_task_plugin
            attempts = plugin.receipts(
                user_id="user", app_name="guard", session_id="session"
            )
            (tool,) = [a for a in attempts if a.operation.kind.value == "tool"]
            material = plugin.lifecycle.get_material(
                plugin._identity("user"), tool.permit.task_id, tool.receipt.result_ref
            )
            assert "BOOKED-42" in material.content
        finally:
            authority.close()
        # Capture identities only, without command arguments or environment.
        rows = subprocess.run(
            ["/bin/ps", "-axo", "pid=,ppid=,lstart="],
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        ).stdout.splitlines()
        owned = {first["pid"]}
        identities = {}
        while True:
            added = False
            for row in rows:
                pid, parent, born = row.strip().split(maxsplit=2)
                if int(parent) in owned and int(pid) not in owned:
                    owned.add(int(pid))
                    identities[int(pid)] = born
                    added = True
            if not added:
                break
        assert len(identities) >= 2, "real launcher/Codex child chain was not observed"
        os.kill(first["pid"], signal.SIGKILL)
        until = time.monotonic() + 30
        while (final := client.status(process_id))["state"] in {
            "running",
            "starting",
            "backoff",
        }:
            assert time.monotonic() < until
            time.sleep(0.05)
        failure = tmp_path / "failure.json"
        assert final["state"] == "completed" and final["generation"] == 2, (
            json.loads(failure.read_text()) if failure.exists() else final
        )
        result = json.loads((tmp_path / "result.json").read_text())
        physical_calls = len(backend.bodies)
        writes = len((tmp_path / "bookings.txt").read_text().splitlines())
        record_property("physical_model_calls", physical_calls)
        record_property("business_writes", writes)
        record_property("answer_delivered", result["answer"] == backend.answer)
        record_property("unknown_usage_reservations", result["after"]["reserved"])
        assert "BOOKED-42" in result["recovery_text"]
        if recover_inflight:
            assert result["error"] is None
            assert result["answer"] == backend.answer
            assert result["after"]["used"] == (2 if use_material else 3)
            assert result["after"]["reserved"] == 1
            assert result["after"]["task_id"] == result["before"]["task_id"]
            assert result["after"]["deadline_at"] == result["before"]["deadline_at"]
            assert "BOOKED-42" in backend.bodies[-1]
        else:
            assert result["error"] == "needs_reconciliation"
            assert result["before"] == result["after"]
            assert result["after"]["used"] == 1 and result["after"]["reserved"] == 1
        assert (tmp_path / "bookings.txt").read_text().splitlines() == ["2"]
        assert backend.tool_calls == (2 if recover_inflight and not use_material else 1)
        assert physical_calls == ((3 if use_material else 4) if recover_inflight else 2)
        rows = subprocess.run(
            ["/bin/ps", "-axo", "pid=,stat=,lstart="],
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        ).stdout.splitlines()
        for row in rows:
            pid, status, born = row.strip().split(maxsplit=2)
            assert not (
                identities.get(int(pid)) == born and not status.startswith("Z")
            ), "old Codex generation still executing after recovery"
    finally:
        client.unregister(process_id)
        release.set()
        backend.server.shutdown()
        backend.server.server_close()
