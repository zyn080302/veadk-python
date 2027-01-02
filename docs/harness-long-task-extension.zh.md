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

开启后的默认上限：64 次物理模型调用、128 次工具调用、
单次输出 4096 tokens、根任务 3600 秒、单次请求 60 秒、流空闲 20 秒、最多两次
模型尝试。`context_window_tokens` 默认仍为 32768，仅用于加载已保存的恢复材料，
不限制或裁剪现有原生历史。恢复材料选择使用 UTF-8 字节数作为保守 token 上界，
不冒充精确 tokenizer；Provider 返回合法 usage 后据此结算累计用量。

累计 tokens 和费用只做观测，不作为硬准入限制。旧 `max_tokens` 配置继续可读，
但不限制单次输出上限或阻断后续请求。Codex 使用原生压缩；扩展不增加摘要调用、
摘要提示词或压缩重试。普通 ADK 模型适配器同样保留原生请求历史。

`codex_recovery_directory` 默认 `.codex/long-task/codex-owners`，应在受监督重启间
保留这个私有本机目录。由进程持有的系统文件锁证明旧发送器已退出后，可把在途
纯模型推理登记为失败，保留未知用量，并将已有工具结果提供给模型决定后续动作。
旧发送器仍存活、锁证据缺失、取消或工具副作用未知时，仍阻止不安全的继续执行。
这份证明只适用于同一宿主机；仅有 PG 持久化不能证明跨机发送器已退出。
将目录设为 `None` 可保持仅允许可信对账的保守行为。自动拉起进程需要单独注册
Sidecar 监督器，Plugin 本身不能重启被强杀的进程；无需修改现有工具 schema 或返回格式。

SQLite 使用独立持久文件。PostgreSQL 配置 `postgres_dsn_env` 环境变量名称和
专用 `postgres_schema`，连接值只留在宿主进程；连接/IO/事务/锁等待默认分别为
5/5/10/2 秒。也可通过 `long_task_store` 注入独立 TaskStore，生命周期由调用方
管理。ADK 原生 SessionService 与根任务存储是两个不同职责，两者均可使用 PG。

`plugins()` 返回稳定的 LongTaskPlugin，可直接挂在原生 App/Runner。Workflow
节点不在 `sub_agents` 时，建图前逐个调用 `extension.bind_agent(agent)`。
`selected_agent_names` 可只保护指定节点。新插件允许和 managed Sidecar 共存；
启用时移除旧 `harness_long_run_control_plugin`，避免重复 guidance 和计数。

同进程 `AgentTool` 委派继承调用方的根任务、调用次数上限、取消状态和原截止，
不会因临时 session 获得新的额度。`include_plugins=True` 或 `False` 均适用；
后者仍不执行其他原生插件回调。增强层包装选中的子模型和工具执行接口，不修改
其 schema。多层本地 AgentTool 共享同一根任务；未知工具副作用须先可信对账，
已结束的委派不能再申请发送许可。`selected_agent_names` 仍决定保护范围。
用户消息持久化被拒绝时会释放该次运行的绑定；运行清理后到达的迟到事件不会重建绑定。

`AgentTool` 将子 Agent 的错误事件或尚未完成的长操作转成普通文本时，增强层仍
保留 `UNKNOWN`，不误记为成功。每次委派使用 ADK 原生插件机制观察结构化事件；
关闭应用插件继承时仍不执行那些应用插件回调。正常答案中的错误字样不会被用于
判断副作用。在子任务内取得匹配函数回执的长操作可以正常完成；未决结果须先可信
对账，才能继续发送。这也保护 `AgentTool(RemoteVeAgent(...))` 丢失 A2A 回包后的
本地调用边界，但不负责远端取消、守护、模型额度共享或自动查询远端任务。
直接挂载的远端子 Agent 和绕过受保护工具边界的任意执行仍需单独的可信传输适配。

自定义 `BaseLlm` 在绑定和调用时不会加载未使用的 LiteLLM 集成；LiteLLM 候选
按需加载适配器，保留相同的实际发送、重试和超时控制。这避免自定义模型应用承担
无关 Provider 的初始化开销，不改变工具 schema。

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

每次实际模型发送保留原生请求内容，包括工具调用和返回。稳定性适配器不删除旧
消息组、不追加输入窗口或摘要；原生运行时和 Provider 的输入限制仍然生效。
已保存恢复材料有独立的存储和加载容量限制，这些限制不会裁剪已有原生历史。
独立 LLM compactor 若没有可信根任务绑定会被拒绝。

## Codex runtime

在 Codex SDK 0.180.0 下，选中的 `Agent(runtime="codex")` 使用独立安装核心的
`CodexResponsesGateway`，在实际 Responses HTTP 出站处执行保护。配置
`CodexRuntimeConfig(model_transport="direct")` 和 Responses 模型端点，沿用上面的
App/Runner 插件注册即可，不需要修改 Codex 源码或导入闭源 SDK。独立核心 wheel
须包含 `long_task_adapters.codex_responses` 和 `long_task_core.codex_task_host`。

每次物理发送消费原任务模型调用额度、记录 token 用量，并在上游请求中执行
`max_output_tokens`。单请求不超过 `request_timeout_seconds`，连接上限为
`min(5, request_timeout_seconds)`，首包/空闲上限为 `idle_timeout_seconds`。
本轮执行截止取原 turn 截止与根任务剩余截止的较小值。重建 Extension 不重置任务
ID、预算和截止；未知副作用在可信对账前阻止后续发送。在途纯推理只有取得上述
本机发送器退出证明后才可继续；缺失用量仍保持未知，其调用预留不释放。节点/轮次的
`receipt_status` 包含实际 Codex 模型调用。
模型调用预算已耗尽时，在新建 Codex 进程前拒绝；实际发送仍须经过 gateway
原子校验以防并发竞争。包装后的 ADK 工具保留原声明供 Codex MCP 发现，实际业务
调用经过同一持久化工具预算和回执记录。

该路径关闭 Codex 请求/流重试，不使用 ADK 模型的 `max_model_attempts` 和 fallback
候选。上下文与压缩仍由原生 Codex 管理，本适配器不新增摘要模型调用或压缩频率。
每轮结束关闭专属 gateway，因此不将对应 Codex 进程放入 warm pool；持久原生
thread 仍可恢复。Provider 凭据仅留在宿主，本轮本地令牌从模型启动的 shell 环境
中排除。清理未确认时保留账本以便迟到结算，并报告失败。
POSIX 宿主通过 SDK 公开的启动配置使用随包进程组启动器，保留原生 stdio 和参数，
在正常退出、终止和宿主丢失时回收后台 Git 子进程。TERM/KILL 清理上限为 1.2 秒，
位于 SDK 原有 2 秒关闭窗口内。该启动器不负责重新拉起宿主；宿主重启仍由 Sidecar
注册契约负责。

此适配器尚不覆盖 chat-completions shim。该传输与长任务保护同时启用时，在模型
发送前明确报配置错误，不会静默绕过。自定义 Provider Header 须符合独立 gateway
支持的 Header 契约。进程自动拉起仍需注册 Sidecar 宿主，业务写入对账仍需应用的
可信查询能力。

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

原生会话仍存在时，也可能因强杀缺失最后一条工具结果。恢复同样会按可信来源
补入缺少的记录，保留材料原始角色；利用原生事件/调用身份及稳定的恢复事件 ID，
避免重复恢复时再次追加已有历史。

恢复事件的 `custom_metadata["long_task_recovery"]` 保留完整持久化来源、历史角色、
会话修订号和短引用。模型输入使用该短引用和原始已存正文，并标明它是历史数据，
避免后续每次请求重复携带较长的存储标识。这不对原文做摘要或压缩。底层
SessionService 需要保留事件元数据，才能在后续进程重启后继续追溯来源。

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
thought。同步工具完成后，在下次模型请求前保存不超过 65,536 UTF-8 字节的 JSON
结果及来源引用；同一宿主过滤器以 `tool` 角色执行。拒绝保存、不支持的类型或超限
结果保留明确省略标记。此上限只限制恢复材料存储，不改变原生模型输入；稳定性
适配器完整传递原生工具结果，输入限制由原生运行时和 Provider 处理。默认还保守拒绝常见
凭据赋值和私钥标记。这不是通用密钥清洗保证，材料授权仍由宿主负责。辅助材料
落盘遇 STORAGE 错误不会阻断已确认工具结果或最终正文的原生交付，但状态变为
`material_storage_unavailable`；工具成功回执本身不能证明恢复材料已保存。模型已确认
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
| 原子调用额度/截止 | 自动约束实际发送与工具执行；tokens/费用仅观测 |
| SQLite/PG 持久状态 | 自动，单独配置 |
| 恢复材料来源 | 显式许可的已存材料；保留原生请求历史 |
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

宿主进程须设置隔离测试库 `C1_E2E_POSTGRES_DSN`，并通过
`VEADK_TEST_SIDECAR_COMMAND` 指定独立安装的 Sidecar runtime。门禁核验 wheel
摘要、安装态逐文件一致性和实际导入路径，要求真实 PG，运行 Runner/本机 HTTP/
实际工具、Codex 0.180.0 预算与历史，以及注册宿主 SIGKILL 后预算继承、业务不重复
的恢复端到端，任何跳过都判失败。模型响应是固定本地夹具，这些检查不衡量云模型
成功率。可用 `--report <junit.xml>` 保留证据。门禁不会拉取
私有制品。普通公开 CI 缺少可选核心时明确不验证这组集成，不代表增强通过；发布
该功能必须绑定专项门禁证据以及准确核心/VeADK 版本。


注册宿主强杀用例区分“本轮已提交”和“模型发送仍在途”。已有持久回执的轮次可恢复；
若宿主在模型回执结算前退出，缺失用量及其预留保持未知。用例分别验证缺少退出证明
时拒绝继续、本机发送器已退出后的安全继续，以及复用持久工具结果交付正文。
模型重复决定调用工具也不得重复业务写入。进程重新拉起或保护性拒绝不算实质回答成功。

配合启动器时使用 Sidecar 0.1.7 或后续兼容版本：宿主退出后仍等待组内启动器完成清理。
监控触发的清理最多 2 秒（原为 1 秒），TERM 最多 1.3 秒并为 KILL 预留 0.5 秒；
注销和整体关闭仍分别最多 2/5 秒。清理宽限不重置任务截止或模型预算。
