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

"""Credential-free native Runner example; the deterministic model is not a benchmark."""

from __future__ import annotations

import argparse
import asyncio

from google.adk.agents import LlmAgent
from google.adk.apps import App
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from veadk.extensions.harness import HarnessExtension, LongTaskConfig


class ExampleModel(BaseLlm):
    async def generate_content_async(self, llm_request, stream=False):
        yield LlmResponse(
            content=types.Content(
                role="model", parts=[types.Part(text="Local example completed.")]
            ),
            partial=False,
            finish_reason=types.FinishReason.STOP,
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                total_token_count=16
            ),
        )


async def main(store_path):
    with HarnessExtension(
        enabled=False,
        long_task=LongTaskConfig(
            enabled=True,
            tenant_id="local-example",
            sqlite_path=store_path,
            material_filter=lambda text, role: text,
        ),
    ) as extension:
        sessions = InMemorySessionService()
        recovery = await extension.restore_session(
            sessions,
            app_name="example",
            user_id="local-user",
            session_id="example-session",
        )
        if recovery is None:
            await sessions.create_session(
                app_name="example", user_id="local-user", session_id="example-session"
            )
        agent = LlmAgent(
            name="example_worker",
            model=ExampleModel(model="deterministic-local-example"),
        )
        runner = Runner(
            app=App(name="example", root_agent=agent, plugins=extension.plugins()),
            session_service=sessions,
        )
        async for event in runner.run_async(
            user_id="local-user",
            session_id="example-session",
            new_message=types.Content(
                role="user", parts=[types.Part(text="Complete the local example.")]
            ),
        ):
            if event.is_final_response() and event.content:
                print("".join(part.text or "" for part in event.content.parts or []))
        print(
            "Durable physical attempts:",
            len(
                extension.long_task_plugin.receipts(
                    user_id="local-user",
                    app_name="example",
                    session_id="example-session",
                )
            ),
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", default=".codex/long-task/example.sqlite3")
    asyncio.run(main(parser.parse_args().store))
