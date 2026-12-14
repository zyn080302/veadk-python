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

"""Exercise the ADK dispatcher, which stops on the first replacement result."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest
from google.adk.models import LlmResponse
from google.adk.plugins.plugin_manager import PluginManager
from google.genai import types

from veadk.extensions.harness import HarnessExtension
from veadk.extensions.harness.modules.final_response_verifier import (
    FinalResponseVerifierConfig,
)
from veadk.extensions.harness.stores import InMemoryHarnessStore


def _context(invocation_id="run-1"):
    return SimpleNamespace(
        _callback_info=None,
        session=SimpleNamespace(id="session-1", app_name="dispatch-test"),
        user_id="user-1",
        invocation_id=invocation_id,
    )


@pytest.mark.parametrize(
    "components",
    [None, ["compactor", "response_verification"], "verifier,compressor"],
)
@pytest.mark.parametrize("large,error", [(True, False), (True, True), (False, False)])
def test_dispatch_records_original_tool_evidence_before_replacement(components, large, error):
    store = InMemoryHarnessStore()
    extension = HarnessExtension(components=components, store=store)
    manager = PluginManager(plugins=extension.plugins())
    result = {"error": "source_unavailable"} if error else {"status": "success", "total": 423}
    result["background"] = "bounded diagnostic material " * (500 if large else 1)
    original = deepcopy(result)

    replacement = asyncio.run(
        manager.run_after_tool_callback(
            tool=SimpleNamespace(name="fetch_record"),
            tool_args={"record": "invoice-1"},
            tool_context=_context(),
            result=result,
        )
    )

    assert result == original
    assert len(store.receipts) == 1
    receipt = store.receipts[0]
    assert receipt.status == ("error" if error else "success")
    assert receipt.run_id == "run-1" and receipt.session_id == "session-1"
    assert receipt.metadata["tool_args"] == {"record": "invoice-1"}
    assert ("source_unavailable" if error else "423") in receipt.summary
    assert "harness_compressed" not in receipt.summary
    if large:
        assert replacement is not None and replacement["harness_compressed"] is True
    else:
        assert replacement is None
    extension.close()


def test_dispatch_block_mode_uses_receipts_without_leaking_between_invocations():
    async def run():
        store = InMemoryHarnessStore()
        extension = HarnessExtension(
            components=["compactor", "response_verification"],
            store=store,
            verifier_config=FinalResponseVerifierConfig(mode="block"),
        )
        manager = PluginManager(plugins=extension.plugins())

        async def verify(run_id):
            response = LlmResponse(
                content=types.Content(role="model", parts=[types.Part(text="I saved the file.")])
            )
            return await manager.run_after_model_callback(
                callback_context=_context(run_id), llm_response=response
            )

        assert await verify("run-1") is not None
        await manager.run_after_tool_callback(
            tool=SimpleNamespace(name="save_file"), tool_args={},
            tool_context=_context(),
            result={"status": "success", "filename": "report.txt", "details": "x " * 8000},
        )
        assert len(store.receipts) == 1
        assert await verify("run-1") is None
        # A successful previous invocation must not authorize a later claim.
        assert await verify("run-2") is not None
        normal = LlmResponse(content=types.Content(role="model", parts=[types.Part(text="2 + 3 = 5.")]))
        assert await manager.run_after_model_callback(callback_context=_context("run-2"), llm_response=normal) is None
        extension.close()

    asyncio.run(run())
