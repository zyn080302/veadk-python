# MCP 大结果处理阈值

`mcp_gateway.max_context_result_bytes` 控制单次 MCP `tools/call` 结果进入大结果处理的阈值。单位是完整结果紧凑 JSON 的 UTF-8 **字节**，不是字符数、Token 数或模型上下文容量。输入结果严格大于阈值时才进行既有压缩/截断；正常结果仍保留原有质量标记行为。

## 默认与兼容

- 省略或 `None` / JSON `null`：保持原有 `min(policy.large_result.max_bytes, 48_000)`，默认 48,000 字节；原来更小的策略上限继续有效。
- 显式设置：使用指定值作为有效阈值，优先于旧 `policy.large_result.max_bytes`（包括 ops profile 的 50,000 默认值）。这是为了让高于 48k 的配置实际生效。
- 范围：1,024 到 16,777,216 的整数。布尔值、浮点、JSON 字符串、零、负数、超范围值在创建配置时拒绝。环境变量使用十进制整数字符串；空字符串无效。
- 配置作用于一个 Sidecar 的 MCP gateway 全部路由。不同 Sidecar 实例相互独立，修改后重启该 Agent/Sidecar 生效。
- 这是未来工具结果的处理配置，不重写已经送入模型的历史消息或工具定义，不改变模型超时或输出 Token 上限。较大值允许更多工具内容进入上下文，不保证耗时、Token 或模型质量改善。

## VeADK 配置

```python
from veadk.extensions.harness import HarnessExtension

extension = HarnessExtension(
    profile="ops",
    sidecar={
        "mcp_gateway": {"max_context_result_bytes": 96_000},
    },
)
# 按应用现有方式将 extension 挂接到 Agent。
```

也可使用现有公开 `HarnessSidecarConfig`：

```python
from veadk.extensions.harness import HarnessSidecarConfig

config = HarnessSidecarConfig(
    profile="ops",
    mcp_gateway={"max_context_result_bytes": 96_000},
)
```

环境变量入口（由 VeADK `HarnessExtension.from_env()` / `HarnessSidecarConfig.from_env()` 读取）：

```sh
export HARNESS_SIDECAR_ENABLED=true
export HARNESS_PROFILE=ops
export HARNESS_MCP_MAX_CONTEXT_RESULT_BYTES=96000
```

直接启动 Sidecar 时，在已有 runtime JSON 的 `mcp_gateway` 对象内增加 `"max_context_result_bytes": 96000`。Sidecar 自身的 JSON 解析不自动读取上述 VeADK 环境变量。

## 新旧组合

| VeADK | Sidecar | 未设置新参数 | 显式设置新参数 |
|---|---|---|---|
| 新版 | 新版 | 保留原默认 | 校验并使用指定值 |
| 新版 | 旧版 | 不发送新字段，保留原默认 | 明确报不支持或未确认，需升级 Sidecar 或移除新参数 |
| 旧版 | 新版 | 新 Sidecar 接受旧配置，保留原默认 | 旧 VeADK 无此接口，不能宣称支持 |
| 旧版 | 旧版 | 原行为不变 | 无此接口 |

新 Sidecar 启动 discovery 的 `mcp_gateway.effective_max_context_result_bytes` 返回实际阈值。新 VeADK 对显式配置核对该值；缺少/不匹配或 MCP gateway 未启动时停止启动并清理子进程，即使配置了 `fail_open=true` 也不静默忽略显式设置。未配置时不要求旧版返回新 discovery 字段。

回滚：移除 Python/JSON 参数及环境变量，重启后恢复旧策略。如果要配合旧 Sidecar，必须删除新增字段，而非把数值改为 48,000。旧版不会自动获得新功能。

## 验证

Sidecar 专项：`python -m pytest tests/test_mcp_result_threshold.py`；已纳入 `scripts/verify.py` 的完整与 quick 门禁。
VeADK 专项：`python -m pytest tests/extensions/harness/sidecar_runtime/test_mcp_result_threshold.py`；已纳入 Harness Sidecar release gate。
联合进程/HTTP兼容：Sidecar 仓库 `compat_tests/test_mcp_threshold_veadk.py`，使用当前双端源码及准确旧版双端目录；它使用合成 MCP 内容，不代表真实模型质量验收。
