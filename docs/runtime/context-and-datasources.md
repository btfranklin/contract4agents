# Context and Datasources

Declare context when an agent needs application data in addition to its input.
Use external context for a named host value, such as the current account. Use a
datasource when a function must resolve a value from typed arguments, such as
an account's recent orders. Target bindings identify those Python functions.

Contract4Agents provides type validation, rendering, and scoped caching for
these values through `system.resolve_context_for_agent(...)`. The application resolves the context
and supplies it to its SDK invocation.

## Origin Categories

- `invocation`: a value passed to an entry agent parameter.
- `parent`: a typed value mapped from a delegating parent.
- `handoff`: a typed value carried by a handoff edge.
- `stage`: a previous host-owned run-spec stage output.
- `datasource`: the result of a declared typed resolver.
- `external`: a named value supplied by a target-bound host provider.

These categories let readers find where each declared value comes from.

## Invocation and Edge Inputs

Agent signature parameters are invocation inputs for an entry agent:

```contract
agent IncidentCommander(
    request: IncidentRequest,
    service: ServiceRecord
) -> IncidentBrief:
```

A composition edge explicitly maps every required child input:

```contract
composition investigate from IncidentCommander to LogInvestigator:
    mode = delegate
    description = "Investigate when log evidence is needed."
    history = none
    map request = input.request
    map service = input.service
```

Semantic analysis rejects missing target-input mappings.

Materialization builds one strict input type for each agent and includes the
declared parameters in the materialization plan. Host code passes the selected
native agent to `system.validate_input_for_agent(...)` or
`system.serialize_input_for_agent(...)` before it starts that agent. This rejects missing fields, extra fields, and
portable scalar coercions at the provider-neutral boundary. Provider adapters
reuse the same input types for typed delegate boundaries.

## Datasource Interfaces

A datasource is a portable typed resolver, not an implementation path:

```contract
datasource incident.timeline(
    incident: IncidentRecord
) -> IncidentTimeline:
    description = "Resolve the current incident timeline."
    render = markdown
    cache = run
```

An agent maps each resolver input from its typed invocation or an earlier
context slot:

```contract
context incident: IncidentRecord from external current_incident
context timeline: IncidentTimeline from datasource incident.timeline:
    map incident = context.incident
```

Mappings are part of canonical IR and are type-checked. The runtime does not
ask the model or host to reconstruct resolver arguments implicitly.

The target binding supplies the implementation:

```toml
[targets.openai.datasources."incident.timeline"]
python = "incident_app.context:resolve_timeline"
```

The contract can change targets without changing the datasource interface.
Planning validates binding coverage and records the selected implementation
identity without executing it. The callable must accept each declared argument
by keyword. A positional-only parameter fails conformance before
materialization.

## External Context

External context names a host-owned value and its portable handling metadata:

```contract
external_context current_incident -> IncidentRecord:
    description = "The incident selected by the authenticated host session."
    sensitivity = confidential
    render = markdown
```

An agent declares exactly how it receives that value:

```contract
context incident: IncidentRecord from external current_incident
```

The target binding supplies the provider:

```toml
[targets.openai.external_context.current_incident]
python = "incident_app.context:current_incident"
```

The materialization plan retains the context semantic ID, provider locator,
type, sensitivity, rendering, and host obligation.

## Rendering and Sensitivity

Portable render modes are `markdown`, `json`, and `text`. Sensitivity values
are `public`, `internal`, `confidential`, and `restricted`.

Structured host values should remain structured for validation, tools, and
application logic until an audience-safe renderer creates model-visible text.
Secrets, provider tokens, forbidden internal identifiers, and unbounded blobs
must not be copied into model instructions or general trace payloads.

Trace provenance records the provider and safe references to supplied values.
Audience redaction rules determine which trace consumers may see sensitive
fields.

## Caching

Datasource cache modes are portable runtime expectations:

- `none`: resolve every time.
- `run`: reuse within one normalized run.
- `thread`: reuse only through explicit thread-scoped state supplied by the
  runtime provider.

The plan reports how the selected target implements the requested cache mode.
A required unsupported semantic fails closed.

`ContextRuntime` owns these caches in memory. The host owns their lifetime. It
must call `system.complete_run(run_id)` after all context work for one
run has stopped. It must call `system.complete_thread(thread_id)` after
all runs in one thread have stopped. A thread-scoped datasource can reuse a
value across runs only when each resolution receives the same explicit
`thread_id`. If `thread_id` is absent, the runtime uses `run_id`, and the thread
cache does not extend beyond that run identity.

Completion is idempotent and fails while another caller is still waiting for a
matching resolution. If all callers cancel, completion detaches the outstanding
provider work and discards its eventual result. A host can use
this ownership pattern:

```python
try:
    agent = system.agents["SupportAgent"]
    context = await system.resolve_context_for_agent(
        agent,
        {"request": request},
        run_id=run_id,
        thread_id=thread_id,
    )
    # Run the agent with the resolved context.
finally:
    system.complete_run(run_id)

# Call this only after all runs in the host thread have stopped.
system.complete_thread(thread_id)
```

Equal concurrent misses in a `run` or `thread` cache use one provider
resolution. Each caller receives the same validated value. The first caller has
`from_cache = false`; callers that join the active resolution have
`from_cache = true`. A provider failure or cancellation removes the active
entry, so a later call can retry. Cancellation of one waiting caller does not
cancel the shared provider work. The `none` mode does not combine concurrent
calls.

## Materialization and Resolution

During planning and materialization Contract4Agents:

1. verifies that every referenced datasource and external context exists;
2. verifies input and output types;
3. requires a compatible target binding;
4. imports and inspects callable signatures when the binding supports it;
5. records the provider, provenance, rendering, caching, and sensitivity in the
   immutable plan;
6. wires the implementation into the native graph;
7. emits materialization evidence with stable semantic IDs.

Signature inspection does not call the resolver, but importing its module can
execute module-level code. Use bindings from application code you trust.

During execution, the runtime or host resolves declared values, validates the
result shape, applies rendering and redaction, records cache behavior, and emits
normalized context/datasource events. Resolution never scans arbitrary installed
modules or invents an undeclared provider.

A datasource or external-context provider can return ordinary structural data
or an application Pydantic model. The runtime converts nested Pydantic models
to ordinary Python data before the generated strict adapter validates the
declared context type. Provider return annotations are not authoritative.
Datasources and external-context providers use the same host-callable boundary
as Python tools. The boundary validates arguments once in Python mode. Thus an
aware contract `datetime` reaches application code as an aware Python
`datetime`, including when the provider SDK supplied an RFC 3339 string. The
validated Python arguments also form datasource cache keys. The runtime runs a
synchronous provider on a worker thread so that it does not block the event-loop
thread. It awaits an asynchronous provider directly.

The host remains responsible for business rules, cross-field rules, domain
model construction, retries, deadlines, and provider lifecycle. Normal
checking, planning, and materialization inspect callable shape but do not call
the provider. The first real result is validated only when the application
resolves context at runtime.

The materialized graph exposes this runtime directly:

```python
from contract4agents.tracing import RecordingNormalizedTraceSink

trace_sink = RecordingNormalizedTraceSink()
system = materialize(
    "agent_contracts",
    target="openai",
    profile="production",
    normalized_trace_sink=trace_sink,
)
agent = system.agents["SupportAgent"]
context = await system.resolve_context_for_agent(
    agent,
    {"request": request},
    run_id=run_id,
    thread_id=thread_id,
)
```

`NormalizedTraceSink` is shared by context resolution, provider response
normalization, and trace processors. Use `AtomicTraceFileSink` when normalized
events need crash-safe single-process JSONL persistence. The host still owns
workflow-state transactions, durable recovery policy, and multi-process
coordination.

The result contains typed values plus audience-safe rendered forms. Run and
thread cache scopes are enforced by the resolver, and every resolution emits a
normalized event carrying the contract, plan, agent, context, and datasource
identities without copying the resolved value into generic trace data.

## Failures

Missing providers, type mismatches, ambiguous origins, binding import failures,
unsupported rendering/caching guarantees, and sensitive-value exposure are
failures or explicit plan caveats according to requiredness. They are never
silently treated as resolved context.
