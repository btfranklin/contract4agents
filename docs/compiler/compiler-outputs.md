# Compiler Outputs

Use `compile` to write JSON Schemas, agent instructions, and readable summaries
from your contracts. Use `generate` to write Python or TypeScript types that
application code can import. Use the Python `materialize()` API to construct
SDK agents in memory; it does not write application source files.

All three start from the same compiled contract model, called the canonical
intermediate representation (IR):

```text
portable source -> parsed AST -> semantic analysis -> canonical IR -> artifacts
```

Every downstream artifact is derived from the immutable canonical IR. The
compiler never imports target application code and never accepts target-specific
permissions, prompts, schemas, or implementation locators as source authority.

## Managed Artifacts

The default output root is `.contract/build`:

```text
compiler-manifest.json
ir/
  contract.json
  contract-digest.txt
schemas/
  TypeName.json
instructions/
  AgentName.md
docs/
  summary.md
  agents/AgentName.md
```

- `compiler-manifest.json` records the relative path and SHA-256 digest of
  each compiler artifact. Version `1` covers the four managed directories.
  Keep the manifest with the files if you commit or distribute the build.
- `ir/contract.json` is the deterministic serialized semantic model.
- `ir/contract-digest.txt` identifies the exact contract revision used by
  plans, traces, and assurance results.
- `schemas/` contains standalone JSON Schema derived from structural types and
  string enums. Portable string and numeric bounds become `minLength`,
  `maxLength`, `minimum`, and `maximum` keywords. List cardinality becomes
  `minItems` and `maxItems`.
- `instructions/` contains only model-visible goals, guidance, composition
  descriptions, and controls whose audience explicitly includes `model`.
- `docs/` contains reviewer-facing summaries generated from the IR.

Keep authored goals and guidance in each agent's `.agent.contract` source.
The files in `instructions/` are generated from that source and the other
model-visible declarations.

The IR retains tool permissions and output requirements. Target planning uses
these declarations to select supported mappings; target bindings supply the
tool and context implementations.

## Determinism and Freshness

Compilation is deterministic for a given canonical IR.

```bash
pdm run contract4agents compile agent_contracts --out .contract/build
pdm run contract4agents compile agent_contracts --out .contract/build --check
```

`--check` reads the output without creating files, directories, or a lock.
It reports `COMPILE001` for a stale build, including a missing manifest. Follow
the diagnostic to distinguish an ordinary refresh from files that need review.

## Ownership and migration

Use a dedicated output directory. Both `compile_project()` and
`write_artifacts()` inspect all managed directories before replacement.
`compile_project()` also checks the project root and discovered source paths.
The writer leaves adjacent outputs such as visualization and target plans
alone. Keep handwritten files outside `ir/`, `schemas/`, `instructions/`, and
`docs/` under the output root.

- A new or empty destination is ready to use.
- An older build without a manifest can be adopted by running `compile` when
  all managed files match the current generation byte for byte. If contracts
  have changed since the old build, use a fresh destination instead.
- A verified build can be refreshed. The compiler recreates missing artifacts
  and removes obsolete files only when the remaining files match their recorded
  digests.
- `COMPILE002` means the destination is unsafe. Examples include modified or
  unknown files, a malformed manifest, symbolic links at the output root or
  inside managed directories, and paths that would replace source files.
  Preserve the existing tree and compile into a new empty directory. Compare
  the two builds and move any authored work to a safe location before retiring
  the old build. Never edit the manifest to claim an unrelated file.

## Publication and recovery

One writer at a time can publish to a resolved output root. The compiler stages
and verifies the new files, moves the previous generation into a recovery
directory, installs the new manifest last, and verifies the result before
removing the backup. A failed installation triggers rollback. Individual
directories move separately, so readers should wait for the writer to finish
and run `--check` before consuming a build.

1. On `COMPILE005`, wait for the active writer to finish. If it was interrupted,
   confirm that no writer is running before touching `.compiler-lock`. The
   compiler never takes over an existing lock automatically.
2. Preserve a copy of the whole output tree, including hidden directories.
   An interrupted build can leave `.compiler-stage-*` or `.compiler-recovery-*`.
   Remove a confirmed stale lock only if it is an empty directory.
3. On `COMPILE004`, inspect both the output and the named recovery directory.
   Some previous files may already have been restored. Check `unpublished/`
   inside the backup for edits made during publication. Keep these files until
   you have accounted for all local work.
4. Compile to a new empty destination and run `--check` there. Restore any
   needed local work outside its managed directories. If you must reuse the
   original destination, move recovery material to a separate safe location
   before retrying. A remaining recovery directory blocks both checks and writes.

## Generated Application Types

Generation requires at least one explicit language target. Repeat `--target`
to generate both languages:

```bash
contract4agents generate agent_contracts --target python --out src/generated
contract4agents generate agent_contracts --target typescript --out web/generated
contract4agents generate agent_contracts \
  --target python --target typescript --out shared/generated
```

The `python` target emits an importable package with Pydantic models and a
package initializer. The `typescript` target emits TypeScript interfaces and
their Zod schemas. `generate --check` checks only the selected targets, so
separate invocations may safely share an output root. Generated source includes
the contract digest and should not be edited manually. The generated Python
package exposes `__contract4agents_contract_digest__` and
`__contract4agents_codegen_version__`. The generated TypeScript schema module
exports `contract4agentsContractDigest` and
`contract4agentsCodegenVersion`. These runtime values let an application reject
stale generated source before its first provider request.
Generated Pydantic and Zod validators enforce the same portable bounds as the
compiler JSON Schema. String lengths use Unicode code-point counts in all
targets. Datetimes use the shared RFC 3339 subset with a literal `T` and a
required `Z` or numeric offset; generated Python retains aware `datetime`
objects, while generated TypeScript represents the lexical value as a string.

## Target Separation

`contract4agents.targets.toml` is not compiler input. `plan` and `materialize`
join target bindings to the canonical IR after compilation and report target
support without changing portable semantics.

Application code can make the same provider-neutral plan without constructing
native agents:

```python
from contract4agents import plan_project

system = plan_project(
    "agent_contracts",
    target="openai",
    profile="production",
)
print(system.plan.plan_digest)
```

`plan_project()` returns a `PlannedSystem`. `materialize()` returns a
`MaterializedSystem`, which adds native agents to the same compiled artifacts
and plan.

Each planned agent includes its typed invocation parameters. Parameter changes
therefore change the plan digest. Materialization builds one strict input type
per agent and exposes provider-neutral validation and serialization before the
host starts an SDK runner.

Materialization reads the final native configuration and tool/output schemas. It
compares them with the values derived from the contract and plan. A mismatch or
missing required public property stops materialization. The returned
`system.validation` object contains deterministic configuration and schema
conformance records for assurance review. Arbitrary provider option payloads
are represented by digests so credentials do not enter evidence files.
