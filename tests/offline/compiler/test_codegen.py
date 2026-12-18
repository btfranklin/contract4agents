from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest

from contract4agents.codegen import (
    GENERATOR_VERSION,
    PYDANTIC_INIT_PATH,
    PYDANTIC_MODELS_PATH,
    TYPESCRIPT_TYPES_PATH,
    ZOD_SCHEMAS_PATH,
    CodeGenerationError,
    GeneratedCodeStaleError,
    generate_code,
    generate_pydantic_models,
    generate_typescript_types,
    generate_zod_schemas,
    stale_generated_paths,
    write_generated_code,
)
from contract4agents.ir import (
    CanonicalIR,
    EnumIR,
    TypeFieldIR,
    TypeIR,
    contract_digest,
    parse_type_ref,
    semantic_id,
)
from tests.support.python_types import generated_model

ROOT = Path(__file__).resolve().parents[3]
TYPESCRIPT_PROVENANCE_HARNESS = ROOT / "tests" / "typescript" / "read-generated-provenance.mjs"


def test_generate_code_emits_stable_paths_headers_and_dependency_order() -> None:
    ir = _portable_ir(reverse=True)

    generated = generate_code(ir, targets=("typescript", "python"))

    assert generated.generator_version == GENERATOR_VERSION
    assert generated.contract_digest == contract_digest(ir)
    assert tuple(generated.files) == (
        PYDANTIC_MODELS_PATH,
        PYDANTIC_INIT_PATH,
        TYPESCRIPT_TYPES_PATH,
        ZOD_SCHEMAS_PATH,
    )
    for source in generated.files.values():
        assert f"codegen v{GENERATOR_VERSION}" in source
        assert contract_digest(ir) in source
        assert "DO NOT EDIT" in source
        assert source.endswith("\n")

    python_source = generated.files[PYDANTIC_MODELS_PATH]
    python_init = generated.files[PYDANTIC_INIT_PATH]
    typescript_source = generated.files[TYPESCRIPT_TYPES_PATH]
    assert python_source.index("class Address") < python_source.index("class Incident")
    assert "from .models import (\n    Address,\n    Incident,\n)" in python_init
    assert '__all__ = [\n    "Address",\n    "Incident",\n]' in python_init
    assert f'__contract4agents_contract_digest__ = "{generated.contract_digest}"' in python_init
    assert f'__contract4agents_codegen_version__ = "{GENERATOR_VERSION}"' in python_init
    assert '"__contract4agents_contract_digest__"' not in python_init
    assert '"__contract4agents_codegen_version__"' not in python_init
    assert typescript_source.index("interface Address") < typescript_source.index("interface Incident")
    zod_source = generated.files[ZOD_SCHEMAS_PATH]
    assert f'export const contract4agentsContractDigest = "{generated.contract_digest}" as const;' in zod_source
    assert f'export const contract4agentsCodegenVersion = "{GENERATOR_VERSION}" as const;' in zod_source

    same_semantics = _portable_ir(reverse=False)
    assert generate_code(same_semantics, targets=("python", "typescript")).files == generated.files


def test_generate_code_emits_only_selected_targets() -> None:
    ir = _portable_ir()

    python = generate_code(ir, targets=("python",))
    typescript = generate_code(ir, targets=("typescript",))
    combined = generate_code(ir, targets=("python", "typescript", "python"))

    assert tuple(python.files) == (PYDANTIC_MODELS_PATH, PYDANTIC_INIT_PATH)
    assert tuple(typescript.files) == (TYPESCRIPT_TYPES_PATH, ZOD_SCHEMAS_PATH)
    assert tuple(combined.files) == (
        PYDANTIC_MODELS_PATH,
        PYDANTIC_INIT_PATH,
        TYPESCRIPT_TYPES_PATH,
        ZOD_SCHEMAS_PATH,
    )

    with pytest.raises(CodeGenerationError, match="CGEN003.*At least one generation target"):
        generate_code(ir, targets=())
    with pytest.raises(CodeGenerationError, match="CGEN003.*Unknown generation target: java"):
        generate_code(ir, targets=("java",))


def test_pydantic_generation_covers_portable_types_defaults_and_forward_refs() -> None:
    ir = _portable_ir()

    source = generate_pydantic_models(ir)

    assert "from datetime import datetime" in source
    assert "from contract4agents" not in source
    assert "def parse_portable_datetime(value: object) -> datetime:" in source
    assert 'ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, validate_default=True)' in source
    assert "address: Address" in source
    assert "aliases: list[str] = []" in source
    assert "labels: dict[str, str]" in source
    assert "score: float | None = None" in source
    assert "active: bool = True" in source
    assert "opened_at: Annotated[datetime, BeforeValidator(parse_portable_datetime)]" in source
    assert "for _model in (Address, Incident):" in source

    namespace: dict[str, object] = {"__name__": "generated_contract_models"}
    exec(compile(source, "<generated>", "exec"), namespace)
    incident_type = generated_model(namespace, "Incident")
    value = incident_type(
        incident_id="inc-1",
        address={"city": "Phoenix"},
        labels={"severity": "high"},
        opened_at="2026-07-15T12:00:00Z",
    )
    assert value.model_dump()["address"]["city"] == "Phoenix"
    assert value.model_dump()["aliases"] == []
    assert value.model_dump()["active"] is True


def test_recursive_pydantic_models_rebuild_after_all_classes_exist() -> None:
    node = TypeIR(
        semantic_id("type", "Node"),
        "Node",
        (
            TypeFieldIR("name", parse_type_ref("string")),
            TypeFieldIR("children", parse_type_ref("list[Node]"), has_default=True, default=()),
        ),
    )
    source = generate_pydantic_models(CanonicalIR.create(types=(node,)))
    namespace: dict[str, object] = {"__name__": "generated_recursive_models"}

    exec(compile(source, "<generated>", "exec"), namespace)

    value = generated_model(namespace, "Node")(name="root", children=[{"name": "child"}])
    assert value.model_dump()["children"][0]["name"] == "child"


def test_nullable_field_without_explicit_default_is_optional_in_every_target() -> None:
    record = TypeIR(
        semantic_id("type", "Record"),
        "Record",
        (TypeFieldIR("note", parse_type_ref("string?")),),
    )
    ir = CanonicalIR.create(types=(record,))
    python = generate_pydantic_models(ir)
    typescript = generate_typescript_types(ir)
    zod = generate_zod_schemas(ir)
    namespace: dict[str, object] = {"__name__": "generated_nullable_models"}

    exec(compile(python, "<generated>", "exec"), namespace)

    assert generated_model(namespace, "Record")().model_dump()["note"] is None
    assert "note: str | None = None" in python
    assert "note?: string | null;" in typescript
    assert "note: z.string().nullable().optional().default(null)," in zod


def test_typescript_and_zod_generation_cover_all_portable_type_forms() -> None:
    ir = _portable_ir()

    typescript = generate_typescript_types(ir)
    zod = generate_zod_schemas(ir)

    assert "address: Address;" in typescript
    assert "aliases: Array<string>;" in typescript
    assert "labels: Record<string, string>;" in typescript
    assert "score: number | null;" in typescript
    assert "active: boolean;" in typescript
    assert "opened_at: string;" in typescript

    assert 'import { z } from "zod";' in zod
    assert 'import type { Address, Incident } from "./types";' in zod
    assert "address: z.lazy(() => AddressSchema)," in zod
    assert "aliases: z.array(z.string()).prefault([])," in zod
    assert "labels: z.record(z.string(), z.string())," in zod
    assert "score: z.number().nullable().prefault(null)," in zod
    assert "active: z.boolean().prefault(true)," in zod
    assert "opened_at: portableDatetime()," in zod
    assert ".strict()," in zod


def test_constrained_types_generate_runtime_validators() -> None:
    bounded = TypeIR(
        semantic_id("type", "Bounded"),
        "Bounded",
        (
            TypeFieldIR("text", parse_type_ref("string(min_length=1,max_length=20)")),
            TypeFieldIR("count", parse_type_ref("integer(minimum=1,maximum=5)")),
            TypeFieldIR("score", parse_type_ref("float(minimum=0,maximum=1)?")),
        ),
    )
    ir = CanonicalIR.create(types=(bounded,))

    python = generate_pydantic_models(ir)
    typescript = generate_typescript_types(ir)
    zod = generate_zod_schemas(ir)
    namespace: dict[str, object] = {"__name__": "generated_bounded_models"}
    exec(compile(python, "<generated>", "exec"), namespace)

    assert "Annotated[int, Field(ge=1, le=5)]" in python
    assert "text: string;" in typescript
    assert "Array.from(value).length >= 1" in zod
    assert "Array.from(value).length <= 20" in zod
    assert "z.number().int().min(1).max(5)" in zod
    assert "z.number().min(0).max(1).nullable()" in zod
    with pytest.raises(ValueError):
        generated_model(namespace, "Bounded")(text="", count=0, score=2)


def test_enum_generation_is_native_and_validates_in_pydantic() -> None:
    status = EnumIR(semantic_id("type", "Status"), "Status", ("accepted", "follow_up", "failed"))
    result = TypeIR(
        semantic_id("type", "Result"),
        "Result",
        (
            TypeFieldIR("status", parse_type_ref("Status")),
            TypeFieldIR("history", parse_type_ref("list[Status]"), has_default=True, default=()),
        ),
    )
    ir = CanonicalIR.create(types=(result, status))

    python = generate_pydantic_models(ir)
    typescript = generate_typescript_types(ir)
    zod = generate_zod_schemas(ir)
    namespace: dict[str, object] = {"__name__": "generated_enum_models"}
    exec(compile(python, "<generated>", "exec"), namespace)

    assert "from typing import Literal" in python
    assert "Status = Literal['accepted', 'follow_up', 'failed']" in python
    assert 'export type Status = "accepted" | "follow_up" | "failed";' in typescript
    assert 'StatusSchema: z.ZodType<Status> = z.enum(["accepted", "follow_up", "failed"]);' in zod
    assert generated_model(namespace, "Result")(status="accepted").model_dump()["status"] == "accepted"
    with pytest.raises(ValueError):
        generated_model(namespace, "Result")(status="unknown")


def test_codegen_rejects_missing_named_types_and_nonportable_identifiers() -> None:
    missing = TypeIR(
        semantic_id("type", "Container"),
        "Container",
        (TypeFieldIR("item", parse_type_ref("Missing")),),
    )
    invalid_field = TypeIR(
        semantic_id("type", "KeywordField"),
        "KeywordField",
        (TypeFieldIR("class", parse_type_ref("string")),),
    )

    with pytest.raises(CodeGenerationError, match="CGEN001.*missing contract type `Missing`"):
        generate_code(CanonicalIR.create(types=(missing,)), targets=("python",))
    with pytest.raises(CodeGenerationError, match="CGEN001.*portable generated-code identifier"):
        generate_code(CanonicalIR.create(types=(invalid_field,)), targets=("python",))


@pytest.mark.parametrize(
    "name",
    [
        "__contract4agents_contract_digest__",
        "__contract4agents_codegen_version__",
        "contract4agentsContractDigest",
        "contract4agentsCodegenVersion",
    ],
)
def test_codegen_rejects_type_names_reserved_for_provenance(name: str) -> None:
    reserved = TypeIR(semantic_id("type", name), name, ())

    with pytest.raises(CodeGenerationError, match="CGEN001.*provenance metadata"):
        generate_code(CanonicalIR.create(types=(reserved,)), targets=("python", "typescript"))


def test_generated_provenance_is_runtime_readable_in_python_and_typescript(tmp_path: Path) -> None:
    generated = generate_code(_portable_ir(), targets=("python", "typescript"))
    output_dir = tmp_path / "generated"
    write_generated_code(generated, output_dir)

    package_name = "generated_contract_models_for_provenance_test"
    package_path = output_dir / PYDANTIC_INIT_PATH
    spec = importlib.util.spec_from_file_location(
        package_name,
        package_path,
        submodule_search_locations=[str(package_path.parent)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[package_name] = module
    try:
        spec.loader.exec_module(module)
        assert module.__contract4agents_contract_digest__ == generated.contract_digest
        assert module.__contract4agents_codegen_version__ == GENERATOR_VERSION
        assert "__contract4agents_contract_digest__" not in module.__all__
        assert "__contract4agents_codegen_version__" not in module.__all__
    finally:
        sys.modules.pop(package_name, None)
        sys.modules.pop(f"{package_name}.models", None)

    completed = subprocess.run(
        [
            "node",
            str(TYPESCRIPT_PROVENANCE_HARNESS),
            str(output_dir / ZOD_SCHEMAS_PATH),
        ],
        cwd=ROOT / "tests" / "typescript",
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(completed.stdout) == {
        "codegenVersion": GENERATOR_VERSION,
        "contractDigest": generated.contract_digest,
    }


def test_write_and_check_freshness_only_touch_deterministic_generated_paths(tmp_path: Path) -> None:
    generated = generate_code(_portable_ir(), targets=("python", "typescript"))
    output_dir = tmp_path / "generated"

    assert stale_generated_paths(generated, output_dir) == tuple(generated.files)
    with pytest.raises(GeneratedCodeStaleError) as exc:
        write_generated_code(generated, output_dir, check=True)
    assert exc.value.stale_paths == tuple(generated.files)
    assert not output_dir.exists()

    written = write_generated_code(generated, output_dir)

    assert tuple(path.relative_to(output_dir).as_posix() for path in written) == tuple(
        str(path) for path in generated.files
    )
    assert stale_generated_paths(generated, output_dir) == ()
    assert write_generated_code(generated, output_dir, check=True) == ()
    assert write_generated_code(generated, output_dir) == ()

    init_path = output_dir / PYDANTIC_INIT_PATH
    init_path.write_text(
        init_path.read_text().replace(
            f'__contract4agents_contract_digest__ = "{generated.contract_digest}"',
            '__contract4agents_contract_digest__ = "sha256:stale"',
        )
    )
    assert stale_generated_paths(generated, output_dir) == (PYDANTIC_INIT_PATH,)
    assert write_generated_code(generated, output_dir) == (init_path,)

    schema_path = output_dir / ZOD_SCHEMAS_PATH
    schema_path.write_text(
        schema_path.read_text().replace(
            f'contract4agentsContractDigest = "{generated.contract_digest}"',
            'contract4agentsContractDigest = "sha256:stale"',
        )
    )
    assert stale_generated_paths(generated, output_dir) == (ZOD_SCHEMAS_PATH,)
    assert write_generated_code(generated, output_dir) == (schema_path,)

    stale_path = output_dir / PYDANTIC_MODELS_PATH
    stale_path.write_text("stale\n")
    unrelated = output_dir / "keep.txt"
    unrelated.write_text("user-owned\n")

    assert stale_generated_paths(generated, output_dir) == (PYDANTIC_MODELS_PATH,)
    assert write_generated_code(generated, output_dir) == (stale_path,)
    assert unrelated.read_text() == "user-owned\n"


def test_separate_targets_can_share_one_generated_source_root(tmp_path: Path) -> None:
    ir = _portable_ir()
    output_dir = tmp_path / "generated"
    python = generate_code(ir, targets=("python",))
    typescript = generate_code(ir, targets=("typescript",))

    write_generated_code(python, output_dir)
    write_generated_code(typescript, output_dir)

    assert write_generated_code(python, output_dir, check=True) == ()
    assert write_generated_code(typescript, output_dir, check=True) == ()
    assert (output_dir / PYDANTIC_MODELS_PATH).is_file()
    assert (output_dir / PYDANTIC_INIT_PATH).is_file()
    assert (output_dir / TYPESCRIPT_TYPES_PATH).is_file()
    assert (output_dir / ZOD_SCHEMAS_PATH).is_file()


def test_generated_code_paths_are_relative_and_normalized() -> None:
    generated = generate_code(CanonicalIR.create(), targets=("python",))

    assert all(isinstance(path, PurePosixPath) and not path.is_absolute() for path in generated.files)


def _portable_ir(*, reverse: bool = False) -> CanonicalIR:
    address = TypeIR(
        semantic_id("type", "Address"),
        "Address",
        (TypeFieldIR("city", parse_type_ref("string")),),
        description="A portable address.",
    )
    incident = TypeIR(
        semantic_id("type", "Incident"),
        "Incident",
        (
            TypeFieldIR("incident_id", parse_type_ref("string")),
            TypeFieldIR("address", parse_type_ref("Address")),
            TypeFieldIR("aliases", parse_type_ref("list[string]"), has_default=True, default=()),
            TypeFieldIR("labels", parse_type_ref("map[string,string]")),
            TypeFieldIR("score", parse_type_ref("float?"), has_default=True, default=None),
            TypeFieldIR("active", parse_type_ref("boolean"), has_default=True, default=True),
            TypeFieldIR("opened_at", parse_type_ref("datetime")),
        ),
    )
    types = (incident, address) if reverse else (address, incident)
    return CanonicalIR.create(types=types)


@pytest.mark.parametrize("name", ["model_config", "_id", "model_dump"])
def test_reserved_python_fields_fail_before_model_construction(name: str) -> None:
    from contract4agents.materialization import MaterializationError
    from contract4agents.materialization._types import build_pydantic_types

    field = TypeFieldIR(name, parse_type_ref("string"))
    ir = CanonicalIR.create(types=(TypeIR(semantic_id("type", "Result"), "Result", (field,)),))
    assert name in generate_typescript_types(ir)
    with pytest.raises(CodeGenerationError, match=f"Result.{name}"):
        generate_pydantic_models(ir)
    with pytest.raises(MaterializationError, match=f"Result.{name}"):
        build_pydantic_types(ir)
