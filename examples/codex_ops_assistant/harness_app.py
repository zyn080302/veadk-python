"""Controlled AI OPS entry for the Studio single-agent Harness contract.

Run from the repository root with:
    uvicorn examples.codex_ops_assistant.harness_app:create_app --factory

Configure MODEL_AGENT_NAME, MODEL_AGENT_API_BASE and MODEL_AGENT_API_KEY in the
process environment. Studio can replace the model and MCP catalog each turn.
Local development uses SQLite. Deployments select PostgreSQL with an isolated
schema through SHORT_TERM_MEMORY_TYPE and AIOPS_DATABASE_POSTGRESQL_* (or legacy
DATABASE_POSTGRESQL_*) configuration. AIOPS_OTEL_SERVICE_NAME sets the standard
OTel and public VeADK APM service names before dependency initialization.
AIOPS_OTEL_RESOURCE_ATTRIBUTES merges standard comma-separated key=value
attributes, preserving platform keys except explicit dedicated overrides.
Values may use percent encoding. Empty, malformed or duplicate entries are
rejected without displaying their contents. Authentication is unchanged.
"""

import os
import re
from contextlib import asynccontextmanager
from urllib.parse import unquote


def configure_telemetry_environment() -> None:
    """Apply business aliases atomically before settings or tracers initialize."""
    pending = {}
    service = os.getenv("AIOPS_OTEL_SERVICE_NAME")
    attributes = os.getenv("AIOPS_OTEL_RESOURCE_ATTRIBUTES")
    if service is None and attributes is None:
        return
    if service is not None:
        if (
            not service.strip()
            or len(service) > 256
            or any(ord(c) < 32 or ord(c) == 127 for c in service)
        ):
            raise ValueError("Invalid AI OPS telemetry service name configuration")
        pending["OTEL_SERVICE_NAME"] = service
        # The installed public exporter also reads its own service-name setting.
        pending["OBSERVABILITY_OPENTELEMETRY_APMPLUS_SERVICE_NAME"] = service
    if attributes is not None:

        def parse(value: str, allow_empty: bool = False) -> dict[str, str]:
            if not value and allow_empty:
                return {}
            if not value or len(value.encode("utf-8")) > 8192:
                raise ValueError("Invalid AI OPS telemetry resource configuration")
            entries = value.split(",")
            if len(entries) > 128:
                raise ValueError("Invalid AI OPS telemetry resource configuration")
            result = {}
            for entry in entries:
                key, separator, raw = entry.strip().partition("=")
                decoded = unquote(raw)
                if (
                    not separator
                    or not re.fullmatch(r"[A-Za-z0-9_.-]+", key)
                    or key in result
                    or not raw
                    or any(ord(c) < 32 or ord(c) == 127 for c in decoded)
                ):
                    raise ValueError("Invalid AI OPS telemetry resource configuration")
                result[key] = raw
            return result

        merged = parse(os.getenv("OTEL_RESOURCE_ATTRIBUTES", ""), allow_empty=True)
        merged.update(parse(attributes))
        combined = ",".join(key + "=" + value for key, value in merged.items())
        parse(combined)
        pending["OTEL_RESOURCE_ATTRIBUTES"] = combined
    os.environ.update(pending)


# Settings and exporters cache configuration during import/initialization.
configure_telemetry_environment()

from fastapi import FastAPI  # noqa: E402
from google.genai import types  # noqa: E402

from veadk import Agent  # noqa: E402
from veadk.runtime.codex import CodexRuntimeConfig  # noqa: E402

from examples.codex_ops_assistant.delivery import (  # noqa: E402
    answer_on_error,
    record_tool_call,
    record_tool_result,
    review_answer,
)
from examples.codex_ops_assistant.incident_report import prepare_report  # noqa: E402
from examples.codex_ops_assistant.session_storage import (  # noqa: E402
    create_memory,
    storage_lifespan,
)

INSTRUCTION = """You are an AI OPS assistant. Investigate only the authorized
service, environment and time window using the tools available this turn.
Separate observations, hypotheses and specific missing evidence. Information
not supplied, not queried, or unavailable after a failed query is not evidence
of absence. Correlation does not establish a root cause. Do not invent facts,
tool execution, fixes or validation results. For every missing source, preserve
its evidence status explicitly: not provided, not queried, query failed, or
successfully queried with no matches. Do not shorten missing data into "no
records" or infer that collection was enabled or a search was performed.
An ambiguous statement about missing data remains a data gap unless the user or
an authorized tool confirms a successful search and its scope. Keep that status
in follow-up answers too; a previous assistant's wording is not new evidence.
Attribute facts supplied in the question to the user. If no tool has run, do
not imply that collection or a search took place. Describe an unavailable source
as "not provided in this conversation" ("本轮未提供，尚未查询"), not "not
collected" ("未采集到") or "no records" ("无记录"). A tool's actual result is
needed to distinguish collection failure, an empty query, and missing input.
An operation occurring in the same window is a candidate explanation; without
its execution profile, neither its CPU intensity nor its likelihood is known.
Preserve the precision and scope of every source statement. A value before a
change is only the reported earlier value: it is not a normal, daily, historical
baseline, average or usual range unless the source explicitly establishes that
statistic. Events mentioned within one reporting window are only co-occurring
within that window; their exact order, duration, start/end alignment and extent
of overlap remain unknown without those bounds. Do not introduce stronger
quantifiers, completeness, synchronization or comparative likelihood in a
summary. In follow-ups, recheck each factual modifier against the original user
statement or returned evidence, not the previous assistant's phrasing. Keep
these facts concise; avoid repeating the same uncertainty in multiple sections.
Answer what the evidence supports and describe the remaining uncertainty in
terms of the user's question. Respond in the user's language.
"""


def build_agent() -> Agent:
    """Keep Codex as the only loop, with capabilities provided by ADK/MCP."""
    from veadk.extensions.aiops import AIOpsExtension, AgentConfig
    from agentkit_aiops.runtime.v11_policy import AIOpsAgent, enforce_before_tool

    agent = AIOpsAgent(
        name="aiops",
        runtime="codex",
        instruction=INSTRUCTION,
        model_name=os.environ["MODEL_AGENT_NAME"],
        model_api_base=os.environ["MODEL_AGENT_API_BASE"],
        model_api_key=os.environ["MODEL_AGENT_API_KEY"],
        model_api_key_name="",
        generate_content_config=types.GenerateContentConfig(max_output_tokens=4096),
        tools=[],
        aiops_report_format="incident-report",
        before_model_callback=prepare_report,
        after_model_callback=review_answer,
        on_model_error_callback=answer_on_error,
        before_tool_callback=record_tool_call,
        after_tool_callback=record_tool_result,
        codex_runtime_config=CodexRuntimeConfig(
            # The native rollout contains the pre-review draft. Reconstruct
            # each turn from ADK's reviewed history instead of resuming it.
            thread_mode="ephemeral",
            native_tools_enabled=False,
            approval_mode="deny_all",
            model_transport="direct",
            turn_timeout_seconds=1800,
            finalization_reserve_seconds=300,
            delivery_timeout_seconds=120,
            tool_timeout_seconds=30,
            max_tool_iterations=32,
        ),
    )
    agent = AIOpsExtension(
        AgentConfig(
            name="aiops",
            instruction_source="harness_config",
            exploration_seconds=1500,
            invocation_seconds=1800,
            thinking_mode="disabled",
            studio_enabled=False,
            sidecar_enabled=False,
        )
    ).apply(agent)
    agent.before_tool_callback = [enforce_before_tool, *agent.before_tool_callback]
    return agent


def create_app():
    """Create the public Harness endpoints and configured persistent store."""
    from veadk.cloud.harness_app.app import HarnessApp
    from agentkit_aiops.runtime.harness_protocol import protocol_adapter

    memory, schema = create_memory()
    harness = HarnessApp(
        build_agent(),
        memory,
        harness_name="aiops",
        max_llm_calls=32,
        protocol_adapter=protocol_adapter(),
    ).app

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with storage_lifespan(memory, schema):
            async with harness.router.lifespan_context(harness):
                yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/", harness)
    return app
