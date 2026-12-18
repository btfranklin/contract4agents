from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from contract4agents.cli import main
from contract4agents.compiler import compile_project, write_artifacts
from contract4agents.diagnostics import ContractError


def _project(root: Path, name: str = "Result") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "project.contract").write_text(
        f'type {name}:\n    value: string\n\nagent Worker() -> {name}:\n    goal = "Return {name}."\n'
    )
    return root


def _snapshot(root: Path) -> dict[Path, bytes]:
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_compile_rejects_output_ancestor_before_replacing_sources(tmp_path: Path) -> None:
    source = _project(tmp_path / "docs" / "contracts")
    before = _snapshot(tmp_path)
    result = CliRunner().invoke(main, ["compile", str(source), "--out", str(tmp_path)])
    assert result.exit_code != 0 and "COMPILE002" in result.output
    assert _snapshot(tmp_path) == before


def test_compile_preserves_sources_discovered_inside_output(tmp_path: Path) -> None:
    _project(tmp_path / "out" / "schemas")
    before = _snapshot(tmp_path)
    with pytest.raises(ContractError, match="COMPILE002"):
        compile_project(tmp_path, tmp_path / "out")
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("kind", ["root_link", "child_link", "nested_link", "file", "source", "notes"])
def test_writer_preflights_all_destinations_before_mutation(tmp_path: Path, kind: str) -> None:
    source = _project(tmp_path / "project")
    artifacts = compile_project(source)
    output = source
    docs = output / "docs"
    if kind == "root_link":
        output = tmp_path / "link"
        output.symlink_to(source, target_is_directory=True)
    elif kind == "child_link":
        docs.symlink_to(_project(tmp_path / "external"), target_is_directory=True)
    elif kind == "file":
        docs.write_text("keep")
    else:
        docs.mkdir()
        if kind == "nested_link":
            (docs / "summary.md").symlink_to(tmp_path / "missing")
        else:
            (docs / ("case.eval" if kind == "source" else "notes.md")).write_text("keep")
    before = _snapshot(tmp_path)
    with pytest.raises(ContractError, match="COMPILE002"):
        write_artifacts(artifacts, output)
    assert _snapshot(tmp_path) == before
    assert not (source / "ir").exists()


def test_writer_cannot_replace_working_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    artifacts = compile_project(_project(tmp_path / "source"))
    working = tmp_path / "out" / "instructions"
    working.mkdir(parents=True)
    monkeypatch.chdir(working)
    with pytest.raises(ContractError, match="COMPILE002"):
        write_artifacts(artifacts, working.parent)
    assert working.samefile(Path.cwd())
