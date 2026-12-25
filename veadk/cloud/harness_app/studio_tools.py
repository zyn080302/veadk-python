"""Request-scoped Studio tools using ADK's long-running result handoff.

The BFF executes these tools. This adapter only validates the declaration and
arguments, emits the normal pending call, and waits for its function response.
It never accepts an executor URL, credentials, or executable code.
"""

import json
from typing import Any, Literal

from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types
from jsonschema import Draft202012Validator, SchemaError
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator


class StudioToolDeclaration(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    name: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
    description: str = Field(min_length=1, max_length=4096)
    input_schema: dict[str, JsonValue] = Field(repr=False)
    executor_revision: str = Field(min_length=1, max_length=128)
    # Executor-side metadata; the BFF owns execution and its finite deadline.
    timeout_ms: int | None = Field(default=None, gt=0)
    idempotent: bool = False
    risk_level: Literal["low", "medium", "high"] = "low"
    long_running: Literal[True] | None = None

    @model_validator(mode="after")
    def validate_schema(self):
        schema = self.input_schema
        if len(json.dumps(schema).encode()) > 65536 or schema.get("type") != "object":
            raise ValueError("Studio tool schema must be a bounded object schema")
        stack: list[Any] = [schema]
        while stack:
            value = stack.pop()
            if isinstance(value, dict):
                # Resolving schemas must never initiate network or file I/O.
                for key in ("$ref", "$dynamicRef", "$recursiveRef"):
                    if key in value and (
                        not isinstance(value[key], str)
                        or not value[key].startswith("#")
                    ):
                        raise ValueError("Studio tool schema references must be local")
                if "$id" in value:
                    raise ValueError(
                        "Studio tool schemas cannot change resolution scope"
                    )
                stack.extend(value.values())
            elif isinstance(value, list):
                stack.extend(value)
        try:
            Draft202012Validator.check_schema(schema)
        except SchemaError:
            raise ValueError("Invalid Studio tool input schema") from None
        return self


class StudioDeferredTool(BaseTool):
    """Let the existing Studio execution loop return the actual tool result."""

    def __init__(self, declaration: StudioToolDeclaration):
        super().__init__(
            name=declaration.name,
            description=declaration.description,
            is_long_running=True,
        )
        self._declaration = declaration.model_copy(deep=True)
        self._validator = Draft202012Validator(self._declaration.input_schema)

    def _get_declaration(self) -> types.FunctionDeclaration:
        return types.FunctionDeclaration(
            name=self.name,
            description=self.description,
            parameters_json_schema=self._declaration.input_schema,
        )

    async def run_async(
        self, *, args: dict[str, Any], tool_context: ToolContext
    ) -> None:
        if not self._validator.is_valid(args):
            raise ValueError("Invalid Studio tool arguments")
        # None on a long-running ADK tool means pending, never tool success.
        return None
