"""The production build as a stage graph (redesign §12, migration step 6).

Registered sources → cover rows → per-species covers → `A` → everything that
serves. The spatial core is native: covers, `A`, `Z`, fine metrics and range
analytics read the matrix and nothing else. Today's metadata, coarse database,
coarse cache and tile commands still run as wrapped commands, unchanged, over
a membership generation exported from `A` (`matrix.lists`), so they need no
matrix awareness. The fixture graph (`graph/fixture.py`) runs these same
stages on one polygon sample.

Everything lands under one output root in the benchmark layout, and the tile
stage publishes `tiles/current/serving.json`, which `map_serving start
--preview-root ROOT` accepts as is.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ark_pipeline.graph.executor import ExternalInput
from ark_pipeline.graph.fingerprint import REPOSITORY_ROOT
from ark_pipeline.graph.identity import content_hash, digest, file_listing, file_sha256
from ark_pipeline.graph.stage import Context, Stage, most_restrictive
from ark_pipeline.profiles import spatial_payload

if TYPE_CHECKING:
    from ark_pipeline.covers.rows import Inputs

ADMIN0_CATALOGUE = REPOSITORY_ROOT / "app/static/data/boundary-catalogs/admin0.json"
LISTS = "spatial/serving/current"
# The serving builders read boundary files from these variables (`serving_tiles.BOUNDARIES` keys).
BOUNDARY_ENV = {"admin0": "JURISDICTIONS_PATH", "admin1": "ADMIN1_BOUNDARIES_PATH",
                "municipality": "MUNICIPALITY_BOUNDARIES_PATH", "eez": "EEZ_BOUNDARIES_PATH",
                "conservation_framework": "CONSERVATION_BOUNDARIES_PATH"}
SERVING_TILES = ("ark_pipeline.cli.serving_tiles", "ark_pipeline.tile_stream_worker",
                 "ark_pipeline.tile_worker_state")
# Wrapped stage: (entry modules, inputs, outputs, exclude). Inputs name stages or external inputs.
WRAPPED: dict[str, tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = {
    "metadata": (("ark_pipeline.cli.serving_metadata",), ("lists", "crosswalk", "sources", "reviewed_evidence"),
                 ("species/*.parquet",), ()),
    "coarse_db": (("ark_pipeline.builders.source_database",), ("metadata", "lists", "crosswalk"),
                  ("source.duckdb",), ()),
    "coarse_cache": (("ark_pipeline.builders.coarse_cache",), ("coarse_db", "boundary_files"),
                     ("build.duckdb", "exports", "coarse-tiles"), ()),
    "prepared_inputs": (SERVING_TILES, ("coarse_cache", "fine_metrics", "lists", "metadata", "crosswalk"),
                        ("prepared-inputs.json",), ()),
    "tiles": (SERVING_TILES, ("prepared_inputs", "boundary_files"), ("tiles/current",),
              ("tiles/current/receipt.json", "tiles/current/build-report.json", "tiles/current/serving.json")),
}


def reviewed_evidence_identity(path: Path | None = None) -> dict:
    """Match metadata's selected override/default, including an absent input.

    Pins the input without importing that optional consumer.
    """
    configured = os.environ.get("GLOBAL_IUCN_REVIEWED_EVIDENCE_PATH")
    selected = path if path is not None else (Path(configured) if configured is not None
        else REPOSITORY_ROOT / "config/iucn_reviewed_ecosystem_evidence.json")
    selected = selected.expanduser()
    # Stage subprocesses run from the repository, even when the caller does not.
    selected = (REPOSITORY_ROOT / selected).resolve()
    present = selected.is_file()
    return {"path": str(selected), "present": present, "sha256": file_sha256(selected) if present else None}


def serving_commands(root: Path, output: Path, profile_path: Path, h3: Path, crosswalk: Path,
                     boundaries: dict[str, str], memory_limit: str, resources) -> tuple[dict[str, list], dict[str, str]]:
    """Today's serving commands over a membership generation `h3`, all writing under `output`.

    Shared by the production and fixture graphs, so both serve through the
    same commands and environment. Returns (commands by stage,
    environment overrides).
    """
    species, systems = output / "species/species.parquet", output / "species/species_systems.parquet"
    python = [sys.executable, "-m"]
    commands = {
        "metadata": [*python, "ark_pipeline.cli.serving_metadata", "--root", root, "--h3-root", h3, "--crosswalk", crosswalk,
                     "--output-dir", output / "species", "--profile", profile_path],
        "coarse_db": [sys.executable, "ark_pipeline/builders/source_database.py", "--target", output / "source.duckdb", "--overwrite",
                      "--resolutions", "3", "--species-parquet", species, "--species-systems-parquet", systems,
                      "--h3-res3", h3 / "h3_res3_species_global_merged.parquet", "--crosswalk", crosswalk,
                      "--defer-lossless-validation"],
        "coarse_cache": [sys.executable, "ark_pipeline/builders/coarse_cache.py", "--rebuild-aggregates", "--resolutions", "3",
                         "--skip-expanded-cell-species", "--defer-lossless-validation"],
        "prepared_inputs": [*python, "ark_pipeline.cli.serving_tiles", "record", "--h3-root", h3, "--parts-dir", output / "metrics",
                            "--build-duckdb", output / "build.duckdb", "--species", species, "--species-systems", systems,
                            "--crosswalk", crosswalk, "--metadata-template", output / "coarse-tiles/map-metadata.json",
                            "--output", output / "prepared-inputs.json"],
        "tiles": [*python, "ark_pipeline.cli.serving_tiles", "build", "--prepared-inputs", output / "prepared-inputs.json",
                  "--output-dir", output / "tiles", "--scratch-dir", output / "scratch/tiles",
                  *[value for key, path in boundaries.items() for value in ("--" + key.replace("_", "-"), path)]],
    }
    paths = {"DATA_DIR": output, "SOURCE_DUCKDB_PATH": output / "source.duckdb", "BUILD_DUCKDB_PATH": output / "build.duckdb",
             "EXPORT_DIR": output / "exports", "TILE_DIR": output / "coarse-tiles", "PMTILES_PATH": output / "coarse-tiles/priorities.pmtiles",
             "MAP_METADATA_PATH": output / "coarse-tiles/map-metadata.json", "VALIDATION_REPORT_PATH": output / "build-validation.json",
             "SOURCE_VALIDATION_REPORT_PATH": output / "source-validation.json", "DUCKDB_SCRATCH_DIR": output / "scratch/duckdb",
             "H3_RES3_PARQUET": h3 / "h3_res3_species_global_merged.parquet", "H3_ID_CROSSWALK_PATH": crosswalk,
             "GLOBAL_DATA_ROOT": root, "GLOBAL_H3_ROOT": h3, "GLOBAL_CROSSWALK_PATH": crosswalk, "GLOBAL_PREVIEW_ROOT": output, "SPATIAL_PROFILE": profile_path}
    environment = {**{key: str(value) for key, value in paths.items()}, **resources.environment(), "DUCKDB_MEMORY_LIMIT": memory_limit,
                   **{BOUNDARY_ENV[key]: path for key, path in boundaries.items()}}
    return {name: list(map(str, command)) for name, command in commands.items()}, environment


def legacy_metric_receipts(output: Path) -> int:
    """Per-part receipts so `serving_tiles record` accepts `metrics/` built from `A`.

    The tile command trusts a fine-metric part only through a receipt naming
    its resolution-7 list part and metadata; the parts are row-identical to the
    list reduction's (step-2 gate). A bridge until serving reads graph records.
    """
    from types import SimpleNamespace

    from ark_pipeline.builders.fine_metrics import input_parts, record_aggregate_receipt

    sources = input_parts(output / LISTS / "res7_merged_parts")
    parts = input_parts(output / "metrics")
    if set(parts) != set(sources):
        raise ValueError("Fine metrics must cover exactly the membership base cells")
    metadata = SimpleNamespace(species=output / "species/species.parquet",
                               species_systems=output / "species/species_systems.parquet")
    for base, part in parts.items():
        record_aggregate_receipt(metadata, sources[base], part)
    return len(parts)


def publish_analytics(target: Path, identity: dict, result: dict) -> None:
    """A receipt over every analytical file, the contract the backend checks."""
    import pyarrow.parquet as pq

    from ark_pipeline.aggregation.species_lists import signature, write_receipt

    outputs = {path.relative_to(target).with_suffix("").as_posix().removeprefix("work/"): path
               for path in sorted(target.rglob("*.parquet"))}
    result["schemas"] = {name: signature(pq.read_schema(path)) for name, path in outputs.items()}
    write_receipt(target / "receipt.json", identity, outputs, result)


def native_stages(output: Path, inputs: Callable[[], Inputs], source_inputs: tuple[str, ...], profile_path: Path,
                  catalogues: dict[str, Path], *, workers: int, coverage_status: str, weights: Path | None,
                  root: Path | None, membership: str = "iucn",
                  gap: bool = False, memory: int | None = None) -> tuple[list[Stage], list[Stage]]:
    """(spatial core up to the list export and boundaries, analysis stages that need metadata).

    `inputs` opens the row sources (`production_inputs` for registered sources,
    one `SampleSource` for the fixture); `source_inputs` names the graph inputs
    they hash to. With `root`, ADM2 boundaries are prepared from its sources.

    `membership` other than "iucn" adds a `membership` stage that builds the
    GBIF-only or combined view from `A` and the external input `presence`
    (`G`); every later stage then reads that view instead of `A`, so the
    build serves it as its own dataset. With `gap`, a `gap_metrics` stage
    writes the map's phylogenetic-gap layer from the external input
    `priorities` (the opportunity generation's species priorities).
    `memory` (bytes) bounds the matrix stages' units in flight; `workers`
    stays the ceiling.
    """
    from ark_pipeline.covers.assemble import assemble_matrix
    from ark_pipeline.covers.build import build_covers
    from ark_pipeline.covers.rows import ingest
    from ark_pipeline.matrix import analytics
    from ark_pipeline.matrix.lists import export_lists
    from ark_pipeline.matrix.metrics import build_metrics
    from ark_pipeline.matrix.zones import build_zones
    from ark_pipeline.spatial.coverage import load_spatial_profile

    profile = load_spatial_profile(profile_path)
    lists, matrix = output / LISTS, output / "matrix"
    # The matrix every serving stage reads: `A`, or a membership view of it.
    served, served_stage = (matrix, "matrix") if membership == "iucn" else (output / "membership", "membership")
    zone_roots = {name: output / "zones" / name for name in catalogues}
    omissions = output / "cover-rows/missing_relationships.parquet"

    def rows(context: Context) -> dict:
        return ingest(inputs(), output / "cover-rows")

    def covers(context: Context) -> dict:
        # Scanning sources again only to check each row against its recorded geometry hash.
        return build_covers(inputs().sources, output / "cover-rows/rows.parquet",
                            output / "covers", profile, context.stage_prefix, workers=workers, spans=context.profile,
                            priors=(context.priors / "covers",) if context.priors else ())

    def assemble(context: Context) -> dict:
        relations = output / "cover-rows/basin_species.parquet"
        return assemble_matrix(output / "covers", relations if relations.is_file() else None, matrix,
                               workers=workers, spans=context.profile, prefix=context.stage_prefix)

    def view(context: Context) -> dict:
        from ark_pipeline.occurrences.membership import build_membership

        return build_membership(matrix, output / "presence", served, membership)

    def export(context: Context) -> dict:
        return export_lists(served, lists, profile_id=profile.profile_id, workers=workers, spans=context.profile)

    def boundaries(context: Context) -> None:
        from ark_pipeline.cli.boundaries_prepare import build as build_adm2

        assert root is not None
        target = output / "static/boundary-catalogs"
        target.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ADMIN0_CATALOGUE, target / "admin0.json")
        build_adm2(root, output / "adm2", output / "static")

    def metrics(context: Context) -> dict:
        result = build_metrics(served, output / "species/species.parquet", output / "species/species_systems.parquet",
                               output / "metrics", workers=workers, spans=context.profile)
        result["legacy_receipts"] = legacy_metric_receipts(output)
        return result

    def zones(context: Context) -> dict:
        return build_zones(served, catalogues, output / "zones", workers=workers, spans=context.profile)

    def analyse(context: Context) -> dict:
        target = output / "analysis/spatial/current"
        membership = file_sha256(lists / "receipt.json")
        result = analytics.build(
            served, target / "work", profile=profile.profile_id, coverage_status=coverage_status,
            membership_generation=membership, zone_roots=zone_roots, weights=weights,
            omissions=omissions if omissions.is_file() else None,
            species=(output / "species/species.parquet", output / "species/species_systems.parquet"),
            workers=workers, spans=context.profile)
        result["jurisdiction_memberships"] = analytics.write_jurisdictions(zone_roots, target / "jurisdictions.parquet")
        publish_analytics(target, {"schema_version": 2, "memberships": membership, "profile": profile.profile_id,
                                   "coverage_status": coverage_status, "inputs": context.input_hashes}, result)
        return result

    def gap_metrics(context: Context) -> dict:
        from ark_pipeline.matrix.gap import build_gap

        return build_gap(served, output / "species/species.parquet", output / "species/species_systems.parquet",
                         output / "priorities.parquet", output / "analysis/spatial/current/work/species_ranges.parquet",
                         output / "analysis/gap/current", workers=workers, spans=context.profile, memory=memory)

    stages = [
        Stage("cover_rows", ("ark_pipeline.covers.rows",), rows, inputs=source_inputs, settings=("profile",),
              outputs=("cover-rows",)),
        # Not cleaned: units are reused by key from the stage's own index, which is also how it resumes,
        # and from the latest retained build's covers (`unit_priors`), which is how an update reuses them.
        Stage("covers", ("ark_pipeline.covers.build",), covers, inputs=("cover_rows", *source_inputs),
              settings=("profile.coverage", "profile.algorithm", "profile.geometry_repair"),
              outputs=("covers/index.parquet", "covers/packs"), clean=False, persistence="persist",
              unit_priors=True),
        Stage("matrix", ("ark_pipeline.covers.assemble",), assemble, inputs=("covers", "cover_rows"),
              outputs=("matrix/species.parquet", "matrix/res7"), clean=False),
        # `receipt.json` stays in: consumers embed its hash as the membership generation.
        Stage("lists", ("ark_pipeline.matrix.lists",), export, inputs=(served_stage,), settings=("profile.profile_id",),
              outputs=(LISTS,)),
    ]
    if membership != "iucn":
        stages.insert(-1, Stage("membership", ("ark_pipeline.occurrences.membership",), view,
                                inputs=("matrix", "presence"), settings=("membership",),
                                outputs=("membership/species.parquet", "membership/res7")))
    if root is not None:
        stages.append(Stage("boundaries", ("ark_pipeline.cli.boundaries_prepare",), boundaries,
                            inputs=("source:geoboundaries-adm2", "boundary:admin0-catalogue"),
                            outputs=("adm2/current", "static"), exclude=("adm2/current/receipt.json",), clean=False))
    analysis = [
        Stage("fine_metrics", ("ark_pipeline.matrix.metrics",), metrics, inputs=(served_stage, "metadata", "lists"),
              outputs=("metrics",)),
        Stage("zones", ("ark_pipeline.matrix.zones",), zones, inputs=(served_stage, "boundary_files"),
              outputs=("zones",)),
        Stage("spatial_analytics", ("ark_pipeline.matrix.analytics",), analyse,
              inputs=(served_stage, "zones", "lists", "cover_rows", "metadata", "weights"),
              settings=("profile.profile_id", "coverage_status"), outputs=("analysis/spatial/current",),
              exclude=("analysis/spatial/current/receipt.json",)),
    ]
    if gap:
        analysis.append(Stage("gap_metrics", ("ark_pipeline.matrix.gap",), gap_metrics,
                              inputs=(served_stage, "metadata", "spatial_analytics", "priorities"),
                              outputs=("analysis/gap/current",)))
    return stages, analysis


def source_hash(source: dict[str, Any]) -> str:
    return digest(sorted([item["logical_name"], item["sha256"], item["bytes"]] for item in source["files"]))


def production_graph(arguments: argparse.Namespace) -> tuple[list[Stage], dict[str, Any], dict[str, ExternalInput], Path]:
    """Declare the production build. Reads sources' recorded checksums, never the data."""
    from ark_pipeline.cli.serving_tiles import BOUNDARIES
    from ark_pipeline.cli.spatial_sources import load_acquisition_manifest
    from ark_pipeline.runtime.dashboard import run_command
    from ark_pipeline.runtime.resources import resolve_resources

    root = arguments.root.expanduser().resolve()
    output = arguments.output_root.expanduser().resolve()
    if "benchmarks" in output.parts:
        raise ValueError("A production build cannot live under a benchmarks directory")
    profile_path = arguments.profile.expanduser().resolve()
    crosswalk = arguments.crosswalk.expanduser().resolve()
    resources = resolve_resources(**{name: getattr(arguments, name) for name in (
        "workers", "spatial_workers", "metric_workers", "duckdb_threads", "metric_threads", "tile_threads",
        "tile_duckdb_threads")})
    build_boundaries = arguments.municipality is None
    boundaries = {key: str((getattr(arguments, key) or output / "adm2/current/municipality.geojson")
                           .expanduser().resolve()) for key in BOUNDARIES}
    lists = output / LISTS
    commands, overrides = serving_commands(root, output, profile_path, lists, crosswalk, boundaries,
                                           arguments.memory_limit, resources)
    # The mode changes metadata's output, so it enters the key; the default leaves keys unchanged.
    if arguments.iucn_metadata_mode != "auto":
        commands["metadata"] += ["--iucn-metadata-mode", arguments.iucn_metadata_mode]
    evidence = reviewed_evidence_identity(arguments.reviewed_evidence)
    overrides["GLOBAL_IUCN_REVIEWED_EVIDENCE_PATH"] = evidence["path"]

    passed = {name: source for name, source in load_acquisition_manifest(root)["sources"].items()
              if source.get("validation_status") == "passed"}
    licence = {item["id"]: item["licence_class"] for item in
               tomllib.loads((REPOSITORY_ROOT / "config/data_sources.toml").read_text(encoding="utf-8"))["sources"]}
    external = {f"source:{name}": ExternalInput(source_hash(source), licence.get(name))
                for name, source in passed.items()}
    external["sources"] = ExternalInput(digest({name: source_hash(source) for name, source in passed.items()}),
                                        most_restrictive([licence.get(name) for name in passed]))
    # The crosswalk joins IUCN and GBIF/NCBI names; it inherits the most restrictive class.
    external["crosswalk"] = ExternalInput(file_sha256(crosswalk), external["sources"].licence_class)
    external["reviewed_evidence"] = ExternalInput(digest(evidence["sha256"]), licence["iucn-red-list-tabular"])
    external["boundary:admin0-catalogue"] = ExternalInput(file_sha256(ADMIN0_CATALOGUE), "open")
    supplied = {key: Path(path) for key, path in boundaries.items() if key != "municipality" or not build_boundaries}
    # Marine Regions asks that EEZ geometry is not mirrored, so the set is restricted.
    external["boundary_files"] = ExternalInput(
        digest({key: file_sha256(path) for key, path in sorted(supplied.items())}), "restricted")
    weights = arguments.spatial_weights.expanduser().resolve() if arguments.spatial_weights else None
    external["weights"] = ExternalInput(file_sha256(weights) if weights else digest(None), "open")
    # Optional inputs are linked into the build root, where their stages read them.
    if arguments.membership != "iucn":
        if arguments.presence is None:
            raise ValueError("A GBIF-only or combined build needs --presence (the G matrix)")
        presence = _link(arguments.presence, output / "presence")
        # GBIF mediated data: records carry per-dataset licences, so the view is restricted.
        external["presence"] = ExternalInput(
            content_hash(file_listing(presence, ("species.parquet", "res7/*.parquet"))), "restricted")
        overrides["MEMBERSHIP_SOURCE"] = arguments.membership
    if arguments.priorities is not None:
        priorities = _link(arguments.priorities, output / "priorities.parquet")
        external["priorities"] = ExternalInput(file_sha256(priorities), external["sources"].licence_class)

    # Supplied paths never enter a key; their content does, through the external inputs.
    replacements = {path: f"<boundary:{key}>" for key, path in boundaries.items()
                    if not Path(path).is_relative_to(output)}
    replacements.update({str(crosswalk): "<crosswalk>", str(output): "<run>", str(root): "<root>",
                         str(REPOSITORY_ROOT): "<repository>"})
    from ark_pipeline.graph.fixture import normalized_arguments

    wanted = [name for name in WRAPPED if name != "tiles" or arguments.tiles]
    settings = {
        "membership": arguments.membership,
        "profile": spatial_payload(profile_path),
        "coverage_status": arguments.spatial_coverage_status,
        "serving_contract": "dynamic-h3-v1",
        "args": {name: normalized_arguments(commands[name], replacements) for name in wanted},
    }
    environment = {**os.environ, **overrides}

    def runner(name: str):
        def run(context: Context) -> None:
            measured = run_command({"name": name, "command": commands[name]}, output, environment, cwd=REPOSITORY_ROOT)
            if measured["exit_code"]:
                tail = "".join(Path(measured["log"]).read_text(errors="replace").splitlines(True)[-40:])
                raise RuntimeError(f"{name} failed; see {measured['log']}\n{tail}")
        return run

    def wrapped(name: str) -> Stage:
        entry, inputs, outputs, exclude = WRAPPED[name]
        if build_boundaries and "boundary_files" in inputs:
            inputs = (*inputs, "boundaries")
        return Stage(name, entry, runner(name), inputs=inputs, settings=("args." + name, "serving_contract"),
                     outputs=outputs, exclude=exclude, clean=False,
                     persistence="persist" if name == "tiles" else "scratch")

    from ark_pipeline.covers.rows import production_inputs
    from ark_pipeline.spatial.coverage import load_spatial_profile

    profile = load_spatial_profile(profile_path)
    catalogues = {name: Path(boundaries[name]) for name in ("admin0", "eez")}
    core, analysis = native_stages(output, lambda: production_inputs(root, profile), ("sources",), profile_path,
                                   catalogues, workers=resources.spatial_workers,
                                   coverage_status=arguments.spatial_coverage_status, weights=weights,
                                   root=root if build_boundaries else None, membership=arguments.membership,
                                   gap=arguments.priorities is not None, memory=arguments.stage_memory)
    stages = [*core, wrapped("metadata"), wrapped("coarse_db"), wrapped("coarse_cache"), *analysis,
              wrapped("prepared_inputs"), *([wrapped("tiles")] if arguments.tiles else [])]
    return stages, settings, external, output


def _link(source: Path, target: Path) -> Path:
    """Point `target` at `source`, replacing an earlier link; refuse to replace real data."""
    source = source.expanduser().resolve(strict=True)
    if target.is_symlink():
        target.unlink()
    elif target.exists():
        raise ValueError(f"{target} exists and is not a link")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.symlink_to(source, target_is_directory=source.is_dir())
    return target


def parser() -> argparse.ArgumentParser:
    from ark_pipeline.cli.serving_tiles import BOUNDARIES
    from ark_pipeline.cli.spatial_sources import DEFAULT_PROFILE, default_duckdb_memory_limit
    from ark_pipeline.runtime.resources import byte_size, positive_int, worker_count

    result = argparse.ArgumentParser(prog="ark build production", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    root = Path(os.environ.get("GLOBAL_DATA_ROOT", "data/external"))
    result.add_argument("--root", type=Path, default=root)
    result.add_argument("--profile", type=Path, default=Path(os.environ.get("SPATIAL_PROFILE", str(DEFAULT_PROFILE))))
    result.add_argument("--crosswalk", type=Path, default=Path(os.environ.get(
        "GLOBAL_CROSSWALK_PATH", str(root / "derived/iucn-goat-crosswalk/current/iucn_goat_crosswalk.parquet"))))
    result.add_argument("--output-root", type=Path, default=Path(os.environ.get(
        "GLOBAL_PREVIEW_ROOT", str(root / "ark_iv_global_preview"))), help="Build root; the served bundle lands here.")
    result.add_argument("--reviewed-evidence", type=Path, default=os.environ.get("GLOBAL_IUCN_REVIEWED_EVIDENCE_PATH"))
    result.add_argument("--iucn-metadata-mode", choices=("auto", "cache-only", "off"),
                        default=os.environ.get("GLOBAL_IUCN_METADATA_MODE", "auto"),
                        help="IUCN detail reconciliation; the cache location comes from GLOBAL_IUCN_DETAILS_DIR.")
    result.add_argument("--spatial-coverage-status", choices=("complete", "partial", "unknown"), default="partial")
    result.add_argument("--spatial-weights", type=Path, help="Explicit species weights for range-rarity outputs.")
    result.add_argument("--membership", choices=("iucn", "gbif", "combined"), default="iucn",
                        help="Serve IUCN ranges (A), GBIF records only, or both (redesign §17).")
    result.add_argument("--presence", type=Path, help="The GBIF presence matrix G, for --membership gbif/combined.")
    result.add_argument("--priorities", type=Path,
                        help="Opportunity species priorities; adds the map's phylogenetic-gap layer.")
    result.add_argument("--tiles", action="store_true", help="Continue through coarse PMTiles and dynamic H3 serving.")
    result.add_argument("--workers", type=worker_count, help="Shared parallelism: positive integer or auto.")
    for flag in ("spatial-workers", "metric-workers", "duckdb-threads", "metric-threads", "tile-threads",
                 "tile-duckdb-threads"):
        result.add_argument("--" + flag, type=positive_int)
    result.add_argument("--stage-memory", type=byte_size,
                        help="Memory for a matrix stage's worker processes, e.g. 3GB; workers then run only while "
                             "their estimated peaks fit.")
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
    result.add_argument("--build", default="production", help="Manifest name for this build.")
    result.add_argument("--verify", action="store_true", help="Re-hash reused outputs instead of checking sizes.")
    result.add_argument("--persist-all", action="store_true",
                        help="Upload every stage's outputs, not only persisted stages (for an uncapped store such as ERDA).")
    result.add_argument("--upload-workers", type=positive_int,
                        help="Upload persisted outputs on N threads while later stages run (directory or ERDA store).")
    result.add_argument("--deadline-minutes", type=float, help="Start no new stage after this many minutes.")
    return result
