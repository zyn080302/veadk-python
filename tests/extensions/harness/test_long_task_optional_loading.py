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

"""Custom BaseLlm recovery must not load an unused provider integration."""

import json
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("fault", [False, True])
def test_custom_model_recovers_without_loading_litellm(tmp_path, fault):
    pytest.importorskip("long_task_core")
    from veadk.extensions import harness

    program = r"""
import asyncio, importlib.abc, json, logging, sys
from pathlib import Path
sys.path[:0] = json.loads(sys.argv[1])
logging.disable(logging.CRITICAL)
from google.adk.agents import LlmAgent
from google.adk.apps import App
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from veadk.extensions.harness import HarnessExtension, LongTaskConfig
assert Path(sys.modules['veadk.extensions.harness'].__file__).resolve() == Path(sys.argv[4])

assert 'google.adk.models.lite_llm' not in sys.modules
class UnusedProvider(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'litellm' or fullname == 'google.adk.models.lite_llm':
            raise RuntimeError('custom_model_loaded_unused_provider')
sys.meta_path.insert(0, UnusedProvider())
fault = sys.argv[3] == 'True'
calls = []
class Model(BaseLlm):
    async def generate_content_async(self, request, stream=False):
        calls.append(request.config.http_options.retry_options.attempts)
        if fault and len(calls) == 1:
            error = RuntimeError('explicit_unavailable')
            error.status_code = 503
            raise error
        yield LlmResponse(content=types.Content(role='model', parts=[types.Part(text='42')]),
                          partial=False, finish_reason=types.FinishReason.STOP)

async def main():
    ext = HarnessExtension(enabled=False, long_task=LongTaskConfig(
        enabled=True, tenant_id='synthetic', sqlite_path=sys.argv[2],
        max_model_attempts=2, max_model_calls=4, task_timeout_seconds=30,
        request_timeout_seconds=3, idle_timeout_seconds=3))
    try:
        root = LlmAgent(name='root', model=Model(model='local-only'))
        ext.bind_agent(root)
        sessions = InMemorySessionService()
        await sessions.create_session(app_name='test', user_id='user', session_id='session')
        runner = Runner(app=App(name='test', root_agent=root, plugins=ext.plugins()),
                        session_service=sessions)
        answers = []
        async for event in runner.run_async(user_id='user', session_id='session',
                new_message=types.Content(role='user', parts=[types.Part(text='Calculate 6 times 7.')])):
            if event.is_final_response() and event.content:
                answers.extend(p.text for p in event.content.parts or [] if p.text and not p.thought)
        plugin = ext.long_task_plugin
        attempts = plugin.store.list_identity_attempts(plugin._identity('user'))
        assert answers == ['42'], answers
        assert calls == ([1, 1] if fault else [1]), calls
        assert len(attempts) == len(calls)
        assert not plugin._bindings
        assert 'google.adk.models.lite_llm' not in sys.modules
        print(json.dumps({'completed': True, 'attempts': len(attempts), 'litellm_loaded': False}))
    finally:
        ext.close()
asyncio.run(main())
"""
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            program,
            json.dumps([str(Path(p).resolve()) for p in sys.path]),
            str(tmp_path / "task.sqlite3"),
            str(fault),
            str(Path(harness.__file__).resolve()),
        ],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "LITELLM_LOCAL_MODEL_COST_MAP": "True"},
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stderr
    outcome = json.loads(result.stdout)
    assert outcome == {
        "completed": True,
        "attempts": 2 if fault else 1,
        "litellm_loaded": False,
    }
