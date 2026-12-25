"""Current Studio resources must be usable and revoked on replacement."""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError


def envelope():
    return {
        "agent_config": {
            "name": "resource-test",
            "runtime": "codex",
            "instruction": "addition",
            "model_name": "fixture",
            "model_connection": {
                "provider": "openai",
                "api_base": "http://127.0.0.1:1/v1",
                "api_key": "synthetic",
            },
        },
    }


def snapshot():
    return {
        "name": "query-method",
        "description": "Read incident evidence.",
        "instructions": "Compare the same service and time window.",
        "references": {"guide.md": "Do not infer absence from query failure."},
        "scripts": {"probe.py": "raise RuntimeError('must never execute')"},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("location", ["run", "context"])
async def test_skill_is_readonly_and_removal_revokes_old_catalog(location, tmp_path):
    from veadk import Agent
    from veadk.cloud.harness_app.studio import StudioHarnessConfig
    from veadk.cloud.harness_app.utils import spawn_harness_agent

    body = envelope()
    body["run_config"] = (
        {"skills": [snapshot()]}
        if location == "run"
        else {"studio_context": {"skills": [snapshot()]}}
    )
    config = StudioHarnessConfig.model_validate(body)
    base = Agent(
        name="resources", model_name="fixture", model_api_key="synthetic", tools=[]
    )
    selected = spawn_harness_agent(
        config.configure_agent(base), config.overrides(), tmp_path
    )
    tools = await selected.canonical_tools()
    assert {tool.name for tool in tools} == {
        "studio_list_skills",
        "studio_load_skill",
        "studio_load_skill_resource",
    }
    load = next(tool for tool in tools if tool.name == "studio_load_skill")
    from google.adk.agents.invocation_context import InvocationContext
    from google.adk.sessions import InMemorySessionService
    from google.adk.sessions.session import Session
    from google.adk.tools.tool_context import ToolContext

    ctx = ToolContext(
        InvocationContext(
            agent=selected,
            invocation_id="resource-turn",
            session_service=InMemorySessionService(),
            session=Session(
                id="resource-session", app_name="resources", user_id="fixture"
            ),
        )
    )
    declaration = load._get_declaration()
    assert "skill_name" in declaration.parameters_json_schema["properties"]
    loaded = await load.run_async(args={"skill_name": "query-method"}, tool_context=ctx)
    assert "same service" in str(loaded)
    removed_config = StudioHarnessConfig.model_validate(envelope())
    removed = spawn_harness_agent(
        removed_config.configure_agent(selected), removed_config.overrides(), tmp_path
    )
    assert not await removed.canonical_tools()
    assert not base.tools
    # An old tool object must not acquire authority in a newly configured turn.
    ctx._invocation_context.agent = removed
    with pytest.raises(ValueError, match="current"):
        await load.run_async(args={"skill_name": "query-method"}, tool_context=ctx)


def test_knowledgebase_fields_preserve_exact_authorized_resource():
    from veadk.cloud.harness_app.studio import StudioHarnessConfig

    body = envelope()
    body["agent_config"]["resource_capabilities"] = {
        "knowledgebase": {
            "name": "Runbook",
            "index": "incident_notes",
            "resource_id": "fixture-resource",
            "project": "fixture-project",
            "provider": "volcengine",
            "region": "cn-beijing",
        }
    }
    parsed = StudioHarnessConfig.model_validate(body)
    resource = parsed.agent_config.resource_capabilities.knowledgebase
    assert resource.resource_id == "fixture-resource"
    assert resource.index == "incident_notes"
    assert parsed.overrides().knowledgebase is None
    # The Studio adapter owns the resolved resource, never legacy id-as-index.


def test_conflicting_or_duplicate_snapshots_are_rejected():
    from veadk.cloud.harness_app.studio import StudioHarnessConfig

    for run in (
        {"skills": [snapshot(), snapshot()]},
        {
            "skills": [snapshot()],
            "studio_context": {"skills": [{**snapshot(), "instructions": "other"}]},
        },
        {"skills": [], "studio_context": {"skills": [snapshot()]}},
    ):
        with pytest.raises(ValidationError):
            StudioHarnessConfig.model_validate({**envelope(), "run_config": run})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        {"code": 0, "data": {"result_list": [{"content": "Synthetic runbook"}]}},
        {"code": 0, "data": {"result_list": []}},
        {"code": 401, "message": "synthetic failure"},
        {"code": False, "data": {"result_list": []}},
        {"message": "not a search result"},
    ],
)
async def test_knowledge_search_is_readonly_bounded_and_current(monkeypatch, result):
    import json
    import httpx
    from veadk.cloud.harness_app import studio_resources as resources

    requests = []
    client_type = httpx.AsyncClient

    def receive(request):
        requests.append(request)
        assert request.method == "POST"
        assert request.url.path == "/api/knowledge/collection/search_knowledge"
        assert request.url.host == "api-knowledgebase.mlp.cn-beijing.volces.com"
        assert "X-Session-Id" not in request.headers
        assert json.loads(request.content) == {
            "name": "incident_notes",
            "resource_id": "selected-resource",
            "project": "selected-project",
            "query": "Investigate latency",
            "limit": 5,
        }
        return httpx.Response(200, json=result)

    def client(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        assert all(v > 0 for v in kwargs["timeout"].as_dict().values())
        return client_type(**kwargs, transport=httpx.MockTransport(receive))

    monkeypatch.setattr(resources.httpx, "AsyncClient", client)
    monkeypatch.setenv("DATABASE_VIKING_API_KEY", "synthetic")
    scope = object()
    ctx = SimpleNamespace(
        _invocation_context=SimpleNamespace(
            agent=SimpleNamespace(_studio_resource_scope=scope)
        )
    )
    tool = resources.StudioKnowledgeTool(
        resources.KnowledgebaseResource(
            name="Runbook",
            index="incident_notes",
            resource_id="selected-resource",
            project="selected-project",
            region="cn-beijing",
            provider="volcengine",
        ),
        scope,
    )
    if type(result.get("code")) is int and result["code"] == 0:
        answer = await tool.run_async(
            args={"query": "Investigate latency"}, tool_context=ctx
        )
        assert answer["data"] == result["data"]
        assert answer["status"] == (
            "queried" if result["data"]["result_list"] else "queried_empty"
        )
    else:
        with pytest.raises(ValueError, match="no absence conclusion"):
            await tool.run_async(
                args={"query": "Investigate latency"}, tool_context=ctx
            )
    assert len(requests) == 1
    ctx._invocation_context.agent._studio_resource_scope = object()
    with pytest.raises(ValueError, match="current"):
        await tool.run_async(args={"query": "Investigate latency"}, tool_context=ctx)
    assert len(requests) == 1


def test_skill_environment_cannot_redirect_credentials():
    from veadk.cloud.harness_app.studio_resources import RemoteSkill

    body = dict(
        source="skill_space",
        space_id="space",
        skill_id="skill",
        version="v1",
        name="runbook",
        path="skills/runbook",
        bucket_name="fixture",
    )
    for host in (
        "untrusted.example",
        "open.volcengineapi.com@untrusted.example",
        "http://open.volcengineapi.com",
    ):
        with pytest.raises(ValidationError):
            RemoteSkill(**body, environment={"AGENTKIT_SKILL_HOST": host})
