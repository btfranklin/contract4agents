from __future__ import annotations

import json
import subprocess
import sys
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


def test_manifest_replaces_only_verified_outputs(tmp_path: Path) -> None:
    source = _project(tmp_path / "source")
    root = tmp_path / "out"
    compile_project(source, root)
    manifest = root / "compiler-manifest.json"
    recorded = json.loads(manifest.read_bytes())
    assert recorded["version"] == "1"
    assert "schemas/Result.json" in recorded["files"]
    plan = root / "plan.json"
    plan.write_text("unmanaged")
    (root / "docs/summary.md").unlink()
    compile_project(_project(source, "Next"), root)
    assert not (root / "schemas/Result.json").exists()
    assert (root / "schemas/Next.json").is_file()
    assert plan.read_text() == "unmanaged"
    compile_project(source, root, check=True)


@pytest.mark.parametrize("name", ["docs/summary.md", "schemas/Result.json", "docs/notes.md", "compiler-manifest.json"])
def test_modified_and_untracked_files_are_never_removed(tmp_path: Path, name: str) -> None:
    source = _project(tmp_path / "source")
    root = tmp_path / "out"
    compile_project(source, root)
    (root / name).write_text("handwritten")
    before = _snapshot(root)
    with pytest.raises(ContractError, match="COMPILE002"):
        compile_project(_project(source, "Next"), root)
    assert _snapshot(root) == before


def test_legacy_build_requires_exact_match_before_adoption(tmp_path: Path) -> None:
    source = _project(tmp_path / "source")
    root = tmp_path / "out"
    compile_project(source, root)
    original = _snapshot(root)
    (root / "compiler-manifest.json").unlink()
    legacy = _snapshot(root)
    with pytest.raises(ContractError, match="COMPILE002"):
        compile_project(_project(source, "Next"), root)
    assert _snapshot(root) == legacy
    compile_project(_project(source), root)
    assert _snapshot(root) == original


@pytest.mark.parametrize("entry", ["../notes.md", "docs/notes.md", "/outside.json"])
def test_manifest_cannot_claim_unmanaged_paths(tmp_path: Path, entry: str) -> None:
    source = _project(tmp_path / "source")
    root = tmp_path / "out"
    compile_project(source, root)
    manifest = root / "compiler-manifest.json"
    payload = json.loads(manifest.read_bytes())
    payload["files"][entry] = "0" * 64
    manifest.write_text(json.dumps(payload))
    before = _snapshot(root)
    with pytest.raises(ContractError, match="invalid compiler manifest entry"):
        compile_project(source, root)
    assert _snapshot(root) == before


@pytest.mark.parametrize("failed", ["ir", "schemas", "instructions", "docs", "compiler-manifest.json"])
def test_publication_failure_restores_complete_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed: str
) -> None:
    source = _project(tmp_path / "source")
    root = tmp_path / "out"
    compile_project(source, root)
    (root / "plan.json").write_text("adjacent")
    before = _snapshot(root)
    rename = Path.rename

    def fail_install(self: Path, target: Path) -> Path:
        if self.parent.name.startswith(".compiler-stage-") and target == root / failed:
            raise OSError("injected failure")
        return rename(self, target)

    monkeypatch.setattr(Path, "rename", fail_install)
    with pytest.raises(OSError, match="injected failure"):
        compile_project(_project(source, "Next"), root)
    assert _snapshot(root) == before
    assert not list(root.glob(".compiler-*"))


def test_failed_rollback_preserves_backups_and_blocks_republication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _project(tmp_path / "source")
    root = tmp_path / "out"
    compile_project(source, root)
    before = _snapshot(root)
    rename = Path.rename

    def fail_install_and_restore(self: Path, target: Path) -> Path:
        if target == root / "schemas":
            raise OSError("injected failure")
        return rename(self, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", fail_install_and_restore)
        with pytest.raises(ContractError, match="COMPILE004") as error:
            compile_project(_project(source, "Next"), root)
    backup, = root.glob(".compiler-recovery-*")
    assert str(backup) in str(error.value)
    for path, data in before.items():
        location = root / path if (root / path).exists() else backup / path
        assert location.read_bytes() == data
    remaining = _snapshot(root)
    with pytest.raises(ContractError):
        compile_project(source, root)
    assert _snapshot(root) == remaining


def test_staging_failure_preserves_previous_generation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _project(tmp_path / "source")
    root = tmp_path / "out"
    compile_project(source, root)
    before = _snapshot(root)

    def fail_write(self: Path, data: bytes) -> int:
        raise OSError("no space")

    monkeypatch.setattr(Path, "write_bytes", fail_write)
    with pytest.raises(OSError, match="no space"):
        compile_project(_project(source, "Next"), root)
    assert _snapshot(root) == before


@pytest.mark.parametrize("fail_restore", [False, True])
def test_edits_during_publication_are_retained_on_verification_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_restore: bool
) -> None:
    source = _project(tmp_path / "source")
    root = tmp_path / "out"
    compile_project(source, root)
    before = _snapshot(root)
    rename = Path.rename

    def edit_published_document(self: Path, target: Path) -> Path:
        if fail_restore and self.parent.name.startswith(".compiler-recovery-") and target == root / "schemas":
            raise OSError("cannot restore schema directory")
        result = rename(self, target)
        if self.parent.name.startswith(".compiler-stage-") and target == root / "docs":
            (target / "notes.md").write_text("new work")
        return result

    monkeypatch.setattr(Path, "rename", edit_published_document)
    with pytest.raises(ContractError, match="COMPILE004"):
        compile_project(_project(source, "Next"), root)
    backup, = root.glob(".compiler-recovery-*")
    assert (backup / "unpublished/docs/notes.md").read_text() == "new work"
    for path, data in before.items():
        location = root / path if (root / path).exists() else backup / path
        assert location.read_bytes() == data


def test_competing_process_cannot_publish_mid_replacement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _project(tmp_path / "first")
    other = _project(tmp_path / "second", "Second")
    root = tmp_path / "out"
    compile_project(source, root)
    rename = Path.rename
    attempted = False

    def competing_compile(self: Path, target: Path) -> Path:
        nonlocal attempted
        if target == root / "schemas" and not attempted:
            attempted = True
            before = _snapshot(root)
            result = subprocess.run(
                [sys.executable, "-m", "contract4agents", "compile", str(other), "--out", str(root)],
                capture_output=True, text=True, timeout=30, check=False,
            )
            assert result.returncode != 0 and "COMPILE005" in result.stderr
            assert _snapshot(root) == before
        return rename(self, target)

    monkeypatch.setattr(Path, "rename", competing_compile)
    compile_project(_project(source, "First"), root)
    assert attempted
    compile_project(source, root, check=True)
    compile_project(other, root)
    compile_project(other, root, check=True)
    assert not (root / "schemas/schemas").exists()


@pytest.mark.parametrize("check", [True, False])
def test_existing_lock_is_never_taken_over(tmp_path: Path, check: bool) -> None:
    source = _project(tmp_path / "source")
    root = tmp_path / "build"
    lock = root / ".compiler-lock"
    lock.mkdir(parents=True)
    with pytest.raises(ContractError, match="COMPILE005"):
        compile_project(source, root, check=check)
    assert list(root.iterdir()) == [lock]


@pytest.mark.parametrize("name", ["docs/summary.md", "docs/notes.md", "compiler-manifest.json"])
def test_check_never_recommends_overwriting_unverified_files(tmp_path: Path, name: str) -> None:
    source = _project(tmp_path / "source")
    root = tmp_path / "out"
    compile_project(source, root)
    (root / name).write_bytes(b"unrelated\xff")
    before = _snapshot(root)
    result = CliRunner().invoke(main, ["compile", str(source), "--out", str(root), "--check"])
    assert result.exit_code != 0
    assert "COMPILE001" in result.output and name in result.output
    assert "Preserve existing files" in result.output
    assert "without --check" not in result.output
    assert _snapshot(root) == before


def test_check_is_read_only_for_new_and_legacy_destinations(tmp_path: Path) -> None:
    source = _project(tmp_path / "source")
    root = tmp_path / "out"
    with pytest.raises(ContractError, match="COMPILE001"):
        compile_project(source, root, check=True)
    assert not root.exists()
    compile_project(source, root)
    (root / "compiler-manifest.json").unlink()
    before = _snapshot(root)
    with pytest.raises(ContractError, match="create the ownership manifest"):
        compile_project(source, root, check=True)
    assert _snapshot(root) == before


@pytest.mark.parametrize("check", [True, False])
def test_interrupted_publication_requires_review_even_if_files_match(tmp_path: Path, check: bool) -> None:
    source = _project(tmp_path / "source")
    root = tmp_path / "out"
    compile_project(source, root)
    backup = root / ".compiler-recovery-test"
    backup.mkdir()
    (backup / "notes").write_text("recover")
    before = _snapshot(root)
    with pytest.raises(ContractError, match="COMPILE004") as error:
        compile_project(source, root, check=check)
    assert str(backup) in str(error.value)
    assert _snapshot(root) == before
