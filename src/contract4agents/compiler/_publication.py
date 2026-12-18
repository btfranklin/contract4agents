"""Publish a staged compiler generation, retaining the previous one through verification."""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from contract4agents.compiler._ownership import (
    MANAGED_ARTIFACT_DIRS,
    MANIFEST,
    Inventory,
    inspect_output,
    unsafe,
)
from contract4agents.diagnostics import ContractError, Diagnostic

RECOVERY_PREFIX = ".compiler-recovery-"
_LOCK = ".compiler-lock"


def _busy(path: Path) -> ContractError:
    return ContractError([
        Diagnostic(
            "COMPILE005",
            f"Compiler output is locked at `{path}`",
            hint="Wait for publication to finish. Inspect interrupted builds before removing a stale lock.",
        )
    ])


def require_recovered(root: Path) -> None:
    if not root.exists():
        return
    for entry in root.iterdir():
        if entry.name.startswith(RECOVERY_PREFIX):
            raise ContractError([
                Diagnostic(
                    "COMPILE004",
                    f"Unresolved compiler recovery directory `{entry}`",
                    hint="Preserve the output and recovery directories. Inspect both before restoring files.",
                )
            ])


def require_idle(root: Path) -> None:
    lock = root / _LOCK
    if lock.exists() or lock.is_symlink():
        raise _busy(lock)


@contextmanager
def publication_lock(root: Path) -> Iterator[None]:
    """Acquire an exclusive directory without ever taking over another writer's lock."""

    root.mkdir(parents=True, exist_ok=True)
    lock = root / _LOCK
    try:
        lock.mkdir()
    except FileExistsError as exc:
        raise _busy(lock) from exc
    try:
        yield
    finally:
        lock.rmdir()


def _move(source: Path, destination: Path) -> None:
    if destination.exists() or destination.is_symlink():
        unsafe(destination, "unexpected entry appeared during publication")
    source.rename(destination)


def _require_snapshot(root: Path, expected: Inventory) -> None:
    if inspect_output(root) != expected:
        unsafe(root, "contents changed during compiler publication")


def publish(root: Path, files: dict[str, bytes], expected: Inventory, existing: Inventory) -> None:
    with tempfile.TemporaryDirectory(prefix=".compiler-stage-", dir=root) as temporary:
        staged = Path(temporary)
        for name, data in files.items():
            path = staged / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        assert expected.manifest is not None
        (staged / MANIFEST).write_bytes(expected.manifest)
        _require_snapshot(staged, expected)
        _require_snapshot(root, existing)
        _install(root, staged, expected, existing)


def _install(root: Path, staged: Path, expected: Inventory, existing: Inventory) -> None:
    # A backup must outlive staging if restoration fails. Withdraw the old manifest
    # first and install the new one last so readers can detect an incomplete build.
    backup = Path(tempfile.mkdtemp(prefix=RECOVERY_PREFIX, dir=root))
    saved: list[str] = []
    installed: list[str] = []
    try:
        for name in (MANIFEST, *MANAGED_ARTIFACT_DIRS):
            if (root / name).exists():
                _move(root / name, backup / name)
                saved.append(name)
        _require_snapshot(backup, existing)
        for name in (*MANAGED_ARTIFACT_DIRS, MANIFEST):
            if (staged / name).exists():
                _move(staged / name, root / name)
                installed.append(name)
        _require_snapshot(root, expected)
    except BaseException:
        try:
            # Never return published paths to disposable staging. They may
            # contain new edits even if a subsequent restore also fails.
            unpublished = backup / "unpublished"
            unpublished.mkdir()
            for name in reversed(installed):
                _move(root / name, unpublished / name)
            for name in reversed(saved):
                _move(backup / name, root / name)
            partial = Inventory(
                {k: v for k, v in expected.files.items() if k.split("/", 1)[0] in installed},
                expected.manifest if MANIFEST in installed else None,
            )
            _remove_verified(unpublished, partial)
            backup.rmdir()
        except BaseException as rollback:
            raise ContractError([
                Diagnostic(
                    "COMPILE004",
                    f"Compiler rollback incomplete. Recovery directory: `{backup}`",
                    hint="Preserve the output and recovery directories for manual restoration.",
                )
            ]) from rollback
        raise
    _remove_verified(backup, existing)


def _remove_verified(backup: Path, existing: Inventory) -> None:
    # Remove only the verified files. Unexpected additions must survive cleanup.
    _require_snapshot(backup, existing)
    for relative in existing.files:
        (backup / relative).unlink()
    if existing.manifest is not None:
        (backup / MANIFEST).unlink()
    for directory in ("docs/agents", *MANAGED_ARTIFACT_DIRS):
        path = backup / directory
        if path.exists():
            path.rmdir()
    backup.rmdir()
