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

"""Actual Codex sends must consume the standalone long-task authority."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


pytestmark = pytest.mark.codex_smoke

CHILD = r"""
import asyncio, json, sys
from pathlib import Path
from google.adk.runners import Runner
from google.adk.sessions import DatabaseSessionService
from google.genai import types
from veadk import Agent
from veadk.extensions.harness import HarnessExtension, LongTaskConfig
from veadk.runtime.codex.config import CodexRuntimeConfig
from veadk.runtime.codex.runtime import shutdown_codex_runtime

codex_starts = []
def audit(event, args):
    if event == 'subprocess.Popen' and (Path(str(args[0])).name == 'codex'
            or any(Path(str(arg)).name == 'process_launcher.py' for arg in args[1])):
        codex_starts.append(1)
sys.addaudithook(audit)

async def main():
    db, url, mode = sys.argv[1:4]
    sessions = DatabaseSessionService(db_url="sqlite+aiosqlite:///" + db)
    await sessions.create_session(app_name="guard", user_id="user", session_id="session")
    config = LongTaskConfig(enabled=True, tenant_id="local-test", sqlite_path=db + ".core",
        max_model_calls=2 if mode == "two-turns" else 1, max_tokens=262144, max_output_tokens=128,
        task_timeout_seconds=60, request_timeout_seconds=15, idle_timeout_seconds=5)
    def extension():
        return HarnessExtension(enabled=False, components=[], long_task=config)
    def runner(ext):
        agent = Agent(name="guard_agent", instruction="Answer the current user.",
            runtime="codex", model_name="veadk-codex-probe-model",
            model_api_base=url, model_api_key="probe-key", model_api_key_name="",
            codex_runtime_config=CodexRuntimeConfig(model_transport="direct",
                reasoning_effort="minimal", turn_timeout_seconds=20))
        return Runner(app_name="guard", agent=agent, session_service=sessions, plugins=ext.plugins())
    async def invoke(value, text):
        answer = []
        failed = False
        async for event in value.run_async(user_id="user", session_id="session",
                new_message=types.Content(role="user", parts=[types.Part(text=text)])):
            if not event.partial and event.content:
                answer.extend(p.text for p in event.content.parts or [] if p.text and not p.thought)
            failed |= bool(event.error_code)
        return "\n".join(answer), failed
    ext = extension()
    try:
        first, first_failed = await invoke(runner(ext), "Remember the task and report its status.")
        assert not first_failed, "first_turn_failed"
        plugin = ext.long_task_plugin
        task = plugin._task(plugin._identity("user"), "guard", "session")
        task_id, deadline = task.task_id, task.spec.deadline_at
        first_calls = task.used.model_calls
        if mode == "restart":
            await shutdown_codex_runtime()
            ext.close()
            ext = extension()
            plugin = ext.long_task_plugin
        failed = False
        second = ""
        try:
            second, failed = await invoke(runner(ext), "Continue the same task without resetting its budget.")
        except Exception:
            failed = True
        final = plugin._task(plugin._identity("user"), "guard", "session")
        history = await sessions.get_session(app_name="guard", user_id="user", session_id="session")
        texts = [p.text for e in history.events if e.author == "guard_agent" and e.content
                 for p in e.content.parts or [] if p.text and not p.thought]
        print(json.dumps({"first_answer": first, "first_model_calls": first_calls,
            "codex_starts": len(codex_starts),
            "second_answer": second,
            "second_rejected": failed, "model_calls": final.used.model_calls,
            "same_task": final.task_id == task_id, "same_deadline": final.spec.deadline_at == deadline,
            "history_keeps_first_answer": first in texts}))
    finally:
        await shutdown_codex_runtime()
        ext.close()

asyncio.run(asyncio.wait_for(main(), 65))
"""


@pytest.mark.parametrize("mode", ["same-process", "restart", "two-turns"])
def test_codex_physical_model_budget_and_history(tmp_path, mode):
    if os.getenv("CODEX_RUN_SMOKE") != "1":
        pytest.skip("requires real Codex smoke opt-in")
    pytest.importorskip("openai_codex")
    pytest.importorskip("long_task_adapters.codex_responses")
    fixture_path = (
        Path(__file__).resolve().parents[2]
        / "runtime/codex/test_codex_crash_recovery_smoke.py"
    )
    spec = importlib.util.spec_from_file_location("codex_guard_fixture", fixture_path)
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    backend = fixture._Backend()
    child = tmp_path / "host.py"
    child.write_text(CHILD)
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(child),
                str(tmp_path / "session.db"),
                backend.url,
                mode,
            ],
            cwd=tmp_path,
            env={"PATH": os.defpath, "LITELLM_LOCAL_MODEL_COST_MAP": "True"},
            capture_output=True,
            text=True,
            timeout=75,
        )
        assert result.returncode == 0, result.stderr[-3000:]
        reports = [
            json.loads(line)
            for line in result.stdout.splitlines()
            if line.startswith('{"first_answer":')
        ]
        assert len(reports) == 1
        report = reports[0]
        assert report == {
            "first_answer": "ok",
            "first_model_calls": 1,
            "codex_starts": 2 if mode == "two-turns" else 1,
            "second_answer": "ok" if mode == "two-turns" else "",
            "second_rejected": mode != "two-turns",
            "model_calls": 2 if mode == "two-turns" else 1,
            "same_task": True,
            "same_deadline": True,
            "history_keeps_first_answer": True,
        }
        assert len(backend.bodies) == (2 if mode == "two-turns" else 1)
        for body, headers in zip(backend.bodies, backend.host_headers, strict=True):
            assert json.loads(body)["max_output_tokens"] == 128
            assert headers["x-is-encrypted"] == "true"
            assert headers["veadk-source"] == "veadk"
        if mode == "two-turns":
            assert "Remember the task" in backend.bodies[-1]
    finally:
        backend.server.shutdown()
        backend.server.server_close()
