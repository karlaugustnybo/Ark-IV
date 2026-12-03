"""MODI pipeline run: restore from ERDA, `ark build fixture|production`, analysis, retain.

Runs inside the python:3.13-bookworm container on one MODI node, from the code
payload extracted into ARK_RUN (node-local /tmp). It restores the frozen inputs
the CoreWeave driver restored, from the ERDA mirror instead of W&B:

1. `pipeline-inputs:v0` raw inputs into real-inputs/;
2. the `scoring-prefull-final:v0` pack (tree/OTT manifest, review, IUCN cache, boundaries);
3. the foundation inventories (GoaT/NCBI snapshots, crosswalk, tree links);
4. the `scoring-all-clades-final:v1` pack; the code payload is re-applied on top.

ARK_MODE picks the graph:

- `fixture`: every production stage on the stratified IUCN polygon sample
  (`ark build fixture --max-per-bin ARK_FIXTURE_PER_BIN`), then serving
  validation and retention. A cheap end-to-end check of restore, the graph on
  the ERDA store, tiles and retention before a full run. Selecting the sample
  scans every IUCN archive, so samples are kept on ERDA under
  `fixture-samples/<identity>/` and restored; the build itself refuses a stale one.
- `production` (default): `ark build production`, then the DNA, phylogenetic
  and opportunity stages.

The graph keeps records in the ERDA store under the build name ARK_BUILD
(default `modi-<mode>`) and uploads every stage's outputs (`--persist-all`),
so a resubmitted job or a later build of the same name restores unchanged
stages instead of recomputing them. ARK_KEEP (comma-separated build names,
default none) also lets it reuse other builds' records, such as the cloud
`production` build. The served bundle is
retained as one blob plus the catalog `<build>-bundle`.
Progress: $ARK_HOME/state/<mode>-<job>.json.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

R = Path(os.environ["ARK_RUN"])
HOME = Path(os.environ["ARK_HOME"])
JOB = os.environ.get("SLURM_JOB_ID", "local")
MODE = os.environ.get("ARK_MODE", "production")
if MODE not in ("fixture", "production"):
    raise SystemExit(f"ARK_MODE must be fixture or production, not {MODE}")
BUILD = os.environ.get("ARK_BUILD") or f"modi-{MODE}"
KEEP = [name for name in os.environ.get("ARK_KEEP", "").split(",") if name]
LOGS = HOME / "logs" / f"{MODE}-{JOB}"
STATE = HOME / "state" / f"{MODE}-{JOB}.json"
STORE_URL = os.environ["ERDA_STORE"]
DEADLINE = float(os.environ["ARK_DEADLINE_EPOCH"])
RETAIN_RESERVE = 45 * 60
PRIVATE = R / "sandbox/coreweave/results/scoring-implementation"
PROFILE = R / "config/profiles/richness-v3-fast-partial-basins.toml"
CROSSWALK = R / "foundation-inputs/crosswalk/iucn_goat_crosswalk.parquet"
OUT, LOCAL_STORE = R / MODE, R / f"{MODE}-store"
SAMPLES = R / "real-inputs/benchmarks/samples"  # `ark build fixture` selects into ROOT/benchmarks/samples/<identity>
SAMPLE_FILES = ("sample.parquet", "sample.json")  # the JSON last: both present means complete
SKIP = ("covers", "matrix", "cover-rows", "zones", "scratch")
PY = sys.executable
CPUS = int(os.environ.get("SLURM_CPUS_PER_TASK") or os.cpu_count() or 8)
WORKERS = os.environ.get("ARK_WORKERS", str(max(8, CPUS // 2)))
THREADS = os.environ.get("ARK_DUCKDB_THREADS", "8")

sys.path[:0] = [str(R), str(R / "sandbox/erda/scripts")]
from erda_store import ErdaStore, sha256_file  # noqa: E402

ENV = {**os.environ, "PYTHONPATH": str(R), "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1",
       "RAYON_NUM_THREADS": "1", "PYTHONFAULTHANDLER": "1", "PYTHONUNBUFFERED": "1",
       "PIPELINE_PROGRESS_PATH": str(LOGS / "progress.jsonl"), "PIPELINE_WORKERS": WORKERS,
       "DUCKDB_MEMORY_LIMIT": os.environ.get("ARK_DUCKDB_MEMORY", "32GB"),
       "RES7_MEMORY_LIMIT": os.environ.get("ARK_RES7_MEMORY", "4GB"),
       "GLOBAL_IUCN_METADATA_MODE": "cache-only", "GLOBAL_IUCN_DETAILS_DIR": str(R / "iucn-cache"),
       "ARK_HOST_CLASS": f"modi-{CPUS}cpu-python3.13-bookworm"}
journal: dict[str, Any] = {"status": "running", "mode": MODE, "build": BUILD, "keep": KEEP, "job": JOB, "node": os.uname().nodename, "started_epoch": time.time(),
                           "deadline_epoch": DEADLINE, "workers": WORKERS, "steps": []}


def save() -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    journal["free_disk_gb"] = round(shutil.disk_usage(R).free / 1e9, 1)
    temporary = STATE.with_suffix(".tmp")
    temporary.write_text(json.dumps(journal, indent=1))
    temporary.replace(STATE)


RESTORE_WORKERS = int(os.environ.get("ARK_RESTORE_WORKERS", "6"))
_store = ErdaStore.from_url(STORE_URL, sessions=RESTORE_WORKERS)


def store() -> ErdaStore:
    """The process's one store: its pool caps this driver at RESTORE_WORKERS ERDA sessions."""
    return _store


def inventory(collection: str, version: str) -> list[dict[str, Any]]:
    found = store().read_json(f"wandb/{collection}/{version}/_cloud_storage/inventory.json")
    if found is None:
        raise RuntimeError(f"{collection}:{version} is not mirrored to ERDA yet")
    return found["files"]


def restore(name: str, items: list[dict[str, Any]], root: Path | None = None) -> None:
    """Fetch inventory items by SHA-256 (into `root`, or each item's own `root`)."""
    started = time.monotonic()

    def one(item: dict[str, Any]) -> int:
        base = root or Path(str(item["root"]).replace("/probe", str(R), 1))
        destination = (base / item["path"]).resolve()
        if not destination.is_relative_to(base.resolve()):
            raise ValueError(f"Inventory path escapes its root: {item['path']}")
        if destination.is_file() and destination.stat().st_size == item["bytes"] and sha256_file(destination) == item["sha256"]:
            return 0
        store().fetch_blob(item["sha256"], destination)
        return item["bytes"]

    with ThreadPoolExecutor(max_workers=RESTORE_WORKERS) as pool:
        copied = sum(pool.map(one, items))
    journal["steps"].append({"name": f"restore-{name}", "status": "passed", "files": len(items),
                             "bytes_fetched": copied, "seconds": round(time.monotonic() - started, 1)})
    save()


def unpack(name: str, collection: str, version: str) -> None:
    pack = R / f"pack-{name}"
    restore(name, inventory(collection, version), pack)
    for archive in sorted(pack.rglob("*.tar")):
        with tarfile.open(archive) as package:
            package.extractall(R, filter="data")
    shutil.rmtree(pack)


def restore_all() -> None:
    restore("inputs", inventory("pipeline-inputs", "v0"), R / "real-inputs")
    unpack("prefull", "scoring-prefull-final", "v0")
    foundation = [item for name in ("foundation-inventory.json", "foundation-stored-inventory.json")
                  for item in json.loads((PRIVATE / name).read_text())["files"]]
    restore("foundation", foundation)
    unpack("all-clades", "scoring-all-clades-final", "v1")
    # Packs carry older code snapshots; re-apply this run's payload on top.
    with tarfile.open(os.environ["ARK_PAYLOAD"]) as package:
        package.extractall(R, filter="data")
    freeze = json.loads((PRIVATE / "expanded-candidate-freeze.json").read_text())
    manifest_sha = sha256_file(R / "real-inputs/acquisition/current.json")
    if manifest_sha != freeze["source_manifest_sha256"]:
        raise RuntimeError("Restored source manifest differs from the frozen candidate")
    journal["source_manifest_sha256"] = manifest_sha
    save()


def restore_samples() -> None:
    for identity in store().listdir("fixture-samples"):
        if set(SAMPLE_FILES) <= set(store().listdir(f"fixture-samples/{identity}")):
            for name in SAMPLE_FILES:
                store().download(f"fixture-samples/{identity}/{name}", SAMPLES / identity / name)
            journal.setdefault("samples_restored", []).append(identity)
    save()


def keep_samples() -> None:
    for marker in SAMPLES.glob(f"*/{SAMPLE_FILES[-1]}"):
        identity = marker.parent.name
        for name in SAMPLE_FILES:
            if store().exists(f"fixture-samples/{identity}/{name}") != (marker.parent / name).stat().st_size:
                store().upload(marker.parent / name, f"fixture-samples/{identity}/{name}")
        journal.setdefault("samples_kept", []).append(identity)
    save()


def step(name: str, args: list[Any], *, fatal: bool = True) -> int:
    started = time.monotonic()
    store().close()  # idle sessions would count against ERDA's limit while the step runs
    entry: dict[str, Any] = {"name": name, "status": "running", "started_epoch": time.time()}
    journal["steps"].append(entry)
    save()
    LOGS.mkdir(parents=True, exist_ok=True)
    with (LOGS / f"{name}.log").open("wb") as stream:
        code = subprocess.call(list(map(str, args)), cwd=R, env=ENV, stdout=stream, stderr=subprocess.STDOUT)
    entry.update(status="passed" if code == 0 else "failed", exit_code=code, seconds=round(time.monotonic() - started, 1))
    if code:
        entry["log_tail"] = (LOGS / f"{name}.log").read_text(errors="replace")[-3000:]
    save()
    if code and fatal:
        raise RuntimeError(f"{name} exited {code}; log in {LOGS}")
    return code


def graph_flags() -> list[Any]:
    """`ark build MODE` arguments; the fixture parser lacks the production-only inputs."""
    evidence = R / "config/iucn_reviewed_ecosystem_evidence.json"
    minutes = max(1, int((DEADLINE - RETAIN_RESERVE - time.time()) / 60))
    specific: list[Any] = (["--max-per-bin", os.environ.get("ARK_FIXTURE_PER_BIN", "2"), "--scan-workers", "8"] if MODE == "fixture" else
                           ["--crosswalk", CROSSWALK, "--spatial-coverage-status", "partial", "--tiles",
                            *(["--reviewed-evidence", evidence] if evidence.is_file() else [])])
    return ["--root", R / "real-inputs", "--profile", PROFILE, *specific,
            "--output-root", OUT, "--store", LOCAL_STORE, "--cloud-store", STORE_URL,
            "--build", BUILD, "--persist-all", "--upload-workers", os.environ.get("ARK_UPLOAD_WORKERS", "4"), *[flag for name in KEEP for flag in ("--keep-manifest", name)],
            "--workers", WORKERS, "--spatial-workers", WORKERS, "--metric-workers", WORKERS,
            "--duckdb-threads", THREADS, "--metric-threads", "1", "--tile-threads", THREADS, "--tile-duckdb-threads", THREADS,
            "--municipality", R / "app/static/data/boundaries/municipality.geojson",
            "--admin0", R / "data/boundaries/country-scope.geojson", "--eez", R / "data/boundaries/eez.geojson",
            "--admin1", R / "app/static/data/boundaries/admin1.geojson",
            "--conservation-framework", R / "app/static/data/boundaries/conservation-framework.geojson",
            "--deadline-minutes", str(minutes)]


def analysis_commands() -> list[tuple[str, list[Any]]]:
    """The stages `serving_prepare --dna-evidence --phylogenetic --phylogenetic-aggregates` appends."""
    from ark_pipeline.spatial.coverage import load_spatial_profile

    inputs = R / "foundation-inputs"
    return [
        ("dna", [PY, "-m", "ark_pipeline.cli.dna_prepare", "--root", R / "real-inputs", "--crosswalk", CROSSWALK,
                 "--output-root", OUT / "analysis/dna"]),
        ("phylogenetic", [PY, "-m", "ark_pipeline.cli.phylogenetic_prepare", "--root", R / "real-inputs",
                          "--crosswalk", CROSSWALK, "--ott-index", inputs / "indexes/ott_index.parquet",
                          "--tree-tips", inputs / "indexes/global_tree_tips.parquet", "--links-dir", inputs / "tree-links",
                          "--config", R / "config/edge_prototype.toml", "--scope", "global",
                          "--output-root", OUT / "analysis/phylogenetic",
                          "--baseline-review", R / "tuning/baseline-review-current/output/report.json"]),
        ("opportunities", [PY, "-m", "ark_pipeline.cli.analytical_prepare",
                           "--phylogenetic-generation", OUT / "analysis/phylogenetic/current",
                           "--h3-root", OUT / "spatial/serving/current", "--profile", load_spatial_profile(PROFILE).profile_id,
                           "--output-root", OUT / "analysis/opportunities", "--scratch-dir", OUT / "scratch/opportunities",
                           "--memory-limit", ENV["DUCKDB_MEMORY_LIMIT"], "--threads", THREADS]),
    ]


def retain_bundle() -> None:
    """The served bundle (all outputs except covers, matrix, cover rows, zones, scratch) as one blob."""
    def keep(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        parts = Path(info.name).parts
        if len(parts) > 1 and parts[1] in SKIP or info.name.endswith(".duckdb.wal") or "/scratch" in info.name:
            return None
        return info

    archive = R / f"{MODE}.tar"
    with tarfile.open(archive, "w") as package:
        package.add(OUT, arcname=MODE, filter=keep)
    sha, size = sha256_file(archive), archive.stat().st_size
    store().put_blob(archive, sha)
    catalog = {"files": [{"path": archive.name, "bytes": size, "sha256": sha, "artifact": f"file-{sha}"}],
               "job": JOB, "build": BUILD, "code": json.loads((R / "payload-identity.json").read_text()),
               "created_epoch": time.time()}
    store().write_catalog(f"{BUILD}-bundle", catalog)
    journal["retention"] = {"catalog": f"{BUILD}-bundle", "sha256": sha, "bytes": size}
    save()


def main() -> None:
    restore_all()
    if MODE == "fixture":
        restore_samples()
    graph = step(MODE, [PY, "-m", "ark_pipeline.cli.ark", "build", MODE, *graph_flags()], fatal=False)
    if MODE == "fixture":
        keep_samples()  # also after a failed build, once selection has finished
    if graph or not (OUT / "tiles/current/serving.json").is_file():
        raise RuntimeError(f"{MODE} build did not finish; resubmit to resume from the ERDA journal")
    step("serving-validate", [PY, "-m", "ark_pipeline.cli.map_serving", "validate", "--preview-root", OUT])
    if MODE == "production":
        for name, command in analysis_commands():
            step(name, command)
    retain_bundle()
    journal.update(status="passed", finished_epoch=time.time())
    save()


if __name__ == "__main__":
    try:
        main()
    except BaseException as error:
        journal.update(status="failed", error_type=type(error).__name__, error=str(error)[:500], finished_epoch=time.time())
        save()
        raise
    finally:
        try:
            store().write_json(f"receipts/{MODE}-{JOB}.json", journal)
        except Exception as error:  # the journal on modi_mount remains
            print("receipt not written:", type(error).__name__, file=sys.stderr)
