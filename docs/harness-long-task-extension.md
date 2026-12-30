# Long-task extension

[中文](harness-long-task-extension.zh.md)

VeADK exposes an optional native ADK plugin. Its task authority is the separately
installed `veadk-long-task-core` distribution (`long_task_core` import). VeADK does
not import or distribute the private Harness SDK, and no core implementation is
copied into this repository. The existing Apache license is unchanged.

## Installation and native App

Install the independently delivered core wheel and VeADK in the same environment.
Verify the supplied wheel SHA256 before installation. PostgreSQL additionally
requires the core wheel's PostgreSQL extra or its pinned `psycopg` driver.

```python
from google.adk.apps import App
from veadk.extensions.harness import HarnessExtension, LongTaskConfig

extension = HarnessExtension(
    enabled=False,  # Legacy plugins are configured independently.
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

`tenant_id`, `task_key`, and the material filter come from authenticated host
configuration. The plugin takes principal, application, and session identity from
ADK's public invocation context. Model metadata and historical material do not
provide authorization. Reusing a task key continues the original task budget and
deadline. A host-issued new key starts a new independent task in the same session;
a model cannot extend a task by asking for another key.

`LongTaskConfig()` is disabled. The defaults when enabled are 64 physical model
calls, 128 physical tool calls, 262144 cumulative tokens, 4096 output tokens per
call, a 3600-second root deadline, 60-second request deadline, 20-second stream
idle timeout, two maximum model attempts, and a 32768-token context window.
Invalid or contradictory settings are rejected. Input admission uses UTF-8 byte
counts as a conservative token upper bound; provider usage, when present, settles
actual cumulative token accounting. This is not a model-specific exact tokenizer.

For PostgreSQL set `postgres_dsn_env="MY_TASK_DATABASE_DSN"` and a dedicated
`postgres_schema`. Only the variable name belongs in source/configuration. The
connection value remains in the host process. Connection/IO/transaction/lock
limits default to 5/5/10/2 seconds. Alternatively inject an independently managed
`TaskStore` using `HarnessExtension(long_task_store=store, ...)`. The extension
closes its own store; the caller closes an injected store. Native ADK session
storage and this root-task store are distinct and can both use PostgreSQL.

## Workflow and Sidecar

`plugins()` returns a stable `LongTaskPlugin` instance. It can be installed on an
ADK `App` with a native `Runner`; it does not require VeADK's Runner. The plugin
wraps selected LlmAgent models and concrete tools/toolsets at their public send
and execution interfaces. For Workflow nodes outside `sub_agents`, call
`extension.bind_agent(agent)` on each selected LlmAgent before constructing the
Workflow. Use `selected_agent_names=("research", "writer")` to scope the feature.

Managed Sidecar can coexist with the new independent plugin. The old
`harness_long_run_control_plugin` guidance plugin is removed when long-task mode
is enabled, avoiding two overlapping counters. Existing legacy plugin defaults
remain unchanged when long-task mode is disabled.

The long-task model owns finite retry and timeout policy. VeADK's exact
`RetryingLiteLlm` class receives an explicit compatibility path to disable its
additional 429 loop; arbitrary custom subclasses retain their behavior and must
honor the public HTTP caps and disable hidden retry/fallback loops. Do not add an
independent model-recovery plugin around the same sender. HTTP 429 retries wait
60 seconds and only proceed when the original deadline can admit the wait plus
the request. Tools are never automatically retried.

Configure fallback as explicit trusted model instances, including the primary:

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

This applies to the selected LlmAgent, before constructing App/Workflow. Rebinding
without candidates preserves the existing chain. Each attempt uses one candidate
in order; after the last candidate it may retry that candidate, subject to the
single `max_model_attempts` total and original root budget/deadline. This limit is
not multiplied by candidate count. Authentication/permission failure, cancellation,
or any already-emitted output prevents switching. Existing configured fallbacks
must be converted explicitly; nested LiteLLM fallbacks are rejected, never silently
dropped. Unselected agents retain their existing behavior.

`LongTaskLiteLLMClient` is also exported from `veadk.extensions.harness`. It keeps
VeADK timing/response telemetry and consumes a single active attempt at the final
`acompletion` boundary. Cap values, including `extra_body` overrides, are bounded
by the smallest of the candidate, request and root caps; a candidate's smaller
cap is never raised. A candidate's smaller positive timeout is also preserved.
Final timeout is finite and bounded by the attempt's remaining
time, and SDK retries are zero. A client used without its bound active attempt or
for a second physical send is rejected. A supplied `AsyncOpenAI` client is copied
through public `with_options` with bounded timeout and zero retries; unsupported
custom clients are rejected. Host HTTP hooks must not clear these timeout values.
This compatibility seam is tested against the locked ADK/LiteLLM versions, not
arbitrary custom senders; custom BaseLlm implementations still own their actual
I/O behavior and must honor the same one-send contract.

Permission storage I/O consumes the original request/task deadline; the sender
rechecks the remaining time immediately before dispatch. If a consumed permit
expires before dispatch, its quota remains conservatively charged, but the
confirmed not-dispatched receipt is excluded from physical-call metrics.

Every actual model call selects bounded context using the independent core.
System instructions remain outside historical selection; the initial goal,
latest user request, latest message group and complete tool-call/result groups
are protected. A required group that cannot fit fails admission. Do not attach an
unscoped LLM compactor: an out-of-invocation model send is rejected. Native history
is retained while the model sees the selected view; no new summary-model cost is
introduced.

## Restart and old session ID

Before calling Runner, a host upgrading to a fresh native SessionService uses:

```python
recovery = await extension.restore_session(
    session_service,
    app_name="my_app",
    user_id=authenticated_user_id,
    session_id=original_session_id,
)
```

Absent durable material or a stopped task returns `None` without creating or
appending native events. When material exists and the native session is missing,
the API creates it with the same ID and app/user identity,
then appends separate historical-data events. Task budget, deadline, cancellation
and pending side effects remain authoritative in the task store. This restores
explicit permitted text, not a serialization of the full framework/tool runtime.
Attachments, credentials and tool implementation state are not reconstructed.

Hosts that read a session before invoking Runner must also perform this lookup
before returning a missing-session error. Pass the underlying native service to
avoid recursively calling a recovery wrapper. Restoration is not authorization:
authenticate the user and enforce app/session ownership before either API.

Before deleting native history, persist the stop using the same trusted identity:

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

The synchronous method returns `True` for a matching task (including an already
stopped task), or `False` when disabled or no matching task exists. Storage and
concurrency errors propagate: do not delete native history if the stop failed.
The host must serialize restore/delete/active runs for the same identity across
its instances. The stop survives a new Extension and prevents that task from
sending again even if native history is recreated. It does not erase audit or
material records, reset budgets, undo side effects, or stop an uncooperative
remote sender. It applies to the configured `task_key`; rotating that trusted key
creates a distinct task and is not a deletion bypass available to clients.

The `material_filter(text, role)` host callback can redact or reject persistence
by returning `None`. Private thought parts and tool bodies are never saved by
this adapter. A conservative default refuses recognizable credential assignments
and private-key markers. That heuristic is not a universal credential scrubber;
the host remains responsible for authorizing persisted material. Previously
confirmed public text remains available after later model/tool failures, but
failed drafts and physical receipts do not mark the task successfully completed.
A final-event material storage failure preserves the confirmed answer for native
delivery and reports `material_storage_unavailable`. If model receipt settlement
fails with a storage error after a confirmed final response and sender closure,
only pure text is delivered; the unresolved attempt remains `DISPATCHING`, status
is `degraded` / `needs_reconciliation`, and later sends are blocked until trusted
reconciliation. Tool calls and other executable parts are never exposed without
settlement. Permission/identity/cancel
failures still propagate. Before-send store failures never authorize dispatch.
If a sender ignores cancellation, bounded waiting returns with UNKNOWN, retains
the pending sender, and defers store close until actual exit. This does not prove
a remote process or synchronous worker has stopped.

## Deferred tools and observable state

A long-running tool's job ID is an unknown business outcome. The plugin records
it as UNKNOWN and blocks further sends until a trusted host checks the actual
job. The host must match its authenticated completion response to the persisted
ADK function-call ID, name, invocation, app, user and session before calling:

```python
plugin = extension.long_task_plugin
plugin.reconcile_tool_result(
    user_id=authenticated_user_id, app_name="my_app", session_id=original_session_id,
    function_call_id=original_call_id, outcome="success",
    evidence_ref=verified_completion_reference, result_ref=verified_result_reference,
)
```

`failed_without_effect` is only valid with evidence that no side effect happened.
An error response alone cannot establish that. Unknown effects and cancellation
must remain unresolved/stopped, not replayed. `reconcile(...)` accepts the core's
full receipt for hosts already implementing that public contract.

`receipt_status(user_id=..., app_name=..., session_id=..., invocation_id=...,
agent_name=...)` returns `status` (`enabled`, `applied`, `degraded`), `reason`, and
physical model/tool counts, plus corresponding boolean flags. Prepared permits
and cancellations before dispatch are excluded. It is a mechanism status, not a
business-success claim. `receipts(...)` returns the persisted attempts for audits.

## Integration coverage and remaining host work

| Core mechanism | VeADK integration |
| --- | --- |
| Trusted root task and identity | Automatic, explicit host task-key boundary |
| Atomic cumulative budget and deadline | At each physical sender/tool boundary |
| Persistent SQLite/PostgreSQL state | Automatic, separately configured task store |
| Bounded context/material provenance | Automatic text material + core group selection |
| Finite model retry and output/stream limits | Automatic; custom senders must honor caps |
| Tool dispatch/receipt and unknown-effect gate | Automatic; trusted reconciliation is explicit |
| Instance/session recovery | Public `restore_session` before Runner admission |
| Cancellation and stopped-task isolation | Persisted; never automatically resumed |
| Artifact verification and bounded correction | Core public lifecycle API; host acceptance rules required |
| Branch hierarchy/checkpoint/delivery acknowledgement | Core public lifecycle API; host workflow/consumer integration required |

Automatic tool success only means the tool returned normally. It does not prove
artifact acceptance, user delivery, semantic answer quality or overall task
completion. Hosts must integrate their own verifier and acknowledgement contracts
with the public core APIs before declaring those guarantees.

## Verification

Run `python examples/harness/long_task.py` for a credential-free native Runner
example with a deterministic local model. This is an API smoke example, not a
cloud-model quality benchmark.

The mandatory optional-component gate is
`python scripts/check_long_task_extension.py --core-wheel <wheel> --sha256 <digest>`.
Set `C1_E2E_POSTGRES_DSN` to an isolated test database in the local process. The
gate verifies the installed core against the exact wheel, requires PostgreSQL,
runs the actual Runner/loopback HTTP/tool tests and rejects skips. It does not
fetch private packages. Generic public CI can omit this optional distribution;
that is explicitly not evidence that long-task integration passed. Release this
feature only with the dedicated gate result and exact wheel/source hashes.
