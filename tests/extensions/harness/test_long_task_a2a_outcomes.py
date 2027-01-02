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

"""Actual loopback A2A HTTP calls with a durable effect before reply loss."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from google.adk.tools import AgentTool
from veadk.a2a.remote_ve_agent import RemoteVeAgent
import test_long_task_e2e as peers

from test_long_task_e2e import extension, receipts, run, text_response
from test_long_task_delegation import leaf, runner, call_response

provider = peers.provider


@pytest.fixture(params=["0.3", "1.0"])
def peer(tmp_path, request):
    version = request.param
    method = "message/send" if version == "0.3" else "SendMessage"
    state = {
        "lost": False,
        "methods": [],
        "lost_responses": 0,
        "expected_method": method,
        "effect_file": tmp_path / "remote-effect.txt",
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            assert self.path == "/.well-known/agent-card.json"
            data = json.dumps(state["card"]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["methods"].append(body["method"])
            assert body["method"] == method
            with state["effect_file"].open("a") as stream:
                stream.write("effect\n")
            if state["lost"]:
                state["lost_responses"] += 1
                # The effect is durable, but a truncated HTTP response cannot
                # communicate its outcome to the real A2A client.
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b"{")
                self.wfile.flush()
                self.close_connection = True
                return
            response = {
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {
                    "kind": "message",
                    "messageId": "reply-1",
                    "role": "agent",
                    "parts": [{"kind": "text", "text": "operation completed"}],
                },
            }
            if version == "1.0":
                response["result"] = {
                    "message": {
                        "messageId": "reply-1",
                        "role": "ROLE_AGENT",
                        "parts": [{"text": "operation completed"}],
                    }
                }
            encoded = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state["url"] = f"http://127.0.0.1:{server.server_port}"
    state["card"] = {
        "name": "remote",
        "description": "local controlled peer",
        "version": "1",
        "capabilities": {"streaming": False},
        "defaultInputModes": ["text"],
        "defaultOutputModes": ["text"],
        "supportedInterfaces": [
            {
                "url": state["url"],
                "protocolBinding": "JSONRPC",
                "protocolVersion": version,
            }
        ],
        "skills": [
            {
                "id": "task",
                "name": "task",
                "description": "perform local effect",
                "tags": ["test"],
            }
        ],
    }
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()


@pytest.mark.asyncio
@pytest.mark.parametrize("include_plugins", [False, True])
@pytest.mark.parametrize("lost", [False, True])
async def test_a2a_effect_before_disconnect_is_unknown_and_not_replayed(
    tmp_path, provider, peer, include_plugins, lost, record_property
):
    peer["lost"] = lost
    ext = extension(tmp_path, max_model_calls=8)
    try:
        async with httpx.AsyncClient(
            base_url=peer["url"], timeout=2, trust_env=False
        ) as client:
            child = RemoteVeAgent(name="remote", url=peer["url"], httpx_client=client)
            root = leaf("root", provider)
            root.tools = [AgentTool(child, include_plugins=include_plugins)]
            provider["responses"] = [
                (
                    200,
                    [
                        call_response(
                            "remote", {"request": "perform operation"}, "delegate-1"
                        )
                    ],
                ),
                (200, [text_response("done")]),
            ]
            execution = await runner(root, ext)
            if lost:
                with pytest.raises(
                    ext.long_task_plugin.core.ContractError,
                    match="needs_reconciliation",
                ):
                    await run(execution)
                with pytest.raises(
                    ext.long_task_plugin.core.ContractError,
                    match="needs_reconciliation",
                ):
                    await run(execution)
            else:
                await run(execution)
            tools = [a for a in receipts(ext) if a.operation.kind.value == "tool"]
            assert len(tools) == 1
            assert tools[0].receipt.outcome.value == ("unknown" if lost else "success")
            assert len(provider["requests"]) == (1 if lost else 2)
            assert peer["methods"] == [peer["expected_method"]]
            assert peer["effect_file"].read_text() == "effect\n"
            assert peer["lost_responses"] == int(lost)
    finally:
        record_property("remote_sends", len(peer["methods"]))
        record_property("lost_http_responses", peer["lost_responses"])
        record_property(
            "durable_effects",
            peer["effect_file"].read_text().count("effect\n")
            if peer["effect_file"].exists()
            else 0,
        )
        record_property("model_calls", len(provider["requests"]))
        attempts = ext.long_task_plugin.store.list_identity_attempts(
            ext.long_task_plugin._identity("user")
        )
        tools = [a for a in attempts if a.operation.kind.value == "tool"]
        record_property(
            "tool_outcomes",
            ",".join(a.receipt.outcome.value for a in tools if a.receipt),
        )
        ext.close()
