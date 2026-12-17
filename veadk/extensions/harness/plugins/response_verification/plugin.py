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

"""Final-response verification plugin for VeADK Runner."""

from __future__ import annotations

from typing import TYPE_CHECKING

from google.adk.models import LlmResponse
from google.adk.plugins import BasePlugin

from veadk.extensions.harness.modules.final_response_verifier import (
    FinalResponseVerifier,
)
from veadk.extensions.harness.plugins._shared.callback_utils import (
    looks_like_error_result,
    run_context_from_callback,
    run_context_from_invocation,
    run_context_from_tool,
    tool_name,
)
from veadk.extensions.harness.plugins.content_adapter import (
    response_text,
    text_response,
)
from veadk.extensions.harness.plugins.response_verification.receipt_scope import (
    belongs_to,
    historical_receipts,
    latest_attempts,
    receipt_metadata,
)
from veadk.extensions.harness.schemas import EvidenceRef, HarnessEvent, ToolReceipt
from veadk.extensions.harness.stores import HarnessStoreProtocol, InMemoryHarnessStore
from veadk.extensions.harness.utils import (
    coerce_json_object,
    stringify_json_value,
    summarize_text,
)

if TYPE_CHECKING:
    from google.adk.agents.callback_context import CallbackContext
    from google.adk.agents.invocation_context import InvocationContext
    from google.adk.events.event import Event
    from google.adk.tools.base_tool import BaseTool
    from google.adk.tools.tool_context import ToolContext


class HarnessResponseVerificationPlugin(BasePlugin):
    """Records receipts and suppresses unsupported final claims."""

    def __init__(
        self,
        *,
        verifier: FinalResponseVerifier | None = None,
        store: HarnessStoreProtocol | None = None,
        profile: str = "default",
    ) -> None:
        super().__init__(name="harness_response_verification_plugin")
        self.verifier = verifier or FinalResponseVerifier()
        self.store = store or InMemoryHarnessStore()
        self.profile = profile

    async def after_tool_callback(
        self,
        *,
        tool: "BaseTool",
        tool_args: dict[str, object],
        tool_context: "ToolContext",
        result: object,
    ) -> dict[str, object] | None:
        run_context = run_context_from_tool(tool_context, profile=self.profile)
        name = tool_name(tool)
        result_object = result if isinstance(result, dict) else {"result": result}
        summary = summarize_text(stringify_json_value(result_object), max_chars=1200)
        status = (
            "error"
            if looks_like_error_result(result_object)
            or result_object.get("isError") is True
            or result_object.get("success") is False
            else "success"
        )
        declared_status = result_object.get("status")
        if (
            status != "error"
            and declared_status is not None
            and str(declared_status).lower()
            not in {
                "success",
                "ok",
                "completed",
                "error",
                "failed",
                "failure",
            }
        ):
            status = "unknown"
        receipt = ToolReceipt(
            name=name,
            status=status,
            summary=summary,
            run_id=run_context.invocation_id,
            session_id=run_context.session_id,
            evidence=[EvidenceRef(source=name, content=summary)],
            metadata={
                "app_name": run_context.app_name,
                "user_id": run_context.user_id,
                "tool_args": coerce_json_object(tool_args),
                **receipt_metadata(name, tool_args, result_object),
            },
        )
        self.store.append_receipt(receipt)
        return None

    async def on_tool_error_callback(
        self,
        *,
        tool: "BaseTool",
        tool_args: dict[str, object],
        tool_context: "ToolContext",
        error: Exception,
    ) -> dict[str, object] | None:
        # Preserve the SDK exception path; never persist exception messages/secrets.
        await self.after_tool_callback(
            tool=tool,
            tool_args=tool_args,
            tool_context=tool_context,
            result={"status": "error"},
        )
        return None

    async def after_model_callback(
        self,
        *,
        callback_context: "CallbackContext",
        llm_response: LlmResponse,
    ) -> LlmResponse | None:
        if llm_response.partial:
            # ADK supplies the aggregate response after streaming deltas. A delta
            # cannot establish the operation/target needed for a final verdict.
            # Block mode must not expose unverified text before that verdict.
            content = llm_response.content
            if self.verifier.config.mode == "block" and content and content.parts:
                parts = [part for part in content.parts if part.text is None]
                if len(parts) != len(content.parts):
                    return llm_response.model_copy(
                        update={"content": content.model_copy(update={"parts": parts})}
                    )
            return None
        text = response_text(llm_response.content)
        if not text:
            return None
        run_context = run_context_from_callback(
            callback_context,
            profile=self.profile,
        )
        scoped_receipts = [
            receipt
            for receipt in self.store.load_receipts(
                session_id=run_context.session_id,
            )
            if belongs_to(receipt, run_context)
        ][-20:]
        receipts = latest_attempts(
            [r for r in scoped_receipts if r.run_id == run_context.invocation_id]
        )
        historical = []
        if not any(r.status == "success" for r in receipts):
            historical = historical_receipts(
                text,
                response_text(getattr(callback_context, "user_content", None)),
                scoped_receipts,
                run_id=run_context.invocation_id,
            )
            receipts = receipts + historical
        report = self.verifier.verify_text(text, receipts=receipts)
        intervention = self.verifier.decide(report)
        self.store.append_event(
            HarnessEvent(
                event_type="verifier.report",
                run_context=run_context,
                payload={
                    "intervention": intervention.model_dump(mode="json"),
                    "receipt_count": len(receipts),
                    "historical_receipt_count": len(historical),
                },
            )
        )
        if intervention.action == "block":
            return llm_response.model_copy(
                update={
                    "content": text_response(
                        "I cannot verify that result from the available tool evidence. "
                        "Please rerun the required tool step or provide supporting evidence."
                    ),
                    "custom_metadata": {
                        **(llm_response.custom_metadata or {}),
                        "harness_verification": report.model_dump(mode="json"),
                    },
                }
            )
        metadata = dict(llm_response.custom_metadata or {})
        metadata["harness_verification"] = report.model_dump(mode="json")
        llm_response.custom_metadata = metadata
        return None

    async def on_event_callback(
        self,
        *,
        invocation_context: "InvocationContext",
        event: "Event",
    ) -> "Event | None":
        run_context = run_context_from_invocation(
            invocation_context,
            profile=self.profile,
        )
        self.store.append_event(
            HarnessEvent(
                event_type="runner.event",
                run_context=run_context,
                payload={"author": str(getattr(event, "author", ""))},
            )
        )
        return None
