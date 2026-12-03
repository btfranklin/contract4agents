# Metacognitron Target

Use this target to run one contract agent with Metacognitron. The host
supplies the provider and a directory for run records.

## Setup

Planning uses the base Contract4Agents installation. To materialize and invoke
the target, make Metacognitron available in the same Python 3.14 environment.
Use a Metacognitron checkout that provides the
`Engine(completion_validator=...)` argument.

Select `adapter = "metacognitron"` in `contract4agents.targets.toml`.
For example, bind the declared `source.read` tool to the host function
`source_tools.read`.

```toml
schema_version = "1"

[targets.review]
adapter = "metacognitron"

[targets.review.profiles.offline]
default_model = "gpt-6-luna"

[targets.review.tools."source.read"]
python = "source_tools:read"
```

## Invoke the Agent

Use `plan_project()` to check the target. Use `materialize()` to get the
generated runner. Call `run()` with inputs that match the agent signature.

```python
from pathlib import Path

from contract4agents import materialize
from contract4agents.adapters.metacognitron import MetacognitronAgent
from metacognitron import Limits


async def review(project_root: Path, run_root: Path, provider: object) -> object:
    system = materialize(project_root, target="review", profile="offline")
    agent = system.agents["Review"]
    assert isinstance(agent, MetacognitronAgent)
    return await agent.run(
        {"path": "report.txt"},
        provider=provider,
        run_root=run_root,
        limits=Limits(max_calls=4),
    )
```

The adapter validates inputs before it starts a run. It adds the compiled
instructions and the output schema to protected engine instructions. The host
can supply additional protected instructions with `host_instructions`.
Each invocation gets a new engine, run store, and usage ledger. The engine
stores requests, replies, tool results, and checkpoints under the run root.
Select a run root that is appropriate for the data in these records.

The engine validates a final reply before it records completion. An invalid
reply uses one call and gives the model a correction. If the limits prevent
another call, the engine stops with an error. A valid reply returns the
generated Python value. The calling application owns decisions that need
evidence or rules outside the contract schema.

## Hosted Web Search

To give an agent access to hosted search, declare a read-only
`web.search(query: string)` tool and add this grant to the agent.

```contract
    use web.search:
        availability = enabled
        authorization = preapproved
        execution = provider_hosted
```

Bind the tool in the Metacognitron target.

```toml
[targets.review.tools."web.search"]
provider = "metacognitron"
tool = "web_search"
```

Use a Metacognitron engine that accepts `web_search` and supply a provider
that supports hosted search. The locator selects the engine capability.
The provider supplies the search query, performs the search, and returns
its evidence through Metacognitron. Contract4Agents validates the agent's
final typed result. The provider handles the search arguments and results.
The target accepts only the two locator keys shown above. An absent or
denied grant keeps hosted search off.

## Required Capabilities

The adapter exposes enabled, preapproved Python host tools. It checks the
grant and the typed arguments before it calls the implementation. It checks
the return value before it sends that value to the model. Metacognitron also
provides `read_context`, `edit_context`, and `read_artifact` for the current run.

Planning rejects multiple agents, approval-required grants, remote or
other provider-hosted tools, named execution environments used by grants, isolation
profiles, delegation, handoffs, and context slots. It also rejects required
controls that need an assessment mechanism outside the supported planning
and output checks. Only model selection is supported in target profiles.
