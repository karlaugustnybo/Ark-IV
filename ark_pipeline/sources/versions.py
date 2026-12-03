"""Retained source versions, the source index and staleness (redesign_sources.md §2).

A version is `(source, release, sha12)`, kept at
`acquisition/snapshots/<source>/<release>--<sha12>/` beside a `version.json`.
`sha12` is the first 12 hex digits of the hash of the sorted
`logical_name:sha256` lines, the form existing snapshots already use, so they
stay valid. Acquisition never overwrites or deletes a version.

The store holds each file once as `file-<sha256>`. The source index is one
store catalog listing every version's `version.json`; it only grows. Indexes by
release or by date are derived when it is read.

Until stages read versions from graph records, registering or pulling with
activation also writes today's `acquisition/current.json` selection.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import shutil
from collections.abc import Mapping
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from ark_pipeline.cli.sources_acquire import (
    Source,
    acquisition_root,
    activate,
    atomic_json,
    load_manifest,
    sha256,
    source_record,
    stored_path,
)
from ark_pipeline.graph.records import Store
from ark_pipeline.sources.contract import Adapter, Release

INDEX = "source-index"
INDEX_SCHEMA = 1
VERSION_SCHEMA = 1


class VersionError(ValueError):
    """A version failed validation or would replace different bytes."""


def listing_hash(digests: Mapping[str, str]) -> str:
    return hashlib.sha256("\n".join(f"{name}:{digest}" for name, digest in sorted(digests.items())).encode()).hexdigest()


def snapshot_dir(data_root: Path, source_id: str, release: str, content: str) -> Path:
    return acquisition_root(data_root) / "snapshots" / source_id / f"{release}--{content[:12]}"


def _adapter_code(adapter: Adapter) -> dict[str, str]:
    path = Path(inspect.getfile(type(adapter)))
    return {"module": type(adapter).__module__, "sha256": sha256(path)}


def register(data_root: Path, source: Source, adapter: Adapter, release: Release, files: Mapping[str, Path], *,
             registered_by: str, move: bool = False, store: Store | None = None,
             activate_version: bool = True) -> dict[str, Any]:
    """Validate, hash and keep one version; upload it and select it when asked.

    Manual registration copies (`move=False`) so the person's download stays;
    automatic commits move files out of staging. Re-registering identical
    bytes is a no-op that returns the existing version.
    """
    validation = adapter.validate(files)
    if not validation.passed:
        raise VersionError(f"{source.id} {release.label} failed validation:\n  - " + "\n  - ".join(validation.errors))
    digests = {name: sha256(path) for name, path in files.items()}
    content = listing_hash(digests)
    snapshot = snapshot_dir(data_root, source.id, release.label, content)
    snapshot.mkdir(parents=True, exist_ok=True)
    for name, path in files.items():
        destination = snapshot / name
        if destination.exists():
            if sha256(destination) != digests[name]:
                raise VersionError(f"Immutable snapshot collision: {destination}")
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)  # GoaT keeps pages/<n>.json.gz
        temporary = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
        if move:
            os.replace(path, temporary)
        else:
            shutil.copy2(path, temporary)
        if sha256(temporary) != digests[name]:
            temporary.unlink()
            raise VersionError(f"{name} changed while it was being registered")
        os.replace(temporary, destination)
    existing = snapshot / "version.json"
    if existing.is_file():
        version = read_version(existing)
    else:
        version = {
            "schema": VERSION_SCHEMA, "id": f"{source.id}/{release.label}--{content[:12]}",
            "source": source.id, "release": release.label,
            "describes": release.describes.isoformat() if release.describes else None,
            "upstream": dict(release.upstream), "content_hash": content,
            "retrieved_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "adapter": _adapter_code(adapter),
            "files": [{"path": name, "sha256": digests[name], "bytes": (snapshot / name).stat().st_size}
                      for name in sorted(digests)],
            "validation": validation.counts,
            # From the catalogue, never from the adapter (decision 2).
            "licence_class": source.get("licence_class"), "licence": source.get("licence"),
            "citation": source.get("citation"), "terms_url": source.get("terms_url"),
            "registered_by": registered_by,
        }
        atomic_json(existing, version)
    if store is not None:
        publish(store, snapshot, version)
    if activate_version:
        select(data_root, source, snapshot, version)
    return version


def read_version(path: Path) -> dict[str, Any]:
    version = json.loads(path.read_text(encoding="utf-8"))
    if version.get("schema") != VERSION_SCHEMA:
        raise VersionError(f"Unsupported version schema in {path}")
    return version


def select(data_root: Path, source: Source, snapshot: Path, version: dict[str, Any]) -> Path:
    """Make this version today's active selection in `acquisition/current.json`."""
    files = [{"logical_name": item["path"], "path": stored_path(data_root, snapshot / item["path"]),
              "bytes": item["bytes"], "sha256": item["sha256"]} for item in version["files"]]
    record = {**source_record(source, version["release"], files, acquisition="version"), "version": version["id"]}
    return activate(data_root, load_manifest(data_root), {source.id: record})


def index(store: Store) -> list[dict[str, Any]]:
    catalog = store.catalog(INDEX)
    if catalog is None:
        return []
    if catalog.get("schema") != INDEX_SCHEMA:
        raise VersionError("Unsupported source index schema")
    return list(catalog["versions"])


def publish(store: Store, snapshot: Path, version: dict[str, Any]) -> None:
    """Upload the files, then append the version. Blobs exist before the index names them."""
    for item in version["files"]:
        store.put_blob(snapshot / item["path"], item["sha256"])
    _append(store, version)


def _append(store: Store, version: dict[str, Any]) -> None:
    versions = index(store)
    known = next((entry for entry in versions if entry["id"] == version["id"]), None)
    if known is not None:
        if known["files"] != version["files"]:
            raise VersionError(f"{version['id']} is indexed with different files")
        return
    store.write_catalog(INDEX, {"schema": INDEX_SCHEMA, "versions": [*versions, version]})


_LAST_MODIFIED = "%a,_%d_%b_%Y_%H-%M-%S_GMT"  # how acquisition once labelled undated downloads


def normalized_release(release: str) -> tuple[str, date | None]:
    """A legacy Last-Modified label as (ISO date, date); any other label unchanged."""
    try:
        described = datetime.strptime(release, _LAST_MODIFIED).date()
    except ValueError:
        return release, None
    return described.isoformat(), described


def adopt(store: Store, source: Source, release: str, files: Mapping[str, tuple[str, int]], *,
          retrieved_at: str, registered_by: str, upstream: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Index a version made before `version.json` whose files the store already holds.

    `files` maps logical names to (sha256, bytes). Nothing is read or uploaded:
    every blob must already be committed. A release labelled with the old
    Last-Modified form (`Mon,_28_Aug_2023_15-18-30_GMT`) becomes its ISO date,
    the label `UrlAdapter` now detects, and the old label stays in `upstream`.
    """
    missing = sorted(name for name, (digest, _) in files.items() if not store.has_blob(digest))
    if missing:
        raise VersionError(f"{source.id} {release}: the store lacks {', '.join(missing)}; register the files instead")
    label, described = normalized_release(release)
    if label != release:
        upstream = {**(upstream or {}), "legacy_release": release}
    content = listing_hash({name: digest for name, (digest, _) in files.items()})
    version = {
        "schema": VERSION_SCHEMA, "id": f"{source.id}/{label}--{content[:12]}", "source": source.id,
        "release": label, "describes": described.isoformat() if described else None,
        "upstream": dict(upstream or {}), "content_hash": content, "retrieved_at": retrieved_at,
        "adapter": {"module": "adopted"},
        "files": [{"path": name, "sha256": files[name][0], "bytes": files[name][1]} for name in sorted(files)],
        "validation": {"files": len(files), "bytes": sum(size for _, size in files.values())},
        "licence_class": source.get("licence_class"), "licence": source.get("licence"),
        "citation": source.get("citation"), "terms_url": source.get("terms_url"),
        "registered_by": registered_by,
    }
    _append(store, version)
    return version


def _as_of(version: dict[str, Any]) -> date:
    return date.fromisoformat(version["describes"] or version["retrieved_at"][:10])


def choose(versions: list[dict[str, Any]], source_id: str, *, release: str | None = None,
           on: date | None = None) -> dict[str, Any]:
    """The newest version of a source, optionally of one release or describing no later than `on`."""
    candidates = [v for v in versions if v["source"] == source_id
                  and (release is None or v["release"] == release) and (on is None or _as_of(v) <= on)]
    if not candidates:
        wanted = f" release {release}" if release else f" on {on}" if on else ""
        raise VersionError(f"No indexed version of {source_id}{wanted}")
    return max(candidates, key=lambda v: (_as_of(v), v["retrieved_at"]))


def pull(store: Store, data_root: Path, version: dict[str, Any]) -> Path:
    """Download one version into the local cache, verifying every checksum."""
    snapshot = snapshot_dir(data_root, version["source"], version["release"], version["content_hash"])
    for item in version["files"]:
        destination = snapshot / item["path"]
        if destination.is_file() and destination.stat().st_size == item["bytes"] and sha256(destination) == item["sha256"]:
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        store.fetch_blob(item["sha256"], destination)
    if listing_hash({item["path"]: sha256(snapshot / item["path"]) for item in version["files"]}) != version["content_hash"]:
        raise VersionError(f"{version['id']}: pulled files do not match the version")
    atomic_json(snapshot / "version.json", version)
    return snapshot


def local_versions(data_root: Path, source_id: str) -> list[dict[str, Any]]:
    root = acquisition_root(data_root) / "snapshots" / source_id
    return [read_version(path) for path in sorted(root.glob("*/version.json"))]


def staleness(source: Source, adapter: Adapter, retained: list[dict[str, Any]],
              *, today: date | None = None) -> str | None:
    """Why a source needs acquiring, or None when its retained versions are current.

    Stale means nothing is retained, the provider's current release is not
    retained, or the newest retained version is older than the catalogue's
    `interval_days`. A discontinued source is current once any version is kept.
    A source without a release check (ValueError from `detect`) relies on its
    interval; without one, the ValueError propagates.
    """
    mine = [v for v in retained if v["source"] == source.id]
    if not mine:
        return "no version retained"
    if source.get("update_policy") == "pinned-discontinued":
        return None
    interval = source.get("interval_days")
    try:
        current: str | None = adapter.detect().label
    except ValueError:
        if interval is None:
            raise
        current = None
    if current is not None and current not in {v["release"] for v in mine}:
        return f"release {current} is not retained"
    if interval is not None:
        newest = max(date.fromisoformat(v["retrieved_at"][:10]) for v in mine)
        age = ((today or datetime.now(UTC).date()) - newest).days
        if age >= int(interval):
            return f"newest version is {age} days old (policy {interval})"
    return None


def acquire(data_root: Path, source: Source, adapter: Adapter, *, registered_by: str, store: Store | None = None,
            activate_version: bool = True) -> dict[str, Any]:
    """Fetch an automatic source into staging and keep it as a version.

    Staging is `acquisition/.staging/<source>/`; an interrupted download resumes
    there. A source without a release check is labelled by its retrieval date
    unless the fetch names a release.
    """
    try:
        release = adapter.detect()
    except ValueError:
        today = datetime.now(UTC).date()
        release = Release(today.isoformat(), today)
    staging = acquisition_root(data_root) / ".staging" / source.id
    staging.mkdir(parents=True, exist_ok=True)
    fetched = adapter.fetch(release, staging)
    version = register(data_root, source, adapter, fetched.release, fetched.files, registered_by=registered_by,
                       move=True, store=store, activate_version=activate_version)
    shutil.rmtree(staging)
    return version
