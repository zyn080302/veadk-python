# VeADK Harness Extension 使用指南

[English](README.md)

VeADK Harness 是面向工具型 VeADK Agent 的轻量扩展。它在 Agent 调用链路外增加运行时治理能力，不要求你重写 Agent、模型或工具实现。

当你的 Agent 会处理大工具结果、多步长任务，或者最终回答必须基于工具证据时，可以使用 Harness。

## 安装

```bash
pip install "veadk-python[harness]"
```

Harness Extension 随 VeADK 内置。`harness` extra 会安装可选依赖，例如进程内 Headroom 压缩 provider。如果只使用默认 `builtin` provider，不需要额外服务。

## 快速接入

创建 `Runner` 时挂载 Harness plugins：

```python
from veadk import Agent, Runner
from veadk.extensions.harness.plugins import build_harness_plugins


agent = Agent(
    name="research_agent",
    instruction="Answer with evidence from tool results.",
)

runner = Runner(
    agent=agent,
    app_name="research_app",
    plugins=build_harness_plugins(
        components=[
            "invocation_context",
            "compactor",
            "response_verification",
        ],
    ),
)
```

如果你想先做最小验证，可以只启用压缩：

```python
plugins = build_harness_plugins(components=["compactor"])
```

## 组件

| Component | Plugin | 能力 |
| --- | --- | --- |
| `invocation_context` | `HarnessInvocationContextPlugin` | 模型调用前注入任务锚点、近期上下文和工具使用约束。 |
| `compactor` | `HarnessCompressPlugin` | 压缩过大的工具结果和旧 function response。 |
| `response_verification` | `HarnessResponseVerificationPlugin` | 记录 tool receipt，并检查最终回答是否有证据支撑。 |
| `long_run_control` | `HarnessLongRunControlPlugin` | 当运行接近模型调用预算时，注入面向收敛的引导。 |

## 核心概念

| 概念 | 含义 |
| --- | --- |
| Harness module | 可直接 import 和测试的独立原子能力。 |
| Harness plugin | 把原子能力接入 VeADK 生命周期回调的运行时包装。 |
| Invocation context block | 模型调用前注入的精简上下文块。 |
| Tool receipt | 工具调用的简短记录，包括状态和关键证据。 |
| Compaction report | 描述上下文或工具结果压缩效果的指标。 |
| Verification report | 描述最终回答是否有证据支撑的校验结果。 |

## 源码结构

| 路径 | 作用 |
| --- | --- |
| `veadk/extensions/harness/extension.py` | 从代码创建 Harness plugins 的 facade。 |
| `veadk/extensions/harness/env.py` | 从环境变量组装 plugins。 |
| `veadk/extensions/harness/schemas.py` | 公共 Pydantic 模型，例如 `ToolReceipt`、`CompactionReport`、`VerificationReport`。 |
| `veadk/extensions/harness/modules/invocation_context/` | 调用上下文构造原子模块。 |
| `veadk/extensions/harness/modules/tool_result_compactor/` | 工具结果压缩原子模块，以及 builtin / Headroom providers。 |
| `veadk/extensions/harness/modules/final_response_verifier/` | 最终回答校验原子模块。 |
| `veadk/extensions/harness/plugins/entrypoints.py` | 对外 plugin 入口。 |
| `veadk/extensions/harness/plugins/builder/` | 共享 store 的 plugin bundle 组装逻辑。 |
| `veadk/extensions/harness/plugins/invocation_context/` | 调用上下文回调 plugin。 |
| `veadk/extensions/harness/plugins/compactor/` | 工具结果和上下文压缩回调 plugin。 |
| `veadk/extensions/harness/plugins/response_verification/` | Receipt 记录和最终回答校验回调 plugin。 |
| `veadk/extensions/harness/plugins/long_run_control/` | 长任务收敛引导回调 plugin。 |
| `veadk/extensions/harness/plugins/_shared/` | 多个 plugin 共享的内部回调工具。 |
| `veadk/extensions/harness/stores/` | Store 协议，以及内存 / JSONL 实现。 |

## 运行链路

```text
用户消息
  -> invocation_context 构造并注入精简上下文块
  -> 模型调用
  -> 工具调用
  -> compactor 压缩过大的工具结果
  -> 模型基于压缩后的证据继续推理
  -> response_verification 校验最终回答证据
  -> 返回结果
```

这些 plugins 共享一个 store。上下文 plugin 记录消息，压缩 plugin 写入压缩事件，校验 plugin 读取 tool receipt，并根据配置写入 verification metadata 或阻断缺少证据的回答。

## 直接使用原子模块

你也可以不挂 plugin，直接使用原子模块。这适合单元测试、自定义运行时或局部集成验证。

```python
from veadk.extensions.harness import (
    HarnessInvocationContextBuilder,
    HarnessInvocationRef,
)


context = HarnessInvocationRef(session_id="session-1", invocation_id="run-1")
block = HarnessInvocationContextBuilder().prepare_context(
    context=context,
    user_input="Compare the tool results and explain the conclusion.",
)
print(block.header)
```

```python
from veadk.extensions.harness.modules.tool_result_compactor import ToolResultCompactor


tool_result = {
    "title": "Search results",
    "content": "important result\n" + ("raw text\n" * 2000),
}

compacted, report = ToolResultCompactor().compress_tool_result(tool_result)
print(compacted)
print(report.model_dump())
```

```python
from veadk.extensions.harness.modules.final_response_verifier import (
    FinalResponseVerifier,
)
from veadk.extensions.harness.schemas import ToolReceipt


receipts = [
    ToolReceipt(
        name="web_search",
        status="success",
        summary="The release date is 2026-05-01.",
    )
]

report = FinalResponseVerifier().verify_text(
    "The release date is 2026-05-01.",
    receipts=receipts,
)
print(report.model_dump())
```

## Runtime 配置

部署运行时可以使用环境变量：

```bash
export HARNESS_ENHANCE_ENABLED=true
export HARNESS_ENHANCE_COMPONENTS=invocation_context,compactor,response_verification
export HARNESS_COMPRESSION_PROVIDER=builtin
export HARNESS_VERIFIER_MODE=observe
```

等价 YAML：

```yaml
harness_enhance:
  enabled: true
  components: [invocation_context, compactor, response_verification]
  compression_provider: builtin
  verifier_mode: observe
```

也可以在单次请求中通过 CLI 打开：

```bash
veadk agentkit invoke \
  --harness my-agent \
  --endpoint "$HARNESS_URL" \
  --apikey "$HARNESS_KEY" \
  --enable-harness-enhance \
  --harness-components "invocation_context,compactor,response_verification" \
  "Summarize the tool results with evidence."
```

## 配置速查

| 配置 | 默认值 | 说明 |
| --- | --- | --- |
| `HARNESS_ENHANCE_ENABLED` | `false` | 是否在运行时组装 Harness plugins。 |
| `HARNESS_ENHANCE_COMPONENTS` | `invocation_context,compactor,response_verification` | 启用哪些组件。 |
| `HARNESS_COMPRESSION_PROVIDER` | `builtin` | 压缩 provider，支持 `builtin` 或 `headroom`。 |
| `HARNESS_MAX_CONTEXT_CHARS` | `24000` | 上下文压缩阈值。 |
| `HARNESS_MAX_TOOL_RESULT_CHARS` | `4000` | 工具结果压缩阈值。 |
| `HARNESS_VERIFIER_MODE` | `observe` | 校验行为，支持 `observe` 或 `block`。 |
| `HARNESS_STORE_PATH` | 未设置 | 设置后使用 JSONL event store。 |

## 压缩 Provider

默认 `builtin` provider 是通用、无额外依赖的实现。它不依赖任务 prompt、工具名称或业务特定返回 schema。对于 JSON-like 结果，它会有界遍历 mapping 和 sequence，保留代表性事实，把超长标量替换为形状信息，记录省略项数量，并在写回摘要前做基础脱敏。

压缩后的工具响应会包含类似标记：

```json
{
  "harness_compressed": true,
  "provider": "builtin",
  "summary": "...",
  "original_chars": 8033
}
```

当配置 `HARNESS_COMPRESSION_PROVIDER=headroom` 且安装了可选依赖时，Harness 会通过 Python import 懒加载 Headroom，并在当前进程内调用它。它不会启动服务。如果 Headroom 不可用或返回不合法结果，Harness 会回退到 builtin provider。

## 推荐默认值

| 配置 | 建议值 | 原因 |
| --- | --- | --- |
| `components` | `invocation_context,compactor,response_verification` | 适合工具型 Agent 的均衡默认组合。 |
| `compression_provider` | `builtin` | 稳定、无额外依赖。 |
| `max_tool_result_chars` | `4000` | 只压缩明显过大的结果，小结果保持原样。 |
| `max_context_chars` | `24000` | 给多步任务保留足够上下文，同时限制 prompt 增长。 |
| `verifier_mode` | `observe` | 先观察校验报告，再决定是否阻断回答。 |

## 如何验证效果

建议从这些信号开始：

| 信号 | 好的表现 |
| --- | --- |
| 工具结果压缩 | 大工具响应包含 `harness_compressed: true`，且 `compressed_chars < original_chars`。 |
| Prompt 大小下降 | 后续模型调用携带的原始工具上下文更少。 |
| 回答证据支撑 | 缺少证据的完成类声明能在 verification metadata 中被发现。 |
| 任务质量 | 最终回答仍正确，同时长输出任务的延迟或 token 使用下降。 |

## 常见问题

### 需要一次开启所有组件吗？

不需要。`compactor` 最容易先通过上下文大小和 token 指标验证。需要更强的上下文控制和回答可靠性时，再加入 `invocation_context` 与 `response_verification`。

### 压缩会不会丢掉关键信息？

压缩目标是保留结构化事实、标题、链接、数值、错误信息和短摘要。对于强依赖原文的任务，可以调高压缩阈值，或只在特定场景启用压缩。

### 校验会不会直接阻断回答？

默认模式是 `observe`，只记录 verification metadata，不阻断。只有确认规则适合你的应用后，再使用 `block`。

### Agent 主代码需要大改吗？

通常不需要。创建 `Runner` 时增加 `plugins=build_harness_plugins(...)` 即可；工具、模型配置和 Agent 指令可以保持原有结构。

## Codex Runtime 的本机进程守护

`codex` extra 固定使用 `openai-codex==0.180.0` 及其配套 CLI。可选的 sidecar
控制客户端通过本机 Unix socket 通信，不导入闭源 Harness SDK 或 service 包；
sidecar runtime 需独立安装。

```python
from pathlib import Path
import sys
import time
from veadk.extensions.harness.sidecar_runtime import (
    HarnessSidecarConfig, start_harness_sidecar,
)
from veadk.extensions.harness.sidecar_runtime.component_catalog import PRODUCT_COMPONENT_ORDER

config = HarnessSidecarConfig(
    fail_open=False,
    component_overrides={name: False for name in PRODUCT_COMPONENT_ORDER},
    model_proxy={"enabled": False},
    mcp_gateway={"enabled": False},
    process_supervisor={"enabled": True},
)
# 生命周期所有者必须独立于被保护的 worker 存活。
with start_harness_sidecar(config) as binding:
    control = binding.process_supervisor
    status = control.register({
        "process_id": "agent-worker-1",
        "argv": [sys.executable, str(Path("agent_worker.py").resolve())],
        "cwd": str(Path.cwd()),
        "env_names": ["PATH", "LANG"],
        "max_restarts": 2,
        "max_runtime_seconds": 900,
        "backoff_seconds": 1,
    })
    # 在此上下文保持打开期间服务业务请求。
    # 用户取消时调用 control.unregister("agent-worker-1")。
    while status["state"] in {"starting", "running", "backoff"}:
        time.sleep(0.1)
        status = control.status("agent-worker-1")
    print(status["state"])
```

worker 文件应已存在，并使用业务持久状态。所有进程代次共享首次注册的截止与
重启上限。相同 ID 和启动信息的重复注册幂等，冲突信息拒绝。控制操作默认有
3 秒总超时；回执丢失抛出 `ProcessControlUnknown`，应先用原 ID 调用 `status()`
对账，不创建新 ID 重发可能已接受的启动请求。

此入口守护可使用 `Agent(runtime="codex")` 的独立宿主。其标准输入输出不是
可重连的 App Server 传输，单独注册 `codex app-server` 不会接续 SDK 原来的
stdio 管道。宿主应恢复原 thread/task 身份、取消状态与剩余额度，先对账未知
业务写入再继续。默认注册表保存在内存中。要在 Sidecar 重启后保留注册并重连
原工作进程，使用支持这两项能力的 runtime，配置如下：

```python
process_supervisor = {
    "enabled": True,
    "state_directory": str(Path(".harness-process-state").resolve()),
    "reconnectable_processes": True,
}
config = config.model_copy(update={
    "process_supervisor": ProcessSupervisorConfig(**process_supervisor),
})
```

从 `veadk.extensions.harness.sidecar_runtime` 导入 `ProcessSupervisorConfig`。
使用私有、可写的状态目录；外层生命周期管理器重启 Sidecar 时复用该目录。
VeADK 会核验 runtime 启动回执中的能力声明，缺失则启动失败，不会静默降级为
内存注册。未启用时不发送新增的可选字段，兼容旧版 runtime。

重连为每代工作进程增加一个本机托管进程，保留原截止和重启次数。它不会自行
重启 Sidecar、重连原生 stdio，也不支持机器重启后的恢复。托管器也丢失时保留
未知状态，不启动副本。不得将进程注册能力暴露给模型工具。

Linux 支持用 `attach_pid` 和 pidfd 登记已有的同用户进程，其他平台明确拒绝
收养；心跳丢失不能证明被收养的外部进程已退出。启用模型/MCP Guardrail 时，
`fail_open=False` 会在 sidecar 退出后关闭转发，不会静默直连 Provider。
单独启用进程守护不会同时获得模型预算和业务对账。

验证入口为 `tests/extensions/harness/sidecar_runtime/test_process_supervisor.py`。
将 `VEADK_TEST_SIDECAR_COMMAND` 指向独立安装的 runtime 可执行文件，再运行
`test_process_supervisor_integration.py`，验证真实 IPC、SIGKILL 恢复、检查点保留、
取消和共享截止，还覆盖 Sidecar 重启后工作进程再异常退出、取消、到期，以及
Sidecar 缺席期间已完成的状态认回。这些检查需要 runtime 实现所请求的持久注册
和重连能力。该套件使用本地 worker，不代表真实模型任务完成率。
