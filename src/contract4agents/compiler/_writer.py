"""Atomic artifact writing and freshness checking for the compiler."""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path

from contract4agents.ast import ContractProject
from contract4agents.compiler._compiler import CompilerArtifacts
from contract4agents.compiler._ownership import (
    MANAGED_ARTIFACT_DIRS,
    MANIFEST,
    expected_inventory,
    inspect_output,
    unsafe,
)
from contract4agents.diagnostics import ContractError, Diagnostic
from contract4agents.ir import canonical_ir_data
from contract4agents.output_paths import validate_output_dir


def write_artifacts(artifacts: CompilerArtifacts, output_dir: Path, *, check: bool = False) -> None:
    _write_project_artifacts(artifacts, output_dir, project=None, check=check)


def _destination(output: Path, project: ContractProject | None) -> Path:
    if output.is_symlink():
        unsafe(output, "output root is a symbolic link")
    root = project.root if project is not None else Path.cwd()
    destination = validate_output_dir(root, output, artifact_label="compiler artifacts")
    if destination.exists() and not destination.is_dir():
        unsafe(destination, "expected a directory")
    protected = {Path.cwd().resolve(), root.resolve()}
    if project is not None:
        protected.update(module.path.resolve() for module in project.modules)
    for name in MANAGED_ARTIFACT_DIRS:
        directory = destination / name
        if any(path.is_relative_to(directory) for path in protected):
            unsafe(directory, "contains the project, working directory or a source file")
    return destination


def _write_project_artifacts(
    artifacts: CompilerArtifacts, output: Path, *, project: ContractProject | None, check: bool
) -> None:
    output_dir = _destination(output, project)
    files = _artifact_files(artifacts)
    expected = expected_inventory(files)
    existing = inspect_output(output_dir)
    if check:
        stale = sorted(name for name in existing.files.keys() | expected.files.keys()
                       if existing.files.get(name) != expected.files.get(name))
        if existing.manifest != expected.manifest:
            stale.append(MANIFEST)
        if stale:
            raise ContractError(
                [
                    Diagnostic(
                        "COMPILE001",
                        "Generated artifacts are stale",
                        hint="Rerun compile without --check.\nStale files:\n"
                        + "\n".join(str(path) for path in stale[:10]),
                    )
                ]
            )
        return

    existing.require_owned(output_dir, expected.files)
    output_dir.mkdir(parents=True, exist_ok=True)
    temporary_root = Path(tempfile.mkdtemp(prefix=".contract4agents-", dir=output_dir))
    try:
        for path, source in files.items():
            temporary = temporary_root / path
            temporary.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_bytes(source)
        assert expected.manifest is not None
        (temporary_root / MANIFEST).write_bytes(expected.manifest)
        for directory in MANAGED_ARTIFACT_DIRS:
            current = output_dir / directory
            replacement = temporary_root / directory
            if current.exists():
                shutil.rmtree(current)
            if replacement.exists():
                shutil.move(str(replacement), str(current))
        (temporary_root / MANIFEST).replace(output_dir / MANIFEST)
    finally:
        shutil.rmtree(temporary_root, ignore_errors=True)


def _artifact_files(artifacts: CompilerArtifacts) -> dict[str, bytes]:
    files = {
        "ir/contract.json": _json(canonical_ir_data(artifacts.ir)),
        "ir/contract-digest.txt": artifacts.contract_digest + "\n",
    }
    for name, schema in artifacts.schemas.items():
        files[f"schemas/{name}.json"] = _json(schema)
    for name, instructions in artifacts.instructions.items():
        files[f"instructions/{name}.md"] = instructions
    for path, source in artifacts.docs.items():
        files[f"docs/{path.as_posix()}"] = source
    return {name: source.encode("utf-8") for name, source in files.items()}


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


__all__ = ["MANAGED_ARTIFACT_DIRS", "write_artifacts"]
