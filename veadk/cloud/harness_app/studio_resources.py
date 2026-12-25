"""Read-only, request-owned resources from Studio's resolved envelope."""

import asyncio
import json
import os
import re
import sys
import tempfile
from typing import Literal

import httpx
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.skill_toolset import SkillToolset
from google.genai import types
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)


class ResourceModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class SkillSnapshot(ResourceModel):
    name: str = Field(min_length=1, max_length=64)
    description: str = Field(min_length=1, max_length=1024)
    instructions: str = Field(min_length=1, max_length=262144, repr=False)
    references: dict[str, str] = Field(default_factory=dict, repr=False)
    assets: dict[str, str] = Field(default_factory=dict, repr=False)
    scripts: dict[str, str] = Field(default_factory=dict, repr=False)

    @model_validator(mode="after")
    def bounded_resources(self):
        if len(self.model_dump_json().encode()) > 2 * 1024 * 1024:
            raise ValueError("Skill snapshot exceeds size limit")
        for paths in (self.references, self.assets, self.scripts):
            if len(paths) > 128 or any(
                p.startswith(("/", "\\"))
                or "\\" in p
                or any(s in {"", ".", ".."} for s in p.split("/"))
                for p in paths
            ):
                raise ValueError("Invalid Skill resource paths")
        return self


class KnowledgebaseResource(ResourceModel):
    name: str = Field(min_length=1, max_length=256)
    index: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,127}$")
    resource_id: str = Field(min_length=1, max_length=256)
    project: str = Field(min_length=1, max_length=128)
    provider: Literal["volcengine", "byteplus"]
    region: str = Field(pattern=r"^[a-z]{2}-[a-z0-9-]{1,40}$")


class RemoteSkill(ResourceModel):
    source: Literal["skill_space", "find_skill"] = "skill_space"
    space_id: str = ""
    skill_id: str = ""
    version: str = ""
    name: str = ""
    description: str = ""
    path: str = ""
    bucket_name: str = ""
    slug: str = ""
    environment: dict[str, SecretStr] = Field(default_factory=dict, repr=False)

    @field_validator("environment")
    @classmethod
    def allowed_environment(cls, value):
        if value.keys() - {
            "VOLCENGINE_ACCESS_KEY",
            "VOLCENGINE_SECRET_KEY",
            "VOLCENGINE_SESSION_TOKEN",
            "CLOUD_PROVIDER",
            "AGENTKIT_TOOL_REGION",
            "AGENTKIT_PROJECT_NAME",
            "AGENTKIT_SKILL_HOST",
        }:
            raise ValueError("Unsupported resource environment")
        host = value.get("AGENTKIT_SKILL_HOST")
        if host is not None and not re.fullmatch(
            r"agentkit\.[a-z]{2}-[a-z0-9-]{1,40}\.(?:volcengineapi|byteplusapi)\.com",
            host.get_secret_value(),
        ):
            raise ValueError("Unsupported Skill service host")
        return value

    @model_validator(mode="after")
    def validate_selection(self):
        if self.source == "find_skill":
            if (
                self.environment
                or not self.slug
                or any(part in {"", ".", ".."} for part in self.slug.split("/"))
                or any(c in self.slug for c in "\\%?#:")
            ):
                raise ValueError("Invalid public Skill reference")
        elif not all(
            (
                self.space_id,
                self.skill_id,
                self.version,
                self.name,
                self.path,
                self.bucket_name,
            )
        ):
            raise ValueError("Incomplete selected Skill version")
        return self


class StudioResources(ResourceModel):
    knowledgebase: KnowledgebaseResource | None = None
    skills: list[RemoteSkill] = Field(default_factory=list, max_length=32, repr=False)


class _CurrentResourceTool(BaseTool):
    def check_current(self, tool_context):
        agent = tool_context._invocation_context.agent
        if getattr(agent, "_studio_resource_scope", None) is not self.scope:
            raise ValueError("Resource is not authorized in the current turn")


class StudioSkillTool(_CurrentResourceTool):
    def __init__(self, tool, scope):
        super().__init__(name=tool.name, description=tool.description)
        self.tool, self.scope = tool, scope

    def _get_declaration(self):
        return self.tool._get_declaration()

    async def process_llm_request(self, *, tool_context, llm_request):
        self.check_current(tool_context)
        await self.tool.process_llm_request(
            tool_context=tool_context, llm_request=llm_request
        )
        # Keep the guarded executor, including when ADK registers itself.
        llm_request.tools_dict[self.name] = self

    async def run_async(self, *, args, tool_context):
        self.check_current(tool_context)
        return await self.tool.run_async(args=args, tool_context=tool_context)


class StudioSkillToolset(SkillToolset):
    def __init__(self, skills, scope, *, prefix="studio"):
        super().__init__(
            skills=skills,
            tool_name_prefix=prefix,
            tool_filter=["list_skills", "load_skill", "load_skill_resource"],
        )
        self.scope = scope

    async def get_tools_with_prefix(self, readonly_context=None):
        return [
            StudioSkillTool(t, self.scope)
            for t in await super().get_tools_with_prefix(readonly_context)
        ]


def snapshot_tools(snapshots, scope):
    from google.adk.skills.models import Frontmatter, Resources, Script, Skill

    if not snapshots:
        return []
    return [
        StudioSkillToolset(
            [
                Skill(
                    frontmatter=Frontmatter(name=s.name, description=s.description),
                    instructions=s.instructions,
                    resources=Resources(
                        references=dict(s.references),
                        assets=dict(s.assets),
                        scripts={
                            name: Script(src=text) for name, text in s.scripts.items()
                        },
                    ),
                )
                for s in snapshots
            ],
            scope,
        )
    ]


class StudioKnowledgeTool(_CurrentResourceTool):
    """Search the selected collection without a management/create precheck."""

    def __init__(self, resource, scope):
        super().__init__(
            name="load_knowledgebase",
            description="Search the currently selected knowledge base.",
        )
        self.resource, self.scope = resource, scope

    def _get_declaration(self):
        return types.FunctionDeclaration(
            name=self.name,
            description=self.description,
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "minLength": 1, "maxLength": 8192}
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        )

    async def run_async(self, *, args, tool_context):
        self.check_current(tool_context)
        if (
            set(args) != {"query"}
            or not isinstance(args["query"], str)
            or not 0 < len(args["query"]) <= 8192
        ):
            raise ValueError("Invalid knowledgebase query")
        resource = self.resource
        suffix = "bytepluses.com" if resource.provider == "byteplus" else "volces.com"
        host = f"api-knowledgebase.mlp.{resource.region}.{suffix}"
        path = "/api/knowledge/collection/search_knowledge"
        body = {
            "name": resource.index,
            "resource_id": resource.resource_id,
            "project": resource.project,
            "query": args["query"],
            "limit": 5,
        }
        headers = {"Content-Type": "application/json"}
        content = json.dumps(body)
        api_key = os.getenv("DATABASE_VIKING_API_KEY", "")
        if api_key:
            headers["Authorization"] = "Bearer " + api_key
        else:
            from volcengine.auth.SignerV4 import SignerV4
            from volcengine.base.Request import Request
            from volcengine.Credentials import Credentials

            prefix = "BYTEPLUS" if resource.provider == "byteplus" else "VOLCENGINE"
            ak, sk = (
                os.getenv(prefix + suffix, "")
                for suffix in ("_ACCESS_KEY", "_SECRET_KEY")
            )
            if not ak or not sk:
                raise ValueError("Knowledgebase credentials are unavailable")
            request = Request()
            request.set_method("POST")
            request.set_shema("https")
            request.set_path(path)
            request.set_headers({**headers, "Host": host})
            request.set_body(content)
            SignerV4.sign(
                request,
                Credentials(
                    ak,
                    sk,
                    "air",
                    resource.region,
                    os.getenv(prefix + "_SESSION_TOKEN", ""),
                ),
            )
            headers = request.headers
        try:
            async with asyncio.timeout(30):
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(10, connect=5),
                    trust_env=False,
                    follow_redirects=False,
                ) as client:
                    async with client.stream(
                        "POST",
                        "https://" + host + path,
                        content=content,
                        headers=headers,
                    ) as response:
                        if response.status_code != 200:
                            raise ValueError("Knowledgebase query failed")
                        raw = bytearray()
                        async for chunk in response.aiter_bytes():
                            raw.extend(chunk)
                            if len(raw) > 2 * 1024 * 1024:
                                raise ValueError("Knowledgebase result exceeds limit")
            result = json.loads(raw)
            if (
                not isinstance(result, dict)
                or type(result.get("code")) is not int
                or result["code"] != 0
                or not isinstance(result.get("data"), dict)
                or not isinstance(result["data"].get("result_list"), list)
            ):
                raise ValueError("Knowledgebase query failed")
            return {
                "status": "queried"
                if result["data"]["result_list"]
                else "queried_empty",
                "data": result["data"],
            }
        except (httpx.HTTPError, TimeoutError, ValueError):
            raise ValueError(
                "Knowledgebase query failed; no absence conclusion"
            ) from None


async def prepare_remote_skills(agent, resources, *, reject_scripts=False):
    """Run the existing materializer with isolated credentials and a hard cutoff."""
    if not resources.skills:
        return
    from google.adk.skills.models import Skill

    payload = [
        {
            **s.model_dump(exclude={"environment"}),
            "environment": {k: v.get_secret_value() for k, v in s.environment.items()},
        }
        for s in resources.skills
    ]
    with tempfile.TemporaryDirectory(prefix="studio-skills-") as directory:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-m",
            "veadk.cloud.harness_app.studio_resource_worker",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            cwd=directory,
            env={
                "PATH": os.defpath,
                "HOME": directory,
                "LANG": "C.UTF-8",
                "PYTHON_DOTENV_DISABLED": "1",
                "OTEL_SDK_DISABLED": "true",
                "LITELLM_LOCAL_MODEL_COST_MAP": "True",
            },
        )
        try:
            async with asyncio.timeout(60):
                process.stdin.write(json.dumps(payload).encode())
                await process.stdin.drain()
                process.stdin.close()
                output = bytearray()
                while chunk := await process.stdout.read(65536):
                    output.extend(chunk)
                    if len(output) > 8 * 1024 * 1024:
                        raise ValueError("Selected Skill resources exceed limit")
                await process.wait()
            if process.returncode:
                raise ValueError("Selected Skill resources could not be loaded")
            skills = [Skill.model_validate(s) for s in json.loads(output)]
            if reject_scripts and any(skill.resources.scripts for skill in skills):
                raise ValueError("Skill scripts are unsupported")
            agent.tools.append(
                StudioSkillToolset(skills, agent._studio_resource_scope, prefix="")
            )
        finally:
            if process.returncode is None:
                process.kill()
                await asyncio.wait_for(process.wait(), 3)
