"""Mirror the private W&B artifact store into the private ERDA store (no laptop staging).

Runs on a MODI compute node. Every `pipeline-file` artifact (`file-<sha256>`,
one `payload` entry) becomes `blobs/file-<sha256>`, checked against its
SHA-256 before upload. Every other artifact version (catalogs with their
`_cloud_storage/inventory.json`, graph manifests, graph catalogs) is copied
entry by entry to `wandb/<collection>/v<N>/`, with `_artifact.json` written
last as its completion marker. The latest `manifest-<name>` and
`catalog-<name>` also land in `manifests/` and `catalogs/`, so the ERDA store
reuses the records the cloud builds made.

Reruns skip what is already present. Progress and the final receipt go to
`<state>/mirror.json` and `receipts/mirror-<utc>.json` on ERDA.
Credentials: WANDB_API_KEY and the ERDA_SFTP_* variables (see erda_store.py).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from erda_store import ErdaStore, sha256_file  # noqa: E402

BLOB_TYPE = "pipeline-file"
SKIPPED_TYPES = {"wandb-events"}  # W&B run telemetry, not pipeline data
local = threading.local()


def api() -> Any:
    if not hasattr(local, "api"):
        import wandb

        local.api = wandb.Api(timeout=180)
    return local.api


_stores: dict[str, ErdaStore] = {}


def store(url: str) -> ErdaStore:
    """One pooled store per URL, shared by the worker threads (ERDA caps concurrent sessions)."""
    if url not in _stores:
        _stores[url] = ErdaStore.from_url(url, sessions=6)
    return _stores[url]


def inside(stage: Path, downloaded: str) -> Path:
    path = Path(downloaded)
    if path.is_symlink() or not path.resolve().is_relative_to(stage.resolve()):
        raise ValueError("SDK download escaped staging")
    return path


def mirror_blob(prefix: str, url: str, stage_root: Path, name: str) -> tuple[str, int]:
    sha = name.removeprefix("file-")
    target = store(url)
    if target.has_blob(sha):
        return "present", 0
    try:
        artifact = api().artifact(f"{prefix}/{name}:latest")
    except Exception as error:
        # Some collections never got a committed version: there is nothing to copy.
        if "not found" in str(error):
            return "no-version", 0
        raise
    if artifact.state != "COMMITTED":
        return "uncommitted", 0
    if artifact.metadata.get("sha256", sha) != sha:
        raise ValueError(f"{name}: metadata identity differs from its name")
    stage = stage_root / sha
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    try:
        payload = inside(stage, artifact.get_entry("payload").download(root=str(stage), skip_cache=True))
        if sha256_file(payload) != sha:
            raise ValueError(f"{name}: downloaded checksum mismatch")
        size = payload.stat().st_size
        target.put_blob(payload, sha)
        return "copied", size
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def mirror_version(prefix: str, url: str, stage_root: Path, kind: str, collection: str, version: str) -> tuple[str, int]:
    target = store(url)
    base = f"wandb/{collection}/{version}"
    if target.exists(f"{base}/_artifact.json") is not None:
        return "present", 0
    artifact = api().artifact(f"{prefix}/{collection}:{version}")
    if artifact.state != "COMMITTED":
        return "uncommitted", 0
    stage = stage_root / f"{collection}-{version}"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    copied = 0
    entries = []
    try:
        for entry_name, entry in sorted(artifact.manifest.entries.items()):
            if getattr(entry, "ref", None):
                entries.append({"path": entry_name, "reference": True})
                continue  # references point elsewhere; their targets are mirrored as file artifacts
            path = inside(stage, artifact.get_entry(entry_name).download(root=str(stage), skip_cache=True))
            target.upload(path, f"{base}/{entry_name}")
            entries.append({"path": entry_name, "bytes": path.stat().st_size, "sha256": sha256_file(path)})
            copied += path.stat().st_size
            path.unlink()
        latest = "latest" in (artifact.aliases or [])
        target.write_json(f"{base}/_artifact.json", {
            "name": f"{collection}:{version}", "type": kind, "aliases": list(artifact.aliases or []),
            "metadata": artifact.metadata, "created_at": str(artifact.created_at), "digest": artifact.digest,
            "entries": entries})
        # Graph journals and catalogs also go where the store reads them.
        for graph_prefix, folder, entry_name in (("manifest-", "manifests", "manifest.json"),
                                                 ("catalog-", "catalogs", "catalog.json")):
            if latest and collection.startswith(graph_prefix) and any(e["path"] == entry_name for e in entries):
                document = target.read_json(f"{base}/{entry_name}")
                if document is not None:
                    target.write_json(f"{folder}/{collection.removeprefix(graph_prefix)}.json", document)
        return "copied", copied
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def tasks(prefix: str) -> list[tuple[str, str, str | None]]:
    """(type, collection, version or None for a blob) for every artifact in the project."""
    found: list[tuple[str, str, str | None]] = []
    for kind in api().artifact_types(prefix):
        if kind.name in SKIPPED_TYPES:
            continue
        for collection in kind.collections():
            if kind.name == BLOB_TYPE and collection.name.startswith("file-"):
                found.append((kind.name, collection.name, None))
            else:
                found.extend((kind.name, collection.name, artifact.version) for artifact in collection.artifacts())
        print(f"listed {kind.name}: {len(found)} tasks so far", flush=True)
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wandb", required=True, help="W&B source as entity/project")
    parser.add_argument("--erda", default="sftp://io.erda.dk/ark-store")
    parser.add_argument("--stage", type=Path, required=True, help="Node-local staging directory")
    parser.add_argument("--state", type=Path, required=True, help="Where progress JSON is written")
    parser.add_argument("--workers", type=int, default=6)
    arguments = parser.parse_args(argv)
    if not os.environ.get("WANDB_API_KEY"):
        raise SystemExit("WANDB_API_KEY is not set")
    arguments.stage.mkdir(parents=True, exist_ok=True)
    arguments.state.mkdir(parents=True, exist_ok=True)
    progress = arguments.state / "mirror.json"
    started = time.time()
    journal: dict[str, Any] = {"status": "listing", "started_epoch": started, "source": arguments.wandb,
                               "target": arguments.erda, "counts": {}, "bytes_copied": 0, "failures": []}

    def save() -> None:
        temporary = progress.with_suffix(".tmp")
        temporary.write_text(json.dumps(journal, indent=1))
        temporary.replace(progress)

    save()
    work = tasks(arguments.wandb)
    journal.update(status="copying", tasks=len(work))
    save()
    # Small catalogs first, so inventories are usable while large blobs copy.
    work.sort(key=lambda task: task[2] is None)
    with ThreadPoolExecutor(max_workers=arguments.workers) as pool:
        futures = {}
        for kind, collection, version in work:
            if version is None:
                future = pool.submit(mirror_blob, arguments.wandb, arguments.erda, arguments.stage, collection)
            else:
                future = pool.submit(mirror_version, arguments.wandb, arguments.erda, arguments.stage, kind, collection, version)
            futures[future] = (collection, version)
        for done, future in enumerate(as_completed(futures), 1):
            collection, version = futures[future]
            try:
                status, size = future.result()
            except Exception as error:  # record and continue; a rerun retries
                status, size = "failed", 0
                journal["failures"].append({"artifact": f"{collection}:{version or 'latest'}",
                                            "error": f"{type(error).__name__}: {str(error)[:300]}"})
            journal["counts"][status] = journal["counts"].get(status, 0) + 1
            journal["bytes_copied"] += size
            journal["done"] = done
            if done % 20 == 0 or size:
                journal["elapsed_seconds"] = round(time.time() - started)
                save()
    journal.update(status="passed" if not journal["failures"] else "incomplete",
                   finished_epoch=time.time(), elapsed_seconds=round(time.time() - started))
    save()
    receipt = ErdaStore.from_url(arguments.erda)
    receipt.write_json(f"receipts/mirror-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.json", journal)
    receipt.close()
    print(json.dumps({key: journal[key] for key in ("status", "tasks", "counts", "bytes_copied", "elapsed_seconds")}))
    return 0 if journal["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
