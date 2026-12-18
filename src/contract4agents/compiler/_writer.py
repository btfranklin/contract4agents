"""Atomic artifact writing and freshness checking for the compiler."""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path
from typing import NoReturn

from contract4agents.ast import ContractProject
from contract4agents.compiler._compiler import CompilerArtifacts
from contract4agents.diagnostics import ContractError, Diagnostic
from contract4agents.ir import canonical_ir_data
from contract4agents.output_paths import validate_output_dir

MANAGED_ARTIFACT_DIRS = ("ir", "schemas", "instructions", "docs")


def write_artifacts(artifacts: CompilerArtifacts, output_dir: Path, *, check: bool = False) -> None:
    _write_project_artifacts(artifacts, output_dir, project=None, check=check)


def _unsafe(path: Path, reason: str) -> NoReturn:
    raise ContractError([Diagnostic("COMPILE002", f"Unsafe compiler destination `{path}`: {reason}")])


def _destination(output: Path, project: ContractProject | None) -> Path:
    if output.is_symlink():
        _unsafe(output, "output root is a symbolic link")
    root = project.root if project is not None else Path.cwd()
    destination = validate_output_dir(root, output, artifact_label="compiler artifacts")
    if destination.exists() and not destination.is_dir():
        _unsafe(destination, "expected a directory")
    protected = {Path.cwd().resolve(), root.resolve()}
    if project is not None:
        protected.update(module.path.resolve() for module in project.modules)
    for name in MANAGED_ARTIFACT_DIRS:
        directory = destination / name
        if any(path.is_relative_to(directory) for path in protected):
            _unsafe(directory, "contains the project, working directory or a source file")
    return destination


def _inventory(root: Path) -> set[Path]:
    files: set[Path] = set()
    pending = [root / name for name in MANAGED_ARTIFACT_DIRS]
    while pending:
        directory = pending.pop()
        if directory.is_symlink() or directory.is_mount():
            _unsafe(directory, "linked or mounted directory")
        if not directory.exists():
            continue
        if not directory.is_dir():
            _unsafe(directory, "expected a directory")
        for entry in directory.iterdir():
            if entry.is_symlink():
                _unsafe(entry, "symbolic link inside managed directory")
            if entry.is_dir():
                pending.append(entry)
            elif entry.is_file() and entry.suffix.lower() not in {".contract", ".eval"}:
                files.add(entry)
            else:
                _unsafe(entry, "source or special file inside managed directory")
    return files


def _write_project_artifacts(
    artifacts: CompilerArtifacts, output: Path, *, project: ContractProject | None, check: bool
) -> None:
    output_dir = _destination(output, project)
    files = _artifact_files(artifacts, output_dir)
    for path in files:
        if not path.is_relative_to(output_dir) or ".." in path.parts:
            _unsafe(path, "artifact outside the output directory")
    existing = _inventory(output_dir)
    if check:
        expected = set(files)
        stale = [path for path, source in files.items() if not path.is_file() or path.read_text() != source]
        stale.extend(sorted(existing - expected))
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

    for path in existing - set(files):
        _unsafe(path, "unrecognized file inside managed directory")
    output_dir.mkdir(parents=True, exist_ok=True)
    temporary_root = Path(tempfile.mkdtemp(prefix=".contract4agents-", dir=output_dir))
    try:
        for path, source in files.items():
            temporary = temporary_root / path.relative_to(output_dir)
            temporary.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(source)
        for directory in MANAGED_ARTIFACT_DIRS:
            current = output_dir / directory
            replacement = temporary_root / directory
            if current.exists():
                shutil.rmtree(current)
            if replacement.exists():
                shutil.move(str(replacement), str(current))
    finally:
        shutil.rmtree(temporary_root, ignore_errors=True)


def _artifact_files(artifacts: CompilerArtifacts, output_dir: Path) -> dict[Path, str]:
    files = {
        output_dir / "ir" / "contract.json": _json(canonical_ir_data(artifacts.ir)),
        output_dir / "ir" / "contract-digest.txt": artifacts.contract_digest + "\n",
    }
    for name, schema in artifacts.schemas.items():
        files[output_dir / "schemas" / f"{name}.json"] = _json(schema)
    for name, instructions in artifacts.instructions.items():
        files[output_dir / "instructions" / f"{name}.md"] = instructions
    for path, source in artifacts.docs.items():
        files[output_dir / "docs" / Path(*path.parts)] = source
    return files


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


__all__ = ["MANAGED_ARTIFACT_DIRS", "write_artifacts"]
