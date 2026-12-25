"""Public provider lifecycle on the v11 native runtime (loopback only)."""

import os
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest


def test_provider_is_programmatic_and_survives_environment_resolution(monkeypatch):
    from veadk.runtime.codex.config import CodexRuntimeConfig

    @asynccontextmanager
    async def factory(agent, context):
        yield None

    config = CodexRuntimeConfig(provider_factory=factory, model_transport="direct")
    assert "provider_factory" not in config.model_dump()
    monkeypatch.setenv("VEADK_CODEX_THREAD_MODE", "ephemeral")
    resolved = CodexRuntimeConfig.from_agent(
        SimpleNamespace(codex_runtime_config=config)
    )
    assert resolved.provider_factory is factory
    with pytest.raises((ValueError, TypeError)):
        CodexRuntimeConfig(
            provider_factory="import.untrusted", model_transport="direct"
        )
    with pytest.raises(ValueError):
        CodexRuntimeConfig(provider_factory=factory, model_transport="shim")


def test_public_extension_is_opt_in_and_does_not_import_core():
    from veadk.extensions.aiops import AIOpsExtension
    from veadk.aiops import AgentConfig, AgentPlugin

    agent = object()
    extension = AIOpsExtension(
        AgentConfig(), (AgentPlugin(name="local"),), enabled=False
    )
    assert extension.apply(agent) is agent


@pytest.mark.codex_smoke
@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_provider_native_lifecycle_and_actual_route(monkeypatch, tmp_path, fails):
    from test_codex_runtime_smoke import _StubResponsesBackend, _skip_reason

    if os.getenv("CODEX_RUN_SMOKE") != "1":
        pytest.skip("set CODEX_RUN_SMOKE=1")
    reason = _skip_reason()
    if reason:
        pytest.skip(reason)
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.genai import types
    from veadk import Agent
    from veadk.runtime.codex import CodexRuntimeConfig
    from veadk.runtime.codex.provider_extension import CodexProviderEndpoint
    from veadk.runtime.codex.runtime import shutdown_codex_runtime

    class Backend(_StubResponsesBackend):
        def _script(self, body):
            if fails:
                from fastapi import HTTPException

                raise HTTPException(503, "synthetic failure")
            return self._response(body, [self._message("provider route reached")])

    backend = Backend()
    base = await backend.start()
    lifecycle = []

    @asynccontextmanager
    async def factory(agent, context):
        lifecycle.append(("enter", context.session.user_id))
        try:
            yield CodexProviderEndpoint(base + "/v1", "synthetic")
        finally:
            lifecycle.append(("exit", context.session.user_id))

    try:
        agent = Agent(
            name="provider_test",
            runtime="codex",
            model_name="synthetic-model",
            model_api_base="http://127.0.0.1:1/v1",
            model_api_key="synthetic",
            model_api_key_name="",
            instruction="Business addition",
            tools=[],
            generate_content_config=types.GenerateContentConfig(max_output_tokens=256),
            codex_runtime_config=CodexRuntimeConfig(
                provider_factory=factory,
                model_transport="direct",
                thread_mode="ephemeral",
                native_tools_enabled=False,
                workspace_root=str(tmp_path),
                turn_timeout_seconds=20,
            ),
        )
        service = InMemorySessionService()
        runner = Runner(agent=agent, app_name="provider_test", session_service=service)
        for user in ("first", "second"):
            await service.create_session(
                app_name="provider_test", user_id=user, session_id="same"
            )
            events = []
            try:
                async for event in runner.run_async(
                    user_id=user,
                    session_id="same",
                    new_message=types.Content(
                        role="user", parts=[types.Part(text="Test current route")]
                    ),
                ):
                    events.append(event)
            except Exception:
                if not fails:
                    raise
            if not fails:
                assert any(
                    "provider route reached" in (p.text or "")
                    for event in events
                    for p in (event.content.parts if event.content else [])
                )
        assert lifecycle == [
            (kind, user) for user in ("first", "second") for kind in ("enter", "exit")
        ]
        assert backend.requests
        assert all(body["max_output_tokens"] == 256 for body in backend.requests)
    finally:
        await shutdown_codex_runtime()
        await backend.stop()
