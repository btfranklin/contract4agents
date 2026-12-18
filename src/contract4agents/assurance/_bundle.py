"""Deterministic portable assurance-bundle assembly and verification."""

from __future__ import annotations

import hashlib
import html
import json
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from contract4agents.assurance._models import ControlResult
from contract4agents.assurance._operational import OperationalControlResult
from contract4agents.assurance._run_specs import RunSpecResult, RunSpecSelection
from contract4agents.ir import CanonicalIR, FrozenMap, canonical_ir_data, contract_digest
from contract4agents.materialization import GraphValidationEvidence
from contract4agents.output_paths import validate_output_dir
from contract4agents.planning import MaterializationPlan, PlannedSystem, materialization_plan_data
from contract4agents.tracing import (
    TRACE_CLOSURE_MANIFEST_VERSION,
    TraceClosureEvidence,
    TraceClosureManifest,
    loads_trace_jsonl,
    validate_trace_closure,
)

BUNDLE_VERSION = "1"


@dataclass(frozen=True)
class BundleDiagnostic:
    code: str
    message: str
    artifact: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {"artifact": self.artifact, "code": self.code, "message": self.message}


@dataclass(frozen=True)
class AssuranceBundle:
    contract_digest: str
    plan_digest: str
    files: FrozenMap[str, str]
    diagnostics: tuple[BundleDiagnostic, ...] = ()
    bundle_version: str = BUNDLE_VERSION

    @property
    def complete(self) -> bool:
        return not self.diagnostics


def assemble_assurance_bundle(
    system: PlannedSystem,
    *,
    normalized_trace_jsonl: str | None,
    control_results: tuple[ControlResult, ...] | None,
    eval_results: object | None,
    provenance: object | None,
    materialization_evidence: GraphValidationEvidence | None = None,
    trace_closures: tuple[TraceClosureEvidence, ...] | None = None,
    run_spec_results: tuple[RunSpecResult, ...] | None = None,
    run_spec_selections: tuple[RunSpecSelection, ...] | None = None,
    operational_control_results: tuple[OperationalControlResult, ...] | None = None,
) -> AssuranceBundle:
    """Assemble all declared, planned, observed, and assessed evidence without timestamps."""

    contract = system.ir
    plan = system.plan
    expected_digest = contract_digest(contract)
    if plan.contract_digest != expected_digest:
        raise ValueError(f"Plan contract digest `{plan.contract_digest}` does not match contract `{expected_digest}`")
    diagnostics: list[BundleDiagnostic] = []
    materialization: object
    if materialization_evidence is None:
        diagnostics.append(
            BundleDiagnostic(
                "BUNDLE016",
                "Materialized configuration and schema conformance evidence is missing.",
                "materialization-conformance.json",
            )
        )
        materialization = {
            "schema_conformance": [],
            "configuration_conformance": [],
            "status": "unverified",
        }
    else:
        if materialization_evidence.contract_digest != expected_digest:
            raise ValueError("Materialization evidence does not match the bundle contract")
        if materialization_evidence.plan_digest != plan.plan_digest:
            raise ValueError("Materialization evidence does not match the bundle plan")
        if materialization_evidence.adapter != plan.adapter.name:
            raise ValueError("Materialization evidence does not match the planned adapter")
        if materialization_evidence.adapter_version != plan.adapter.version:
            raise ValueError("Materialization evidence does not match the planned adapter version")
        missing_boundaries = _missing_schema_boundaries(contract, plan, materialization_evidence)
        inventory_mismatches = _materialization_inventory_mismatches(plan, materialization_evidence)
        missing_configuration = _missing_configuration_properties(plan, materialization_evidence)
        if not materialization_evidence.complete or missing_boundaries or inventory_mismatches or missing_configuration:
            details = ", ".join((*inventory_mismatches, *missing_boundaries, *missing_configuration))
            message = "Materialized configuration conformance evidence is incomplete."
            if details:
                message += f" Missing: {details}."
            diagnostics.append(BundleDiagnostic("BUNDLE017", message, "materialization-conformance.json"))
        materialization = materialization_evidence.to_dict()
    trace = _required_text(
        "normalized-trace.jsonl",
        normalized_trace_jsonl,
        diagnostics,
        "BUNDLE001",
        "Normalized trace evidence is missing.",
    )
    loaded_trace = loads_trace_jsonl(trace) if trace else None
    closures = tuple(trace_closures or ())
    if loaded_trace is None and closures:
        raise ValueError("Trace closure evidence cannot be bundled without a normalized trace")
    closure_runs = [item.context.run_id for item in closures]
    if len(closure_runs) != len(set(closure_runs)):
        raise ValueError("Trace closures must have unique run_id values")
    trace_run_ids = set(loaded_trace.run_ids) if loaded_trace is not None else set()
    closure_coverage_incomplete = loaded_trace is not None and (
        trace_closures is None or set(closure_runs) != trace_run_ids or any(not item.complete for item in closures)
    )
    if closure_coverage_incomplete:
        diagnostics.append(
            BundleDiagnostic(
                "BUNDLE015",
                "Complete trace-closure evidence must cover every run in the normalized trace.",
                "trace-closure.json",
            )
        )
    if loaded_trace is not None:
        for closure in closures:
            validate_trace_closure(loaded_trace, closure)
            if closure.context.contract_digest != expected_digest or closure.context.plan_digest != plan.plan_digest:
                raise ValueError("Trace closure does not match the bundle contract and plan")
    controls: dict[str, object]
    declared_control_ids = {str(item.id) for item in contract.controls.values()}
    if control_results is None:
        diagnostics.append(
            BundleDiagnostic("BUNDLE002", "Control assessment evidence is missing.", "control-results.json")
        )
        controls = {"results": [], "status": "unverified"}
    else:
        result_ids = [item.control_id for item in control_results]
        if len(result_ids) != len(set(result_ids)):
            raise ValueError("Control assessment results must have unique IDs")
        unknown = sorted(set(result_ids) - declared_control_ids)
        missing = sorted(declared_control_ids - set(result_ids))
        if unknown:
            details = f"Undeclared IDs: {', '.join(unknown)}."
            if missing:
                details += f" Missing IDs: {', '.join(missing)}."
            raise ValueError(f"Control assessment results do not match the declared inventory. {details}")
        controls = {"results": [item.to_dict() for item in control_results]}
        if missing:
            diagnostics.append(
                BundleDiagnostic(
                    "BUNDLE018",
                    f"Control assessment evidence is missing for declared controls: {', '.join(missing)}.",
                    "control-results.json",
                )
            )
            controls["status"] = "unverified"
    operational: dict[str, object]
    declared_operational_ids = {str(item.id) for item in contract.operational_controls.values()}
    if operational_control_results is None:
        # Keep the artifact explicit for callers that assemble a legacy bundle
        # without running the operational assessor.  The workflow always
        # supplies assessed results when a trace is available.  A missing
        # result file is therefore represented as unverified data, while the
        # strict identity checks below apply whenever results are supplied.
        operational = {"results": []}
        if declared_operational_ids:
            operational["status"] = "unverified"
    else:
        result_ids = [item.operational_control_id for item in operational_control_results]
        if len(result_ids) != len(set(result_ids)):
            raise ValueError("Operational-control results must have unique IDs")
        unknown = sorted(set(result_ids) - declared_operational_ids)
        if unknown:
            raise ValueError(f"Operational-control results reference undeclared IDs: {', '.join(unknown)}")
        missing = sorted(declared_operational_ids - set(result_ids))
        operational = {"results": [item.to_dict() for item in operational_control_results]}
        if missing:
            diagnostics.append(
                BundleDiagnostic(
                    "BUNDLE019",
                    "Operational-control assessment evidence is missing for one or more declared controls.",
                    "operational-control-results.json",
                )
            )
            operational["status"] = "unverified"
    declared_ids = {str(item.id) for item in contract.run_specs.values()}
    selections = tuple(run_spec_selections or ())
    results = tuple(run_spec_results or ())
    selection_runs = [item.run_id for item in selections]
    if len(selection_runs) != len(set(selection_runs)):
        raise ValueError("Run-spec selections must have unique run_id values")
    selection_trace_run_ids = trace_run_ids if contract.run_specs else set()
    selection_coverage_incomplete = bool(contract.run_specs) and (
        run_spec_selections is None or set(selection_runs) != selection_trace_run_ids
    )
    if selection_coverage_incomplete:
        diagnostics.append(
            BundleDiagnostic(
                "BUNDLE013",
                "Run-spec selection evidence must identify one selection for every run in the normalized trace.",
                "run-spec-results.json",
            )
        )
    unknown_selections = sorted(
        item.run_spec_id for item in selections if item.run_spec_id is not None and item.run_spec_id not in declared_ids
    )
    if unknown_selections:
        raise ValueError(f"Run-spec selections reference undeclared IDs: {', '.join(unknown_selections)}")
    for result in results:
        if result.contract_digest != expected_digest or result.plan_digest != plan.plan_digest:
            raise ValueError(f"Run-spec result `{result.run_spec_id}` does not match the bundle contract and plan")
        if result.run_spec_id not in declared_ids:
            raise ValueError(f"Run-spec assurance result references undeclared ID: {result.run_spec_id}")
    selected_keys = {(item.run_id, item.run_spec_id) for item in selections if item.run_spec_id is not None}
    result_keys = [(item.run_id, item.run_spec_id) for item in results]
    if len(result_keys) != len(set(result_keys)):
        raise ValueError("Run-spec assurance results must be unique per run and run_spec_id")
    unexpected_results = sorted(set(result_keys) - selected_keys)
    if unexpected_results:
        raise ValueError("Run-spec assurance results were supplied without matching selection evidence")
    missing_results = sorted(selected_keys - set(result_keys))
    if missing_results:
        diagnostics.append(
            BundleDiagnostic(
                "BUNDLE014",
                "Assessment evidence is missing for one or more selected run specs.",
                "run-spec-results.json",
            )
        )
    run_specs: dict[str, object] = {
        "results": [item.to_dict() for item in results],
        "selections": [item.to_dict() for item in selections],
    }
    if selection_coverage_incomplete or missing_results:
        run_specs["status"] = "unverified"
    if eval_results is None:
        diagnostics.append(BundleDiagnostic("BUNDLE003", "Eval evidence is missing.", "eval-results.json"))
        eval_results = {"campaigns": [], "status": "unverified"}
    else:
        diagnostics.extend(
            _eval_diagnostics(eval_results, expected_digest, plan.plan_digest, plan.target, plan.profile)
        )
    if provenance is None:
        diagnostics.append(BundleDiagnostic("BUNDLE004", "Provenance evidence is missing.", "provenance.json"))
        provenance = {"sources": [], "status": "unverified"}

    files: dict[str, str] = {
        "contract.snapshot.json": _pretty_json(canonical_ir_data(contract)),
        "materialization-plan.json": _pretty_json(materialization_plan_data(plan)),
        "materialization-conformance.json": _pretty_json(materialization),
        "normalized-trace.jsonl": trace,
        "trace-closure.json": _pretty_json(
            TraceClosureManifest(closures=closures).to_dict()
            if closures
            else {"closures": [], "version": TRACE_CLOSURE_MANIFEST_VERSION}
        ),
        "control-results.json": _pretty_json(controls),
        "operational-control-results.json": _pretty_json(operational),
        "run-spec-results.json": _pretty_json(run_specs),
        "eval-results.json": _pretty_json(eval_results),
        "provenance.json": _pretty_json(provenance),
    }
    files["summary.html"] = _summary_html(
        contract,
        plan,
        control_results or (),
        run_spec_results or (),
        operational_control_results or (),
        diagnostics,
    )
    attestation = {
        "bundle_version": BUNDLE_VERSION,
        "complete": not diagnostics,
        "contract_digest": expected_digest,
        "diagnostics": [item.to_dict() for item in diagnostics],
        "files": {
            name: {"sha256": _sha256(source), "size": len(source.encode("utf-8"))}
            for name, source in sorted(files.items())
        },
        "plan_digest": plan.plan_digest,
    }
    files["attestation.json"] = _pretty_json(attestation)
    return AssuranceBundle(
        contract_digest=expected_digest,
        plan_digest=plan.plan_digest,
        files=FrozenMap(files),
        diagnostics=tuple(diagnostics),
    )


def _missing_schema_boundaries(
    contract: CanonicalIR,
    plan: MaterializationPlan,
    evidence: GraphValidationEvidence,
) -> tuple[str, ...]:
    observed = {(item.semantic_id, item.boundary) for item in evidence.schema_conformance if item.matches}
    expected: set[tuple[object, str]] = set()
    for agent_id in contract.agents:
        if not any((agent_id, boundary) in observed for boundary in ("agent_output", "host_structural_output")):
            expected.add((agent_id, "agent_output"))
    for grant in contract.grants.values():
        if grant.availability != "enabled" or grant.capability_id.kind != "tool":
            continue
        if plan.bindings[grant.capability_id].execution == "host":
            expected.add((grant.id, "tool_input"))
    for edge in contract.composition.values():
        if edge.mode == "delegate" and contract.agents[edge.target_agent_id].parameters:
            expected.add((edge.id, "delegate_input"))
    missing = expected - observed
    return tuple(sorted(f"{identifier}:{boundary}" for identifier, boundary in missing))


def _materialization_inventory_mismatches(
    plan: MaterializationPlan,
    evidence: GraphValidationEvidence,
) -> tuple[str, ...]:
    mismatches = []
    if evidence.agent_ids != tuple(plan.agents):
        mismatches.append("agent inventory")
    if evidence.grant_ids != tuple(plan.grants):
        mismatches.append("grant inventory")
    if evidence.composition_ids != tuple(plan.composition):
        mismatches.append("composition inventory")
    return tuple(mismatches)


def _missing_configuration_properties(
    plan: MaterializationPlan,
    evidence: GraphValidationEvidence,
) -> tuple[str, ...]:
    """Return required configuration properties absent or unpassed in evidence."""

    expected = {
        *((identifier, "agent.name") for identifier in plan.agents),
        *((identifier, "agent.identity") for identifier in plan.agents),
        *((identifier, "agent.model") for identifier in plan.agents),
        *((identifier, "agent.model_options") for identifier in plan.agents),
        *((identifier, "agent.output_type") for identifier in plan.agents),
        *((identifier, "agent.output_mode") for identifier in plan.agents),
        *((identifier, "agent.tools") for identifier in plan.agents),
        *((identifier, "agent.handoffs") for identifier in plan.agents),
        *((identifier, "grant.identity") for identifier in plan.grants),
        *((identifier, "grant.approval") for identifier in plan.grants),
        *((identifier, "edge.identity") for identifier in plan.composition),
        *((identifier, "edge.schema") for identifier in plan.composition),
    }
    observed = {(item.semantic_id, item.property_path) for item in evidence.configuration_conformance}
    missing = [f"{identifier}:{path}" for identifier, path in expected - observed]
    missing.extend(
        f"{item.semantic_id}:{item.property_path} ({item.status})"
        for item in evidence.configuration_conformance
        if item.required and item.status != "passed"
    )
    return tuple(sorted(missing))


def _eval_diagnostics(
    results: object, contract_digest: str, plan_digest: str, target: str, profile: str
) -> list[BundleDiagnostic]:
    expected = {"contract_digest": contract_digest, "plan_digest": plan_digest, "target": target, "profile": profile}
    reports = [results]
    if isinstance(results, dict) and "campaigns" in results:
        if not isinstance(results["campaigns"], list):
            return [BundleDiagnostic("BUNDLE020", "Invalid eval campaign list.", "eval-results.json")]
        reports = list(results["campaigns"])
        if expected.keys() & results.keys() or "campaign_id" in results:
            reports.append(results)
    diagnostics = []
    for index, report in enumerate(reports):
        invalid = [key for key, value in expected.items() if not isinstance(report, dict) or report.get(key) != value]
        if invalid:
            message = f"Eval report {index} has missing or incompatible {', '.join(invalid)}."
            diagnostics.append(BundleDiagnostic("BUNDLE020", message, "eval-results.json"))
    return diagnostics


def verify_assurance_bundle(bundle: AssuranceBundle) -> tuple[BundleDiagnostic, ...]:
    """Verify every attested digest and internal contract/plan identity."""

    integrity = _verify_manifest(bundle)
    if integrity:
        return integrity
    try:
        plan = json.loads(bundle.files["materialization-plan.json"])
        results = json.loads(bundle.files["eval-results.json"])
        if not isinstance(plan, dict) or not all(isinstance(plan.get(k), str) for k in ("target", "profile")):
            raise ValueError("Invalid plan")
    except (KeyError, ValueError):
        return (BundleDiagnostic("BUNDLE020", "Cannot establish eval report identity."),)
    return tuple(_eval_diagnostics(
        results, bundle.contract_digest, bundle.plan_digest, plan["target"], plan["profile"]
    ))


def _verify_manifest(bundle: AssuranceBundle) -> tuple[BundleDiagnostic, ...]:
    diagnostics: list[BundleDiagnostic] = []
    raw_attestation = bundle.files.get("attestation.json")
    if raw_attestation is None:
        return (BundleDiagnostic("BUNDLE005", "Bundle has no attestation.json.", "attestation.json"),)
    try:
        attestation = json.loads(raw_attestation)
    except json.JSONDecodeError as exc:
        return (BundleDiagnostic("BUNDLE006", f"Invalid attestation JSON: {exc}", "attestation.json"),)
    if attestation.get("contract_digest") != bundle.contract_digest:
        diagnostics.append(BundleDiagnostic("BUNDLE007", "Attested contract digest does not match bundle."))
    if attestation.get("plan_digest") != bundle.plan_digest:
        diagnostics.append(BundleDiagnostic("BUNDLE008", "Attested plan digest does not match bundle."))
    expected_files = attestation.get("files")
    if not isinstance(expected_files, dict):
        diagnostics.append(BundleDiagnostic("BUNDLE009", "Attestation file manifest is missing or invalid."))
        return tuple(diagnostics)
    for name, expected in sorted(expected_files.items()):
        source = bundle.files.get(name)
        if source is None:
            diagnostics.append(BundleDiagnostic("BUNDLE010", "Attested artifact is missing.", name))
            continue
        expected_digest = expected.get("sha256") if isinstance(expected, dict) else None
        if expected_digest != _sha256(source):
            diagnostics.append(BundleDiagnostic("BUNDLE011", "Artifact digest does not match attestation.", name))
    unattested = sorted(set(bundle.files) - {"attestation.json"} - set(expected_files))
    diagnostics.extend(
        BundleDiagnostic("BUNDLE012", "Artifact is present but not attested.", name) for name in unattested
    )
    return tuple(diagnostics)


def _check_destination(root: Path, names: set[str]) -> None:
    if not root.exists():
        return
    if not root.is_dir():
        raise ValueError(f"Not a bundle directory: {root}")
    entries = list(root.iterdir())
    if not entries:
        return
    error = f"Refusing to replace unrelated or modified files in {root}"
    if {path.name for path in entries} != names or any(p.is_symlink() or not p.is_file() for p in entries):
        raise ValueError(error)
    files = FrozenMap((p.name, p.read_text(encoding="utf-8")) for p in entries)
    manifest = json.loads(files["attestation.json"])
    if not isinstance(manifest, dict) or manifest.get("bundle_version") != BUNDLE_VERSION:
        raise ValueError(error)
    existing = AssuranceBundle(manifest.get("contract_digest", ""), manifest.get("plan_digest", ""), files)
    if _verify_manifest(existing):
        raise ValueError(error)


def write_assurance_bundle(bundle: AssuranceBundle, output_dir: Path | str) -> tuple[Path, ...]:
    """Publish a bundle without discarding unrelated files or a failed replacement's predecessor."""

    if Path(output_dir).is_symlink():
        raise ValueError("Refusing to replace a symlinked bundle directory")
    root = validate_output_dir(Path.cwd(), output_dir, artifact_label="assurance bundle")
    names = set(bundle.files)
    if "attestation.json" not in names or any(not name or Path(name).name != name or name == ".." for name in names):
        raise ValueError("Invalid bundle filenames")
    _check_destination(root, names)
    root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{root.name}.", dir=root.parent) as staging:
        replacement = Path(staging) / "new"
        replacement.mkdir()
        for name, source in bundle.files.items():
            (replacement / name).write_text(source, encoding="utf-8")
        if root.exists():
            # Keep the backup outside staging so a failed rollback cannot erase it.
            backup = Path(tempfile.mkdtemp(prefix=f".{root.name}.backup-", dir=root.parent))
            previous = backup / "previous"
            root.rename(previous)
            try:
                _check_destination(previous, names)
                replacement.rename(root)
            except BaseException:
                previous.rename(root)
                raise
            else:
                shutil.rmtree(previous)
            finally:
                if not previous.exists():
                    backup.rmdir()
        else:
            replacement.rename(root)
    return tuple(root / name for name in bundle.files)


def _required_text(
    artifact: str,
    value: str | None,
    diagnostics: list[BundleDiagnostic],
    code: str,
    message: str,
) -> str:
    if value is None or not value.strip():
        diagnostics.append(BundleDiagnostic(code, message, artifact))
        return ""
    return value if value.endswith("\n") else value + "\n"


def _summary_html(
    contract: CanonicalIR,
    plan: MaterializationPlan,
    results: tuple[ControlResult, ...],
    run_spec_results: tuple[RunSpecResult, ...],
    operational_control_results: tuple[OperationalControlResult, ...],
    diagnostics: list[BundleDiagnostic],
) -> str:
    counts = {"passed": 0, "violated": 0, "unverified": 0}
    for result in results:
        counts[result.status] += 1
    run_spec_counts = {"passed": 0, "violated": 0, "unverified": 0}
    for run_spec_result in run_spec_results:
        run_spec_counts[run_spec_result.status] += 1
    operational_counts = {"passed": 0, "violated": 0, "unverified": 0}
    for operational_result in operational_control_results:
        operational_counts[operational_result.status] += 1
    missing = "".join(f"<li>{html.escape(item.message)}</li>" for item in diagnostics) or "<li>None</li>"
    return (
        '<!doctype html>\n<html lang="en"><meta charset="utf-8">'
        "<title>Contract4Agents assurance summary</title>"
        "<body><main><h1>Assurance summary</h1>"
        f"<p>Contract <code>{html.escape(contract_digest(contract))}</code></p>"
        f"<p>Plan <code>{html.escape(plan.plan_digest)}</code></p>"
        f"<p>{len(contract.agents)} agents; {len(contract.controls)} declared or derived controls.</p>"
        f"<p>Configuration conformance records: {sum(1 for item in plan.agents)} agents, "
        f"{len(plan.grants)} grants, {len(plan.composition)} composition edges.</p>"
        f"<p>Passed: {counts['passed']}; violated: {counts['violated']}; "
        f"unverified: {counts['unverified']}.</p>"
        f"<p>Run specs passed: {run_spec_counts['passed']}; violated: "
        f"{run_spec_counts['violated']}; unverified: {run_spec_counts['unverified']}.</p>"
        f"<p>Operational controls passed: {operational_counts['passed']}; violated: "
        f"{operational_counts['violated']}; unverified: {operational_counts['unverified']}.</p>"
        f"<h2>Missing evidence</h2><ul>{missing}</ul>"
        "</main></body></html>\n"
    )


def _pretty_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2, sort_keys=True) + "\n"


def _sha256(source: str) -> str:
    return f"sha256:{hashlib.sha256(source.encode('utf-8')).hexdigest()}"


__all__ = [
    "BUNDLE_VERSION",
    "AssuranceBundle",
    "BundleDiagnostic",
    "assemble_assurance_bundle",
    "verify_assurance_bundle",
    "write_assurance_bundle",
]
