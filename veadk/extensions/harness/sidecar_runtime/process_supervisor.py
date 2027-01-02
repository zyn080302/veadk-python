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

"""Public local IPC client; no dependency on the private service or Harness SDK."""

from __future__ import annotations

import json
import math
import os
import socket
import stat
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_MAX_MESSAGE = 65536


class ProcessSupervisorConfig(BaseModel):
    """Opt-in service capabilities, with no embedded environment values."""

    model_config = ConfigDict(extra="forbid", strict=True, validate_default=True)
    enabled: bool = False
    max_registrations: int = Field(default=32, ge=1, le=128)
    allowed_env_names: list[str] = Field(
        default_factory=lambda: ["HOME", "LANG", "PATH", "TMPDIR"]
    )
    state_directory: str | None = None
    reconnectable_processes: bool = False

    @model_validator(mode="after")
    def validate_state_directory(self):
        if self.state_directory is not None and (
            not self.enabled
            or not os.path.isabs(self.state_directory)
            or "\0" in self.state_directory
        ):
            raise ValueError("invalid process state directory")
        if self.reconnectable_processes and self.state_directory is None:
            raise ValueError("process reconnection requires a durable registry")
        return self

    def runtime_payload(self) -> dict[str, Any]:
        # Older services reject unknown fields. Send opt-in capabilities only
        # when enabled, including when False was explicitly supplied.
        return self.model_dump(
            exclude_none=True,
            exclude=set()
            if self.reconnectable_processes
            else {"reconnectable_processes"},
        )

    @field_validator("allowed_env_names")
    @classmethod
    def validate_names(cls, value: list[str]) -> list[str]:
        import re

        if len(value) > 64 or any(
            not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", name) for name in value
        ):
            raise ValueError("invalid environment names")
        return sorted(set(value))


class ProcessControlError(RuntimeError):
    """Fixed local error code; never includes command or environment material."""


class ProcessControlUnknown(ProcessControlError):
    """A request may have executed. Query its original ID instead of replaying."""


class ProcessSupervisorClient:
    """Bounded same-user IPC for registration, inspection, heartbeat and stop."""

    def __init__(self, socket_path: str, *, timeout_seconds: float = 3.0):
        if not isinstance(socket_path, str) or not os.path.isabs(socket_path):
            raise ValueError("an absolute control socket path is required")
        if (
            type(timeout_seconds) not in (int, float)
            or not math.isfinite(timeout_seconds)
            or not 0 < timeout_seconds <= 30
        ):
            raise ValueError("control timeout must be finite and within 0..30 seconds")
        self._socket_path = socket_path
        self._timeout = float(timeout_seconds)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, **kwargs: Any):
        values = os.environ if env is None else env
        path = values.get("HARNESS_PROCESS_SUPERVISOR_SOCKET")
        if not path:
            raise ProcessControlError("process_supervisor_unavailable")
        return cls(path, **kwargs)

    def register(self, spec: Mapping[str, Any]) -> dict[str, Any]:
        return self._request("register", spec=dict(spec))

    def status(self, process_id: str) -> dict[str, Any]:
        return self._request("status", process_id=process_id)

    def heartbeat(
        self, process_id: str, *, generation: int, pid: int
    ) -> dict[str, Any]:
        return self._request(
            "heartbeat", process_id=process_id, generation=generation, pid=pid
        )

    def unregister(self, process_id: str) -> dict[str, Any]:
        return self._request("unregister", process_id=process_id)

    def _request(self, action: str, **values: Any) -> dict[str, Any]:
        try:
            body = (
                json.dumps(
                    {"version": 1, "action": action, **values}, allow_nan=False
                ).encode()
                + b"\n"
            )
        except (TypeError, ValueError):
            raise ProcessControlError("invalid_control_request") from None
        if len(body) > _MAX_MESSAGE:
            raise ProcessControlError("control_request_too_large")
        deadline = time.monotonic() + self._timeout
        sent = False
        try:
            info = Path(self._socket_path).lstat()
            if (
                not stat.S_ISSOCK(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
            ):
                raise ProcessControlError("unsafe_control_socket")
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(max(0.001, deadline - time.monotonic()))
                connection.connect(self._socket_path)
                sent = True
                connection.sendall(body)
                data = bytearray()
                while not data.endswith(b"\n"):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError
                    connection.settimeout(remaining)
                    part = connection.recv(min(4096, _MAX_MESSAGE + 1 - len(data)))
                    if not part or len(data) + len(part) > _MAX_MESSAGE:
                        raise ProcessControlUnknown("invalid_control_response")
                    data.extend(part)
            reply = json.loads(data)
            if not isinstance(reply, dict) or type(reply.get("ok")) is not bool:
                raise ProcessControlUnknown("invalid_control_response")
            if not reply["ok"]:
                # A remote exception is not trusted text for user logs.
                raise ProcessControlError("control_request_rejected")
            result = reply.get("process")
            if not isinstance(result, dict) or not isinstance(result.get("state"), str):
                raise ProcessControlUnknown("invalid_control_response")
            return result
        except ProcessControlError:
            raise
        except (OSError, ValueError, RecursionError):
            error = ProcessControlUnknown if sent else ProcessControlError
            raise error(
                "control_result_unknown" if sent else "control_unavailable"
            ) from None
