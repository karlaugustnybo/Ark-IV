"""Keys and content hashes (identity note §1.1, §1.2, §1.4, §2.1).

A *key* says what was asked for; a *content hash* says what came out. Keys
refer to inputs by content hash, so an upstream change that reproduces the same
bytes invalidates nothing downstream.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Iterable

# Bump for any change to the preimage field set or hashing rules. Old records
# then miss; they can never collide with new keys.
IDENTITY_SCHEMA = 1

Listing = list[list[Any]]  # [[relative_path, file_sha256, bytes], ...] sorted by path


def canonical_json(value: Any) -> bytes:
    """Same form as `spatial.coverage.canonical_json`, plus `allow_nan=False`.

    Callers convert sets and tuples to lists themselves; a non-finite float or
    a non-string key is an error rather than a silently unstable key.
    """
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def file_sha256(path: Path, chunk_size: int = 8 * 1024 * 1024) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def file_listing(root: Path, patterns: Iterable[str], exclude: Iterable[str] = ()) -> Listing:
    """Hash the data files matched by `patterns` (globs relative to `root`).

    Receipts, logs and progress files carry timestamps; stage declarations keep
    them out through `exclude`. Symlinks are rejected so a listing can never
    describe bytes outside the build root.
    """
    root = root.resolve()
    excluded = {path for pattern in exclude for path in root.glob(pattern)}
    files: set[Path] = set()
    for pattern in patterns:
        for path in root.glob(pattern):
            members = path.rglob("*") if path.is_dir() else [path]
            files.update(member for member in members if member.is_file())
    listing = []
    for path in sorted(files):
        if path in excluded or any(parent in excluded for parent in path.parents):
            continue
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError(f"Stage output escapes the build root: {path}")
        listing.append([path.relative_to(root).as_posix(), file_sha256(path), path.stat().st_size])
    return listing


def content_hash(listing: Listing) -> str:
    return digest(sorted(listing))


def preimage(*, stage: str, code: dict[str, str], env: dict[str, Any], params: dict[str, Any],
             inputs: dict[str, str], unit: str | None = None) -> dict[str, Any]:
    """The stored, diffable statement of what a key asks for.

    Never put paths, hostnames, timestamps, git commits, build or profile
    names, worker counts or memory limits in any field.
    """
    return {"identity_schema": IDENTITY_SCHEMA, "stage": stage, "code": code, "env": env,
            "params": params, "inputs": inputs, "unit": unit}


def key(preimage_value: dict[str, Any]) -> str:
    return digest(preimage_value)


def stage_prefix(preimage_value: dict[str, Any]) -> str:
    """Digest of a preimage without inputs and unit, computed once per build."""
    return digest({name: value for name, value in preimage_value.items() if name not in ("inputs", "unit")})


def unit_key(prefix: str, unit_id: str, unit_input_hash: str) -> str:
    return digest([prefix, unit_id, unit_input_hash])


def units_content_hash(units: Iterable[tuple[str, str]]) -> str:
    """A partitioned artifact's hash: sorted (unit_id, unit content hash).

    Pack layout is physical and excluded, so an incremental build and a clean
    build of the same units have the same hash.
    """
    ordered = sorted(units)
    if len({unit_id for unit_id, _ in ordered}) != len(ordered):
        raise ValueError("Duplicate unit IDs in a partitioned artifact")
    return digest([list(unit) for unit in ordered])
