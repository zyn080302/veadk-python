"""Exercise the actual Runner/LiteLLM consumer over a synthetic HTTP provider."""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.genai import types

from veadk import Agent, Runner
from veadk.extensions.harness.sidecar_runtime.failover_proxy import StableHttpRelay
from veadk.extensions.harness.sidecar_runtime.runtime_gateway_proxy import RuntimeGatewayHttpRelay


@pytest.mark.parametrize("kind", ("stable", "gateway"))
def test_runner_consumes_relay_stream_and_continues_same_session(kind):
    requests = []

    class Provider(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def do_POST(self):  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            base = dict(id="synthetic-completion", object="chat.completion.chunk",
                        created=1, model="synthetic-model")
            events = [
                dict(base, choices=[dict(index=0, delta=dict(role="assistant", content="Haitang 37"), finish_reason=None)], usage=None),
                dict(base, choices=[dict(index=0, delta={}, finish_reason="stop")],
                     usage=dict(prompt_tokens=12, completion_tokens=4, total_tokens=16)),
            ]
            try:
                for event in events:
                    self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())
                    self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                self.close_connection = True

    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}/v1"
    relay = (StableHttpRelay(base, base) if kind == "stable" else RuntimeGatewayHttpRelay(
        base, source_path="/v1", api_key="synthetic-gateway", target_port=8000, timeout_seconds=5
    ))

    async def run():
        agent = Agent(
            name="compat_test", model_provider="openai", model_name="synthetic-model",
            model_api_base=relay.url, model_api_key="synthetic-local-test",
            model_extra_config={"max_tokens":64,"timeout":5,"num_retries":0},
            instruction="Return the remembered project and number.",
        )
        runner = Runner(agent=agent, app_name="compat_test", user_id="test")
        await runner.session_service.create_session(app_name=runner.app_name, user_id=runner.user_id, session_id="same")
        try:
            for prompt in ("Remember Haitang 37.", "Repeat the project and number."):
                final = []
                async for event in runner.run_async(
                    user_id=runner.user_id, session_id="same",
                    new_message=types.Content(role="user", parts=[types.Part(text=prompt)]),
                    run_config=RunConfig(streaming_mode=StreamingMode.SSE, max_llm_calls=2),
                ):
                    assert not event.error_code
                    if event.is_final_response() and not event.partial and event.content:
                        final.extend(part.text for part in event.content.parts if part.text and not part.thought)
                assert final == ["Haitang 37"]
            history = await runner.session_service.get_session(app_name=runner.app_name, user_id=runner.user_id, session_id="same")
            assert sum(event.is_final_response() and event.content.role == "model" for event in history.events if event.content) == 2
        finally:
            await runner.close()

    try:
        asyncio.run(asyncio.wait_for(run(), timeout=20))
        assert len(requests) == 2
        assert requests[1]["messages"][:len(requests[0]["messages"])] == requests[0]["messages"]
        assert all(body["max_tokens"] == 64 and body["stream"] for body in requests)
    finally:
        relay.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
