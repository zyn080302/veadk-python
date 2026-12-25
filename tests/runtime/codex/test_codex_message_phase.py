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

"""Keep native progress distinct from the answer consumed by ADK/Studio."""

import pytest
from openai_codex.generated.v2_all import ItemCompletedNotification

from veadk.runtime.codex.translate import (
    is_codex_final_text_event,
    notification_to_events,
)


@pytest.mark.parametrize("phase", ["commentary", "final_answer", None])
def test_completed_agent_message_preserves_phase_and_finality(phase):
    payload = ItemCompletedNotification.model_validate(
        {
            "threadId": "phase-thread",
            "turnId": "phase-turn",
            "completedAtMs": 1,
            "item": {
                "id": "message-1",
                "type": "agentMessage",
                "text": "The supplied samples show CPU at 94%; no SQL profile was supplied.",
                "phase": phase,
            },
        }
    )
    events = notification_to_events(payload, "ops", "invocation-1")
    assert len(events) == 1
    event = events[0]
    assert event.custom_metadata.get("phase") == phase
    assert event.content.parts[0].text == payload.item.root.text
    expected_final = phase != "commentary"
    assert event.is_final_response() is expected_final
    assert is_codex_final_text_event(event) is expected_final
    assert bool(event.partial) is (not expected_final)


def test_late_commentary_cannot_replace_completed_answer():
    events = []
    for phase, text in [
        ("final_answer", "CPU is 94%; collect a SQL profile next."),
        ("commentary", "Closing the tool connection."),
    ]:
        payload = ItemCompletedNotification.model_validate(
            {
                "threadId": "thread",
                "turnId": "turn",
                "completedAtMs": 1,
                "item": {
                    "id": phase,
                    "type": "agentMessage",
                    "text": text,
                    "phase": phase,
                },
            }
        )
        events.extend(notification_to_events(payload, "ops", "invocation-1"))
    finals = [e.content.parts[0].text for e in events if e.is_final_response()]
    assert finals == ["CPU is 94%; collect a SQL profile next."]
