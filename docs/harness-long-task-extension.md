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
calls, 128 physical tool calls, 4096 output tokens per
call, a 3600-second root deadline, 60-second request deadline, 20-second stream
idle timeout, and two maximum model attempts. `context_window_tokens` retains
its default of 32768 solely for loading saved recovery material; it does not
limit or trim live native history. Recovery material selection uses UTF-8 byte
counts as a conservative token upper bound. Provider usage, when present, settles
actual cumulative token accounting; byte counts are not an exact tokenizer.

Cumulative tokens and costs are observations, not hard admission limits. The
legacy `max_tokens` configuration remains readable but does not constrain the
per-call output cap or stop later requests. Codex uses its native compaction;
the extension does not add summary calls, summary prompts or compaction retries.
The ordinary ADK model adapter also preserves the native request history.

`codex_recovery_directory` defaults to `.codex/long-task/codex-owners`. Keep this
private local directory across supervised restarts. A process-held OS lock proves
that a previous sender has exited; a pending pure model inference can then be
marked failed with missing usage retained. Existing tool results remain available
for the next model decision. Active senders, missing lock evidence, cancellation
and unknown tool effects still prevent unsafe continuation. This proof is local
to one host; PostgreSQL persistence alone does not provide cross-host ownership
proof. Set the directory to `None` to keep conservative reconciliation-only
behavior. Automatic process restart requires the separately registered Sidecar
supervisor; the Plugin alone cannot restart a killed process. No existing tool
schema or return format needs changing.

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

In-process `AgentTool` delegation also inherits the caller's root task, call
allowance, cancellation and original deadline. Its temporary session does not
create a fresh allowance. This applies with `include_plugins=True` or `False`;
the latter still omits other native plugin callbacks. The extension wraps the
selected child model and tools without changing their schemas. Nested local
AgentTools share the same root; unknown tool effects remain blocked until
trusted reconciliation, and a closed delegation cannot authorize new sends.
Rejected user-message persistence releases its invocation binding; late events
cannot recreate a binding after the invocation has been cleaned up.
`selected_agent_names` still limits which agents are protected.

For `AgentTool`, typed child error events and unresolved long-running calls
remain `UNKNOWN` even when the native tool converts them to ordinary text.
An invocation-local observer runs through ADK's plugin mechanism; disabling
application plugin inheritance still omits those application callbacks. Normal
answer text, including quoted error messages, is never used to classify effects.
Calls resolved by a matching function response within the child run are accepted.
Unknown outcomes require trusted reconciliation before any further dispatch.
This also protects the local boundary of `AgentTool(RemoteVeAgent(...))` after
an A2A response is lost. It does not cancel or supervise remote execution, share
remote model-call allowances, or query a remote task automatically. Direct remote
sub-agents and arbitrary code bypassing the guarded tool boundary still require
a separate authenticated transport adapter.

Custom `BaseLlm` implementations do not load the LiteLLM integration when bound
or called. LiteLLM candidates load their adapter on demand and retain the same
physical-send, retry and timeout controls. This avoids unrelated provider
initialization in custom-model applications without changing their tool schemas.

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

Every actual model call preserves the native request contents, including tool
calls and results. The stability adapter does not drop old message groups,
apply its own input window, or summarize history. Native runtime/provider input
limits still apply. Saved recovery material has separate storage and loading
bounds; those bounds never trim an already available native conversation.
Do not attach an unscoped LLM compactor: an out-of-invocation model send is rejected.

## Codex runtime

With Codex SDK 0.180.0, a selected `Agent(runtime="codex")` uses the independently
installed core's `CodexResponsesGateway` at the actual Responses HTTP boundary.
Configure `CodexRuntimeConfig(model_transport="direct")` and a Responses endpoint.
The normal `App`/`Runner` plugin registration above is sufficient; no Codex source
modification or private SDK import is required. The core wheel must include
`long_task_adapters.codex_responses` and `long_task_core.codex_task_host`.

Each physical send consumes the original task's model-call allowance, records token usage and enforces
`max_output_tokens` upstream. The request deadline is at most
`request_timeout_seconds`, with a connect bound of `min(5, request_timeout_seconds)`
and first-byte/idle bounds of `idle_timeout_seconds`. The invocation also inherits
the smaller of its configured turn deadline and the remaining root deadline.
Recreating the Extension does not reset these budgets or its task ID. Unknown
effects block further sends until trusted reconciliation. Lost pure inference
may continue only with the local sender-exit proof described above; missing usage
remains unknown and its call reservation is retained. Receipt status
includes the actual Codex model sends for the owning invocation and agent.
An exhausted model-call budget is rejected before launching another Codex
process; the atomic gateway check still protects each send against races.
Guarded ADK tools retain their original declarations for Codex MCP discovery,
so actual business calls pass through the same durable tool budget and receipts.

This route disables Codex's request/stream retries and does not use the ADK model's
`max_model_attempts` or fallback candidates. Native Codex continues to own context
and compaction; this adapter adds no summary-model calls or compaction frequency.
The per-invocation gateway is closed with the turn, so its Codex process is not
parked in the warm pool; durable native thread restoration remains available.
Provider credentials stay in the host, while an invocation-scoped local token
is excluded from model-launched shell environments. Unconfirmed cleanup retains
the authority for late settlement and reports failure.
On POSIX hosts the SDK's public launch override runs a bundled process-group
launcher. It preserves native stdio and arguments, and reclaims background Git
children on normal exit, termination or host loss. Its bounded TERM/KILL cleanup
takes at most 1.2 seconds inside the SDK's existing two-second close window.
This launcher does not restart a killed host; Sidecar owns that registration.

The chat-completions shim is not covered by this adapter. Selecting long-task
protection with that transport raises an explicit configuration error before
model dispatch; it never silently bypasses enforcement. Custom provider headers
must satisfy the standalone gateway's supported header contract. Process restart
and business-effect reconciliation still require the registered Sidecar host and
the application's trusted readback respectively.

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

An existing native session can still be missing its final tool result after a
crash. Restoration merges source-bound missing records into that session as well.
Original material roles are retained; native event/call identities and stable
restore-event IDs avoid duplicating already persisted history on repeated restore.

Restored event `custom_metadata["long_task_recovery"]` retains the full durable
source, historical role, session revision and short reference. Model input uses
that short reference and the original stored text, marked as historical data,
so long storage identifiers do not repeat on every subsequent request. This does
not summarize or compress the source text. The underlying SessionService must
preserve event metadata for provenance to survive a later process restart.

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
by returning `None`. Private thought parts are never saved. After a synchronous
tool completes, the adapter persists its JSON result (at most 65,536 UTF-8 bytes)
with a source reference before the next model request. The same host filter is
applied with role `tool`; rejected, unsupported and oversized results have an
explicit omission marker. This limit bounds recovery storage, not live model
input: the stability adapter forwards complete native tool results and leaves
input limits to the runtime/provider. A conservative default refuses recognizable credential assignments
and private-key markers. That heuristic is not a universal credential scrubber;
the host remains responsible for authorizing persisted material. Previously
confirmed public text remains available after later model/tool failures, but
failed drafts and physical receipts do not mark the task successfully completed.
A material storage failure preserves confirmed tool results or final text for
native delivery and reports `material_storage_unavailable`; a successful tool
receipt does not by itself prove recovery material was saved. If model receipt settlement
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
| Atomic call allowance and deadline | At each physical sender/tool boundary; tokens/cost observed |
| Persistent SQLite/PostgreSQL state | Automatic, separately configured task store |
| Recovery material provenance | Authorized saved material; native request history is preserved |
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
`VEADK_TEST_SIDECAR_COMMAND` must name the separately installed Sidecar runtime.
The gate verifies the installed core against the exact wheel, requires PostgreSQL,
runs actual Runner/loopback HTTP/tools, Codex 0.180.0 budget and history tests,
and registered host SIGKILL recovery with preserved budget and no repeated
business write. It rejects skips. The model responses are deterministic local
fixtures; these checks do not measure cloud-model success rates. It does not
fetch private packages. Generic public CI can omit this optional distribution;
that is explicitly not evidence that long-task integration passed. Release this
feature only with the dedicated gate result and exact wheel/source hashes.


The guarded-host crash tests distinguish a committed turn from an in-flight
model dispatch. A completed turn can resume from its durable receipt. If the
host dies before a model receipt is settled, missing usage and its reservation
are retained. The tests separately cover refusal without sender-exit evidence,
safe continuation after proven local sender exit, and reuse of the persisted
tool result to deliver an answer. A repeated tool decision must not repeat the
business write. Restart alone or a protective refusal is not successful delivery.

Use Sidecar 0.1.7 or newer with the launch override: its group cleanup waits for
surviving launchers even after the host exits. Monitor-triggered cleanup is
bounded by two seconds (previously one), with up to 1.3 seconds for TERM and a
0.5-second KILL reserve; unregister and global shutdown retain their two/five
second limits. Task deadlines and model budgets are never reset by this grace.
