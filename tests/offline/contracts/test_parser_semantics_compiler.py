from __future__ import annotations

import json
from pathlib import Path

import pytest

from contract4agents.compiler import build_artifacts, compile_project
from contract4agents.diagnostics import ContractError
from contract4agents.ir import build_canonical_ir, semantic_id
from contract4agents.parser import parse_project
from contract4agents.semantics import analyze_project

ROOT = Path(__file__).resolve().parents[3]
INCIDENT = ROOT / "examples" / "incident-command"


def test_public_example_uses_canonical_source_semantics() -> None:
    project = parse_project(INCIDENT)
    result = analyze_project(project)

    assert result.ok, [item.format() for item in result.diagnostics]
    assert set(project.tools) == {"deploys.list", "logs.search", "metrics.query", "status_page.draft_update"}
    assert set(project.compositions) == {
        "inspect_deploys",
        "investigate_logs",
        "measure_impact",
        "rewrite_customer_impact",
    }
    assert project.agents["IncidentCommander"].grants[-1].authorization == "approval_required"


@pytest.mark.parametrize("kind", ["missing", "file"])
def test_parse_project_rejects_invalid_roots(tmp_path: Path, kind: str) -> None:
    root = tmp_path / kind
    if kind == "file":
        root.write_text("not a project", encoding="utf-8")

    with pytest.raises(ContractError) as caught:
        parse_project(root)

    assert caught.value.diagnostics[0].code == "PARSE002"


def test_parser_builds_shared_capabilities_grants_context_and_assurance(tmp_path: Path) -> None:
    source = tmp_path / "surface.contract"
    source.write_text(
        """\
type Request:
    id: string

type Record:
    value: string

type Result:
    ok: boolean

tool records.lookup(request: Request) -> Record:
    description = "Look up a record."
    side_effect = false

datasource records.current(request: Request) -> Record:
    description = "Resolve the current record."
    render = json
    cache = run

external_context tenant_record -> Record:
    description = "Host-owned tenant record."
    sensitivity = confidential
    render = json

agent Worker(request: Request) -> Result:
    use records.lookup:
        availability = enabled
        authorization = preapproved
        execution = host
    context record: Record from external tenant_record
    goal = "Return a verified result."
    guidance = ["Use declared evidence."]

control evidence_required for Worker:
    severity = high
    required = true
    audience = [host, evaluator, reviewer]
    assessment = post_run
    require = trace.tool_called(records.lookup)

quality evidence_backed for Worker:
    rubric = "The result is supported by the record."
    audience = [evaluator, reviewer]
"""
    )

    project = parse_project(tmp_path)
    result = analyze_project(project)
    ir = build_canonical_ir(project)

    assert result.ok, [item.format() for item in result.diagnostics]
    assert project.datasources["records.current"].return_type == "Record"
    assert semantic_id("tool", "records.lookup") in ir.capabilities
    assert semantic_id("control", "Worker", "evidence_required") in ir.controls
    assert semantic_id("quality", "Worker", "evidence_backed") in ir.qualities


def test_unknown_agent_attributes_report_the_current_surface(tmp_path: Path) -> None:
    (tmp_path / "invalid.contract").write_text(
        "type Result:\n    ok: boolean\n\nagent A() -> Result:\n    typoed_attribute = true\n"
    )

    result = analyze_project(parse_project(tmp_path))

    assert [(item.code, item.message) for item in result.diagnostics] == [
        ("SEM070", "Unknown agent attribute `typoed_attribute` on `A`")
    ]


def test_compile_project_is_the_canonical_compiler(tmp_path: Path) -> None:
    artifacts = compile_project(INCIDENT, tmp_path / "build")

    assert artifacts.ir.agents[semantic_id("agent", "IncidentCommander")].name == "IncidentCommander"
    assert artifacts.contract_digest.startswith("sha256:")
    assert "IncidentBrief" in artifacts.schemas
    assert (tmp_path / "build" / "ir" / "contract.json").is_file()
    assert (tmp_path / "build" / "schemas" / "IncidentBrief.json").is_file()
    assert (tmp_path / "build" / "docs" / "summary.md").is_file()


def test_build_artifacts_accepts_canonical_ir_only() -> None:
    project = parse_project(INCIDENT)
    artifacts = build_artifacts(build_canonical_ir(project))

    assert "IncidentCommander" in artifacts.instructions
    assert "summary.md" in {str(path) for path in artifacts.docs}


def test_json_quoted_agent_goal_decodes_before_compilation(tmp_path: Path) -> None:
    goal = "Use Markdown.\nKeep this word: café — “ready”. Literal slash sequence: \\n"
    encoded_goal = json.dumps(goal)
    source = tmp_path / "agent.contract"
    source.write_text(
        f'type Result:\n    value: string\n\nagent Worker() -> Result:\n    goal = {encoded_goal}\n',
        encoding="utf-8",
    )

    artifacts = compile_project(tmp_path, tmp_path / "build")

    assert artifacts.ir.agents[semantic_id("agent", "Worker")].goal == goal
    assert artifacts.instructions["Worker"].startswith(f"# Worker\n\n{goal}\n\n")


@pytest.mark.parametrize(
    ("source_goal", "expected"),
    [
        ('"Keep\\n as written"', "Keep\n as written"),
        ("'Keep\\n as written'", "Keep\\n as written"),
        ("Keep\\n as written", "Keep\\n as written"),
    ],
)
def test_agent_goal_preserves_supported_legacy_forms(
    tmp_path: Path,
    source_goal: str,
    expected: str,
) -> None:
    (tmp_path / "agent.contract").write_text(
        f'type Result:\n    value: string\n\nagent Worker() -> Result:\n    goal = {source_goal}\n',
        encoding="utf-8",
    )

    artifacts = compile_project(tmp_path, tmp_path / "build")

    assert artifacts.ir.agents[semantic_id("agent", "Worker")].goal == expected


def test_malformed_json_escape_in_double_quoted_agent_goal_has_diagnostic(tmp_path: Path) -> None:
    (tmp_path / "agent.contract").write_text(
        'type Result:\n    value: string\n\nagent Worker() -> Result:\n    goal = "Keep\\q as written"\n',
        encoding="utf-8",
    )

    project = parse_project(tmp_path)
    result = analyze_project(project)

    assert [(item.code, item.message) for item in result.diagnostics] == [
        ("SEM072", "Agent goal on `Worker` has an invalid JSON string: Invalid \\escape")
    ]
    diagnostic = result.diagnostics[0]
    assert diagnostic.span is not None
    assert diagnostic.span.path.name == "agent.contract"
    assert diagnostic.span.line == 5
    with pytest.raises(ContractError, match="SEM072"):
        build_canonical_ir(project)


def test_run_spec_ir_retains_derived_values_and_checks_agent_output_signature(tmp_path: Path) -> None:
    (tmp_path / "run.contract").write_text(
        """\
type Expected:
    value: string

type Wrong:
    value: string

agent Worker() -> Expected:
    goal = "Return a value."

run_spec Run:
    stages = [
        work: Worker -> Wrong,
    ]
    derived_values = [
        allowed_ids: list[string],
    ]
"""
    )

    project = parse_project(tmp_path)
    result = analyze_project(project)

    assert [(item.code, item.message) for item in result.diagnostics] == [
        (
            "SEM092",
            "Run spec `Run` stage `work` output type `Wrong` does not match agent `Worker` output type `Expected`",
        )
    ]

    source_path = tmp_path / "run.contract"
    source_path.write_text(source_path.read_text().replace("work: Worker -> Wrong", "work: Worker -> Expected"))
    project = parse_project(tmp_path)
    ir = build_canonical_ir(project)
    run_spec = next(iter(ir.run_specs.values()))

    assert [(item.name, item.type_name) for item in run_spec.derived_values] == [("allowed_ids", "list[string]")]
    artifacts = build_artifacts(ir)
    summary_path = next(path for path in artifacts.docs if str(path) == "summary.md")
    assert "derived `value.allowed_ids: list[string]`" in artifacts.docs[summary_path]


def test_run_spec_data_relations_require_declared_derived_values(tmp_path: Path) -> None:
    (tmp_path / "run.contract").write_text(
        """\
type Expected:
    value: string

agent Worker() -> Expected:
    goal = "Return a value."

run_spec Run:
    stages = [
        work: Worker -> Expected,
    ]
    assertions = [
        expect(value.observed_ids subset_of value.allowed_ids),
    ]
"""
    )

    diagnostics = analyze_project(parse_project(tmp_path)).diagnostics

    assert [item.code for item in diagnostics] == ["SEM091", "SEM091"]


def test_compiler_emits_standalone_and_referenced_enum_schemas(tmp_path: Path) -> None:
    (tmp_path / "enum.contract").write_text(
        """\
enum Status:
    "accepted"
    "failed"

type Result:
    status: Status
"""
    )

    artifacts = compile_project(tmp_path)

    assert artifacts.schemas["Status"] == {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "urn:contract4agents:type:Status",
        "title": "Status",
        "type": "string",
        "enum": ["accepted", "failed"],
    }
    assert artifacts.schemas["Result"]["$defs"] == {
        "Status": {"title": "Status", "type": "string", "enum": ["accepted", "failed"]}
    }
    assert "`Status` enum: `accepted`, `failed`" in artifacts.docs[next(iter(artifacts.docs))]


def test_compile_check_detects_stale_artifacts(tmp_path: Path) -> None:
    build = tmp_path / "build"
    compile_project(INCIDENT, build)
    (build / "ir" / "contract.json").write_text("{}\n")

    with pytest.raises(ContractError) as caught:
        compile_project(INCIDENT, build, check=True)

    assert caught.value.diagnostics[0].code == "COMPILE001"


def test_compile_check_requires_an_output_directory() -> None:
    with pytest.raises(ContractError) as caught:
        compile_project(INCIDENT, check=True)

    assert caught.value.diagnostics[0].code == "COMPILE003"


def test_constrained_types_compile_into_closed_json_schemas(tmp_path: Path) -> None:
    (tmp_path / "bounded.contract").write_text(
        """\
type Query:
    text: string(min_length=1,max_length=4000)
    limit: integer(minimum=1,maximum=100)?
    score: float(minimum=0,maximum=1) = 0.5

tool records.lookup(query: string(min_length=1, max_length=4000), limit: integer(minimum=1,maximum=100)?) -> Query:
    description = "Look up bounded records."
    side_effect = false
"""
    )

    artifacts = compile_project(tmp_path)
    schema = artifacts.schemas["Query"]

    assert schema["additionalProperties"] is False
    assert schema["properties"] == {
        "text": {"type": "string", "minLength": 1, "maxLength": 4000},
        "limit": {
            "anyOf": [
                {"type": "integer", "minimum": 1, "maximum": 100},
                {"type": "null"},
            ]
        },
        "score": {"type": "number", "minimum": 0, "maximum": 1, "default": 0.5},
    }


def test_constrained_default_fails_semantic_validation(tmp_path: Path) -> None:
    (tmp_path / "invalid.contract").write_text(
        """\
type Query:
    text: string(min_length=2,max_length=10) = "x"
"""
    )

    diagnostics = analyze_project(parse_project(tmp_path)).diagnostics

    assert [item.code for item in diagnostics] == ["SEM017"]


def test_compile_rejects_output_inside_source_root(tmp_path: Path) -> None:
    (tmp_path / "project.contract").write_text("type Result:\n    ok: boolean\n")

    with pytest.raises(ContractError) as caught:
        compile_project(tmp_path, tmp_path / "types" / "build")

    assert caught.value.diagnostics[0].code == "COMPILE002"


@pytest.mark.parametrize("first, second", [("approval_required", "preapproved"), ("preapproved", "approval_required")])
def test_duplicate_authorization_reports_both_assignments(tmp_path: Path, first: str, second: str) -> None:
    (tmp_path / "worker.contract").write_text(f"""agent Worker() -> Result:
    use write:
        authorization = {first}
        authorization = {second}
    goal = "Write."
""")
    with pytest.raises(ContractError, match="PARSE004") as error:
        compile_project(tmp_path)
    diagnostic = error.value.diagnostics[0]
    assert diagnostic.span is not None and diagnostic.span.line == 4
    assert diagnostic.hint and "worker.contract:3:" in diagnostic.hint


def test_duplicate_agent_goal_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "worker.contract").write_text('agent Worker() -> Result:\n    goal = "A"\n    goal = "B"\n')
    with pytest.raises(ContractError, match="Duplicate assignment for `goal`"):
        parse_project(tmp_path)


@pytest.mark.parametrize("header, indent", [
    ("composition task from Manager to Worker:", "    "),
    ("agent Worker() -> Result:\n    use write:", "        "),
])
def test_unknown_policy_attribute_is_source_located(tmp_path: Path, header: str, indent: str) -> None:
    (tmp_path / "worker.contract").write_text(f"{header}\n{indent}isolaton = Locked\n")
    with pytest.raises(ContractError, match="isolaton") as error:
        compile_project(tmp_path)
    diagnostic = error.value.diagnostics[0]
    assert diagnostic.code == "PARSE005"
    assert diagnostic.span and diagnostic.span.line == len(header.splitlines()) + 1
