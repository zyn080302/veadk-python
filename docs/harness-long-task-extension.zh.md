# 长任务扩展

[English](harness-long-task-extension.md)

VeADK 只提供原生 ADK 薄适配。根任务机制来自单独安装的
`veadk-long-task-core` 制品（导入名 `long_task_core`），不直接依赖或复制闭源
Harness SDK；本仓库的 Apache 许可不变。安装前核对独立 wheel 的交付 SHA256。

## 装配

```python
from google.adk.apps import App
from veadk.extensions.harness import HarnessExtension, LongTaskConfig

extension = HarnessExtension(
    enabled=False,
    long_task=LongTaskConfig(
        enabled=True,
        tenant_id=trusted_tenant_id,
        task_key=host_task_id,
        sqlite_path="state/long-task.sqlite3",
        material_filter=authorize_and_redact_material,
    ),
)
app = App(name="my_app", root_agent=agent, plugins=extension.plugins())
```

`LongTaskConfig()` 默认关闭。`tenant_id`、`task_key`、材料许可/脱敏函数必须来自
可信宿主配置；用户、应用、会话取自 ADK 的公开 InvocationContext，不采信模型
metadata。相同 task key 跨轮次和进程保留原预算、截止和取消状态；用户另起任务
时由宿主显式生成新 key，不能让模型自动续期。

开启后的默认上限：64 次物理模型调用、128 次工具调用、262144 累计 tokens、
单次输出 4096 tokens、根任务 3600 秒、单次请求 60 秒、流空闲 20 秒、最多两次
模型尝试、上下文窗口 32768 tokens。输入准入使用 UTF-8 字节数作为保守的 token
上界，不冒充精确 tokenizer；Provider 返回合法 usage 后据此结算累计用量。

SQLite 使用独立持久文件。PostgreSQL 配置 `postgres_dsn_env` 环境变量名称和
专用 `postgres_schema`，连接值只留在宿主进程；连接/IO/事务/锁等待默认分别为
5/5/10/2 秒。也可通过 `long_task_store` 注入独立 TaskStore，生命周期由调用方
管理。ADK 原生 SessionService 与根任务存储是两个不同职责，两者均可使用 PG。

`plugins()` 返回稳定的 LongTaskPlugin，可直接挂在原生 App/Runner。Workflow
节点不在 `sub_agents` 时，建图前逐个调用 `extension.bind_agent(agent)`。
`selected_agent_names` 可只保护指定节点。新插件允许和 managed Sidecar 共存；
启用时移除旧 `harness_long_run_control_plugin`，避免重复 guidance 和计数。

## 真实执行边界

插件在公开 BaseLlm 和工具执行接口取得/消费许可，再进行实际 I/O。模型有唯一
有限重试层；VeADK 自有的准确 RetryingLiteLlm 类型有明确兼容路径，关闭其额外
429 循环。自定义模型保留原行为，宿主须确保它遵守 cap、timeout 并关闭隐藏的
重试/fallback。不要再叠加独立 ModelRecovery 插件。429 至少等 60 秒，原任务
剩余时间不足则不重试；工具从不自动重放。

备用模型通过显式可信模型列表配置，列表包含主模型：

```python
from google.adk.models.lite_llm import LiteLlm
from veadk.extensions.harness.long_task import LongTaskLiteLLMClient

candidates = tuple(
    LiteLlm(
        model=endpoint.model,
        api_base=endpoint.api_base,
        api_key=endpoint.api_key,
        max_tokens=endpoint.output_cap,
        llm_client=LongTaskLiteLLMClient(),
    )
    for endpoint in trusted_endpoints
)
extension.bind_agent(agent, model_candidates=candidates)
```

在构建 App/Workflow 前对选中 LlmAgent 调用；后续不传 candidates 的重复绑定保留
原候选链。每次尝试按顺序使用一个候选，最后候选可在剩余尝试内再次尝试；整个
候选链共用一个 `max_model_attempts` 总上限及原根任务预算/截止，次数不按候选
相乘。鉴权/权限失败、取消或已经输出任何内容后都不切换。已有 fallback 配置
须显式转换；嵌套 LiteLLM fallback 会明确拒绝，不静默丢弃。未选节点保持原行为。

`LongTaskLiteLLMClient` 也可从 `veadk.extensions.harness` 导入。它保留 VeADK
耗时/响应观测，在最终 `acompletion` 边界只消费一次有效尝试。包括 `extra_body`
覆盖在内的 cap 取候选、请求、根限制的最小值，不提高候选自身较小的上限；最终
候选较小的正数 timeout 也会保留，最终 timeout 有限且不超过本次尝试剩余时间，SDK 重试为零。脱离绑定的有效尝试或
同一许可再次发送会被拒绝。传入的 `AsyncOpenAI` 客户端通过公开 `with_options`
复制有限 timeout/零重试选项，其他不支持的自定义客户端会明确拒绝；宿主的 HTTP
hook 不得再清空这些 timeout。适配已在锁定 ADK/LiteLLM 版本验证，不代表任意
自定义发送器均受控制；自定义 BaseLlm 仍须在实际 I/O 边界遵守一次发送契约。

许可存储耗时计入原请求和任务截止，实际发送前再次核对剩余时间。许可消费后若
在发送前过期，仍保守占用任务额度，但确认未发送的回执不计入物理调用指标。

每次实际模型发送都通过独立核心的 `select_context` 选择有界历史，保留 system
指令、首个目标、最新用户要求、最新消息组以及完整工具调用/返回组。必选材料
放不下时拒绝准入。原生历史不删除。独立 LLM compactor 若没有可信根任务绑定
会被拒绝；本机制不新增摘要模型调用。

## 实例升级和旧 session ID

Runner 在调用插件前就可能因原生 session 不存在返回错误，因此宿主必须先调用：

```python
recovery = await extension.restore_session(
    session_service,
    app_name="my_app",
    user_id=authenticated_user_id,
    session_id=original_session_id,
)
```

无持久材料或根任务已停止时返回 None，不创建会话、不追加原生事件。
有材料且原生会话缺失时，按相同 app/user/session 创建
会话，逐条恢复显式许可的历史数据。预算、截止、取消、未决副作用仍以根任务
账本为准。这不是序列化整个框架；附件、工具运行对象、凭据不能据此重建。

若宿主在 Runner 前先 GET 会话，也须在返回缺失错误前执行该恢复。传入底层
原生 SessionService，避免递归调用恢复装饰器。恢复不是鉴权；宿主必须先验证
当前用户及 app/session 归属，不能直接信任请求或模型传入的身份。

删除原生历史前，先以相同可信身份持久停止恢复：

```python
extension.forget_session(
    app_name="my_app",
    user_id=authenticated_user_id,
    session_id=original_session_id,
)
await session_service.delete_session(
    app_name="my_app",
    user_id=authenticated_user_id,
    session_id=original_session_id,
)
```

该同步接口在任务存在（含已经停止）时返回 True，未启用或同身份任务不存在时
返回 False。存储、并发冲突继续抛出；停止失败时不能删除原生历史。宿主必须
跨实例串行化同身份的恢复、删除和活跃执行。停止状态在 Extension 重建后仍有效，
即使人为重建原生会话也不能重新发送。该接口不擦除审计/材料，不重置预算、不
撤销已发生副作用，也不能证明不合作的远端发送器已退出。作用域包含配置中的
task_key；更换该可信值表示独立新任务，不能作为客户端绕过删除的入口。

`material_filter(text, role)` 返回 None 可拒绝保存，或返回脱敏文字。插件不保存
thought 和工具正文；默认还保守拒绝常见凭据赋值和私钥标记。这不是通用密钥清洗
保证，材料授权仍由宿主负责。最终正文已经确认后，辅助材料落盘遇 STORAGE
错误不会阻断原生正文交付，但状态变为 `material_storage_unavailable`。模型已确认
final 且 sender 已关闭后，若回执结算发生存储错误，只允许纯文本正文继续交付；
未结算尝试保留 `DISPATCHING`，状态为 `degraded` / `needs_reconciliation`，
可信对账完成前禁止后续发送。工具调用及其他可执行内容不能在未结算时放行。身份、
权限和取消错误不被吞掉，发送前的存储失败依然禁止发送。

不合作的工具/模型取消后，插件有限停止等待并保留 UNKNOWN；仍活跃的发送器
没有退出前不关闭自建 store。迟到任务实际退出才清理引用。这不能证明远端进程
或同步线程已停止，也不能据此重放未知副作用。

## 长运行工具与状态

长运行工具返回 job ID 不能算完成。插件记录 UNKNOWN，后续发送先被阻止。宿主
必须验证实际任务完成回执，并与持久 ADK 的 function call ID、名称、invocation、
app/user/session 对齐，再调用：

```python
extension.long_task_plugin.reconcile_tool_result(
    user_id=authenticated_user_id,
    app_name="my_app",
    session_id=original_session_id,
    function_call_id=original_call_id,
    outcome="success",
    evidence_ref=verified_completion_reference,
    result_ref=verified_result_reference,
)
```

`failed_without_effect` 只适用于有证据确认没有产生副作用的失败；普通错误或未知
不能据此解除保护。已有 core Receipt 的宿主也可使用公开 `reconcile(...)`。

`receipt_status(..., invocation_id=..., agent_name=...)` 按可信节点/轮次返回
`enabled/applied/degraded`、原因及物理模型/工具次数；未消费许可和发送前取消不
算物理调用。`receipts(...)` 返回持久尝试供审计。机制状态不是业务完成结论。

## 自动接线与宿主职责

| 核心机制 | 当前 VeADK 接线 |
| --- | --- |
| 可信根任务/身份 | 自动，任务边界由宿主给定 |
| 原子累计预算/截止 | 自动约束实际发送与工具执行 |
| SQLite/PG 持久状态 | 自动，单独配置 |
| 材料来源/上下文选择 | 显式许可文字与核心完整组选择 |
| 有限模型重试/cap/流限制 | 自动；自定义 sender 仍须遵守契约 |
| 工具许可/回执/未知效果 | 自动；可信对账由宿主主动调用 |
| 跨实例会话恢复 | Runner 前调用 restore_session |
| 取消/停止隔离 | 持久化，禁止自动恢复 |
| 制品核验/有限纠正 | 需要宿主验收规则和 core lifecycle API |
| 子分支预算/检查点/交付确认 | 需要宿主工作流和消费者接 core API |

工具正常返回不等于制品验收通过、用户已收到正文或整个任务完成。应用必须接入
自己的 verifier、业务验收和交付确认契约，不能声称所有机制都已自动装配。

## 验证入口

`python examples/harness/long_task.py` 是无凭据的原生 Runner 本地示例，模型为
确定性实现，仅用于 API 快速反馈，不是云模型质量评测。

专项强制门禁：

```bash
python scripts/check_long_task_extension.py --core-wheel <wheel> --sha256 <digest>
```

宿主进程须设置隔离测试库 `C1_E2E_POSTGRES_DSN`。门禁核验 wheel 摘要、安装态
逐文件一致性和实际导入路径，要求真实 PG，运行 Runner/本机 HTTP/实际工具
端到端，任何跳过都判失败。可用 `--report <junit.xml>` 保留证据。门禁不会拉取
私有制品。普通公开 CI 缺少可选核心时明确不验证这组集成，不代表增强通过；发布
该功能必须绑定专项门禁证据以及准确核心/VeADK 版本。
