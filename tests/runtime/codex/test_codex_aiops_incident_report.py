"""Incident report transport, bounded recovery and reviewed history.

The backend is a local protocol fixture, not a model quality evaluation.
"""

import asyncio
import json
import os

import httpx
import pytest

from examples.codex_ops_assistant import delivery
from test_codex_aiops_delivery_policy import context
from test_codex_runtime_smoke import _StubResponsesBackend, _skip_reason


HEADINGS = (
    "# 运维诊断报告",
    "## 核心结论（一句话）",
    "## 当前判断",
    "## 证据与分析",
    "## 建议",
    "## 数据说明",
)
QUESTION = "用户报告订单查询延迟升高，CPU为94%，尚未提供SQL profile。"
REPORT = "\n\n".join(
    (
        HEADINGS[0],
        HEADINGS[1],
        "据用户报告订单查询延迟升高；现有资料不足以确认SQL是原因。",
        HEADINGS[2],
        "CPU为用户报告的94%，未独立核实。",
        HEADINGS[3],
        QUESTION,
        HEADINGS[4],
        "在授权范围核对同一时间窗口的SQL profile与订单链路。",
        HEADINGS[5],
        "本轮未提供SQL profile，尚未查询，不能据此认定无记录。",
    )
)


@pytest.mark.asyncio
async def test_incident_report_recovery_preserves_scope_and_template_without_calls():
    first = context(QUESTION)
    first._invocation_context.agent.aiops_report_format = "incident-report"
    first.function_call_id = "profile-1"
    from types import SimpleNamespace

    tool = SimpleNamespace(name="profile_lookup")
    delivery.record_tool_call(tool, {}, first)
    delivery.record_tool_result(tool, {}, first, {"status": "failed"})
    ctx, state = delivery._context(first)
    state.review_started = True
    response = await delivery.answer_on_error(first, None, TimeoutError())
    text = response.content.parts[0].text
    assert all(heading in text for heading in HEADINGS)
    assert [text.index(heading) for heading in HEADINGS] == sorted(
        text.index(heading) for heading in HEADINGS
    )
    assert QUESTION in text and "profile_lookup" in text
    assert "query failed" in text
    assert state.calls == 0 and state.outcome == "evidence_only"
    assert first.state["temp:aiops_delivery"]["investigation_complete"] is False
    assert first.state["temp:aiops_delivery"]["report_format_complete"] is True
    second = context("另一个用户询问网络情况", user="second")
    second._invocation_context.agent.aiops_report_format = "incident-report"
    assert "订单查询" not in delivery._fallback(second._invocation_context)
    # The opt-in must not change ordinary delivery callbacks on another Agent.
    ordinary = context(QUESTION)
    assert HEADINGS[0] not in delivery._fallback(ordinary._invocation_context)


@pytest.mark.codex_smoke
@pytest.mark.asyncio
@pytest.mark.parametrize("native_failure", [False, True])
async def test_incident_report_reaches_native_review_and_recreated_history(
    monkeypatch, tmp_path, native_failure
):
    if os.getenv("CODEX_RUN_SMOKE") != "1":
        pytest.skip("set CODEX_RUN_SMOKE=1")
    reason = _skip_reason()
    if reason:
        pytest.skip(reason)
    from fastapi import HTTPException

    class Backend(_StubResponsesBackend):
        round = 1

        def _script(self, body):
            body["_round"] = self.round
            if body.get("text", {}).get("format", {}).get("name") == "aiops_review":
                return self._response(
                    body,
                    [
                        self._message(
                            json.dumps({"decision": "REPLACE", "answer": REPORT})
                        )
                    ],
                )
            if body.get("stream") is False:
                return self._response(body, [self._message("Unreviewed draft")])
            if native_failure and self.round == 1:
                raise HTTPException(status_code=503, detail="synthetic unavailable")
            return self._response(body, [self._message("Unreviewed draft")])

    backend = Backend()
    base = await backend.start()
    monkeypatch.setenv("MODEL_AGENT_NAME", "synthetic-model")
    monkeypatch.setenv("MODEL_AGENT_API_BASE", base + "/v1")
    monkeypatch.setenv("MODEL_AGENT_API_KEY", "synthetic")
    monkeypatch.setenv("SHORT_TERM_MEMORY_TYPE", "local")
    monkeypatch.setenv("AIOPS_STATE_DIR", str(tmp_path))
    from examples.codex_ops_assistant.harness_app import create_app
    from veadk.runtime.codex.runtime import shutdown_codex_runtime

    try:
        for number in (1, 2):
            backend.round = number
            app = create_app()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://harness",
                timeout=45,
            ) as client:
                root = "/apps/aiops/users/fixture/sessions"
                if number == 1:
                    assert (
                        await client.post(root, json={"id": "report"})
                    ).status_code == 200
                else:
                    history = (await client.get(root + "/report")).json()
                    assert REPORT in json.dumps(history, ensure_ascii=False).replace(
                        "\\n", "\n"
                    )
                    assert "Unreviewed draft" not in json.dumps(history)
                async with asyncio.timeout(45):
                    response = await client.post(
                        "/run_sse",
                        json={
                            "app_name": "aiops",
                            "user_id": "fixture",
                            "session_id": "report",
                            "streaming": True,
                            "new_message": {
                                "role": "user",
                                "parts": [{"text": QUESTION}],
                            },
                            "harness_config": {
                                "agent_config": {
                                    "name": "aiops",
                                    "runtime": "codex",
                                    "instruction": f"本轮业务补充 {number}",
                                    "model_name": "synthetic-model",
                                    "model_connection": {
                                        "provider": "openai",
                                        "api_base": base + "/v1",
                                        "api_key": "synthetic",
                                    },
                                },
                            },
                        },
                    )
                assert response.status_code == 200
                events = [
                    json.loads(line[6:])
                    for line in response.text.splitlines()
                    if line.startswith("data: ")
                ]
                texts = [
                    part["text"]
                    for event in events
                    if event.get("author") != "user" and not event.get("partial")
                    for part in (event.get("content") or {}).get("parts", [])
                    if part.get("text") and not part.get("thought")
                ]
                assert texts == [REPORT]
                assert "Unreviewed draft" not in response.text
            await shutdown_codex_runtime()
        reviews = []
        recovery = []
        for body in backend.requests:
            if body.get("text", {}).get("format", {}).get("name") == "aiops_review":
                reviews.append(body)
                content = json.dumps(body["input"], ensure_ascii=False)
                assert all(heading in content for heading in HEADINGS)
                assert body["text"]["format"]["strict"] is True
            elif body.get("stream") is False:
                recovery.append(body)
                assert all(
                    heading in json.dumps(body, ensure_ascii=False)
                    for heading in HEADINGS
                )
            else:
                # Studio replaces the editable instruction each turn; the
                # report format must still reach the actual native request.
                encoded = json.dumps(body, ensure_ascii=False)
                assert all(heading in encoded for heading in HEADINGS)
                assert f"本轮业务补充 {body['_round']}" in encoded
            assert 0 < body["max_output_tokens"] <= 4096
        assert len(reviews) == 2 and len(recovery) == int(native_failure)
        for body in reviews + recovery:
            assert body["tools"] == [] and body["tool_choice"] == "none"
    finally:
        await shutdown_codex_runtime()
        await backend.stop()


@pytest.mark.parametrize("separator", ["：", ": "])
def test_reviewed_incident_title_suffix_preserves_body_and_receipt(separator):
    cb = context(QUESTION)
    cb._invocation_context.agent.aiops_report_format = "incident-report"
    _, state = delivery._context(cb)
    state.review_started = True
    state.outcome = "corrected"
    state.calls = 1
    subtitle = "库存服务错误率短时上升"
    original = REPORT.replace(HEADINGS[0], HEADINGS[0] + separator + subtitle, 1)
    response = delivery._response(cb, state, original)
    text = response.content.parts[0].text
    assert text.startswith(HEADINGS[0] + "\n\n" + subtitle + "\n")
    assert text[text.index(HEADINGS[1]) :] == original[original.index(HEADINGS[1]) :]
    assert state.final == text
    assert cb.state["aiops:last_delivery"]["report_format_complete"] is True
    assert cb.state["aiops:last_delivery"]["calls"] == 1
    assert cb.state["aiops:last_delivery"]["outcome"] == "corrected"
    assert delivery._response(cb, state, text).content.parts[0].text == text


@pytest.mark.parametrize(
    "text",
    [REPORT, "# 其他报告：原样保留\n正文", "```markdown\n# 运维诊断报告：引用\n```"],
)
def test_incident_title_normalization_preserves_other_text(text):
    cb = context(QUESTION)
    cb._invocation_context.agent.aiops_report_format = "incident-report"
    _, state = delivery._context(cb)
    assert delivery._response(cb, state, text).content.parts[0].text == text


def test_title_normalization_does_not_hide_missing_sections_or_affect_other_agents():
    original = "# 运维诊断报告：故障范围未知\n\n## 当前判断\n缺少足够事实。"
    cb = context(QUESTION)
    cb._invocation_context.agent.aiops_report_format = "incident-report"
    _, state = delivery._context(cb)
    delivery._response(cb, state, original)
    assert cb.state["aiops:last_delivery"]["report_format_complete"] is False
    ordinary = context(QUESTION)
    _, state = delivery._context(ordinary)
    assert (
        delivery._response(ordinary, state, original).content.parts[0].text == original
    )
