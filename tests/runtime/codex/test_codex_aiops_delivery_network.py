"""Real loopback HTTP failure, deadline and cancellation of delivery calls."""

import asyncio
import json
import os
import time

import pytest

from examples.codex_ops_assistant import delivery
from test_codex_aiops_delivery_policy import answer, context


@pytest.mark.codex_smoke
@pytest.mark.asyncio
@pytest.mark.parametrize("with_core", [False, True])
@pytest.mark.parametrize(
    ("question", "draft", "corrected", "obligations"),
    [
        (
            "用户提供过去7天同时段延迟中位数40ms，未提供本次事件分位数。",
            "历史中位数约40ms（未提供p50/p95/p99）。本次事件p50未知。",
            "历史中位数即p50约40ms；历史p95/p99与本次事件p50尚未提供。",
            (
                "median is p50",
                "population, time window, aggregation and units",
                "mean is not the median",
                "Do not transfer",
            ),
        ),
        (
            "用户报告一小时内有告警和维护，各自起止不详。",
            "告警与维护同时发生；但无法确定是否重叠。",
            "据用户报告，一小时内有告警和维护，是否重叠仍未知。",
            (
                "whether ANY overlap occurred",
                "simultaneous or concurrent",
                "disjoint intervals",
                "Explicitly label user-supplied observations",
            ),
        ),
        (
            "用户报告服务发布build-208后错误增加，旧制品和迁移情况未提供。",
            "建议回滚至build-207；回滚不影响数据，低风险且随时可逆。",
            "旧制品身份及数据迁移兼容性未提供。先核发布记录和兼容性，获准后才评估恢复至已验证制品；回滚风险与可逆性尚不能判断。",
            (
                "Never derive a missing identifier",
                "Recommendations contain factual claims too",
                "reversibility, compatibility or low risk",
                "Apply this audit to your corrected answer",
                "preserve its exact Markdown headings",
            ),
        ),
    ],
    ids=("statistic_alias", "coarse_window_any_overlap", "unsupported_recommendation"),
)
async def test_statistic_alias_audit_reaches_actual_review_request(
    question, draft, corrected, obligations, with_core
):
    """Verify the review contract transport, not the fixture's model judgement."""
    if os.getenv("CODEX_RUN_SMOKE") != "1":
        pytest.skip("set CODEX_RUN_SMOKE=1")
    requests = []
    handlers = set()

    async def serve(reader, writer):
        task = asyncio.current_task()
        handlers.add(task)
        try:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
            length = next(
                int(line.split(b":", 1)[1])
                for line in header.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            requests.append(json.loads(await reader.readexactly(length)))
            data = json.dumps(
                {
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": json.dumps(
                                        {"decision": "REPLACE", "answer": corrected}
                                    ),
                                }
                            ],
                        }
                    ],
                }
            ).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode()
                + data
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            handlers.discard(task)

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    cb = context(question)
    ctx, state = delivery._context(cb)
    if with_core:
        from veadk.extensions.aiops import AgentConfig

        ctx.agent._aiops_config = AgentConfig(name="audit")
    ctx.agent.model_api_base = (
        f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
    )
    try:
        result = await delivery.review_answer(cb, answer(draft))
        assert len(requests) == state.calls == 1
        request = requests[0]
        # These are reviewer obligations at the real HTTP boundary. The fixed
        # response above cannot demonstrate that a real model fulfils them.
        instructions = (
            request["instructions"]
            + "\n"
            + "\n".join(
                item["content"]
                for item in request["input"]
                if item.get("role") == "developer"
            )
        )
        assert all(obligation in instructions for obligation in obligations)
        material = "\n".join(
            item["content"] for item in request["input"] if item.get("role") == "user"
        )
        assert question in material
        assert draft in material
        assert result.content.parts[0].text == corrected
        assert state.outcome == "corrected"
        assert request["max_output_tokens"] == 256
        assert request["tools"] == [] and request["tool_choice"] == "none"
        assert request["text"]["format"]["strict"] is True
    finally:
        server.close()
        await server.wait_closed()
        for task in list(handlers):
            task.cancel()
        await asyncio.gather(*handlers, return_exceptions=True)


@pytest.mark.codex_smoke
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("review", "expected"),
    [
        ('{"decision":"ACCEPT","answer":""}', "accepted"),
        ('{"decision":"REPLACE","answer":"Supported correction"}', "corrected"),
        ('{"decision":"REJECT","answer":""}', "evidence_only"),
        ('{"decision":"ACCEPT","answer":"unapproved extra"}', "evidence_only"),
        ('{"decision":"REPLACE","answer":""}', "evidence_only"),
        ('{"decision":"REJECT","answer":"unsafe"}', "evidence_only"),
        ('{"decision":"other","answer":"unsafe"}', "evidence_only"),
        ('{"decision":true,"answer":"unsafe"}', "evidence_only"),
        ('{"decision":"REPLACE","answer":null}', "evidence_only"),
        ('{"decision":"REPLACE","answer":"ok","extra":true}', "evidence_only"),
        ('{"decision":"REJECT","decision":"ACCEPT","answer":""}', "evidence_only"),
        ('{"decision":"ACCEPT"}', "evidence_only"),
        ('["ACCEPT", ""]', "evidence_only"),
        ("REPLACE\nSupported correction", "evidence_only"),
    ],
)
async def test_structured_review_decision_at_real_http_boundary(review, expected):
    """A real HTTP response cannot bypass the strict review machine contract."""
    if os.getenv("CODEX_RUN_SMOKE") != "1":
        pytest.skip("set CODEX_RUN_SMOKE=1")
    requests = []
    handlers = set()

    async def serve(reader, writer):
        task = asyncio.current_task()
        handlers.add(task)
        try:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
            length = next(
                int(line.split(b":", 1)[1])
                for line in header.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            body = json.loads(await reader.readexactly(length))
            requests.append(body)
            # Without an enforced response format, reproduce the observed
            # provider's bare prose; it must not be mistaken for review success.
            text = review if body.get("text", {}).get("format") else "Bare correction"
            data = json.dumps(
                {
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": text}],
                        }
                    ],
                }
            ).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode()
                + data
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            handlers.discard(task)

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    cb = context()
    ctx, state = delivery._context(cb)
    ctx.agent.model_api_base = (
        f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
    )
    try:
        result = await delivery.review_answer(cb, answer("Proposed claim"))
        text = result.content.parts[0].text
        assert state.outcome == expected
        if expected == "accepted":
            assert text == "Proposed claim"
        elif expected == "corrected":
            assert text == "Supported correction"
        else:
            assert "CPU is 94%" in text
            assert "Proposed claim" not in text and "unsafe" not in text
        assert len(requests) == state.calls == 1
        request = requests[0]
        fmt = request["text"]["format"]
        assert fmt["type"] == "json_schema" and fmt["strict"] is True
        assert set(fmt["schema"]["required"]) == {"decision", "answer"}
        assert fmt["schema"]["additionalProperties"] is False
        assert fmt["schema"]["properties"]["decision"]["enum"] == [
            "ACCEPT",
            "REPLACE",
            "REJECT",
        ]
        assert request["tools"] == [] and request["tool_choice"] == "none"
        assert request["max_output_tokens"] == 256
        assert request["thinking"] == {"type": "disabled"}
        assert "text" not in delivery.model_body(ctx.agent)
    finally:
        server.close()
        await server.wait_closed()
        for task in list(handlers):
            task.cancel()
        await asyncio.gather(*handlers, return_exceptions=True)


@pytest.mark.codex_smoke
@pytest.mark.asyncio
async def test_review_keeps_answer_style_out_of_its_control_instructions():
    """Business answer formatting must not replace the reviewer's wire role."""
    if os.getenv("CODEX_RUN_SMOKE") != "1":
        pytest.skip("set CODEX_RUN_SMOKE=1")
    business = "Use Chinese Markdown. Return only the answer, without review details."
    draft = "CPU is definitely high because of SQL."
    corrected = (
        "CPU is user-reported as 94%; SQL profile, threads and timing are missing."
    )
    requests = []
    handlers = set()

    async def serve(reader, writer):
        task = asyncio.current_task()
        handlers.add(task)
        try:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
            length = next(
                int(line.split(b":", 1)[1])
                for line in header.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            body = json.loads(await reader.readexactly(length))
            requests.append(body)
            # Emulate the observed conflict: answer-style instructions in the
            # reviewer's instruction channel produce bare prose, not a verdict.
            text = (
                draft
                if business in body["instructions"]
                else json.dumps({"decision": "REPLACE", "answer": corrected})
            )
            data = json.dumps(
                {
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": text}],
                        }
                    ],
                }
            ).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode()
                + data
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            handlers.discard(task)

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    cb = context()
    ctx, state = delivery._context(cb)
    ctx.agent.instruction = business
    ctx.agent.model_api_base = (
        f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
    )
    try:
        result = await delivery.review_answer(cb, answer(draft))
        assert result.content.parts[0].text == corrected
        assert state.outcome == "corrected" and state.calls == 1
        request = requests[0]
        assert business not in request["instructions"]
        assert business in request["input"][0]["content"]
        assert draft in request["input"][0]["content"]
        assert request["max_output_tokens"] == 256
        assert request["tools"] == [] and request["tool_choice"] == "none"
        inherited_deadline = state.deadline
        await delivery._generate(ctx, state, delivery._DRAFT, "facts")
        assert business in requests[1]["instructions"]
        assert ctx.agent.instruction == business
        assert state.calls == 2 and state.deadline == inherited_deadline
    finally:
        server.close()
        await server.wait_closed()
        for task in list(handlers):
            task.cancel()
        await asyncio.gather(*handlers, return_exceptions=True)


@pytest.mark.codex_smoke
@pytest.mark.asyncio
@pytest.mark.parametrize("remaining", [2.0, 0.3])
async def test_review_uses_its_window_without_resetting_delivery_deadline(
    monkeypatch, remaining
):
    """A slower review may finish, but never outlive the inherited window."""
    if os.getenv("CODEX_RUN_SMOKE") != "1":
        pytest.skip("set CODEX_RUN_SMOKE=1")
    requests = []
    handlers = set()

    async def serve(reader, writer):
        task = asyncio.current_task()
        handlers.add(task)
        try:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
            length = next(
                int(line.split(b":", 1)[1])
                for line in header.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            requests.append(json.loads(await reader.readexactly(length)))
            await asyncio.sleep(0.6)
            data = json.dumps(
                {
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": json.dumps(
                                        {"decision": "ACCEPT", "answer": ""}
                                    ),
                                }
                            ],
                        }
                    ],
                }
            ).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode()
                + data
            )
            await writer.drain()
        except (ConnectionError, BrokenPipeError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()
            handlers.discard(task)

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    cb = context()
    ctx, state = delivery._context(cb)
    ctx.agent.model_api_base = (
        f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
    )
    delivery.model_body(ctx.agent)
    monkeypatch.setattr(delivery, "_REQUEST_SECONDS", 0.3)
    monkeypatch.setattr(delivery, "_REVIEW_SECONDS", 2.0, raising=False)
    state.deadline = time.monotonic() + remaining
    inherited_deadline = state.deadline
    try:
        if remaining > 0.6:
            assert (
                await delivery._generate(ctx, state, delivery._REVIEW, "facts")
                == "ACCEPT"
            )
        else:
            with pytest.raises(TimeoutError):
                await delivery._generate(ctx, state, delivery._REVIEW, "facts")
        assert state.deadline == inherited_deadline and state.calls == 1
        assert len(requests) == 1
        assert requests[0]["max_output_tokens"] == 256
        assert requests[0]["tools"] == [] and requests[0]["tool_choice"] == "none"
    finally:
        server.close()
        await server.wait_closed()
        for task in list(handlers):
            task.cancel()
        await asyncio.gather(*handlers, return_exceptions=True)


@pytest.mark.codex_smoke
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["first_byte", "drip", "disconnect", "cancel"])
async def test_delivery_real_http_deadline_and_cancel(monkeypatch, mode):
    if os.getenv("CODEX_RUN_SMOKE") != "1":
        pytest.skip("set CODEX_RUN_SMOKE=1")
    received = asyncio.Event()
    disconnected = asyncio.Event()
    requests = []
    handlers = set()

    async def serve(reader, writer):
        task = asyncio.current_task()
        handlers.add(task)
        try:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
            length = next(
                int(line.split(b":", 1)[1])
                for line in header.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            requests.append(json.loads(await reader.readexactly(length)))
            received.set()
            if mode == "disconnect":
                return
            if mode == "drip":
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n"
                )
                while not reader.at_eof():
                    writer.write(b"1\r\n \r\n")
                    await writer.drain()
                    await asyncio.sleep(0.03)
            else:
                assert await asyncio.wait_for(reader.read(1), 3) == b""
        except (ConnectionError, BrokenPipeError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()
            disconnected.set()
            handlers.discard(task)

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    cb = context()
    cb._invocation_context.agent.model_api_base = (
        f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
    )
    # The first model-body import loads the provider stack synchronously.
    # Prepare it before measuring the deliberately tiny network deadline.
    delivery.model_body(cb._invocation_context.agent)
    # Cancellation is triggered after the server receives the request. Keep
    # its setup independent of the intentionally tiny timeout scenarios.
    monkeypatch.setattr(delivery, "_REQUEST_SECONDS", 5.0 if mode == "cancel" else 0.4)
    started = time.monotonic()
    pending = asyncio.create_task(
        delivery.answer_on_error(cb, None, TimeoutError("investigation expired"))
    )
    try:
        try:
            await asyncio.wait_for(received.wait(), 3)
        except TimeoutError:
            pytest.fail(
                "HTTP fixture did not receive the request; "
                f"delivery_done={pending.done()}, "
                f"errors={delivery._context(cb)[1].errors}"
            )
        if mode == "cancel":
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert delivery._context(cb)[1].final == ""
        else:
            result = await asyncio.wait_for(pending, 3)
            text = result.content.parts[0].text
            assert "CPU is 94%" in text
            assert "SQL profile has not been provided" in text
            assert cb.state["temp:aiops_delivery"]["investigation_complete"] is False
        await asyncio.wait_for(disconnected.wait(), 3)
        assert time.monotonic() - started < 3
        assert len(requests) == 1
        assert requests[0]["max_output_tokens"] == 256
        assert requests[0]["tools"] == []
        assert requests[0]["tool_choice"] == "none"
    finally:
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        server.close()
        await server.wait_closed()
        for task in list(handlers):
            task.cancel()
        await asyncio.gather(*handlers, return_exceptions=True)


@pytest.mark.codex_smoke
@pytest.mark.asyncio
@pytest.mark.parametrize("thinking", ["enabled", None])
async def test_review_reserves_output_without_changing_investigation(thinking):
    """Review must not consume the shared output cap on inherited reasoning."""
    if os.getenv("CODEX_RUN_SMOKE") != "1":
        pytest.skip("set CODEX_RUN_SMOKE=1")
    requests = []
    handlers = set()

    async def serve(reader, writer):
        task = asyncio.current_task()
        handlers.add(task)
        try:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
            length = next(
                int(line.split(b":", 1)[1])
                for line in header.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            body = json.loads(await reader.readexactly(length))
            requests.append(body)
            truncated = body["instructions"].startswith(delivery._REVIEW) and body.get(
                "thinking"
            ) == {"type": "enabled"}
            payload = {
                "status": "incomplete" if truncated else "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": (
                                    json.dumps({"decision": "ACCEPT", "answer": ""})
                                    if body.get("text", {}).get("format")
                                    else "ACCEPT"
                                ),
                            }
                        ],
                    }
                ],
            }
            data = json.dumps(payload).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode()
                + data
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            handlers.discard(task)

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    ctx, state = delivery._context(context())
    ctx.agent.model_api_base = (
        f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
    )
    ctx.agent.model_extra_config = (
        {"extra_body": {"thinking": {"type": thinking}}} if thinking else {}
    )
    original = json.dumps(ctx.agent.model_extra_config, sort_keys=True)
    try:
        assert (
            await delivery._generate(ctx, state, delivery._REVIEW, "facts") == "ACCEPT"
        )
        inherited_deadline = state.deadline
        assert (
            await delivery._generate(ctx, state, delivery._DRAFT, "facts") == "ACCEPT"
        )
        assert state.deadline == inherited_deadline and state.calls == 2
        assert len(requests) == 2
        for request in requests:
            assert request["model"] == "dynamic-model"
            assert request["max_output_tokens"] == 256
            assert request["tools"] == [] and request["tool_choice"] == "none"
        if thinking:
            assert requests[0]["thinking"] == {"type": "disabled"}
            assert requests[1]["thinking"] == {"type": "enabled"}
            assert delivery.model_body(ctx.agent)["thinking"] == {"type": "enabled"}
        else:
            assert all("thinking" not in request for request in requests)
        assert json.dumps(ctx.agent.model_extra_config, sort_keys=True) == original
    finally:
        server.close()
        await server.wait_closed()
        for task in list(handlers):
            task.cancel()
        await asyncio.gather(*handlers, return_exceptions=True)
