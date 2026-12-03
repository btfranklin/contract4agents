"""Planning rules for the single-agent Metacognitron target."""

from collections.abc import Mapping
from pathlib import Path

from contract4agents.diagnostics import Diagnostic
from contract4agents.ir import CanonicalIR, CapabilityIR, CompositionEdgeIR, ControlIR, GrantIR, PrimitiveTypeRef
from contract4agents.planning import (
    AgentPlan,
    BindingKind,
    BindingPlan,
    BindingResolution,
    MappingSupport,
    PlannerCapabilities,
    describe_locator,
)
from contract4agents.target_bindings import BindingEntry, BindingSection, TargetBinding

_UNSUPPORTED = MappingSupport("unsupported", None)
_WEB_SEARCH = {"provider": "metacognitron", "tool": "web_search"}


def _is_web_search_capability(capability: CapabilityIR) -> bool:
    if capability.name != "web.search" or capability.side_effect is not False or len(capability.parameters) != 1:
        return False
    (query,) = capability.parameters
    return query.name == "query" and query.required and query.type_ref == PrimitiveTypeRef("string")


class _MappingResolver:
    def resolve_binding(self, *, kind: BindingKind, locator: Mapping[str, object]) -> BindingResolution:
        description = describe_locator(locator)
        if kind == "tool" and description.is_python_binding:
            return BindingResolution("host", MappingSupport("exact", "host.implementation_binding"))
        if kind == "tool" and locator == _WEB_SEARCH:
            return BindingResolution("provider_hosted", MappingSupport("emulated", "metacognitron.web_search"))
        return BindingResolution(description.execution, _UNSUPPORTED)

    def binding_support(
        self,
        *,
        ir: CanonicalIR,
        capability: CapabilityIR | None,
        kind: BindingKind,
        locator: Mapping[str, object],
        declared: BindingResolution,
    ) -> BindingResolution | None:
        if declared.execution == "provider_hosted" and (
            capability is None or not _is_web_search_capability(capability)
        ):
            return BindingResolution("provider_hosted", _UNSUPPORTED)
        return None

    def approval_support(self, *, grant: GrantIR, binding: BindingPlan) -> MappingSupport:
        return _UNSUPPORTED

    def composition_support(self, *, edge: CompositionEdgeIR, declared: MappingSupport) -> MappingSupport:
        return _UNSUPPORTED

    def grant_support(
        self, *, grant: GrantIR, binding: BindingPlan, named_environment: bool
    ) -> MappingSupport | None:
        if named_environment or grant.isolation_id is not None or grant.authorization != "preapproved":
            return _UNSUPPORTED
        if binding.execution == "provider_hosted" and grant.execution != "provider_hosted":
            return _UNSUPPORTED
        return None

    def control_support(
        self,
        *,
        control: ControlIR,
        agent: AgentPlan | None,
        has_tools: bool,
        tool_bindings: tuple[BindingPlan, ...],
        declared: MappingSupport,
    ) -> MappingSupport | None:
        if control.assessment == "adapter" and agent is not None and control.derived_from == agent.id:
            return MappingSupport("exact", "metacognitron.completion_validator")
        return None


def metacognitron_planner_capabilities() -> PlannerCapabilities:
    return PlannerCapabilities.create(
        adapter="metacognitron",
        version="1",
        mapping_resolver=_MappingResolver(),
    )


def metacognitron_target_binding_validator(
    target_name: str, section: BindingSection, name: str, entry: BindingEntry
) -> tuple[Diagnostic, ...]:
    if section == "tools" and describe_locator(entry.values).is_python_binding:
        return ()
    if section == "tools" and name == "web.search":
        if entry.values == _WEB_SEARCH:
            return ()
        return (Diagnostic(
            "TGT117",
            f"Unsupported hosted web search locator or options for `targets.{target_name}.{section}.{name}`",
            hint='Use only `provider = "metacognitron"` and `tool = "web_search"` for hosted search.',
        ),)
    return (Diagnostic(
        "TGT117",
        f"Metacognitron requires a Python host tool binding for `targets.{target_name}.{section}.{name}`",
    ),)


def metacognitron_target_profile_validator(
    ir: CanonicalIR, target_name: str, target: TargetBinding, project_root: Path
) -> tuple[Diagnostic, ...]:
    diagnostics: list[Diagnostic] = []
    if len(ir.agents) != 1:
        ids = ", ".join(map(str, ir.agents))
        diagnostics.append(Diagnostic("TGT117", f"Metacognitron requires exactly one agent. Found {ids or 'none'}."))
    for kind, items in (
        ("context slot", ir.contexts),
        ("composition edge", ir.composition),
        ("isolation profile", ir.isolation_profiles),
        ("operational control", ir.operational_controls),
    ):
        diagnostics.extend(
            Diagnostic("TGT117", f"Metacognitron does not support {kind} `{identifier}`")
            for identifier in items
        )
    for profile_name, profile in target.profiles.items():
        options = set(profile.options)
        for agent in profile.agents.values():
            options.update(agent.options)
        for option in sorted(options):
            diagnostics.append(Diagnostic(
                "TGT117",
                f"Metacognitron does not support profile option `targets.{target_name}.{profile_name}.{option}`",
            ))
    return tuple(diagnostics)
