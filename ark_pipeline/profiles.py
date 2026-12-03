"""Build profiles: one TOML file per build or scenario, with single inheritance.

A profile file may name a parent with ``extends = "<name>"``: a sibling file
``<name>.toml`` if one exists, otherwise ``config/profiles/<name>.toml``, so a
scenario profile anywhere can extend a shipped one. Tables merge key by key;
scalars and arrays replace. ``unset`` lists dotted keys to remove after merging,
for children whose settings omit a key the parent sets. ``extends``, ``unset`` and ``description`` describe the file
and are not part of the resolved profile.

The resolved ``[spatial]`` table is the spatial semantics payload that
``load_spatial_profile`` hashes, so moving a semantics file into a profile
keeps its digest when the resolved table is unchanged.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

PROFILE_DIRECTORY = Path(__file__).resolve().parents[1] / "config" / "profiles"
FILE_KEYS = frozenset({"extends", "unset", "description"})


def merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def remove(payload: dict[str, Any], dotted: str) -> None:
    *parents, last = dotted.split(".")
    table = payload
    for key in parents:
        table = table.get(key)
        if not isinstance(table, dict):
            raise ValueError(f"unset {dotted!r}: {key!r} is not a table")
    if last not in table:
        raise ValueError(f"unset {dotted!r}: key is not set")
    del table[last]


def parent_path(path: Path, name: str) -> Path:
    sibling = path.with_name(f"{name}.toml")
    return sibling if sibling.is_file() else profile_path(name)


def resolve_profile(path: Path, _seen: tuple[Path, ...] = ()) -> dict[str, Any]:
    """Return the fully merged profile without its file keys."""
    path = path.resolve()
    if path in _seen:
        raise ValueError(f"profile inheritance cycle: {' -> '.join(p.stem for p in (*_seen, path))}")
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    parent = raw.get("extends")
    if parent is not None and not isinstance(parent, str):
        raise ValueError(f"{path.name}: extends must be a profile name")
    base = resolve_profile(parent_path(path, parent), (*_seen, path)) if parent else {}
    resolved = merge(base, {key: value for key, value in raw.items() if key not in FILE_KEYS})
    for dotted in raw.get("unset", []):
        remove(resolved, dotted)
    return resolved


def spatial_payload(path: Path) -> dict[str, Any]:
    """The spatial semantics payload of a profile, or of a bare semantics file."""
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    if "spatial" not in raw and not FILE_KEYS & raw.keys():
        return raw
    spatial = resolve_profile(path).get("spatial")
    if not isinstance(spatial, dict):
        raise ValueError(f"{path.name} has no [spatial] table")
    return spatial


def profile_path(name: str) -> Path:
    return PROFILE_DIRECTORY / f"{name}.toml"
