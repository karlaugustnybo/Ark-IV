"""Blobs, records and build manifests (identity note §1.7, redesign §15).

Three immutable kinds of object. A blob is one file's bytes, addressed by
SHA-256 (the cloud store's `file-<sha256>`). A record maps a key to a content
hash and carries the preimage. A manifest lists the records a build used or
made; written incrementally it is the run journal, and a partial manifest is a
valid checkpoint.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
from pathlib import Path
from typing import Any, Protocol

from ark_pipeline.graph.identity import Listing, file_sha256

MANIFEST_SCHEMA = 1


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Replace atomically: a crash leaves the previous, slightly shorter journal."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=1, sort_keys=True, allow_nan=False)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


class Store(Protocol):
    """Persistent space. The cloud store implements the same four operations."""

    def has_blob(self, sha256: str) -> bool: ...
    def put_blob(self, path: Path, sha256: str) -> None: ...
    def fetch_blob(self, sha256: str, destination: Path) -> None: ...
    def manifests(self) -> list[dict[str, Any]]: ...
    def write_manifest(self, name: str, manifest: dict[str, Any]) -> None: ...
    # Named catalogs that are not builds, such as the source index (`ark_pipeline.sources`).
    def catalog(self, name: str) -> dict[str, Any] | None: ...
    def write_catalog(self, name: str, payload: dict[str, Any]) -> None: ...


class LocalStore:
    """Directory-backed store: `blobs/file-<sha256>`, `manifests/<name>.json` and `catalogs/<name>.json`."""

    def __init__(self, root: Path):
        self.root = root

    def _blob(self, sha256: str) -> Path:
        return self.root / "blobs" / f"file-{sha256}"

    def has_blob(self, sha256: str) -> bool:
        return self._blob(sha256).is_file()

    def put_blob(self, path: Path, sha256: str) -> None:
        """Copy, verify, then publish under the content address."""
        target = self._blob(sha256)
        if target.is_file():
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
        shutil.copyfile(path, temporary)
        if file_sha256(temporary) != sha256:
            temporary.unlink()
            raise ValueError(f"Output changed while it was being stored: {path}")
        os.replace(temporary, target)

    def fetch_blob(self, sha256: str, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(destination.name + f".{os.getpid()}.tmp")
        shutil.copyfile(self._blob(sha256), temporary)
        if file_sha256(temporary) != sha256:
            temporary.unlink()
            raise ValueError(f"Stored blob is corrupt: {sha256}")
        os.replace(temporary, destination)

    def manifests(self) -> list[dict[str, Any]]:
        found = []
        for path in sorted((self.root / "manifests").glob("*.json")):
            manifest = json.loads(path.read_text(encoding="utf-8"))
            if manifest.get("manifest_schema") == MANIFEST_SCHEMA:
                found.append(manifest)
        return found

    def write_manifest(self, name: str, manifest: dict[str, Any]) -> None:
        atomic_write_json(self.root / "manifests" / f"{name}.json", manifest)

    def catalog(self, name: str) -> dict[str, Any] | None:
        path = self.root / "catalogs" / f"{name}.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None

    def write_catalog(self, name: str, payload: dict[str, Any]) -> None:
        atomic_write_json(self.root / "catalogs" / f"{name}.json", payload)


def records_by_key(manifests: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Union the records of retained manifests. Lookup is by manifest; no ledger.

    Two records for one key with different content hashes mean a past
    determinism failure; refuse to choose between them.
    """
    index: dict[str, dict[str, Any]] = {}
    for manifest in manifests:
        for record in manifest.get("records", []):
            known = index.setdefault(record["key"], record)
            if known["content_hash"] != record["content_hash"]:
                raise ValueError(f"Conflicting records for one key (stage {record['stage']}): "
                                 "the same request produced different bytes")
    return index


def bytes_present(root: Path, listing: Listing, *, verify: bool) -> bool:
    """Size check by default; `verify` re-hashes (outputs were hashed at write time)."""
    for relative, sha256, size in listing:
        path = root / relative
        if not path.is_file() or path.stat().st_size != size:
            return False
        if verify and file_sha256(path) != sha256:
            return False
    return True


def store_use(manifests: list[dict[str, Any]]) -> int:
    """Bytes the kept manifests pin: unique blobs of persisted records."""
    blobs = {sha256: size for manifest in manifests for record in manifest.get("records", [])
             if record.get("persistence") == "persist" for _, sha256, size in record["files"]}
    return sum(blobs.values())
