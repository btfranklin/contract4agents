# CLI Reference

Start with `check` to find contract errors. Use `compile` to write schemas,
instructions, and summaries, or `generate` to write Python and TypeScript types.
Use `plan` to inspect how a selected SDK target will represent the contract.
The Python `materialize()` API constructs the SDK objects; there is no
materialization CLI command. The eval, assessment, assurance, visualization,
and diff commands are optional review tools. They are not the main build path.

Commands that accept `[ROOT]` default to the current directory. `diff` requires
two project paths. Repository development examples add the `pdm run` prefix.

## `check [ROOT]`

Parse portable source and run semantic analysis. If
`ROOT/contract4agents.targets.toml` exists, also validate its schema, every
declared target's canonical binding coverage and callable shape, and every named
profile's canonical-agent coverage. Python modules may be imported to inspect
bound functions. The functions are not invoked, but their module-level code can
run during import. Without a target-binding file, the check remains
provider-neutral.

```bash
contract4agents check agent_contracts
```

Success prints `Contract4Agents check passed`.

## `compile [ROOT]`

Compile provider-neutral canonical IR and artifacts.

```bash
contract4agents compile agent_contracts --out .contract/build
contract4agents compile agent_contracts --out .contract/build --check
```

Options:

- `--out PATH`: output root; default `.contract/build`.
- `--check`: write nothing and fail if managed artifacts are stale.

Managed output includes canonical IR and digest, JSON Schemas, audience-safe
instructions, generated reviewer docs, and `compiler-manifest.json`.
`COMPILE001` reports stale output. `COMPILE002` rejects unsafe destinations,
including locally modified or unrecognized files. `COMPILE004` identifies
recovery material that needs inspection. `COMPILE005` means the destination is
locked. See [compiler ownership and recovery](../compiler/compiler-outputs.md#ownership-and-migration)
before refreshing an older or interrupted build.

## `generate [ROOT]`

Write only application-consumed language source derived from canonical IR.

```bash
contract4agents generate agent_contracts --target python --out .contract/generated
contract4agents generate agent_contracts --target python --out .contract/generated --check
contract4agents generate agent_contracts \
  --target python --target typescript --out .contract/generated
```

Options:

- `--target [python|typescript]`: required generated-source target; repeat the
  option to select both targets.
- `--out PATH`: output root; default `.contract/generated`.
- `--check`: fail when selected generated source is missing, modified, or stale.

The `python` target emits an importable package with Pydantic models and a
package initializer. The `typescript` target emits TypeScript interfaces and
their Zod schemas. Run `generate` only for targets the application consumes,
commonly into a dedicated checked-in generated directory. Generated files
remain machine-owned and must not be edited.

## `harness-config [ROOT]`

Generate reviewed AWS CLI `create-harness` input files without AWS access.

```bash
contract4agents harness-config agent_contracts --target harness --profile test \
  --out .contract/harness
```

`--target` and `--profile` are required. `--bindings PATH` selects a complete
binding file. `--out PATH` defaults to `.contract/harness`. The directory
contains one request per agent and an identity manifest. See the
[Harness target reference](agentcore-harness-adapter.md).

## `plan [ROOT]`

Resolve a target/profile plan without constructing native agents or calling
tool implementations. Binding inspection can execute module-level code during
Python imports.

```bash
contract4agents plan agent_contracts \
  --target openai \
  --profile production \
  --out .contract/build/production-plan.json
```

Options:

- `--target NAME`: required adapter target.
- `--profile NAME`: required complete profile.
- `--bindings PATH`: optional binding document override; default
  `ROOT/contract4agents.targets.toml`.
- `--out PATH`: write JSON; otherwise print to stdout.

Planning validates target-binding coverage and inspectable callable shape, then
resolves models, implementations, grants, composition, controls, isolation,
host obligations, caveats, and expected event types. Required degraded or
unsupported guarantees fail the command.

## `visualize [ROOT]`

Write a static declared, planned, observed, and assured review graph from the
evidence supplied.

```bash
contract4agents visualize agent_contracts \
  --target openai \
  --profile production \
  --trace run.trace.jsonl \
  --out .contract/build/visualization
```

Options:

- `--target NAME` and `--profile NAME`: optional together; add planned truth.
- `--bindings PATH`: optional binding override for planned truth.
- `--trace PATH`: optional normalized trace; add observed truth. With a plan,
  the command also assesses controls for the assured layer.
- `--out PATH`: default `.contract/build/visualization`.

The command writes deterministic graph data, Mermaid source, and standalone
HTML. Missing layers remain visibly unavailable rather than inferred.

## `eval replay [ROOT]`

Assess a target/profile eval campaign from supplied normalized contract-bound
evidence. Replay does not materialize or invoke the planned graph.

```bash
contract4agents eval replay agent_contracts \
  --target openai \
  --profile test \
  --trials 5 \
  --min-pass-rate 0.8 \
  --max-violation-rate 0.1 \
  --out .contract/eval-replay.json
```

Options:

- `--target NAME`: required.
- `--profile NAME`: required.
- `--bindings PATH`: optional target-binding override.
- `--data PATH`: file-backed replay data; default `ROOT/eval-data.json`.
- `--trials N`: trials per eval case; default `1`.
- `--min-pass-rate RATE`: optional campaign threshold from `0` to `1`.
- `--max-violation-rate RATE`: optional threshold from `0` to `1`.
- `--out PATH`: default `ROOT/.contract/eval-replay.json`.

The command compiles, plans, derives the runtime inventory, runs every canonical
eval case through `FileEvalProvider`, and assesses the supplied output, trace,
closure, and judge evidence against expectations, controls, and quality
rubrics. The report contains an invocation digest and an explicit redacted
`report` projection rather than raw invocation, host-context, or evaluator-truth
values. Any violated or unverified trial or failed threshold produces a nonzero
exit.

## `assess [ROOT]`

Apply the same contract control assessor to an existing normalized trace.

```bash
contract4agents assess agent_contracts \
  --target openai \
  --profile production \
  --trace run.trace.jsonl \
  --trace-closure run.trace-closure.json
```

Options:

- `--target NAME`, `--profile NAME`: required.
- `--bindings PATH`: optional binding override.
- `--trace PATH`: required normalized trace JSONL.
- `--trace-closure PATH`: optional versioned `TraceClosureManifest` JSON. It is
  required for negative, upper-bound, and other absence-dependent passes. The
  current v1 manifest must match the trace's exact ordered event frontier.
- `--run-id ID`: optional run selection.

Every control result is printed. Violated or unverified controls produce a
nonzero exit. Assessment derives behavioral requirements from contracts; there
is no separate behavioral rule file. A continuous monitoring service may run
this assessment whenever a complete trace arrives, but the command itself does
not watch a live system. Evidence that does not conform to the selected
contract and plan—such as digest mismatches, undeclared capabilities, or tool
events without exact grant identity—is rejected before controls are assessed.

## `assure [ROOT]`

Assemble a deterministic assurance bundle from declared, planned, and available
observed evidence.

```bash
contract4agents assure agent_contracts \
  --target openai \
  --profile production \
  --materialization-evidence materialization-conformance.json \
  --trace run.trace.jsonl \
  --trace-closure run.trace-closure.json \
  --run-spec-evidence run-spec-evidence.json \
  --eval-results .contract/eval-results.json \
  --provenance provenance.json \
  --out .contract/assurance
```

Options:

- `--target NAME`, `--profile NAME`: required.
- `--bindings PATH`: optional binding override.
- `--materialization-evidence PATH`: optional graph validation evidence from
  `materialize(...).validation`. It must contain complete configuration
  and schema conformance records for a complete bundle.
- `--trace PATH`: optional normalized trace.
- `--trace-closure PATH`: optional versioned closure manifest covering every
  trace run at its exact ordered event frontier.
- `--run-spec-evidence PATH`: optional versioned raw assessment manifest with
  one explicit `RunSpecSelection` per run and `RunSpecEvidence` for every
  non-null selection.
- `--eval-results PATH`: optional eval report JSON.
- `--provenance PATH`: optional provenance JSON.
- `--out PATH`: default `.contract/assurance`.

Missing optional evidence is recorded as an explicit bundle diagnostic. It is
never synthesized into a passing result.

The CLI validates exact run coverage, assesses raw run-spec evidence itself,
and writes the resulting selections and results into the bundle. It never
accepts caller-authored `RunSpecResult` objects as proof. A null selection
attests that no declared run spec applied and cannot carry assessment evidence.

## `diff BEFORE AFTER`

Compare the semantic changes between two external contract projects.

```bash
contract4agents diff approved-contracts candidate-contracts \
  --out .contract/semantic-diff.json
```

Without `--out`, JSON is printed to stdout. The diff classifies changes in
capability access, authorization, schemas, context, isolation,
controls, audiences, quality, and eval coverage.

## Exit and Error Behavior

Commands emit structured diagnostics to stderr where available and use nonzero
exit status for parse/semantic errors, binding failures, unsupported required
guarantees, invalid traces, violated/unverified control gates, failed eval
campaigns, stale generated output, and unsafe output paths.

Repository documentation validation is available as `pdm run docs-check`; it is
not an installed Contract4Agents command.
