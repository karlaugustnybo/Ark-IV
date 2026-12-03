#!/usr/bin/env python3
"""Source catalogue, the active acquisition manifest, downloads and file checks.

`ark sources` (cli/sources.py) acquires and registers versions through the
adapters in `ark_pipeline/sources/`, which use the helpers here. The only
command left is `doctor`, which validates the active manifest (`--deep`
recomputes every checksum).
"""

from __future__ import annotations

import argparse
import csv
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
import tomllib
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ark_pipeline.licences import validate_source_licence
from ark_pipeline.runtime.progress import emit

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = REPOSITORY_ROOT / "config" / "data_sources.toml"
MANIFEST_SCHEMA_VERSION = 1
USER_AGENT = "Ark-IV-data-acquisition/1.0"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utc_now().isoformat(timespec="seconds").replace("+00:00", "Z")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
    ) as handle:
        json.dump(value, handle, indent=2, sort_keys=True)
        handle.write("\n")
        temporary = Path(handle.name)
    os.replace(temporary, path)


@dataclass(frozen=True)
class Source:
    values: dict[str, Any]

    @property
    def id(self) -> str:
        return str(self.values["id"])

    def get(self, key: str, default: Any = None) -> Any:
        return self.values.get(key, default)


@dataclass(frozen=True)
class Catalogue:
    sources: dict[str, Source]
    profiles: dict[str, dict[str, Any]]


def load_catalogue(path: Path) -> Catalogue:
    with path.open("rb") as handle:
        raw = tomllib.load(handle)
    if raw.get("schema_version") != 1:
        raise ValueError(f"Unsupported source catalogue schema: {raw.get('schema_version')}")
    sources = {item["id"]: Source(item) for item in raw.get("sources", [])}
    if len(sources) != len(raw.get("sources", [])):
        raise ValueError("Source catalogue contains duplicate IDs")
    for item in raw.get("sources", []):
        validate_source_licence(item)
    return Catalogue(sources=sources, profiles=raw.get("profiles", {}))


def acquisition_root(data_root: Path) -> Path:
    return data_root.resolve() / "acquisition"


def current_manifest_path(data_root: Path) -> Path:
    return acquisition_root(data_root) / "current.json"


def load_manifest(data_root: Path) -> dict[str, Any]:
    path = current_manifest_path(data_root)
    if not path.exists():
        return {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "updated_at": None,
            "sources": {},
        }
    value = json.loads(path.read_text(encoding="utf-8"))
    if value.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        raise ValueError(f"Unsupported acquisition manifest schema in {path}")
    return value


def stored_path(data_root: Path, path: Path) -> str:
    resolved = path.resolve()
    try:
        return resolved.relative_to(data_root.resolve()).as_posix()
    except ValueError:
        return str(resolved)


def resolve_stored_path(data_root: Path, value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else data_root.resolve() / path


def source_columns(source: Source, logical_name: str) -> list[str]:
    for requirement in source.get("column_requirements", []):
        if requirement["file"] == logical_name:
            return list(requirement["columns"])
    return []


def source_inventory(source: Source) -> dict[str, Any] | None:
    configured = source.get("inventory_file")
    if not configured:
        return None
    path = Path(configured)
    if not path.is_absolute():
        path = REPOSITORY_ROOT / path
    with path.open("rb") as handle:
        inventory = tomllib.load(handle)
    if inventory.get("schema_version") != 1:
        raise ValueError(f"Unsupported source inventory schema in {path}")
    files = inventory.get("files", [])
    names = [item.get("logical_name") for item in files]
    if not files or any(not name for name in names) or len(set(names)) != len(names):
        raise ValueError(f"Invalid or duplicate logical file names in {path}")
    return inventory


def inventory_release(inventory: dict[str, Any] | None) -> str | None:
    if inventory is None:
        return None
    release = inventory.get("release", inventory.get("red_list_version"))
    return str(release) if release is not None else None


def required_file_names(source: Source) -> set[str]:
    required = set(source.get("required_files", []))
    inventory = source_inventory(source)
    if inventory:
        required.update(item["logical_name"] for item in inventory["files"])
    return required


def delimited_header(path: Path) -> list[str]:
    delimiter = "\t" if path.suffix.lower() == ".tsv" else ","
    with path.open("r", encoding="utf-8-sig", newline="", errors="strict") as handle:
        return next(csv.reader(handle, delimiter=delimiter))


def validate_input_files(source: Source, files: dict[str, Path]) -> list[str]:
    errors: list[str] = []
    required_files = required_file_names(source)
    missing = sorted(required_files - files.keys())
    if missing:
        errors.append(f"missing required file(s): {', '.join(missing)}")
    minimum = int(source.get("min_files", 0))
    if len(files) < minimum:
        errors.append(f"requires at least {minimum} file(s), received {len(files)}")
    allowed = {suffix.lower() for suffix in source.get("allowed_suffixes", [])}
    inventory = source_inventory(source)
    inventory_files = {
        item["logical_name"]: item for item in (inventory or {}).get("files", [])
    }
    archive_suffixes = {
        suffix.lower() for suffix in source.get("archive_required_suffixes", [])
    }
    for logical_name, path in files.items():
        if not path.is_file():
            errors.append(f"{logical_name}: file does not exist: {path}")
            continue
        if path.stat().st_size == 0:
            errors.append(f"{logical_name}: file is empty")
        pinned_hash = source.get("file_sha256", {}).get(logical_name)
        if pinned_hash and sha256(path) != pinned_hash:
            errors.append(f"{logical_name}: pinned checksum changed")
        expected_bytes = inventory_files.get(logical_name, {}).get("expected_bytes")
        if expected_bytes is not None and path.stat().st_size != int(expected_bytes):
            errors.append(
                f"{logical_name}: expected {expected_bytes} bytes, "
                f"received {path.stat().st_size}"
            )
        if allowed and path.suffix.lower() not in allowed:
            errors.append(f"{logical_name}: unsupported suffix {path.suffix!r}")
        if archive_suffixes and path.suffix.lower() == ".zip":
            try:
                with zipfile.ZipFile(path) as archive:
                    members = {
                        Path(name).suffix.lower()
                        for name in archive.namelist()
                        if not name.endswith("/")
                    }
            except (OSError, zipfile.BadZipFile) as error:
                errors.append(f"{logical_name}: invalid ZIP archive: {error}")
            else:
                absent_suffixes = sorted(archive_suffixes - members)
                if absent_suffixes:
                    errors.append(
                        f"{logical_name}: archive missing member type(s): "
                        + ", ".join(absent_suffixes)
                    )
        for requirement in source.get("archive_column_requirements", []):
            try:
                with zipfile.ZipFile(path) as archive, archive.open(requirement["member"]) as raw:
                    with io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as handle:
                        header = set(next(csv.reader(handle, delimiter="\t", quoting=csv.QUOTE_NONE)))
                absent = sorted(set(requirement["columns"]) - header)
                if absent:
                    errors.append(f"{logical_name}/{requirement['member']}: missing column(s): {', '.join(absent)}")
            except (OSError, UnicodeError, StopIteration, csv.Error, KeyError, zipfile.BadZipFile) as error:
                errors.append(f"{logical_name}: invalid archive table {requirement['member']}: {error}")
        required_columns = source_columns(source, logical_name)
        if required_columns:
            try:
                header = set(delimited_header(path))
            except (OSError, UnicodeError, StopIteration, csv.Error) as error:
                errors.append(f"{logical_name}: cannot read header: {error}")
                continue
            absent = sorted(set(required_columns) - header)
            if absent:
                errors.append(f"{logical_name}: missing column(s): {', '.join(absent)}")
    return errors


def source_record(
    source: Source,
    release: str,
    files: list[dict[str, Any]],
    *,
    acquisition: str,
    remote: dict[str, Any] | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "source_id": source.id,
        "provider": source.get("provider"),
        "release": release,
        "acquired_at": iso_now(),
        "acquisition": acquisition,
        "official_url": source.get("official_url"),
        "terms_url": source.get("terms_url"),
        "update_policy": source.get("update_policy"),
        "files": sorted(files, key=lambda item: item["logical_name"]),
        "validation_status": "passed",
    }
    if remote:
        record["remote"] = remote
    return record


def activate(data_root: Path, base: dict[str, Any], updates: dict[str, Any]) -> Path:
    """Merge completed sources without dropping concurrent registrations.

    Downloads run outside the lock. A competing update of the same source must
    be reviewed rather than silently replacing a selection made during the run.
    """
    root = acquisition_root(data_root)
    root.mkdir(parents=True, exist_ok=True)
    current = current_manifest_path(data_root)
    with (root / ".manifest.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        latest = load_manifest(data_root)
        for source_id, record in updates.items():
            selected = latest.get("sources", {}).get(source_id)
            if selected != base.get("sources", {}).get(source_id) and selected != record:
                raise ValueError(f"{source_id}: active selection changed during acquisition; retry against the current manifest")
        manifest = {**latest, "schema_version": MANIFEST_SCHEMA_VERSION,
                    "updated_at": iso_now(), "sources": {**latest.get("sources", {}), **updates}}
        timestamp = utc_now().strftime("%Y%m%dT%H%M%S.%fZ")
        historical = root / "manifests" / f"{timestamp}.json"
        atomic_json(historical, manifest)
        atomic_json(current, manifest)
    return current


def request_headers(previous: dict[str, Any] | None) -> dict[str, str]:
    # Providers serve pinned text, archives and other file MIME types. An
    # octet-stream-only Accept header makes Zenodo reject tree downloads (406).
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    remote = (previous or {}).get("remote", {})
    if remote.get("etag"):
        headers["If-None-Match"] = remote["etag"]
    if remote.get("last_modified"):
        headers["If-Modified-Since"] = remote["last_modified"]
    return headers


def download(
    source: Source,
    previous: dict[str, Any] | None,
    destination: Path,
    *,
    url: str | None = None,
) -> dict[str, Any] | None:
    requested_url = url or source.get("download_url")
    receipt_path = destination.with_name(destination.name + ".download.json")
    try:
        receipt = json.loads(receipt_path.read_text())
    except (OSError, ValueError):
        receipt = {}
    offset = destination.stat().st_size if destination.is_file() else 0
    validator = receipt.get("etag")
    if not validator or validator.startswith("W/"):
        validator = receipt.get("last_modified")
    resume = (requested_url.startswith(("http://", "https://"))
              and receipt.get("request_url") == requested_url and validator
              and isinstance(receipt.get("total"), int) and 0 < offset < receipt["total"])
    headers = request_headers(None if resume else previous)
    if resume:
        headers.update({"Range": f"bytes={offset}-", "If-Range": validator})
    request = urllib.request.Request(requested_url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            try:
                total = max(0, int(response.headers.get("Content-Length") or 0))
            except ValueError:
                total = 0
            append = response.status == 206
            if append:
                match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
                if (not resume or not match or int(match[1]) != offset
                        or int(match[3]) != receipt["total"]
                        or int(match[2]) < offset or int(match[2]) >= int(match[3])
                        or (total and total != int(match[2]) - offset + 1)
                        or (receipt.get("etag") and response.headers.get("ETag")
                            and receipt["etag"] != response.headers.get("ETag"))):
                    raise ValueError("Invalid or changed HTTP range response; partial file preserved")
                total = int(match[3])
            remote = {"url": response.geturl(), "etag": response.headers.get("ETag"),
                      "last_modified": response.headers.get("Last-Modified")}
            completed = offset if append else 0
            with destination.open("ab" if append else "wb") as output:
                atomic_json(receipt_path, {**remote, "request_url": requested_url, "total": total})
                while chunk := response.read(8 * 1024 * 1024):
                    output.write(chunk)
                    completed += len(chunk)
                    emit(task="download", phase=f"Download {destination.name}", completed=completed, total=total,
                         fraction=min(1, completed / total) if total else None, unit="download bytes")
            if total and completed != total:
                raise ValueError(f"Incomplete download: {completed}/{total} bytes; rerun to resume when validators permit")
            emit("task_end", task="download")
            return remote
    except urllib.error.HTTPError as error:
        if error.code == 304:
            if resume:
                raise ValueError("Unexpected not-modified response for a partial download") from error
            return None
        raise


def safe_extract_tar(archive: Path, members: list[str], destination: Path) -> list[Path]:
    extracted: list[Path] = []
    with tarfile.open(archive, "r:*") as handle:
        available = {member.name: member for member in handle.getmembers()}
        for name in members:
            member = available.get(name)
            if member is None or not member.isfile():
                raise ValueError(f"Archive is missing regular file {name!r}")
            target = destination / name
            source_handle = handle.extractfile(member)
            if source_handle is None:
                raise ValueError(f"Cannot read archive member {name!r}")
            with source_handle, target.open("wb") as output:
                shutil.copyfileobj(source_handle, output, length=8 * 1024 * 1024)
            extracted.append(target)
    return extracted


def doctor(args: argparse.Namespace, catalogue: Catalogue) -> int:
    if args.profile not in catalogue.profiles:
        raise SystemExit(f"Unknown profile: {args.profile}")
    manifest = load_manifest(args.root)
    required = catalogue.profiles[args.profile].get("required_sources", [])
    results: list[dict[str, Any]] = []
    failures = 0
    for source_id in required:
        source = catalogue.sources[source_id]
        record = manifest.get("sources", {}).get(source_id)
        errors: list[str] = []
        if record is None:
            errors.append("not registered")
        else:
            files: dict[str, Path] = {}
            for item in record.get("files", []):
                path = resolve_stored_path(args.root, item["path"])
                files[item["logical_name"]] = path
                if not path.is_file():
                    errors.append(f"missing: {item['path']}")
                    continue
                if path.stat().st_size != item.get("bytes"):
                    errors.append(f"size changed: {item['path']}")
                if args.deep and sha256(path) != item.get("sha256"):
                    errors.append(f"checksum changed: {item['path']}")
            errors.extend(validate_input_files(source, files))
        status = "failed" if errors else "ready"
        failures += bool(errors)
        results.append({"source": source_id, "status": status, "errors": errors})
    report = {
        "schema_version": 1,
        "checked_at": iso_now(),
        "profile": args.profile,
        "status": "failed" if failures else "ready",
        "sources": results,
    }
    if args.output:
        atomic_json(args.output, report)
    print(json.dumps(report, indent=2))
    return 1 if failures else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    subparsers = parser.add_subparsers(dest="command", required=True)

    doctor_parser = subparsers.add_parser("doctor", help="validate the active source manifest")
    doctor_parser.add_argument("--root", type=Path, required=True)
    doctor_parser.add_argument("--profile", default="authorized")
    doctor_parser.add_argument("--deep", action="store_true", help="recompute every checksum")
    doctor_parser.add_argument("--output", type=Path)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    catalogue = load_catalogue(args.config)
    if args.command == "doctor":
        return doctor(args, catalogue)
    parser.error(f"Unsupported command: {args.command}")
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("Interrupted; the active manifest was not changed.", file=sys.stderr)
        raise SystemExit(130) from None
