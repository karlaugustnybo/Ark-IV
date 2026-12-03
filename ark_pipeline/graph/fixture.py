"""The benchmark fixture as a stage graph: the production stages on one polygon sample.

`ark build fixture` runs the stages `ark build production` runs, from cover
rows to tiles, but its rows come from the stratified IUCN polygon sample
(`cli/benchmark_sample.py`) instead of every registered source. It is the
candidate of the equality gate: `ark gate fixture BASELINE RUN` compares it,
stage by stage over `GATED`, with the `redesign-baseline` run of the same
sample, whose pairs, SQL lists and SQL analytics this graph has replaced.

Wrapped serving stages run today's commands; their settings are their whole
normalized command line. Outputs that embed absolute paths (DuckDB files and
the JSON manifests) are not byte-stable, so they lose early cutoff, and the
gate compares DuckDB, PMTiles and Arrow files by content.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tomllib
from pathlib import Path
from typing import Any

from ark_pipeline.graph.executor import ExternalInput
from ark_pipeline.graph.fingerprint import REPOSITORY_ROOT
from ark_pipeline.graph.identity import digest, file_sha256
from ark_pipeline.graph.production import (
    ADMIN0_CATALOGUE,
    LISTS,
    WRAPPED,
    native_stages,
    source_hash,
)
from ark_pipeline.graph.stage import Context, Stage, most_restrictive
from ark_pipeline.profiles import spatial_payload

# Flags that change how a stage runs, not what it writes. Each takes one value
# unless listed in SWITCHES. They never enter a key.
RUNTIME_FLAGS = {"--memory-limit", "--threads", "--workers", "--scratch-dir", "--config"}
RUNTIME_SWITCHES = {"--no-progress"}
CROSSWALK = (("ark_pipeline.cli.crosswalk_refresh", "ark_pipeline.cli.crosswalk_match"), ("sources",),
             ("crosswalk/current/*.parquet", "crosswalk/current/*.csv"), ())

# What the gate compares with the baseline run, at the baseline's paths:
# stage -> (output globs, exclude globs).
GATED: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "source_scan": (("selection.json",), ()),
    "crosswalk": CROSSWALK[2:],
    # The baseline's receipts name pair files; the data are the Parquet parts.
    "lists": ((LISTS,), (f"{LISTS}/receipt.json", f"{LISTS}/partition-receipt.json", f"{LISTS}/receipts")),
    "boundaries": (("adm2/current", "static"), ("adm2/current/receipt.json",)),
    **{name: WRAPPED[name][2:] for name in ("metadata", "coarse_db", "coarse_cache", "tiles")},
    "fine_metrics": (("metrics/*.parquet",), ()),
    # The baseline never built rarity sums (redesign_progress finding 5); the
    # local comparison with the SQL builder covers them.
    "spatial_analytics": (("analysis/spatial/current",),
                          ("analysis/spatial/current/receipt.json", "analysis/spatial/current/work/rarity_sums_res3.parquet",
                           "analysis/spatial/current/work/rarity_sums_res7")),
}
# `prepared_inputs` is absent: `prepared-inputs.json` is a manifest of absolute
# paths, and the files it pins are compared under their own stages.


def normalized_arguments(command: list[str], replacements: dict[str, str]) -> list[str]:
    """A command line without the interpreter, paths' roots or runtime flags."""
    arguments, skip = [], False
    for argument in command[1:]:
        if skip:
            skip = False
            continue
        if argument in RUNTIME_FLAGS:
            skip = True
            continue
        if argument in RUNTIME_SWITCHES:
            continue
        for prefix, label in replacements.items():
            argument = argument.replace(prefix, label)
        arguments.append(argument)
    return arguments


def current_sample(arguments: argparse.Namespace, root: Path, profile) -> tuple[Path, bool]:
    """(sample path, whether it must be selected first).

    The default sample is replaced by a content-addressed one under
    `ROOT/benchmarks/samples` when the sources or the row policy changed; an
    explicit `--sample` that is stale is refused.
    """
    from ark_pipeline.cli.benchmark_sample import DEFAULT_OUTPUT, row_policy, sample_identity
    from ark_pipeline.cli.spatial_sources import load_acquisition_manifest, spatial_files
    from ark_pipeline.runtime.provenance import identity_digest

    sample = arguments.sample.expanduser().resolve()
    records = spatial_files(root, load_acquisition_manifest(root))
    if sample.is_file():
        metadata = json.loads(sample.with_suffix(".json").read_text())
        expected = sample_identity(records, profile, metadata.get("rows", 1000),
                                   metadata.get("selection", {}).get("candidates_per_bin", 75))
        if metadata.get("selection_identity") == expected and metadata.get("row_policy") == row_policy(profile):
            return sample, False
        if sample != DEFAULT_OUTPUT.resolve():
            raise ValueError("The explicit fixture sample is stale; omit --sample to select a current one")
    elif sample != DEFAULT_OUTPUT.resolve():
        raise ValueError(f"Missing fixture sample: {sample}")
    sample = root / "benchmarks/samples" / identity_digest(sample_identity(records, profile)) / "sample.parquet"
    return sample, not (sample.is_file() and sample.with_suffix(".json").is_file())


def fixture_graph(arguments: argparse.Namespace, *, prepare_sample: bool = False) -> tuple[list[Stage], dict[str, Any], dict[str, ExternalInput], Path]:
    """Declare the fixture build.

    Reads sources' recorded checksums only, unless `prepare_sample` allows the
    one-off sample selection, which scans the registered spatial source.
    """
    from ark_pipeline.cli.benchmark_sample import build_sample, select_sample, source_scan
    from ark_pipeline.cli.serving_tiles import BOUNDARIES
    from ark_pipeline.cli.spatial_sources import load_acquisition_manifest
    from ark_pipeline.covers.rows import Inputs, SampleSource
    from ark_pipeline.graph.production import reviewed_evidence_identity, serving_commands
    from ark_pipeline.runtime.dashboard import run_command
    from ark_pipeline.runtime.provenance import atomic_json
    from ark_pipeline.runtime.resources import resolve_resources
    from ark_pipeline.spatial.coverage import load_spatial_profile

    if arguments.output_root is None:
        raise ValueError("A graph build needs a stable workspace: pass --output-root")
    root = arguments.root.expanduser().resolve()
    output = arguments.output_root.expanduser().resolve()
    profile_path = arguments.profile.expanduser().resolve()
    profile = load_spatial_profile(profile_path)
    sample, missing = current_sample(arguments, root, profile)
    if missing:
        # The sample is an input identified by content, not a stage of the graph.
        if not prepare_sample:
            raise ValueError("The fixture sample is missing or stale; `ark build fixture` selects it first")
        build_sample(root, sample, profile_path, 1000, 75, set())
    resources = resolve_resources(**{name: getattr(arguments, name) for name in (
        "workers", "spatial_workers", "metric_workers", "duckdb_threads", "metric_threads", "tile_threads",
        "tile_duckdb_threads")})
    build_boundaries = arguments.municipality is None
    boundaries = {key: str((getattr(arguments, key) or output / "adm2/current/municipality.geojson")
                           .expanduser().resolve()) for key in BOUNDARIES}
    crosswalk = output / "crosswalk/current/iucn_goat_crosswalk.parquet"
    commands, overrides = serving_commands(root, output, profile_path, output / LISTS, crosswalk, boundaries,
                                           arguments.memory_limit, resources)
    evidence = reviewed_evidence_identity()
    overrides["GLOBAL_IUCN_REVIEWED_EVIDENCE_PATH"] = evidence["path"]
    commands["crosswalk"] = list(map(str, [sys.executable, "-m", "ark_pipeline.cli.crosswalk_refresh", "--root", root,
                                           "--output-root", output / "crosswalk", "--memory-limit",
                                           arguments.memory_limit]))
    census = {"root": str(root), "output": str(output), "profile": str(profile_path),
              "scan_workers": arguments.scan_workers, "resources": resources.report(),
              "census_cache": str(arguments.census_cache.expanduser().resolve()) if arguments.census_cache else None}

    passed = {name: source for name, source in load_acquisition_manifest(root)["sources"].items()
              if source.get("validation_status") == "passed"}
    # Classes come from the source registry; an unregistered source stays unknown.
    licence = {item["id"]: item["licence_class"] for item in
               tomllib.loads((REPOSITORY_ROOT / "config/data_sources.toml").read_text(encoding="utf-8"))["sources"]}
    external = {f"source:{name}": ExternalInput(source_hash(source), licence.get(name))
                for name, source in passed.items()}
    external["sources"] = ExternalInput(digest({name: source_hash(source) for name, source in passed.items()}),
                                        most_restrictive([licence.get(name) for name in passed]))
    # The sample and reviewed habitat evidence are IUCN-derived.
    external["sample"] = ExternalInput(digest([file_sha256(sample), file_sha256(sample.with_suffix(".json"))]),
                                       licence["iucn-spatial"])
    external["reviewed_evidence"] = ExternalInput(digest(evidence["sha256"]), licence["iucn-red-list-tabular"])
    # Natural Earth, in the public domain (NOTICE.md).
    external["boundary:admin0-catalogue"] = ExternalInput(file_sha256(ADMIN0_CATALOGUE), "open")
    supplied = {key: Path(path) for key, path in boundaries.items() if key != "municipality" or not build_boundaries}
    # Marine Regions asks that EEZ geometry is not mirrored, so the set is restricted.
    external["boundary_files"] = ExternalInput(
        digest({key: file_sha256(path) for key, path in sorted(supplied.items())}), "restricted")
    external["weights"] = ExternalInput(digest(None), "open")

    # Supplied boundary files are inputs by content hash; their paths never enter a key.
    replacements = {path: f"<boundary:{key}>" for key, path in boundaries.items()
                    if not Path(path).is_relative_to(output)}
    replacements.update({str(output): "<run>", str(root): "<root>", str(REPOSITORY_ROOT): "<repository>"})
    wanted = ["crosswalk", *(name for name in WRAPPED if name != "tiles" or arguments.tiles)]
    settings = {
        "profile": spatial_payload(profile_path),
        "max_per_bin": arguments.max_per_bin,
        "coverage_status": "partial",
        "serving_contract": "dynamic-h3-v1",
        "args": {name: normalized_arguments(commands[name], replacements) for name in wanted},
    }
    environment = {**os.environ, **overrides}

    def scan(context: Context) -> None:
        source_scan(census)
        atomic_json(output / "selection.json", select_sample(sample, root, profile, arguments.max_per_bin))

    def runner(name: str):
        def run(context: Context) -> None:
            measured = run_command({"name": name, "command": commands[name]}, output, environment, cwd=REPOSITORY_ROOT)
            if measured["exit_code"]:
                # The tail travels with the error so remote journals show the cause.
                tail = "".join(Path(measured["log"]).read_text(errors="replace").splitlines(True)[-40:])
                raise RuntimeError(f"{name} failed; see {measured['log']}\n{tail}")
        return run

    def wrapped(name: str) -> Stage:
        entry, inputs, outputs, exclude = CROSSWALK if name == "crosswalk" else WRAPPED[name]
        if build_boundaries and "boundary_files" in inputs:
            inputs = (*inputs, "boundaries")
        return Stage(name, entry, runner(name), inputs=inputs, settings=("args." + name, "serving_contract"),
                     outputs=outputs, exclude=exclude, clean=False,
                     persistence="persist" if name == "tiles" else "scratch")

    def inputs() -> Inputs:
        selection = json.loads((output / "selection.json").read_text(encoding="utf-8"))
        return Inputs([SampleSource(Path(selection["path"]), {row["sample_id"] for row in selection["rows"]},
                                    profile.geometry_batch_rows)])

    catalogues = {name: Path(boundaries[name]) for name in ("admin0", "eez")}
    core, analysis = native_stages(output, inputs, ("source_scan", "sample"), profile_path, catalogues,
                                   workers=resources.spatial_workers, coverage_status="partial", weights=None,
                                   root=root if build_boundaries else None)
    stages = [
        Stage("source_scan", ("ark_pipeline.cli.benchmark_sample",), scan, inputs=("source:iucn-spatial", "sample"),
              settings=("profile", "max_per_bin"), outputs=("selection.json", "population.json"),
              exclude=("population.json",)),
        wrapped("crosswalk"), *core, wrapped("metadata"), wrapped("coarse_db"), wrapped("coarse_cache"), *analysis,
        wrapped("prepared_inputs"), *([wrapped("tiles")] if arguments.tiles else []), *research_stages(output),
    ]
    return stages, settings, external, output


def research_stages(output: Path) -> list[Stage]:
    """Research outputs (redesign step 8) that no serving stage reads."""
    from ark_pipeline.matrix import robustness as grid
    from ark_pipeline.matrix.build import derive_res3

    def res3(context: Context) -> dict:
        return derive_res3(output / "matrix", output / "matrix-res3")

    def robustness(context: Context) -> dict:
        return grid.build(output / "matrix", output / "matrix-res3/res3.parquet", output / "species/species.parquet",
                          output / "species/species_systems.parquet", output / "analysis/robustness")

    return [
        Stage("matrix_res3", ("ark_pipeline.matrix.build",), res3, inputs=("matrix",), outputs=("matrix-res3",)),
        Stage("robustness_grid", ("ark_pipeline.matrix.robustness",), robustness,
              inputs=("matrix", "matrix_res3", "metadata"), outputs=("analysis/robustness",)),
    ]


def parser() -> argparse.ArgumentParser:
    from ark_pipeline.cli.benchmark_sample import DEFAULT_OUTPUT
    from ark_pipeline.cli.serving_tiles import BOUNDARIES
    from ark_pipeline.cli.spatial_sources import DEFAULT_PROFILE, default_duckdb_memory_limit
    from ark_pipeline.runtime.resources import positive_int, worker_count

    result = argparse.ArgumentParser(prog="ark build fixture", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    result.add_argument("--root", type=Path, default=Path(os.environ.get("GLOBAL_DATA_ROOT", "data/external")))
    result.add_argument("--profile", type=Path, default=Path(os.environ.get("SPATIAL_PROFILE", str(DEFAULT_PROFILE))))
    result.add_argument("--sample", type=Path, default=DEFAULT_OUTPUT)
    result.add_argument("--max-per-bin", type=positive_int,
                        help="At most N hash-selected polygons per size band, plus the two extremes. Default: all.")
    result.add_argument("--scan-workers", type=positive_int, default=1)
    result.add_argument("--census-cache", type=Path, help="Reuse verified archive census; omit for a cold measurement.")
    result.add_argument("--output-root", type=Path, help="Build root; required.")
    result.add_argument("--tiles", action=argparse.BooleanOptionalAction, default=True,
                        help="Continue through coarse PMTiles and dynamic H3 serving (default).")
    result.add_argument("--workers", type=worker_count, help="Shared parallelism: positive integer or auto.")
    for flag in ("spatial-workers", "metric-workers", "duckdb-threads", "metric-threads", "tile-threads",
                 "tile-duckdb-threads"):
        result.add_argument("--" + flag, type=positive_int)
    result.add_argument("--memory-limit", default=os.environ.get("DUCKDB_MEMORY_LIMIT") or default_duckdb_memory_limit())
    for key, path in BOUNDARIES.items():
        result.add_argument("--" + key.replace("_", "-"), type=Path, default=None if key == "municipality" else path,
                            help="Existing municipality file; skips ADM2 preparation." if key == "municipality"
                            else "Existing boundary file.")
    result.add_argument("--store", type=Path, help="Record and blob store; defaults to ROOT/store.")
    result.add_argument("--cloud-store", metavar="ENTITY/PROJECT|sftp://HOST/ROOT",
                        help="Keep records and persisted blobs in the private W&B or ERDA store instead of --store.")
    result.add_argument("--keep-manifest", action="append", default=[],
                        help="With --cloud-store: an earlier build whose records may be reused. Repeatable.")
    result.add_argument("--build", default="fixture", help="Manifest name for this build.")
    result.add_argument("--verify", action="store_true", help="Re-hash reused outputs instead of checking sizes.")
    result.add_argument("--persist-all", action="store_true",
                        help="Upload every stage's outputs, not only persisted stages (for an uncapped store such as ERDA).")
    result.add_argument("--upload-workers", type=positive_int,
                        help="Upload persisted outputs on N threads while later stages run (directory or ERDA store).")
    result.add_argument("--deadline-minutes", type=float, help="Start no new stage after this many minutes.")
    return result
