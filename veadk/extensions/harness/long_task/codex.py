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

"""Connect actual Codex Responses sends to the standalone task authority."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import os
from pathlib import Path
import sys
import time

from veadk.runtime.codex.model_provider import CodexModelRoute

from .plugin import _fingerprint


def sender_id(invocation_id, agent_name):
    return "veadk-codex-" + _fingerprint([invocation_id, agent_name])


class LongTaskCodexRoute:
    """One authenticated invocation; no shared credentials or warm process."""

    def __init__(self, plugin, context, agent_name, route):
        if route.transport != "direct":
            raise ValueError(
                "Codex long-task enforcement requires model_transport='direct' "
                "and a Responses endpoint; the chat shim is not supported"
            )
        try:
            from long_task_adapters.codex_responses import (
                CodexResponsesGateway,
                GatewayLimits,
            )
            from long_task_core.codex_task_host import CodexTaskHost
        except ImportError:
            raise RuntimeError(
                "Install the standalone core wheel with CodexResponsesGateway support"
            ) from None
        self.plugin = plugin
        self.binding = plugin._ensure_binding(context)
        self.sender_id = sender_id(context.invocation_id, agent_name)
        host = CodexTaskHost(
            plugin.store,
            self.binding.identity,
            self.binding.task.task_id,
            self.sender_id,
        )
        if plugin.config.codex_recovery_directory is not None:
            from long_task_adapters.codex_abandoned import recover_abandoned_models

            recover_abandoned_models(host, plugin.config.codex_recovery_directory)
        task = plugin.check_pending(self.binding)
        if time.time() >= min(
            task.spec.deadline_at, task.spec.authorization_expires_at
        ):
            raise plugin.core.ContractError(plugin.core.ErrorCode.DEADLINE)
        if (
            task.used.model_calls + task.reserved.model_calls
            >= task.spec.budget.model_calls
        ):
            # A new turn cannot send even one request. Reject before starting
            # a gateway, workspace or Codex process. This is only an early
            # check; atomic admission still runs on every physical send.
            raise plugin.core.ContractError(plugin.core.ErrorCode.BUDGET)
        config = plugin.config
        provider = route.provider_config
        headers = {"Authorization": "Bearer " + route.env[provider["env_key"]]}
        headers.update(provider.get("http_headers", {}))
        headers.update(
            {
                name: route.env[key]
                for name, key in provider.get("env_http_headers", {}).items()
            }
        )
        # Preserve the legacy conservative reservation policy across upgrades.
        # Each physical request settles its provider usage; unknown stays unknown.
        self.gateway = CodexResponsesGateway(
            host,
            provider["base_url"].rstrip("/") + "/responses",
            target="host-bound",
            upstream_headers=headers,
            admission_guard=self._admit,
            recovery_directory=config.codex_recovery_directory,
            limits=GatewayLimits(
                max_output_tokens=config.max_output_tokens,
                connect_seconds=min(5, config.request_timeout_seconds),
                first_byte_seconds=config.idle_timeout_seconds,
                idle_seconds=config.idle_timeout_seconds,
                total_seconds=config.request_timeout_seconds,
            ),
        )
        plugin._codex_gateways.add(self)
        self._close_task = None

    def _admit(self):
        task = self.plugin.check_pending(self.binding)
        return task.execution_epoch, task.control_revision

    def start(self):
        self.gateway.start()
        provider = self.gateway.provider_config()
        # The runtime's existing shell policy excludes this entire prefix.
        variable = "VEADK_CODEX_LONG_TASK_TOKEN"
        provider["env_http_headers"] = {"X-C1-Gateway-Token": variable}
        return CodexModelRoute(
            transport="direct",
            provider_id="veadk_long_task",
            provider_config=provider,
            env={variable: self.gateway.token},
        )

    def sdk_config(self, config):
        """Keep SDK stdio semantics while owning background Git descendants."""
        from codex_cli_bin import bundled_codex_path, bundled_path_dir
        from veadk.runtime.codex import process_launcher

        if os.name != "posix" or config.launch_args_override is not None:
            raise ValueError("Codex long-task process cleanup requires a POSIX launch")
        binary = Path(config.codex_bin or bundled_codex_path()).resolve(strict=True)
        args = [str(binary)]
        for item in config.config_overrides:
            args.extend(["--config", item])
        args.extend(["app-server", "--listen", "stdio://"])
        env = dict(config.env or {})
        path_dir = bundled_path_dir() if config.codex_bin is None else None
        if path_dir is not None:
            env["PATH"] = (
                str(path_dir)
                + os.pathsep
                + env.get("PATH", os.environ.get("PATH", os.defpath))
            )
        return replace(
            config,
            env=env,
            launch_args_override=(
                sys.executable,
                "-I",
                "-B",
                process_launcher.__file__,
                *args,
            ),
        )

    async def close(self):
        if self._close_task is None:
            self._close_task = asyncio.create_task(
                asyncio.to_thread(self.gateway.close)
            )

            def finished(task):
                # Retain the authority if cleanup is unknown; a closing caller
                # must not invalidate a late transport's durable settlement.
                if (
                    not task.cancelled()
                    and task.exception() is None
                    and task.result() == 0
                ):
                    self.plugin._codex_gateways.discard(self)
                    if self.plugin._close_requested:
                        self.plugin.close_store()

            self._close_task.add_done_callback(finished)
        unresolved = await asyncio.shield(self._close_task)
        if unresolved:
            raise RuntimeError("Codex long-task transport cleanup is unconfirmed")
