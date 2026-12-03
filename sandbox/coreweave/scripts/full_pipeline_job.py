"""Cloud job: verified inputs, bounded preflight, or explicitly requested full build."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from cloud_storage import main as storage_main
from launch import owned_process

from ark_pipeline.graph.production import reviewed_evidence_identity
from ark_pipeline.runtime.dashboard import Dashboard
from ark_pipeline.runtime.provenance import atomic_json
from ark_pipeline.runtime.resources import positive_int, resolve_resources, worker_count
from ark_pipeline.spatial.coverage import load_spatial_profile

ROOT = Path("/scratch/ark-data")
OUT = Path("/scratch/ark-output")
PROFILE = (
    Path(__file__).resolve().parents[3 if Path(__file__).resolve().parent.name == "scripts" else 2]
    / "config/profiles/richness-v3.toml"
)


RESOURCE_FLAGS = ("workers", "spatial_workers", "metric_workers", "duckdb_threads", "metric_threads",
                  "tile_threads", "tile_duckdb_threads")


def full_plan(profile: Path = PROFILE, *, boundaries=None, resource_options=None,
              memory_limit: str = "2GB", iucn_details_dir: Path | None = None,
              iucn_metadata_mode: str = "auto"):
    """Two stages: refresh the crosswalk, then `ark build production` through tiles.

    The build keeps its record store under the output root, so a fresh job
    computes every stage. Returns (config, stages, environment, boundaries).
    """
    sources = boundaries or {}
    boundary_args = [value for name, source in sources.items()
                     for value in ("--" + name.replace("_", "-"), str(Path(source)))]
    options = resource_options or {}
    unknown = set(options) - set(RESOURCE_FLAGS)
    if unknown:
        raise ValueError(f"Unknown pipeline resource setting: {sorted(unknown)[0]}")
    resource_args = [value for name, setting in options.items() if setting is not None
                     for value in ("--" + name.replace("_", "-"), str(setting))]
    resources = resolve_resources(**options)
    crosswalk = OUT / "crosswalk/current/iucn_goat_crosswalk.parquet"
    python = [sys.executable, "-m"]
    stages = [
        {"name": "crosswalk", "command": [*python, "ark_pipeline.cli.crosswalk_refresh", "--root", ROOT,
                                          "--output-root", OUT / "crosswalk", "--memory-limit", memory_limit]},
        {"name": "build", "command": [*python, "ark_pipeline.cli.ark", "build", "production", "--root", ROOT,
                                      "--output-root", OUT, "--profile", profile, "--crosswalk", crosswalk,
                                      "--store", OUT / "store", "--tiles", "--memory-limit", memory_limit,
                                      "--iucn-metadata-mode", iucn_metadata_mode, *resource_args, *boundary_args]},
    ]
    for stage in stages:
        stage["command"] = list(map(str, stage["command"]))
    evidence = reviewed_evidence_identity()
    config = {"root": str(ROOT), "output": str(OUT), "profile": str(profile.resolve()),
              "profile_sha256": load_spatial_profile(profile).digest, "resources": resources.report(),
              "memory_limit": memory_limit, "boundaries": sources, "serving_contract": "dynamic-h3-v1",
              "reviewed_evidence": evidence,
              "iucn_reconciliation": "automatic" if iucn_metadata_mode == "auto" else iucn_metadata_mode}
    env = {**resources.environment(), "GLOBAL_DATA_ROOT": str(ROOT), "SPATIAL_PROFILE": str(profile.resolve()),
           "DUCKDB_MEMORY_LIMIT": memory_limit, "DUCKDB_SCRATCH_DIR": str(OUT / "scratch/duckdb"),
           "GLOBAL_IUCN_REVIEWED_EVIDENCE_PATH": evidence["path"],
           "GLOBAL_IUCN_DETAILS_DIR": str(iucn_details_dir or OUT / "species/iucn-details")}
    return config, stages, env, sources


def coverage_summary(omissions: Path) -> dict:
    """Counts of basin relationships left out because the basin has no geometry."""
    import pyarrow.parquet as pq

    table = pq.read_table(omissions, columns=["hybas_id", "iucn_sis_id"])
    return {"omitted_distinct_relationships": table.num_rows,
            "missing_geometry_basins": len(set(table["hybas_id"].to_pylist())),
            "affected_species": len(set(table["iucn_sis_id"].to_pylist()))}


def disk_bytes():
    result = subprocess.run(
        ["du", "-s", "--block-size=1", "/scratch"], capture_output=True, text=True
    )
    # Aggregation deletes spill/partition files while this read-only probe walks
    # scratch. GNU du can report a valid total and exit 1 for those vanished files.
    vanished = result.stderr.splitlines()
    if result.returncode and not (
        result.returncode == 1
        and vanished
        and all("No such file or directory" in line for line in vanished)
        and result.stdout.split()
    ):
        raise subprocess.CalledProcessError(
            result.returncode, result.args, output=result.stdout, stderr=result.stderr
        )
    return int(result.stdout.split()[0])


def memory_observation(report):
    """Record cgroup memory and leave margin for persistence before a slow rise."""
    root = Path("/sys/fs/cgroup")
    try:
        stat = dict(line.split() for line in (root / "memory.stat").read_text().splitlines())
        working = sum(int(stat.get(key, 0)) for key in ("anon", "shmem", "kernel"))
        current = int((root / "memory.current").read_text())
        limit = (root / "memory.max").read_text().strip()
        events = dict(line.split() for line in (root / "memory.events").read_text().splitlines())
    except (OSError, ValueError):
        report["memory_observation_available"] = False
        return False
    report["memory_observation_available"] = True
    report["peak_cgroup_memory_bytes"] = max(report.get("peak_cgroup_memory_bytes", 0), current)
    report["peak_working_memory_proxy_bytes"] = max(
        report.get("peak_working_memory_proxy_bytes", 0), working
    )
    report["memory_events"] = {key: int(value) for key, value in events.items()}
    # Cache may fill memory.current safely. The proxy is approximate and the
    # polling interval cannot prevent a sudden allocation from causing OOM.
    return limit != "max" and working > int(limit) * 0.90


def run_command(name, command, environment, report, deadline):
    report["current_stage"] = name
    atomic_json(OUT / "run-report.json", report)
    if time.monotonic() >= deadline:
        raise RuntimeError("Compute deadline exhausted before stage launch")
    start = time.monotonic()
    telemetry = Dashboard([name], OUT / 'runs' / name, {}, ui='plain',
                          identity={'command': command})
    telemetry.scratch_paths = [OUT / 'scratch']
    if environment.get('DUCKDB_SCRATCH_DIR'):
        telemetry.scratch_paths.append(Path(environment['DUCKDB_SCRATCH_DIR']))
    environment = {**environment, 'PIPELINE_STAGE': name,
                   'PIPELINE_PROGRESS_PATH': str(telemetry.output / 'progress.jsonl'),
                   'PYTHONUNBUFFERED': '1', 'PYTHONFAULTHANDLER': '1'}
    last_guard = 0
    with telemetry, (OUT / "logs" / f"{name}.log").open("w") as log:
        telemetry.begin_stage(name)
        with owned_process(
            command,
            stdout=log,
            stderr=subprocess.STDOUT,
            cwd=str(Path(__file__).resolve().parents[3]),
            env=environment,
        ) as child:
            while child.poll() is None:
                telemetry.tick(child.pid)
                try:
                    child.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    if time.monotonic() - last_guard < 15:
                        continue
                    last_guard = time.monotonic()
                    usage = disk_bytes()
                    report["peak_allocated_scratch_bytes"] = max(
                        report.get("peak_allocated_scratch_bytes", 0), usage
                    )
                    memory_headroom_exhausted = memory_observation(report)
                    atomic_json(OUT / "run-report.json", report)
                    if (
                        memory_headroom_exhausted
                        or time.monotonic() >= deadline
                        or usage > 450 * 1024**3
                        or shutil.disk_usage("/scratch").free < 20 * 1024**3
                    ):
                        raise RuntimeError(
                            "Job stopped to preserve time/disk/memory headroom for result persistence"
                        )
        telemetry.status = 'passed' if child.returncode == 0 else 'failed'
        telemetry.accept({'stage': name, 'kind': 'stage_end', 'time': time.time(),
                          'status': telemetry.status, 'elapsed': time.monotonic() - start})
    entry = {"name": name, "seconds": time.monotonic() - start, "exit_code": child.returncode}
    report["stages"].append(entry)
    atomic_json(OUT / "run-report.json", report)
    if child.returncode:
        raise RuntimeError(f"{name} failed; see cloud result log")


def main(argv=None):
    global ROOT, OUT
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["plan", "preflight", "full"], default="plan")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument(
        "--boundaries",
        type=Path,
        required=True,
        help="JSON mapping benchmark boundary names to explicit paths",
    )
    parser.add_argument("--artifact", required=True)
    parser.add_argument("--result-name", required=True)
    parser.add_argument("--compute-seconds", type=int, default=1800)
    parser.add_argument("--workers", type=worker_count,
                        help="Shared worker budget (default: memory-aware auto).")
    for name in RESOURCE_FLAGS[1:]:
        parser.add_argument("--" + name.replace("_", "-"), type=positive_int)
    parser.add_argument("--memory-limit", default="2GB",
                        help="Per-connection DuckDB limit, multiplied by concurrent workers.")
    parser.add_argument('--iucn-details-dir', type=Path,
                        help='Existing release-matched private cache, outside the fresh output root.')
    parser.add_argument('--iucn-metadata-mode', choices=('auto', 'cache-only', 'off'), default='auto')
    parser.add_argument(
        "--persist",
        action="store_true",
        help="Explicitly authorize result transfer; requires separate input rights",
    )
    parser.add_argument("--result-max-gb", type=float, default=50)
    parser.add_argument("--input-receipt", type=Path)
    args = parser.parse_args(argv)
    import re

    if not re.fullmatch(r"[^:/]+/[^:/]+/[^:/]+:v[0-9]+", args.artifact):
        parser.error("Use an immutable versioned input artifact identity")
    if args.input_receipt:
        receipt = json.loads(args.input_receipt.read_text())
        if receipt.get("status") != "committed" or receipt.get("catalog") != args.artifact:
            parser.error("Committed input receipt does not match selected artifact")
    ROOT, OUT = args.root.resolve(), args.output.resolve()
    if (
        args.compute_seconds <= 0
        or OUT.exists()
        or OUT.is_relative_to(ROOT)
        or ROOT.is_relative_to(OUT)
    ):
        parser.error("Use positive compute budget and fresh, separate input/output roots")
    boundaries = json.loads(args.boundaries.read_text())
    required = {"admin0", "admin1", "eez", "conservation_framework", "municipality"}
    if set(boundaries) != required or not all(Path(p).is_file() for p in boundaries.values()):
        parser.error("All five explicit benchmark boundary files are required")
    config, stages, env, _ = full_plan(args.profile, boundaries=boundaries,
        resource_options={name: getattr(args, name) for name in RESOURCE_FLAGS},
        memory_limit=args.memory_limit, iucn_details_dir=args.iucn_details_dir,
        iucn_metadata_mode=args.iucn_metadata_mode)
    if args.mode == "plan":
        print(json.dumps({"config": config, "stages": stages, "environment": env}, indent=2))
        return 0
    OUT.mkdir(parents=True)
    (OUT / "logs").mkdir()
    atomic_json(OUT / "config.json", config)
    report = {
        "status": "running",
        "input_artifact": args.artifact,
        "profile_sha256": config["profile_sha256"],
        "stages": [],
        "coverage_scope": "Selected profile only; no claim of complete global coverage or lossless audit",
        "persistence_status": "not-requested",
    }
    environment = {**os.environ, **env}
    deadline = time.monotonic() + args.compute_seconds
    failure = None
    try:
        if args.mode == "preflight":
            run_command(
                "preflight",
                [
                    sys.executable,
                    str(Path(__file__).with_name("preflight_checks.py")),
                    "--root",
                    str(ROOT),
                    "--output",
                    str(OUT / "preflight"),
                ],
                environment,
                report,
                deadline,
            )
        else:
            for stage in stages:
                run_command(stage["name"], stage["command"], environment, report, deadline)
                if stage["name"] == "build":
                    omissions = OUT / "cover-rows/missing_relationships.parquet"
                    if omissions.is_file():
                        audit = OUT / "coverage-audit"
                        audit.mkdir()
                        shutil.copy2(omissions, audit / "missing_relationships.parquet")
                        atomic_json(audit / "coverage-summary.json", coverage_summary(omissions))
            current = OUT / "tiles/current"
            if (current / "serving.json").is_file():
                generation = current.resolve()
                if not generation.is_relative_to(OUT):
                    raise ValueError("Serving generation escapes output root")
                atomic_json(
                    OUT / "serving-selection.json",
                    {
                        "original_root": str(OUT),
                        "generation": generation.relative_to(OUT).as_posix(),
                    },
                )
                report["serving_selection"] = "recorded"
            else:
                report["serving_selection"] = "unavailable-in-selected-code"
        report["status"] = "passed"
    except BaseException as error:
        report.update(status="failed", error_type=type(error).__name__)
        failure = error
    finally:
        atomic_json(OUT / "run-report.json", report)
        if args.persist:
            try:
                state = OUT.parent / (OUT.name + "-transfer")
                includes = ["logs", "config.json", "run-report.json"]
                includes += [
                    name
                    for name in (
                        "runs",
                        "prepare-report.json",
                        "coverage-audit",
                        "preflight",
                        "serving-selection.json",
                        "tiles/generations",
                        "species",
                        "exports",
                        "coarse-tiles",
                        "static",
                        "metrics",
                        "adm2",
                        "crosswalk",
                        "prepared-inputs.json",
                        "build-validation.json",
                        "source-validation.json",
                        "build.duckdb",
                        "source.duckdb",
                    )
                    if (OUT / name).exists()
                ]
                storage_main(
                    [
                        "upload-results",
                        "--authorize-transfer",
                        "--root",
                        str(OUT),
                        *[v for name in includes for v in ("--include", name)],
                        "--state-dir",
                        str(state),
                        "--name",
                        args.result_name,
                        "--input-artifact",
                        args.artifact,
                        "--max-gb",
                        str(args.result_max_gb),
                    ]
                )
                receipt = json.loads((state / "results-receipt.json").read_text())
                report.update(
                    result_artifact=receipt["catalog"], persistence_status=receipt["status"]
                )
            except BaseException as error:
                report.update(
                    persistence_status="failed", persistence_error_type=type(error).__name__
                )
                failure = failure or error
        atomic_json(OUT / "run-report.json", report)
    if failure:
        raise RuntimeError("Pipeline failed; see private report and persistence status") from None
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
