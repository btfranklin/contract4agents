"""Inspect compiler-owned files without following links or claiming adjacent outputs."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

from contract4agents._strict_json import decode_json, json_object, require_exact_keys
from contract4agents.diagnostics import ContractError, Diagnostic

MANAGED_ARTIFACT_DIRS = ("ir", "schemas", "instructions", "docs")
MANIFEST = "compiler-manifest.json"
_REQUIRED = {"ir/contract.json", "ir/contract-digest.txt", "docs/summary.md"}
_NAMED = re.compile(r"(?:schemas/[A-Za-z_]\w*\.json|(?:instructions|docs/agents)/[A-Za-z_]\w*\.md)", re.ASCII)


def unsafe(path: Path, reason: str) -> NoReturn:
    raise ContractError([
        Diagnostic(
            "COMPILE002",
            f"Unsafe compiler destination `{path}`: {reason}",
            hint="Preserve existing files. Choose a new, empty output directory and compare the builds.",
        )
    ])


def _managed(name: str) -> bool:
    return name in _REQUIRED or _NAMED.fullmatch(name) is not None


def manifest_bytes(files: dict[str, str]) -> bytes:
    data = {"version": "1", "files": files}
    return (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _read_manifest(path: Path, raw: bytes) -> dict[str, str]:
    try:
        payload = json_object("compiler manifest", decode_json(raw.decode("utf-8")))
        require_exact_keys("compiler manifest", payload, {"version", "files"})
        if payload["version"] != "1":
            raise ValueError("unsupported compiler manifest version")
        entries = json_object("files", payload["files"])
        if not _REQUIRED.issubset(entries):
            raise ValueError("incomplete compiler manifest")
        result: dict[str, str] = {}
        for name, digest in entries.items():
            if not _managed(name) or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError(f"invalid compiler manifest entry `{name}`")
            result[name] = digest
        return result
    except (TypeError, ValueError) as exc:
        unsafe(path, str(exc))


@dataclass(frozen=True)
class Inventory:
    files: dict[str, str]
    manifest: bytes | None

    def require_owned(self, root: Path, expected: dict[str, str]) -> None:
        if self.manifest is None:
            if self.files and self.files != expected:
                mismatch = next(
                    (name for name in sorted(self.files) if self.files[name] != expected.get(name)), MANIFEST
                )
                unsafe(root / mismatch, "untracked build does not exactly match the current compiler output")
            return
        recorded = _read_manifest(root / MANIFEST, self.manifest)
        for name, digest in self.files.items():
            if name not in recorded:
                unsafe(root / name, "unrecognized file")
            if recorded[name] != digest:
                unsafe(root / name, "locally modified compiler artifact")


def inspect_output(root: Path) -> Inventory:
    files: dict[str, str] = {}
    pending = [root / name for name in MANAGED_ARTIFACT_DIRS]
    while pending:
        directory = pending.pop()
        if directory.is_symlink() or directory.is_mount():
            unsafe(directory, "linked or mounted directory")
        if not directory.exists():
            continue
        if not directory.is_dir():
            unsafe(directory, "expected a directory")
        for entry in directory.iterdir():
            if entry.is_symlink():
                unsafe(entry, "symbolic link inside managed directory")
            if entry.is_dir() and entry == root / "docs" / "agents":
                pending.append(entry)
            elif entry.is_file() and entry.suffix.lower() not in {".contract", ".eval"}:
                files[entry.relative_to(root).as_posix()] = hashlib.sha256(entry.read_bytes()).hexdigest()
            else:
                unsafe(entry, "source, unexpected directory or special file inside managed directory")
    manifest = root / MANIFEST
    if manifest.is_symlink() or (manifest.exists() and not manifest.is_file()):
        unsafe(manifest, "expected a regular compiler manifest")
    return Inventory(files, manifest.read_bytes() if manifest.exists() else None)


def expected_inventory(files: dict[str, bytes]) -> Inventory:
    for name in files:
        if not _managed(name):
            unsafe(Path(name), "invalid generated artifact name")
    digests = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    return Inventory(digests, manifest_bytes(digests))
