"""Materialize one contract agent for the Metacognitron engine."""

from __future__ import annotations

import inspect
import json
import time
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from importlib import import_module
from importlib.resources import files
from pathlib import Path
from types import ModuleType
from typing import Protocol, cast
from uuid import uuid4

from jsonschema.exceptions import ValidationError as SchemaError
from pydantic import BaseModel, TypeAdapter, ValidationError

from contract4agents._portable_validation import validate_portable_json_schema
from contract4agents._strict_json import decode_json
from contract4agents.adapters._metacognitron import metacognitron_planner_capabilities
from contract4agents.adapters._native_names import NativeNameRegistry, native_name
from contract4agents.compiler import CompilerArtifacts
from contract4agents.ir import CanonicalIR, FrozenMap, NamedTypeRef, SemanticId
from contract4agents.materialization._configuration import configuration_evidence
from contract4agents.materialization._context import ContextRuntime
from contract4agents.materialization._errors import MaterializationError, MaterializationIssue
from contract4agents.materialization._host_callables import HostCallableBoundary
from contract4agents.materialization._models import (
    GraphValidationEvidence,
    NativeAgentGraph,
    SchemaConformanceEvidence,
)
from contract4agents.materialization._tracing import MaterializationTraceSink, _emit_materialization_events
from contract4agents.materialization._types import GeneratedType, build_parameter_model, type_adapter_for
from contract4agents.planning import AgentPlan, MaterializationPlan, PlannerCapabilities
from contract4agents.runtime import EnvironmentProvider
from contract4agents.target_bindings import TargetBinding
from contract4agents.tracing import NormalizedTraceSink, TraceEvent, TraceRunContext, TraceSemanticRefs

_BUILT_IN_TOOLS = ("edit_context", "read_artifact", "read_context")
_EMPTY_INPUT = {"type": "object", "properties": {}, "additionalProperties": False}
_OUTPUT_MODE = "completion_validator"
_HOSTED_SEARCH_NAME = "web_search"


class _Engine(Protocol):
    def add_instructions(self, text: str) -> None: ...

    async def run(self) -> str: ...


@dataclass(frozen=True)
class _HostTool:
    name: str
    grant_id: SemanticId
    description: str
    boundary: HostCallableBoundary

    def definition(self) -> dict[str, object]:
        adapter = self.boundary.input_adapter
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": adapter.json_schema() if adapter is not None else deepcopy(_EMPTY_INPUT),
        }


@dataclass(frozen=True)
class _HostedSearch:
    grant_id: SemanticId
    name: str = _HOSTED_SEARCH_NAME


@dataclass(frozen=True)
class _ToolSet:
    tools: FrozenMap[str, _HostTool]
    backend: ModuleType

    def definitions(self) -> list[dict[str, object]]:
        return [tool.definition() for tool in self.tools.values()]

    async def execute(self, name: str, arguments: dict[str, object], call_id: str) -> object:
        tool = self.tools.get(name)
        if tool is None:
            raise self.backend.ToolRejectedError("The contract does not grant this tool.")
        try:
            validated = tool.boundary.validate_arguments(arguments)
        except ValueError as exc:
            raise self.backend.ToolRejectedError("Tool arguments do not satisfy the contract.") from exc
        return (await tool.boundary.invoke_validated(validated)).json_value


@dataclass(frozen=True)
class _OutputValidator:
    schema_json: str
    adapter: TypeAdapter[object]

    def validate(self, text: str) -> object:
        value = decode_json(text)
        schema: dict[str, object] = json.loads(self.schema_json)
        validate_portable_json_schema(value, schema)
        return self.adapter.validate_json(text, strict=True)


@dataclass(frozen=True)
class MetacognitronAgent:
    """Generated invocation boundary for one contract agent."""

    id: SemanticId
    name: str
    model: str
    instructions: str
    input_type: type[BaseModel] | None
    _output: _OutputValidator
    _tools: _ToolSet
    _hosted_search: _HostedSearch | None
    _plan: MaterializationPlan
    _trace: NormalizedTraceSink

    async def run(
        self,
        inputs: Mapping[str, object],
        *,
        provider: object,
        run_root: Path,
        limits: object | None = None,
        host_instructions: str = "",
    ) -> object:
        """Validate inputs and run with a host-supplied provider and limits."""

        try:
            if not isinstance(inputs, Mapping) or (self.input_type is None and inputs):
                raise ValueError("Invalid invocation inputs")
            task = self.input_type.model_validate(inputs).model_dump_json() if self.input_type else "{}"
        except ValueError:
            raise MaterializationError(
                (MaterializationIssue("MAT700", "Invocation inputs do not satisfy the contract", self.id),)
            ) from None

        run_id = uuid4().hex
        directory = run_root / run_id
        directory.mkdir(parents=True)
        backend = self._tools.backend
        trace_context = TraceRunContext(run_id, run_id, self._plan.contract_digest, self._plan.plan_digest)
        event_number = 0

        def emit(event_type: str) -> None:
            nonlocal event_number
            event_number += 1
            self._trace.emit(TraceEvent(
                trace_context, f"{run_id}-{event_number}", None, event_type, time.time(), TraceSemanticRefs(self.id),
                data={"validation_phase": "contract_structure"},
            ))

        accepted: tuple[str, object] | None = None
        rejected_answer = False

        def validate_answer(answer: str) -> str | None:
            nonlocal accepted, rejected_answer
            accepted = None
            rejected_answer = False
            try:
                value = self._output.validate(answer)
            except SchemaError as exc:
                rejected_answer = True
                return f"The result fails the JSON Schema rule {exc.validator}. Check the required fields and types."
            except (ValidationError, ValueError):
                rejected_answer = True
                return "Return one valid JSON value that matches the declared output type."
            accepted = (answer, value)
            return None

        engine_options = {"web_search": True} if self._hosted_search is not None else {}
        engine = cast(_Engine, backend.Engine(
            run_id=run_id,
            agent_id=str(self.id),
            task=task,
            provider=provider,
            store=backend.RunStore(directory),
            ledger=backend.ExpenseLedger(directory / "usage.jsonl"),
            tools=self._tools,
            limits=limits if limits is not None else backend.Limits(),
            model=self.model,
            completion_validator=validate_answer,
            **engine_options,
        ))
        engine.add_instructions(self.instructions)
        if host_instructions:
            engine.add_instructions(host_instructions)
        try:
            result = await engine.run()
        except backend.RunLimitError:
            if rejected_answer:
                emit("output.schema_failed")
            raise
        if accepted is None or result != accepted[0]:
            raise RuntimeError("Metacognitron completed without the validated answer.")
        emit("output.accepted")
        return accepted[1]


class MetacognitronMaterializationProvider:
    """Build the generated Metacognitron invocation boundary."""

    adapter = "metacognitron"

    def planner_capabilities(self, environment: EnvironmentProvider | None) -> PlannerCapabilities:
        return metacognitron_planner_capabilities()

    def build_graph(
        self,
        *,
        ir: CanonicalIR,
        artifacts: CompilerArtifacts,
        target: TargetBinding,
        plan: MaterializationPlan,
        implementations: FrozenMap[SemanticId, object],
        input_types: FrozenMap[SemanticId, type[BaseModel] | None],
        output_types: FrozenMap[str, GeneratedType],
        context_runtime: ContextRuntime,
        environment: EnvironmentProvider | None,
        materialization_trace_sink: MaterializationTraceSink,
    ) -> NativeAgentGraph:
        backend = _load_backend()
        (agent_plan,) = plan.agents.values()
        names = NativeNameRegistry()
        tools: dict[str, _HostTool] = {}
        hosted_search: _HostedSearch | None = None
        for grant in plan.grants.values():
            if grant.availability != "enabled":
                continue
            binding = plan.bindings[grant.capability_id]
            if binding.execution == "provider_hosted":
                if "web_search" not in inspect.signature(backend.Engine).parameters:
                    raise MaterializationError((MaterializationIssue(
                        "MAT702", "This grant requires a Metacognitron Engine with web_search support", grant.id,
                    ),))
                hosted_search = _HostedSearch(grant.id)
                continue
            capability = ir.capabilities[grant.capability_id]
            name = names.assign("tool", capability.id)
            if name in _BUILT_IN_TOOLS:
                raise MaterializationError(
                    (MaterializationIssue("MAT701", "Host tool name collides with an engine tool", grant.id),)
                )
            boundary = HostCallableBoundary.create(
                capability.name,
                implementations[capability.id],
                build_parameter_model(f"{name}Input", capability.parameters, output_types),
                type_adapter_for(capability.output_type, output_types),
            )
            tools[name] = _HostTool(name, grant.id, capability.description or capability.name, boundary)

        output_adapter = type_adapter_for(agent_plan.output_type, output_types)
        schema = (
            artifacts.schemas[agent_plan.output_type.type_id.parts[0]]
            if isinstance(agent_plan.output_type, NamedTypeRef)
            else output_adapter.json_schema()
        )
        schema_json = json.dumps(schema, ensure_ascii=False, sort_keys=True)
        instructions = artifacts.instructions[agent_plan.name]
        native_agent = MetacognitronAgent(
            agent_plan.id,
            agent_plan.name,
            agent_plan.model,
            _render_instructions(instructions, schema_json),
            input_types[agent_plan.id],
            _OutputValidator(schema_json, output_adapter),
            _ToolSet(FrozenMap(tools), backend),
            hosted_search,
            plan,
            context_runtime.trace_sink,
        )
        validation = _graph_evidence(
            native_agent, plan, agent_plan, instructions, schema, input_types[agent_plan.id],
        )
        _emit_materialization_events(materialization_trace_sink, ir, plan)
        grants: dict[SemanticId, object] = {tool.grant_id: tool for tool in tools.values()}
        if hosted_search is not None:
            grants[hosted_search.grant_id] = hosted_search
        return NativeAgentGraph(
            agents=FrozenMap({agent_plan.id: native_agent}),
            input_types=input_types,
            output_types=output_types,
            implementations=implementations,
            grant_objects=FrozenMap(grants),
            composition_objects=FrozenMap(),
            context=context_runtime,
            environment_evidence=(),
            validation=validation,
        )


def _load_backend() -> ModuleType:
    try:
        backend = import_module("metacognitron")
    except ModuleNotFoundError as exc:
        raise MaterializationError((MaterializationIssue(
            "MAT702",
            "Install Metacognitron with its dependencies in a Python 3.14 environment to materialize this target",
        ),)) from exc
    if "completion_validator" not in inspect.signature(backend.Engine).parameters:
        raise MaterializationError((MaterializationIssue(
            "MAT702", "The Metacognitron target requires an Engine with completion_validator",
        ),))
    return backend


def _render_instructions(instructions: str, schema_json: str) -> str:
    template = files("contract4agents.adapters").joinpath(
        "prompts/metacognitron/structured_output.md",
    ).read_text(encoding="utf-8")
    return f"{instructions}\n\n{template.replace('{{OUTPUT_SCHEMA}}', schema_json)}"


def _graph_evidence(
    agent: MetacognitronAgent,
    plan: MaterializationPlan,
    agent_plan: AgentPlan,
    instructions: str,
    schema: Mapping[str, object],
    input_type: type[BaseModel] | None,
) -> GraphValidationEvidence:
    expected_tools = {
        grant.id: (
            _HOSTED_SEARCH_NAME
            if plan.bindings[grant.capability_id].execution == "provider_hosted"
            else native_name("tool", grant.capability_id)
        )
        for grant in plan.grants.values()
        if grant.availability == "enabled"
    }
    observed_tools = {tool.grant_id: tool.name for tool in agent._tools.tools.values()}
    advertised_tools = [str(tool["name"]) for tool in agent._tools.definitions()]
    if agent._hosted_search is not None:
        observed_tools[agent._hosted_search.grant_id] = agent._hosted_search.name
        advertised_tools.append(agent._hosted_search.name)
    records = [
        ("agent.name", agent_plan.name, agent.name),
        ("agent.identity", str(agent_plan.id), str(agent.id)),
        ("agent.model", agent_plan.model, agent.model),
        ("agent.model_options", dict(agent_plan.model_options), {}),
        ("agent.output_type", schema, json.loads(agent._output.schema_json)),
        ("agent.output_mode", _OUTPUT_MODE, _OUTPUT_MODE),
        (
            "agent.instructions",
            _render_instructions(instructions, json.dumps(schema, ensure_ascii=False, sort_keys=True)),
            agent.instructions,
        ),
        (
            "agent.tools",
            sorted((*expected_tools.values(), *_BUILT_IN_TOOLS)),
            sorted((*advertised_tools, *_BUILT_IN_TOOLS)),
        ),
        ("agent.handoffs", [], []),
    ]
    configuration = [
        configuration_evidence(agent.id, path, planned, observed, source="generated_wrapper",
                               safe=path != "agent.instructions")
        for path, planned, observed in records
    ]
    for grant_id, name in expected_tools.items():
        configuration.extend((
            configuration_evidence(
                grant_id, "grant.identity", name, observed_tools.get(grant_id), source="generated_wrapper",
            ),
            configuration_evidence(
                grant_id, "grant.approval", plan.grants[grant_id].authorization, "preapproved",
                source="adapter_boundary",
            ),
        ))
    evidence = GraphValidationEvidence(
        plan.adapter.name,
        plan.adapter.version,
        plan.contract_digest,
        plan.plan_digest,
        (agent.id,),
        tuple(expected_tools),
        (),
        (
            SchemaConformanceEvidence(
                agent.id, "agent_input",
                input_type.model_json_schema() if input_type else _EMPTY_INPUT,
                agent.input_type.model_json_schema() if agent.input_type else _EMPTY_INPUT,
            ),
            SchemaConformanceEvidence(agent.id, "agent_output", schema, json.loads(agent._output.schema_json)),
        ),
        tuple(configuration),
    )
    if not evidence.complete:
        raise MaterializationError(
            (MaterializationIssue("MAT703", "Generated Metacognitron configuration differs from the plan", agent.id),)
        )
    return evidence
