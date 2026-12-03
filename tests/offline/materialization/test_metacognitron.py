"""Test the optional adapter without installing its runtime."""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Protocol, cast

import pytest
from pydantic import BaseModel

from contract4agents import materialize, plan_project
from contract4agents.adapters.metacognitron import MetacognitronAgent
from contract4agents.ir import semantic_id
from contract4agents.materialization import MaterializationError
from contract4agents.planning import PlanningError
from contract4agents.tracing import RecordingNormalizedTraceSink

_CONTRACT = '''enum Status:
    "accepted"
    "failed"

type Result:
    status: Status

tool source.read(path: string) -> string:
    description = "Read a fixture file."
    side_effect = false

agent Review(path: string) -> Result:
    use source.read:
        availability = enabled
        authorization = preapproved
        execution = host
    goal = "Review the requested path."
'''


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delitem(sys.modules, "metacognitron_fixture_tools", raising=False)
    (tmp_path / "metacognitron_fixture_tools.py").write_text(
        'def read(path: str) -> str:\n    return f"Read {path}"\n',
    )
    (tmp_path / "project.contract").write_text(_CONTRACT)
    (tmp_path / "contract4agents.targets.toml").write_text('''
schema_version = "1"
[targets.test]
adapter = "metacognitron"
[targets.test.profiles.offline]
default_model = "fixture-model"
[targets.test.tools."source.read"]
python = "metacognitron_fixture_tools:read"
''')
    return tmp_path


def test_planning_does_not_load_metacognitron(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "metacognitron", None)
    system = plan_project(project, target="test", profile="offline")
    assert system.plan.adapter.name == "metacognitron"
    assert len(system.plan.grants) == 1
    with pytest.raises(MaterializationError, match="Install Metacognitron"):
        materialize(project, target="test", profile="offline")


def test_planning_rejects_required_approval(project: Path) -> None:
    (project / "project.contract").write_text(_CONTRACT.replace("preapproved", "approval_required"))
    with pytest.raises(PlanningError, match="approval support is unavailable"):
        plan_project(project, target="test", profile="offline")


def test_planning_rejects_named_environment(project: Path) -> None:
    (project / "project.contract").write_text(_CONTRACT.replace("execution = host", "execution = isolated"))
    binding = project / "contract4agents.targets.toml"
    binding.write_text(binding.read_text() + '\n[targets.test.environments.isolated]\nprovider = "in_process"\n')
    with pytest.raises(PlanningError, match="execution or isolation context"):
        plan_project(project, target="test", profile="offline")


def test_planning_rejects_isolation_and_composition(project: Path) -> None:
    (project / "project.contract").write_text(_CONTRACT + '''
agent Worker(path: string) -> Result:
    goal = "Review a path."

composition review_more from Review to Worker:
    mode = delegate
    description = "Review another path."
    history = none
    map path = input.path

isolation Restricted:
    capabilities = declared_only
    network = denied
''')
    with pytest.raises(MaterializationError, match="requires exactly one agent") as error:
        plan_project(project, target="test", profile="offline")
    assert "isolation:Restricted" in str(error.value)
    assert "review_more" in str(error.value)


def test_planning_rejects_remote_tool(project: Path) -> None:
    binding = project / "contract4agents.targets.toml"
    binding.write_text(binding.read_text().replace(
        'python = "metacognitron_fixture_tools:read"', 'provider = "fixture"',
    ))
    with pytest.raises(MaterializationError, match="requires a Python host tool"):
        plan_project(project, target="test", profile="offline")


_SEARCH_BINDING = (
    '\n[targets.test.tools."web.search"]\n'
    'provider = "metacognitron"\n'
    'tool = "web_search"\n'
)


def _add_search(project: Path, grant_policy: str, binding: str = _SEARCH_BINDING) -> None:
    contract = _CONTRACT + """
tool web.search(query: string) -> string:
    description = "Search the public web."
    side_effect = false
"""
    (project / "project.contract").write_text(contract.replace(
        '    goal = "Review the requested path."',
        f'    use web.search:\n{grant_policy}    goal = "Review the requested path."',
    ))
    if binding:
        bindings = project / "contract4agents.targets.toml"
        bindings.write_text(bindings.read_text() + binding)


_SEARCH_POLICY = (
    "        availability = enabled\n"
    "        authorization = preapproved\n"
    "        execution = provider_hosted\n"
)


@pytest.mark.parametrize(
    "policy",
    (
        _SEARCH_POLICY.replace("preapproved", "approval_required"),
        _SEARCH_POLICY.replace("provider_hosted", "host"),
    ),
)
def test_plan_rejects_unsupported_hosted_search_policy(project: Path, policy: str) -> None:
    _add_search(project, policy)
    with pytest.raises(PlanningError, match="web.search"):
        plan_project(project, target="test", profile="offline")


def test_plan_rejects_hosted_search_options(project: Path) -> None:
    _add_search(project, _SEARCH_POLICY, _SEARCH_BINDING + 'search_context_size = "low"\n')
    with pytest.raises(MaterializationError, match="Unsupported hosted web search locator or options"):
        plan_project(project, target="test", profile="offline")


def test_hosted_search_requires_an_engine_with_search(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _add_search(project, _SEARCH_POLICY)

    class OldEngine:
        def __init__(self, *, completion_validator: Callable[[str], str | None]) -> None:
            pass

    class OldBackend(ModuleType):
        Engine = OldEngine

    monkeypatch.setitem(sys.modules, "metacognitron", OldBackend("metacognitron"))
    with pytest.raises(MaterializationError, match="Engine with web_search support"):
        materialize(project, target="test", profile="offline")


class _ToolRejectedError(RuntimeError):
    pass


class _Tools(Protocol):
    def definitions(self) -> list[dict[str, object]]: ...

    async def execute(self, name: str, arguments: dict[str, object], call_id: str) -> object: ...


@dataclass(frozen=True)
class _FixtureProvider:
    expect_search: bool


class _FixtureEngine:
    def __init__(
        self,
        *,
        task: str,
        tools: _Tools,
        completion_validator: Callable[[str], str | None],
        web_search: bool = False,
        provider: _FixtureProvider,
        **kwargs: object,
    ) -> None:
        assert web_search == provider.expect_search
        self.task = task
        self.tools = tools
        self.validator = completion_validator
        self.instructions = ""

    def add_instructions(self, text: str) -> None:
        self.instructions += text

    async def run(self) -> str:
        assert self.task == '{"path":"fixture.txt"}'
        assert "Review the requested path." in self.instructions
        assert "Host role guidance." in self.instructions
        (definition,) = self.tools.definitions()
        name = cast(str, definition["name"])
        with pytest.raises(_ToolRejectedError, match="does not grant"):
            await self.tools.execute("ungranted", {}, "unknown")
        with pytest.raises(_ToolRejectedError, match="does not grant"):
            await self.tools.execute("web_search", {"query": "fixture"}, "hosted")
        with pytest.raises(_ToolRejectedError, match="arguments"):
            await self.tools.execute(name, {"path": 1}, "invalid")
        assert await self.tools.execute(name, {"path": "fixture.txt"}, "read") == "Read fixture.txt"
        assert self.validator('{"status":"accepted","status":"accepted"}')
        assert self.validator('{"status":"other"}')
        answer = '{"status":"accepted"}'
        assert self.validator(answer) is None
        return answer


class _FixtureBackend(ModuleType):
    Engine = _FixtureEngine
    RunStore = str
    ExpenseLedger = str
    ToolRejectedError = _ToolRejectedError


@pytest.mark.asyncio
@pytest.mark.parametrize("search", ["absent", "denied", "enabled"])
async def test_adapter_validates_tools_and_completion(
    project: Path, monkeypatch: pytest.MonkeyPatch, search: str,
) -> None:
    if search == "denied":
        _add_search(project, "        availability = denied\n", "")
    if search == "enabled":
        _add_search(project, _SEARCH_POLICY)

    monkeypatch.setitem(sys.modules, "metacognitron", _FixtureBackend("metacognitron"))
    trace = RecordingNormalizedTraceSink()
    system = materialize(project, target="test", profile="offline", normalized_trace_sink=trace)

    assert system.validation.complete
    search_id = semantic_id("tool", "web.search")
    if search == "enabled":
        assert system.plan.bindings[search_id].execution == "provider_hosted"
        assert search_id not in system.graph.implementations
        assert len(system.graph.grant_objects) == 2
    else:
        assert search_id not in system.plan.bindings
        assert len(system.graph.grant_objects) == 1
    agent = system.agents["Review"]
    assert isinstance(agent, MetacognitronAgent)
    run_root = project / "runs"
    with pytest.raises(MaterializationError, match="Invocation inputs"):
        await agent.run({"path": 1}, provider=object(), run_root=run_root)
    assert not run_root.exists()
    result = await agent.run(
        {"path": "fixture.txt"}, provider=_FixtureProvider(search == "enabled"), run_root=run_root, limits=object(),
        host_instructions="Host role guidance.",
    )
    assert isinstance(result, BaseModel)
    assert result.model_dump() == {"status": "accepted"}
    assert [event.event_type for event in trace.events] == ["output.accepted"]
