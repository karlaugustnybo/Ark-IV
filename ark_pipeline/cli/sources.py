"""Retained source versions (docs/pipeline/redesign_sources.md).

    ark sources checklist SOURCE
    ark sources register SOURCE --root DATA_ROOT --from DOWNLOAD_DIR --authorized [--release R] [store]
    ark sources acquire SOURCE --root DATA_ROOT [--force] [store]
    ark sources update --root DATA_ROOT [--profile P] [--authorized] [store]
    ark sources status --root DATA_ROOT [--profile P | --source S ...] [store]
    ark sources pull [SOURCE ...] --root DATA_ROOT [--profile P] [--pins BUILD_PROFILE]
                     [--release R | --on DATE] [--activate] [store]
    ark sources adopt --manifest CURRENT_JSON [--source S ...] --store DIR [--cloud-store E/P]

`[store]` is `--store DIR` (a directory store) and optionally `--cloud-store
entity/project` (the private cloud store, with DIR as its local state). Without
a store, register keeps the version locally only and status reads local
versions. Registration needs `--authorized`: a person confirms the files came
through the provider's official route. Nothing here publishes data.

`update` brings a source profile up to date: it acquires every stale automatic
source and registers stale manual sources from
`acquisition/incoming/<source>/<release>/` once a person has put the checklist's
files there and passes `--authorized` (or sets IUCN_DATA_AUTHORIZED). What
still needs a person is written to `acquisition/action-required.json`, and the
command exits 2.

`pull` fills a data root from the store, which is how a sandbox restores its
inputs: each named source, or every source a catalogue profile requires, gets
its newest indexed version (or the newest describing no later than `--on`).
A build profile's `[sources]` table pins a release per source (`--pins`).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

from ark_pipeline.cli.sources_acquire import (
    DEFAULT_CONFIG,
    atomic_json,
    load_catalogue,
    load_manifest,
    resolve_stored_path,
)
from ark_pipeline.graph.records import Store
from ark_pipeline.profiles import profile_path, resolve_profile
from ark_pipeline.runtime.progress import tracked_stage
from ark_pipeline.sources import adapter_for
from ark_pipeline.sources.contract import Release
from ark_pipeline.sources.versions import (
    INDEX,
    VersionError,
    acquire,
    adopt,
    choose,
    index,
    local_versions,
    normalized_release,
    pull,
    register,
    select,
    staleness,
)


def _store(arguments: argparse.Namespace) -> Store | None:
    if arguments.store is None:
        if arguments.cloud_store:
            raise SystemExit("--cloud-store needs --store DIR for its local state")
        return None
    from ark_pipeline.cli.ark import open_store

    return open_store(arguments.store.expanduser().resolve(), arguments.cloud_store, [INDEX])


def _close(store: Store | None) -> None:
    if store is not None and hasattr(store, "close"):
        store.close()


def _retained(root: Path, source_id: str, indexed: list[dict], active: dict) -> list[dict]:
    """Indexed and local versions, plus the active selection when it predates `version.json`."""
    retained = [*indexed, *local_versions(root, source_id)]
    selected = active.get(source_id)
    label = normalized_release(str(selected["release"]))[0] if selected else None
    if selected and not any(v["source"] == source_id and v["release"] == label for v in retained):
        retained.append({"source": source_id, "release": label,
                         "retrieved_at": str(selected.get("checked_at") or selected.get("acquired_at") or "1970-01-01")})
    return retained


def _previous(root: Path, active: dict, source_id: str) -> dict[str, Path]:
    """The active version's files, for crawlers that update incrementally."""
    return {item["logical_name"]: resolve_stored_path(root, item["path"])
            for item in (active.get(source_id) or {}).get("files", [])}


def _update(root: Path, catalogue, source_ids: list[str], store: Store | None, *, authorized: bool,
            registered_by: str) -> tuple[dict[str, dict], list[dict]]:
    """Acquire or register every stale source; returns the report and what needs a person."""
    indexed = index(store) if store is not None else []
    report: dict[str, dict] = {}
    actions: list[dict] = []
    for source_id in source_ids:
        entry = catalogue.sources[source_id]
        active = load_manifest(root).get("sources", {})
        adapter = adapter_for(entry, _previous(root, active, source_id))
        try:
            reason = staleness(entry, adapter, _retained(root, source_id, indexed, active))
            if reason is None:
                report[source_id] = {"state": "current"}
                continue
            if not adapter.manual:
                version = acquire(root, entry, adapter, registered_by=registered_by, store=store)
                report[source_id] = {"state": "acquired", "reason": reason, "version": version["id"]}
                continue
            release = adapter.detect()
            checklist = adapter.checklist(release)
        except (ValueError, VersionError, OSError, subprocess.CalledProcessError) as error:
            report[source_id] = {"state": "action-required", "reason": str(error)}
            actions.append({"source": source_id, "official_url": entry.get("official_url"), "detail": str(error)})
            continue
        incoming = root.resolve() / "acquisition/incoming" / source_id / release.label
        incoming.mkdir(parents=True, exist_ok=True)
        files = adapter.files_in(incoming, release)
        validation = adapter.validate(files)
        if validation.passed and authorized:
            version = register(root, entry, adapter, release, files, registered_by=registered_by, store=store)
            report[source_id] = {"state": "registered", "reason": reason, "version": version["id"]}
            continue
        missing = sum(not path.is_file() for path in files.values())
        detail = ("files are ready; pass --authorized after accepting the provider's terms" if validation.passed
                  else f"{missing} file(s) missing from {incoming}" if missing else "; ".join(validation.errors))
        report[source_id] = {"state": "authorization-required" if validation.passed else "action-required",
                             "reason": reason, "detail": detail}
        actions.append({"source": source_id, "release": release.label, "official_url": checklist.url,
                        "destination": str(incoming), "detail": detail,
                        "files": [vars(item) for item in checklist.files]})
    return report, actions


def parser() -> argparse.ArgumentParser:
    options = argparse.ArgumentParser(prog="ark sources", description=__doc__,
                                      formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("--catalogue", type=Path, default=DEFAULT_CONFIG)
    commands = options.add_subparsers(dest="command", required=True)

    def with_store(command: argparse.ArgumentParser) -> None:
        command.add_argument("--root", type=Path, required=True, help="Data root holding acquisition/.")
        command.add_argument("--store", type=Path)
        command.add_argument("--cloud-store")

    commands.add_parser("checklist", help="What a person downloads for a manual source").add_argument("source")
    registering = commands.add_parser("register", help="Validate and keep an authorized manual download")
    registering.add_argument("source")
    registering.add_argument("--from", dest="directory", type=Path, required=True,
                             help="Directory holding the provider filenames from the checklist.")
    registering.add_argument("--release", help="Defaults to the release the inventory or catalogue names.")
    registering.add_argument("--authorized", action="store_true")
    registering.add_argument("--by", default=os.environ.get("ARK_REGISTERED_BY", "operator"),
                             help="Who registered it, such as a sandbox run ID (default: $ARK_REGISTERED_BY).")
    registering.add_argument("--no-activate", action="store_true", help="Keep the version without selecting it.")
    with_store(registering)
    acquiring = commands.add_parser("acquire", help="Fetch an automatic source when it is stale")
    acquiring.add_argument("source")
    acquiring.add_argument("--force", action="store_true", help="Fetch even when the retained versions are current.")
    acquiring.add_argument("--by", default=os.environ.get("ARK_REGISTERED_BY", "operator"))
    acquiring.add_argument("--no-activate", action="store_true")
    with_store(acquiring)
    updating = commands.add_parser("update", help="Acquire or register every stale source in a profile")
    updating.add_argument("--profile", default="authorized", help="A source profile in the catalogue.")
    updating.add_argument("--authorized", action="store_true",
                          default=os.environ.get("IUCN_DATA_AUTHORIZED", "").lower() in {"1", "true", "yes"},
                          help="Register staged manual downloads (default: $IUCN_DATA_AUTHORIZED).")
    updating.add_argument("--by", default=os.environ.get("ARK_REGISTERED_BY", "operator"))
    with_store(updating)
    adopting = commands.add_parser("adopt", help="Index the selections of an older current.json already in the store")
    adopting.add_argument("--manifest", type=Path, required=True, help="An acquisition/current.json.")
    adopting.add_argument("--source", action="append", help="Only these sources (default: every selection).")
    adopting.add_argument("--by", default=os.environ.get("ARK_REGISTERED_BY", "operator"))
    adopting.add_argument("--store", type=Path, required=True)
    adopting.add_argument("--cloud-store")
    status = commands.add_parser("status", help="Which sources need acquiring")
    chosen = status.add_mutually_exclusive_group()
    chosen.add_argument("--source", action="append")
    chosen.add_argument("--profile", help="Every source a catalogue profile requires.")
    with_store(status)
    pulling = commands.add_parser("pull", help="Download indexed versions and verify them")
    pulling.add_argument("source", nargs="*")
    pulling.add_argument("--profile", help="Also every source a catalogue profile requires.")
    pulling.add_argument("--pins", help="A build profile name or path whose [sources] table pins releases.")
    which = pulling.add_mutually_exclusive_group()
    which.add_argument("--release", help="Only with one source.")
    which.add_argument("--on", type=date.fromisoformat, help="Newest version describing no later than DATE.")
    pulling.add_argument("--activate", action="store_true", help="Also select it in acquisition/current.json.")
    with_store(pulling)
    return options


def _pins(name: str | None) -> dict[str, str]:
    """Source releases pinned by a build profile's `[sources]` table."""
    if name is None:
        return {}
    path = Path(name) if Path(name).suffix == ".toml" else profile_path(name)
    pins = resolve_profile(path).get("sources", {})
    if not isinstance(pins, dict) or not all(isinstance(value, str) for value in pins.values()):
        raise SystemExit(f"{path.name}: [sources] maps source IDs to release labels")
    return pins


def _profile(catalogue, name: str | None) -> list[str]:
    if name is None:
        return []
    if name not in catalogue.profiles:
        raise SystemExit(f"Unknown source profile: {name}")
    return list(catalogue.profiles[name]["required_sources"])


@tracked_stage("acquisition")
def _run_update(arguments: argparse.Namespace, catalogue, store: Store | None) -> int:
    report, actions = _update(arguments.root, catalogue, _profile(catalogue, arguments.profile), store,
                              authorized=arguments.authorized, registered_by=arguments.by)
    plan = arguments.root.resolve() / "acquisition/action-required.json"
    atomic_json(plan, {"complete": not actions, "actions": actions})
    print(json.dumps({"profile": arguments.profile, "sources": report,
                      **({"action_required": str(plan)} if actions else {})}, indent=2))
    return 2 if actions else 0


def main(argv: list[str]) -> int:
    arguments = parser().parse_args(argv)
    catalogue = load_catalogue(arguments.catalogue)

    def source(source_id: str):
        if source_id not in catalogue.sources:
            raise SystemExit(f"Unknown source: {source_id}")
        return catalogue.sources[source_id]

    if arguments.command == "checklist":
        adapter = adapter_for(source(arguments.source))
        checklist = adapter.checklist(adapter.detect())
        print(json.dumps({"source": arguments.source, "release": checklist.release.label, "url": checklist.url,
                          "files": [vars(item) for item in checklist.files]}, indent=2))
        return 0

    store = _store(arguments)
    try:
        if arguments.command == "register":
            if not arguments.authorized:
                raise SystemExit("Registration requires --authorized to record that the files came through the "
                                 "provider's official route and that you may use them.")
            entry = source(arguments.source)
            adapter = adapter_for(entry)
            try:
                release = adapter.detect()
            except ValueError:
                if not arguments.release:
                    raise SystemExit(f"{entry.id} names no release; pass --release") from None
                release = Release(arguments.release)
            if arguments.release and arguments.release != release.label:
                raise SystemExit(f"{entry.id} is configured for {release.label}, not {arguments.release}")
            files = adapter.files_in(arguments.directory.expanduser(), release)
            version = register(arguments.root, entry, adapter, release, files, registered_by=arguments.by,
                               store=store, activate_version=not arguments.no_activate)
            print(json.dumps({"registered": version["id"], "uploaded": store is not None,
                              "activated": not arguments.no_activate}))
            return 0
        if arguments.command == "acquire":
            entry = source(arguments.source)
            active = load_manifest(arguments.root).get("sources", {})
            adapter = adapter_for(entry, _previous(arguments.root, active, entry.id))
            if adapter.manual:
                raise SystemExit(f"{entry.id} is downloaded by a person; see `ark sources checklist {entry.id}`")
            indexed = index(store) if store is not None else []
            reason = "forced" if arguments.force else staleness(
                entry, adapter, _retained(arguments.root, entry.id, indexed, active))
            if reason is None:
                print(json.dumps({"source": entry.id, "state": "current"}))
                return 0
            version = acquire(arguments.root, entry, adapter, registered_by=arguments.by, store=store,
                              activate_version=not arguments.no_activate)
            print(json.dumps({"acquired": version["id"], "reason": reason, "uploaded": store is not None}))
            return 0
        if arguments.command == "update":
            return _run_update(arguments, catalogue, store)
        if arguments.command == "adopt":
            manifest_bytes = arguments.manifest.read_bytes()
            selections = json.loads(manifest_bytes)["sources"]
            adopted = {}
            for source_id in arguments.source or sorted(selections):
                record = selections[source_id]
                version = adopt(store, source(source_id), str(record["release"]),
                                {item["logical_name"]: (item["sha256"], int(item["bytes"])) for item in record["files"]},
                                retrieved_at=str(record.get("acquired_at") or record["checked_at"]),
                                registered_by=arguments.by,
                                upstream={"manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest()})
                adopted[source_id] = version["id"]
            print(json.dumps(adopted, indent=2))
            return 0
        if arguments.command == "status":
            indexed = index(store) if store is not None else []
            active = load_manifest(arguments.root).get("sources", {})
            report = {}
            for source_id in _profile(catalogue, arguments.profile) or arguments.source or sorted(catalogue.sources):
                entry = source(source_id)
                try:
                    adapter = adapter_for(entry)
                except ValueError as error:
                    report[source_id] = {"state": "no adapter", "reason": str(error)}
                    continue
                retained = _retained(arguments.root, source_id, indexed, active)
                try:
                    reason = staleness(entry, adapter, retained)
                except ValueError as error:
                    report[source_id] = {"state": "no release check", "reason": str(error),
                                         "retained": sorted({v["release"] for v in retained})}
                    continue
                try:
                    detected: str | None = adapter.detect().label
                except ValueError:
                    detected = None  # judged by interval_days alone
                report[source_id] = {"state": "stale" if reason else "current", "reason": reason,
                                     "detected": detected}
            print(json.dumps(report, indent=2))
            return 0
        if arguments.command == "pull":
            if store is None:
                raise SystemExit("pull needs --store (and --cloud-store for the private cloud store)")
            wanted = list(dict.fromkeys([*arguments.source, *_profile(catalogue, arguments.profile)]))
            if not wanted:
                raise SystemExit("pull needs a source or --profile")
            if arguments.release and len(wanted) > 1:
                raise SystemExit("--release names one source's release; use --pins for several")
            pins = _pins(arguments.pins)
            indexed, pulled = index(store), {}
            for source_id in wanted:
                entry = source(source_id)
                version = choose(indexed, entry.id, release=arguments.release or pins.get(source_id),
                                 on=arguments.on)
                snapshot = pull(store, arguments.root, version)
                if arguments.activate:
                    select(arguments.root, entry, snapshot, version)
                pulled[source_id] = version["id"]
            print(json.dumps({"pulled": pulled, "activated": arguments.activate}, indent=2))
            return 0
    except VersionError as error:
        print(error, file=sys.stderr)
        return 1
    finally:
        _close(store)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
