"""Type and datasource semantic checks."""

from __future__ import annotations

import json
from graphlib import CycleError, TopologicalSorter

from contract4agents._portable_validation import is_portable_datetime
from contract4agents.ast import DatasourceDef, EnumDef, SourceSpan, TypeDef
from contract4agents.diagnostics import Diagnostic
from contract4agents.ir._type_refs import (
    ConstrainedTypeRef,
    ListTypeRef,
    MapTypeRef,
    NamedTypeRef,
    NullableTypeRef,
    PrimitiveTypeRef,
    TypeRef,
    parse_type_ref,
)
from contract4agents.language_spec import CACHE_SCOPES, RENDER_MODES
from contract4agents.parser._values import unquote
from contract4agents.semantic_checks._index import ProjectIndex


def check_types(index: ProjectIndex) -> list[Diagnostic]:
    diagnostics: list[Diagnostic] = []
    # Only omitted defaulted fields cause expansion. Recursive type references alone are safe.
    dependencies: dict[str, set[str]] = {}
    for declaration in index.type_defs.values():
        if isinstance(declaration, EnumDef):
            diagnostics.extend(check_enum(declaration))
        else:
            diagnostics.extend(_check_type(declaration, index, dependencies))
    try:
        TopologicalSorter(dependencies).prepare()
    except CycleError as exc:
        cycle = exc.args[1]
        owner, name = cycle[0].split(".", 1)
        declaration = index.type_defs[owner]
        assert isinstance(declaration, TypeDef)
        span = next(field.span for field in declaration.fields if field.name == name)
        diagnostics.append(Diagnostic("SEM146", f"Recursive default expansion: {' -> '.join(cycle)}", span=span))
    return diagnostics


def _check_type(type_def: TypeDef, index: ProjectIndex, dependencies: dict[str, set[str]]) -> list[Diagnostic]:
    diagnostics: list[Diagnostic] = []
    seen: set[str] = set()
    for field in type_def.fields:
        if field.name in seen:
            diagnostics.append(
                Diagnostic("SEM001", f"Duplicate field `{field.name}` on type `{type_def.name}`", span=field.span)
            )
        seen.add(field.name)
        diagnostics.extend(check_type_ref(field.type_name, index, field.span, f"field `{field.name}`"))
        if field.default is not None:
            raw_type = field.type_name + ("?" if field.nullable else "")
            diagnostics.extend(
                _check_default(
                    type_def.name, field.name, raw_type, field.default, index, field.span,
                    dependencies.setdefault(f"{type_def.name}.{field.name}", set()),
                )
            )
    return diagnostics


def check_enum(enum_def: EnumDef) -> list[Diagnostic]:
    diagnostics: list[Diagnostic] = []
    if not enum_def.values:
        diagnostics.append(
            Diagnostic("SEM014", f"Enum `{enum_def.name}` must declare at least one value", span=enum_def.span)
        )
    seen: set[str] = set()
    for value in enum_def.values:
        if not value:
            diagnostics.append(
                Diagnostic("SEM015", f"Enum `{enum_def.name}` values cannot be empty", span=enum_def.span)
            )
        elif value in seen:
            diagnostics.append(
                Diagnostic(
                    "SEM016",
                    f"Duplicate value `{value}` on enum `{enum_def.name}`",
                    span=enum_def.span,
                )
            )
        seen.add(value)
    return diagnostics


def check_datasource(datasource: DatasourceDef, index: ProjectIndex) -> list[Diagnostic]:
    diagnostics: list[Diagnostic] = []
    diagnostics.extend(check_type_ref(datasource.return_type, index, datasource.span, "datasource output"))
    for parameter in datasource.parameters:
        diagnostics.extend(
            check_type_ref(parameter.type_name, index, parameter.span, f"datasource parameter `{parameter.name}`")
        )
    if datasource.cache not in CACHE_SCOPES:
        diagnostics.append(
            Diagnostic("SEM011", f"Invalid datasource cache scope `{datasource.cache}`", span=datasource.span)
        )
    if datasource.render not in RENDER_MODES:
        diagnostics.append(
            Diagnostic("SEM012", f"Invalid datasource render mode `{datasource.render}`", span=datasource.span)
        )
    if not datasource.description:
        diagnostics.append(
            Diagnostic("SEM013", f"Datasource `{datasource.name}` requires a description", span=datasource.span)
        )
    return diagnostics


def check_type_ref(
    raw_type: str,
    index: ProjectIndex,
    span: SourceSpan | None,
    context: str,
) -> list[Diagnostic]:
    try:
        parsed = parse_type_ref(raw_type)
    except ValueError as exc:
        return [
            Diagnostic("SEM002", f"Invalid portable type `{raw_type}` in {context}", span=span, hint=str(exc))
        ]
    unknown = sorted(name for name in _named_type_names(parsed) if name not in index.type_defs)
    return [Diagnostic("SEM002", f"Unknown type `{name}` in {context}", span=span) for name in unknown]


def _named_type_names(type_ref: TypeRef) -> set[str]:
    if isinstance(type_ref, NamedTypeRef):
        return {type_ref.type_id.parts[0]}
    if isinstance(type_ref, NullableTypeRef | ListTypeRef):
        return _named_type_names(type_ref.item)
    if isinstance(type_ref, MapTypeRef):
        return _named_type_names(type_ref.value)
    if isinstance(type_ref, PrimitiveTypeRef | ConstrainedTypeRef):
        return set()
    raise TypeError(f"Unsupported type reference {type(type_ref).__name__}")


def _check_default(
    type_name: str,
    field_name: str,
    raw_type: str,
    raw_default: str,
    index: ProjectIndex,
    span: SourceSpan | None,
    dependencies: set[str],
) -> list[Diagnostic]:
    try:
        type_ref = parse_type_ref(raw_type)
    except ValueError:
        return []
    try:
        value = json.loads(raw_default)
    except json.JSONDecodeError:
        value = unquote(raw_default)
    if _default_conforms(value, type_ref, index, dependencies):
        return []
    return [
        Diagnostic(
            "SEM017",
            f"Default for field `{type_name}.{field_name}` does not conform to `{raw_type}`",
            span=span,
        )
    ]


def _default_conforms(value: object, type_ref: TypeRef, index: ProjectIndex, dependencies: set[str]) -> bool:
    if isinstance(type_ref, NullableTypeRef):
        return value is None or _default_conforms(value, type_ref.item, index, dependencies)
    if isinstance(type_ref, PrimitiveTypeRef):
        if type_ref.name == "string":
            return isinstance(value, str)
        if type_ref.name == "integer":
            return isinstance(value, int) and not isinstance(value, bool)
        if type_ref.name == "float":
            return isinstance(value, int | float) and not isinstance(value, bool)
        if type_ref.name == "boolean":
            return isinstance(value, bool)
        return is_portable_datetime(value)
    if isinstance(type_ref, ConstrainedTypeRef):
        if type_ref.item.name == "string":
            if not isinstance(value, str):
                return False
            return (
                (type_ref.min_length is None or len(value) >= type_ref.min_length)
                and (type_ref.max_length is None or len(value) <= type_ref.max_length)
            )
        if isinstance(value, bool) or not isinstance(value, int | float):
            return False
        if type_ref.item.name == "integer" and not isinstance(value, int):
            return False
        return (
            (type_ref.minimum is None or value >= type_ref.minimum)
            and (type_ref.maximum is None or value <= type_ref.maximum)
        )
    if isinstance(type_ref, ListTypeRef):
        if not isinstance(value, list):
            return False
        if type_ref.min_items is not None and len(value) < type_ref.min_items:
            return False
        if type_ref.max_items is not None and len(value) > type_ref.max_items:
            return False
        return all(_default_conforms(item, type_ref.item, index, dependencies) for item in value)
    if isinstance(type_ref, MapTypeRef):
        return isinstance(value, dict) and all(
            isinstance(key, str) and _default_conforms(item, type_ref.value, index, dependencies)
            for key, item in value.items()
        )
    if isinstance(type_ref, NamedTypeRef):
        declaration = index.type_defs.get(type_ref.type_id.parts[0])
        if isinstance(declaration, EnumDef):
            return isinstance(value, str) and value in declaration.values
        if isinstance(declaration, TypeDef):
            if not isinstance(value, dict):
                return False
            fields = {field.name: field for field in declaration.fields}
            if any(name not in fields for name in value):
                return False
            for field in declaration.fields:
                if field.name not in value:
                    if field.default is not None:
                        dependencies.add(f"{declaration.name}.{field.name}")
                    elif not field.nullable:
                        return False
                    continue
                field_type = parse_type_ref(
                    field.type_name + ("?" if field.nullable else "")
                )
                if not _default_conforms(value[field.name], field_type, index, dependencies):
                    return False
            return True
        return True
    raise TypeError(f"Unsupported type reference {type(type_ref).__name__}")


__all__ = ["check_datasource", "check_types", "check_type_ref"]
