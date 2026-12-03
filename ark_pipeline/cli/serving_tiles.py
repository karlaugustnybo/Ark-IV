"""Build verified, resumable PMTiles generations from prepared map metrics."""

from __future__ import annotations

import argparse
import contextlib
import faulthandler
import fcntl
import gc
import json
import os
import shutil
import subprocess
import sys
import time
from copy import copy
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace

import duckdb
import psutil
import pyarrow as pa
import pyarrow.ipc as ipc
import pyarrow.parquet as pq

from ark_pipeline.aggregation.pairs import RES3_PARENT_SQL
from ark_pipeline.builders.coarse_cache import (
    BOUNDARY_TILE_PROPERTIES,
    COARSE_SNAPSHOT_SCHEMA_VERSION,
    METRIC_TILE_NAMES,
    METRICS,
    SYSTEM_TILE_PREFIXES,
    SYSTEMS,
    aggregate_partition_query,
    coarse_snapshot_query,
    sql_path,
    wide_aggregate_query,
)
from ark_pipeline.builders.fine_metrics import (
    aggregate_input_identity,
    aggregate_receipt_matches,
    input_parts,
    write_preview_metadata,
)
from ark_pipeline.runtime.progress import emit, tracked_stage
from ark_pipeline.runtime.progress import enabled as progress_enabled
from ark_pipeline.runtime.provenance import (
    atomic_json,
    code_fingerprint,
    dependency_identity,
    identity_digest,
    sha256,
)
from ark_pipeline.runtime.resources import configure_duckdb, configured_count, positive_int
from ark_pipeline.tiles import METRIC_COLUMNS, PROPERTY_KEYS, BoundaryBatchIndex, stream_query
from backend.config import get_settings

ROOT = Path(__file__).resolve().parents[2]
BOUNDARIES = {
    "admin0": ROOT / "data/boundaries/country-scope.geojson",
    "admin1": ROOT / "app/static/data/boundaries/admin1.geojson",
    "municipality": get_settings().municipality_boundaries_path,
    "eez": ROOT / "data/boundaries/eez.geojson",
    "conservation_framework": ROOT / "app/static/data/boundaries/conservation-framework.geojson",
}


def file_record(path: Path) -> dict:
    path = path.resolve(strict=True)
    return {"path": str(path), "bytes": path.stat().st_size, "sha256": sha256(path)}


def verify_record(record: dict) -> Path:
    path = Path(record["path"])
    if not path.is_file() or path.stat().st_size != record["bytes"] or sha256(path) != record["sha256"]:
        raise ValueError(f"Prepared input changed: {path}; rerun just data-prepare")
    return path


@tracked_stage("prepared_inputs")
def record_prepared(args: argparse.Namespace) -> dict:
    """Capture only a complete, receipt-verified coarse/fine preparation."""
    h3_root = args.h3_root.resolve(strict=True)
    sources = input_parts(h3_root / "res7_merged_parts")
    if not sources:
        raise ValueError("No resolution-7 source partitions")
    if set(sources) != set(input_parts(args.parts_dir)):
        raise ValueError("Prepared metrics must cover exactly the source base cells")
    coarse_source = h3_root / "h3_res3_species_global_merged.parquet"
    _validation_phase("coarse source counts")
    with duckdb.connect(str(args.build_duckdb), read_only=True) as connection:
        configure_duckdb(connection)
        mismatch = connection.execute("""
            WITH expected AS (
                SELECT lower(to_hex(h3_cell)) AS h3_index, len(species_ids) AS total_species
                FROM read_parquet(?)
            ), actual AS (SELECT h3_index, total_species FROM h3_res3_agg_all)
            SELECT count(*) FROM (
                (SELECT * FROM expected EXCEPT ALL SELECT * FROM actual)
                UNION ALL (SELECT * FROM actual EXCEPT ALL SELECT * FROM expected)
            )
        """, [str(coarse_source)]).fetchall()[0][0]
        if mismatch:
            raise ValueError("Coarse metrics do not match this source generation; rerun just data-prepare")
    _validation_phase("fine partition receipts and input identities")
    metric_args = SimpleNamespace(species=args.species, species_systems=args.species_systems)
    identities = {base: aggregate_input_identity(metric_args, source) for base, source in sources.items()}
    metadata_identity = next(iter(identities.values()))["metadata"]
    if any(identity["metadata"] != metadata_identity for identity in identities.values()):
        raise ValueError("Metric metadata changed while recording prepared inputs")
    parts = {}
    for base, source in sorted(sources.items()):
        target = args.parts_dir / source.name
        if not aggregate_receipt_matches(metric_args, source, target, identity=identities[base]):
            raise ValueError(f"Stale or unverified metrics: {target}; rerun just data-prepare")
        receipt = json.loads(target.with_suffix(".receipt.json").read_text())
        if receipt["identity"] != identities[base]:
            raise ValueError("Metric receipt changed while recording prepared inputs")
        output = receipt["outputs"]["aggregate"]
        parts[str(base)] = {
            "source": {"path": str(source.resolve()), "bytes": source.stat().st_size,
                       "sha256": identities[base]["source_sha256"]},
            "aggregate": {"path": str(target.resolve()), "bytes": output["bytes"], "sha256": output["sha256"]},
            "receipt": file_record(target.with_suffix(".receipt.json")),
        }
    report = {
        "status": "passed", "schema_version": 1, "h3_root": str(h3_root),
        "parts_dir": str(args.parts_dir.resolve()), "parts": parts,
        "metric_identity": metadata_identity,
        "files": {name: file_record(path) for name, path in {
            "build_duckdb": args.build_duckdb, "metadata": args.metadata_template,
            "species": args.species, "species_systems": args.species_systems,
            "coarse_source": coarse_source,
            "crosswalk": args.crosswalk,
        }.items()},
    }
    snapshot = json.loads(args.metadata_template.read_text()).get("coarse_snapshot")
    if snapshot:
        report["files"]["coarse_snapshot"] = file_record(args.metadata_template.parent / Path(snapshot["url"]).name)
    passage = args.species.parent / "species_passage_cells_res3.parquet"
    if passage.is_file():
        receipt_path = passage.with_suffix(".report.json")
        receipt = json.loads(receipt_path.read_text())
        if (receipt.get("status") != "passed" or receipt.get("scope") != "species-range-overlay"
                or receipt.get("resolution") != 3 or receipt.get("output_sha256") != sha256(passage)
                or receipt.get("species_sha256") != report["files"]["species"]["sha256"]):
            raise ValueError("Passage supplement does not match the prepared species metadata")
        report["files"]["species_passage"] = file_record(passage)
        report["files"]["species_passage_report"] = file_record(receipt_path)
    exports = args.build_duckdb.parent / "exports"
    report["exports"] = {path.name: file_record(path) for path in sorted(exports.glob("*.parquet"))
                         if not path.name.startswith(".")}
    validate_exports(report)
    _validation_phase("final input and output checksums")
    for base, source in sources.items():
        if aggregate_input_identity(metric_args, source) != identities[base]:
            raise ValueError("Metric input changed while recording prepared inputs")
    if (report["files"]["species"]["sha256"] != metadata_identity["species_sha256"]
            or report["files"]["species_systems"]["sha256"] != metadata_identity["systems_sha256"]):
        raise ValueError("Metric metadata changed while recording prepared inputs")
    for records in parts.values():
        for record in records.values():
            verify_record(record)
    atomic_json(args.output, report)
    return report


def _validation_phase(phase: str) -> None:
    """Keep the last native validation boundary visible in redirected logs."""
    print(f"Prepared-input validation: {phase}", file=sys.stderr, flush=True)


def validate_exports(report: dict) -> None:
    """Reconcile consumed metadata and optional SQL exports with the coarse build."""
    _validation_phase("coarse source-to-serving membership")
    validate_coarse_membership(report)
    exports = report.get("exports", {})
    if "species_passage_cells_res3.parquet" in exports and "species_passage" not in report["files"]:
        raise ValueError("Passage exports require a receipt-verified explicit passage supplement beside species metadata")
    required = {"species.parquet", "species_systems.parquet", "cell_species_lists.parquet"}
    if exports and not required <= exports.keys():
        raise ValueError("Incomplete serving export set")
    with duckdb.connect(report["files"]["build_duckdb"]["path"], read_only=True) as connection:
        configure_duckdb(connection)
        _validation_phase("fine-to-coarse source membership")
        validate_fine_membership(connection, report)
        # Source/build producers copy the supplied species dimension verbatim.
        # Compare all supplied fields, including optional identity/evidence fields;
        # an older schema can omit them, but supplied values must not be stale.
        species_path = report["files"]["species"]["path"]
        names = pq.ParquetFile(species_path).schema_arrow.names
        build_names = {row[0] for row in connection.execute("DESCRIBE SpecInfo").fetchall()}
        if not set(names) <= build_names:
            raise ValueError("Consumed species metadata does not match prepared build: missing fields")
        columns = ", ".join('"' + name.replace('"', '""') + '"' for name in names)
        metadata_queries = {
            "species": (f"SELECT {columns} FROM SpecInfo", f"SELECT {columns} FROM read_parquet(?)"),
            "species_systems": (
                "SELECT DISTINCT gbif_accepted_id, system FROM SpecSystems WHERE system IN ('Terrestrial','Freshwater','Marine')",
                "SELECT DISTINCT gbif_accepted_id, system FROM read_parquet(?) WHERE system IN ('Terrestrial','Freshwater','Marine')",
            ),
        }
        for name, (expected, actual) in metadata_queries.items():
            _validation_phase(f"consumed {name} metadata")
            mismatch = connection.execute(f"""
                WITH expected AS ({expected}), actual AS ({actual})
                SELECT count(*) FROM ((SELECT * FROM expected EXCEPT ALL SELECT * FROM actual)
                UNION ALL (SELECT * FROM actual EXCEPT ALL SELECT * FROM expected))
            """, [report["files"][name]["path"]]).fetchall()[0][0]
            if mismatch:
                raise ValueError(f"Consumed {name} metadata does not match prepared build")
        _validation_phase("coarse metrics")
        validate_coarse_metrics(connection)
        _validation_phase("coarse Arrow snapshot")
        validate_coarse_snapshot(connection, report)
        if not exports:
            return  # Maps without SQL still require matching coarse/fine metadata.
        queries = {
            "species.parquet": "SELECT {columns} FROM SpecInfo",
            "species_systems.parquet": "SELECT DISTINCT gbif_accepted_id, system FROM SpecSystems WHERE system IN ('Terrestrial','Freshwater','Marine')",
            "cell_species_lists.parquet": "SELECT CAST(CAST('0x' || h3_index AS UBIGINT) AS BIGINT) AS h3_index, 3::SMALLINT AS resolution, gbif_ids AS species_ids FROM H3Res3Species",
        }
        # Optional inverse/expanded tables feed species highlights and legacy
        # detail readers. They must agree with the same coarse membership.
        if "species_cells_res3.parquet" in exports:
            queries["species_cells_res3.parquet"] = """
                SELECT ids.gbif_id AS gbif_accepted_id, 3::SMALLINT AS resolution,
                    list_sort(list(CAST(CAST('0x' || hs.h3_index AS UBIGINT) AS BIGINT))) AS h3_indexes
                FROM H3Res3Species hs, UNNEST(hs.gbif_ids) AS ids(gbif_id)
                GROUP BY ids.gbif_id
            """
        if "cell_species.parquet" in exports:
            queries["cell_species.parquet"] = """
                SELECT CAST(CAST('0x' || hs.h3_index AS UBIGINT) AS BIGINT) AS h3_index,
                    3::SMALLINT AS resolution, ids.gbif_id AS gbif_accepted_id
                FROM H3Res3Species hs, UNNEST(hs.gbif_ids) AS ids(gbif_id)
            """
        for name, query in queries.items():
            _validation_phase(f"SQL export {name}")
            path = exports[name]["path"]
            names = pq.ParquetFile(path).schema_arrow.names
            columns = ", ".join('"' + column.replace('"', '""') + '"' for column in names)
            query = query.format(columns=columns)
            actual = f"SELECT {columns} FROM read_parquet(?)"
            if name == "species_cells_res3.parquet":
                actual = "SELECT gbif_accepted_id, resolution, list_sort(h3_indexes) AS h3_indexes FROM read_parquet(?)"
            # This serving contract loads coarse SQL lists; fine lists stay external.
            mismatch = connection.execute(f"""
                WITH expected AS ({query}), actual AS ({actual})
                SELECT count(*) FROM ((SELECT * FROM expected EXCEPT ALL SELECT * FROM actual)
                UNION ALL (SELECT * FROM actual EXCEPT ALL SELECT * FROM expected))
            """, [path]).fetchall()[0][0]
            if mismatch:
                raise ValueError(f"Serving export does not match prepared build: {name}")


def validate_fine_membership(connection: duckdb.DuckDBPyConnection, report: dict) -> None:
    """Reconcile raw source IDs before the shared explicit serving-ID mapping.

    Legacy/manual packs have no trustworthy common producer receipt. Reduce
    the fine lists natively to the distinct parent/species relation instead;
    DuckDB's configured memory and spill govern the scan, not Python lists.
    """
    sources = [records["source"]["path"] for records in report["parts"].values()]
    mismatch = connection.execute(f"""
        WITH fine AS (
            SELECT h3_cell AS h3_index, unnest(species_ids) AS species_id
            FROM read_parquet(?)
        ), expected AS MATERIALIZED (SELECT DISTINCT {RES3_PARENT_SQL} AS h3_cell, species_id FROM fine),
        actual AS MATERIALIZED (SELECT DISTINCT h3_cell, unnest(species_ids) AS species_id FROM read_parquet(?))
        SELECT count(*) FROM ((SELECT * FROM expected EXCEPT SELECT * FROM actual)
        UNION ALL (SELECT * FROM actual EXCEPT SELECT * FROM expected))
    """, [sources, report["files"]["coarse_source"]["path"]]).fetchall()[0][0]
    if mismatch:
        raise ValueError("Coarse source does not match fine parent membership; rerun just data-prepare")


def validate_coarse_metrics(connection: duckdb.DuckDBPyConnection) -> None:
    """Reconcile scored aggregates with current dimensions and mapped membership.

    Recompute one base cell at a time using the materializer's exact SQL. Legacy
    packs may represent a zero-species ecosystem with either no row or a single
    zero row; retain both representations, while rejecting extras/duplicates.
    Only the small set of base-cell numbers leaves DuckDB.
    """
    base = "((CAST('0x' || h3_index AS UBIGINT) >> 45) & 127)"
    tables = ['H3Res3Species', *(f'h3_res3_agg_{system}' for system in SYSTEMS)]
    bases = connection.execute(' UNION '.join(f'SELECT DISTINCT {base} AS base_cell FROM {table}' for table in tables)).fetchall()
    metrics = ', '.join(f'coalesce("{metric}", 0) AS "{metric}"' for metric in METRICS)
    for (base_cell,) in bases:
        if base_cell is None:
            raise ValueError("Coarse scored metrics contain a null cell")
        predicate = f"{base} = {int(base_cell)}"
        query = aggregate_partition_query(3, predicate.replace('h3_index', 'hs.h3_index'))
        expected, actual = [], []
        for system in SYSTEMS:
            suffix = system.lower()
            projection = ', '.join(f'"{metric}__{suffix}" AS "{metric}"' for metric in METRICS)
            expected.append(f"""SELECT '{system}' AS system, h3_index, {projection} FROM recomputed
                WHERE "total_species__{suffix}" > 0 OR EXISTS (
                    SELECT 1 FROM actual WHERE actual.system = '{system}' AND actual.h3_index = recomputed.h3_index)
            """)
            actual.append(f"SELECT '{system}' AS system, h3_index, {metrics} FROM h3_res3_agg_{system} WHERE {predicate}")
        mismatch = connection.execute(f"""
            WITH recomputed AS MATERIALIZED ({query}),
            actual AS MATERIALIZED ({' UNION ALL '.join(actual)}),
            expected AS ({' UNION ALL '.join(expected)})
            SELECT count(*) FROM ((SELECT * FROM expected EXCEPT ALL SELECT * FROM actual)
            UNION ALL (SELECT * FROM actual EXCEPT ALL SELECT * FROM expected))
        """).fetchall()[0][0]
        if mismatch:
            raise ValueError("Coarse scored metrics do not match current dimensions and membership; rerun just data-prepare")


def validate_coarse_snapshot(connection: duckdb.DuckDBPyConnection, report: dict) -> None:
    """Stream a selected Arrow snapshot against its current producer projection."""
    files = report["files"]
    descriptor = json.loads(Path(files["metadata"]["path"]).read_text()).get("coarse_snapshot")
    if not descriptor:
        if "coarse_snapshot" in files:
            raise ValueError("Prepared coarse snapshot is absent from its metadata template")
        return
    expected_descriptor = {
        "format": "arrow-ipc-v1", "schema_version": COARSE_SNAPSHOT_SCHEMA_VERSION,
        "resolution": 3, "systems": [SYSTEM_TILE_PREFIXES[system] for system in SYSTEMS],
        "metrics": list(METRIC_TILE_NAMES.values()), "boundary_columns": list(BOUNDARY_TILE_PROPERTIES),
    }
    if any(descriptor.get(key) != value for key, value in expected_descriptor.items()):
        raise ValueError("Invalid coarse snapshot descriptor; rerun just data-prepare")
    path = Path(files["metadata"]["path"]).parent / Path(descriptor["url"]).name
    if "coarse_snapshot" not in files or path.resolve() != Path(files["coarse_snapshot"]["path"]):
        raise ValueError("Coarse snapshot does not match its recorded metadata dependency")
    query = coarse_snapshot_query()
    columns = [column[0] for column in connection.execute(f"DESCRIBE ({query})").fetchall()]
    with ipc.open_file(path) as reader:
        if not set(columns + list(BOUNDARY_TILE_PROPERTIES)) <= set(reader.schema.names):
            raise ValueError("Invalid coarse snapshot columns; rerun just data-prepare")
        batches = pa.RecordBatchReader.from_batches(reader.schema,
            (reader.get_batch(index) for index in range(reader.num_record_batches)))
        connection.register("prepared_snapshot", batches)
        try:
            projection = ", ".join('"' + name + '"' for name in columns)
            mismatch, cells = connection.execute(f"""
                WITH expected AS ({query}),
                actual AS MATERIALIZED (SELECT {projection} FROM prepared_snapshot)
                SELECT (SELECT count(*) FROM (
                    (SELECT * FROM expected EXCEPT ALL SELECT * FROM actual)
                    UNION ALL (SELECT * FROM actual EXCEPT ALL SELECT * FROM expected))),
                    (SELECT count(*) FROM actual)
            """).fetchall()[0]
        finally:
            connection.unregister("prepared_snapshot")
            batches.close()
    if mismatch or descriptor.get("cells") != cells:
        raise ValueError("Coarse snapshot does not match prepared build; rerun just data-prepare")


def validate_coarse_membership(report: dict) -> None:
    """Compare source lists through the explicit source producer's ID mapping."""
    from ark_pipeline.builders.source_database import build_h3_table, validate_crosswalk

    files = report["files"]
    if "crosswalk" not in files:
        raise ValueError("Prepared coarse membership requires an explicit crosswalk; rerun just data-prepare")
    crosswalk = Path(files["crosswalk"]["path"])
    # Reuse the producer's schema/mapping validation. Managed fine metrics and
    # detail readers require identity IDs, unlike the standalone coarse builder.
    with duckdb.connect() as connection:
        configure_duckdb(connection)
        mapping = validate_crosswalk(connection, crosswalk)
        mapped = build_h3_table(connection, 3, Path(files["coarse_source"]["path"]),
                                crosswalk, deep_validation=False)
        if mapped.get("unmatched_relationships", 0) or mapped.get("unmatched_cells", 0):
            raise ValueError("Consumed coarse membership has unmapped source IDs")
        connection.execute(f"ATTACH {sql_path(Path(files['build_duckdb']['path']))} AS build (READ_ONLY)")
        mismatch = connection.execute("""
            WITH expected AS (SELECT h3_index, list_sort(gbif_ids) AS gbif_ids FROM H3Res3Species),
            actual AS (SELECT h3_index, list_sort(gbif_ids) AS gbif_ids FROM build.H3Res3Species)
            SELECT count(*) FROM ((SELECT * FROM expected EXCEPT ALL SELECT * FROM actual)
            UNION ALL (SELECT * FROM actual EXCEPT ALL SELECT * FROM expected))
        """).fetchall()[0][0]
        if mismatch:
            raise ValueError("Consumed coarse membership does not match prepared build; rerun just data-prepare")
        nonidentity = connection.execute(f"""
            WITH used AS (SELECT DISTINCT CAST(unnest(species_ids) AS VARCHAR) AS source_id
                FROM read_parquet(?)),
            mapping AS (SELECT CAST({mapping['source_column']} AS VARCHAR) AS source_id,
                CAST({mapping['target_column']} AS VARCHAR) AS serving_id FROM read_parquet(?))
            SELECT count(*) FROM used JOIN mapping USING (source_id)
            WHERE serving_id IS DISTINCT FROM source_id
        """, [files["coarse_source"]["path"], str(crosswalk)]).fetchall()[0][0]
        if nonidentity:
            raise ValueError("Managed fine serving requires identity source-to-serving IDs for used species: "
                "native fine metrics and detail readers use raw IDs directly; prepare matching SIS-valued "
                "serving keys and rebuild coarse/fine products, rather than relabeling the crosswalk")


def read_prepared(path: Path) -> dict:
    report = json.loads(path.read_text())
    if report.get("status") != "passed" or report.get("schema_version") != 1:
        raise ValueError("Prepared-input report is incomplete; rerun just data-prepare")
    for record in (*report["files"].values(), *report.get("exports", {}).values()):
        verify_record(record)
    sources = input_parts(Path(report["h3_root"]) / "res7_merged_parts")
    if {str(base) for base in sources} != set(report["parts"]):
        raise ValueError("Source partition coverage changed; rerun just data-prepare")
    if set(input_parts(Path(report["parts_dir"]))) != set(sources):
        raise ValueError("Metric partition coverage changed; rerun just data-prepare")
    metric_args = SimpleNamespace(
        species=Path(report["files"]["species"]["path"]),
        species_systems=Path(report["files"]["species_systems"]["path"]),
    )
    current = aggregate_input_identity(metric_args, next(iter(sources.values())))["metadata"]
    if current != report["metric_identity"]:
        raise ValueError("Metric code or dependencies changed; rerun just data-prepare")
    for base, records in report["parts"].items():
        if Path(records["source"]["path"]) != sources[int(base)].resolve():
            raise ValueError("Prepared source paths no longer match the generation")
        for record in records.values():
            verify_record(record)
    validate_exports(report)
    return report


def tool_record(executable: str) -> dict:
    path = shutil.which(executable)
    if path is None:
        raise ValueError(f"Required executable is unavailable: {executable}")
    return file_record(Path(path))


def valid_archive(path: Path) -> bool:
    # Tippecanoe/tile-join validate the tile directories while writing/merging.
    # This is a format/truncation guard, not an exhaustive decoder audit.
    try:
        with path.open("rb") as stream:
            return path.stat().st_size > 127 and stream.read(8) == b"PMTiles\x03"
    except OSError:
        return False


def reusable(directory: Path, identity: dict, names: tuple[str, ...]) -> bool:
    try:
        receipt = json.loads((directory / "receipt.json").read_text())
        if receipt.get("status") != "passed" or receipt["identity"] != identity:
            return False
        for name in names:
            path = directory / name
            record = receipt["outputs"][name]
            if path.stat().st_size != record["bytes"] or sha256(path) != record["sha256"]:
                return False
            if name.endswith(".pmtiles") and not valid_archive(path):
                return False
        return True
    except (OSError, ValueError, KeyError):
        return False


def write_receipt(directory: Path, identity: dict, names: tuple[str, ...], **extra) -> None:
    atomic_json(directory / "receipt.json", {
        "status": "passed", "identity": identity,
        "outputs": {name: {"bytes": (directory / name).stat().st_size,
                           "sha256": sha256(directory / name)} for name in names}, **extra,
    })


def parallel_stream(jobs, target, stream, args, environment, progress, total, offset):
    """Isolate the producer so its fork server exits before native compilation."""
    config_path = target.with_suffix(".stream.json")
    report_path = target.with_suffix(".stream-report.json")
    report_path.unlink(missing_ok=True)
    atomic_json(config_path, {
        "database": args._tile_database, "jobs": jobs, "workers": max(1, args.tile_threads - 1),
        "threads": args.threads, "memory_limit": args.memory_limit, "scratch_dir": str(args.scratch_dir),
        "batch_size": args.batch_size, "overall_total": total, "overall_offset": offset,
        "report": str(report_path), "format": "fgb",
    })
    child_env = {**environment,
                 "ARK_TILE_BOUNDARIES": json.dumps({key: str(getattr(args, key)) for key in BOUNDARIES}),
                 "OPENBLAS_NUM_THREADS": "1", "VECLIB_MAXIMUM_THREADS": "1", "OMP_NUM_THREADS": "1"}
    producer = subprocess.Popen([sys.executable, "-m", "ark_pipeline.tile_stream_worker", str(config_path)],
                                stdout=stream, env=child_env)
    reported = set()
    def read_report():
        if report_path.exists():
            report = json.loads(report_path.read_text())
            for name, detail in report.items():
                if name not in reported:
                    if progress:
                        progress(name, detail)
                    reported.add(name)
            return report
        return {}
    try:
        while producer.poll() is None:
            read_report()
            time.sleep(.2)
        if producer.returncode:
            raise subprocess.CalledProcessError(producer.returncode, producer.args)
        return read_report()
    except BaseException:
        # Keep descendants in the benchmark's process group, so its normal
        # SIGTERM cleanup reaches them too. Local exceptions kill only this tree.
        with contextlib.suppress(psutil.NoSuchProcess):
            for child in reversed(psutil.Process(producer.pid).children(recursive=True)):
                with contextlib.suppress(psutil.NoSuchProcess):
                    child.kill()
        producer.kill()
        producer.wait()
        raise


def split_balanced_jobs(jobs: list, count: int) -> list[list]:
    """Divide jobs into deterministic feature-balanced buckets for parallel compilers."""
    buckets: list[list] = [[] for _ in range(count)]
    totals = [0] * count
    for job in sorted(jobs, key=lambda job: (-job[3], job[0])):
        index = totals.index(min(totals))
        buckets[index].append(job)
        totals[index] += job[3]
    return [bucket for bucket in buckets if bucket]


def compile_queries(connection, jobs: list, target: Path, indexes: dict,
                    args: argparse.Namespace, environment: dict, progress=None,
                    *, release_indexes: bool = False, overall_total: int | None = None,
                    overall_offset: int = 0, groups: int | None = None) -> dict:
    from ark_pipeline.runtime.progress import relay_compiler
    target.parent.mkdir(parents=True, exist_ok=True)
    minimum = min(0 if resolution == 3 else 8 for _, resolution, _, _ in jobs)
    maximum = max(6 if resolution == 3 else 12 for _, resolution, _, _ in jobs)
    parallel = bool(getattr(args, "_parallel_tiles", False))
    # Several concurrent compiler processes trade temporary space for wall
    # time. One process per balanced partition group keeps each compiler's
    # resident tile buffers small while saturating more cores during mushing.
    effective = max(1, min(groups or 1, len(jobs))) if parallel else 1
    shared_flags = ["--minimum-zoom", str(minimum), "--maximum-zoom", str(maximum),
                    "--no-feature-limit", "--no-tile-size-limit", "--preserve-input-order",
                    "--read-parallel"]
    started = time.perf_counter()
    feature_total = sum(expected for _, _, _, expected in jobs)
    overall_total = feature_total if overall_total is None else overall_total
    emit("work", task="tile-stream", phase="Stream map features", overall=True, scope="phase",
         completed=overall_offset, total=overall_total, unit="features streamed", force=True)
    profiles = None
    commands = []
    processes, relays = [], []
    # The producer can leave a partial file before it returns any profile.
    # These per-job paths belong to this compilation, including setup failures.
    input_paths = {target.parent / f"input-{job[0]}.fgb" for job in jobs} if parallel else set()
    try:
        resolutions = None
        if parallel:
            resolutions = {job[1] for job in jobs}
            if len(resolutions) != 1:
                raise ValueError("Binary compiler inputs must belong to one resolution group")
            emit("phase", phase="Encode binary map features", force=True)
            profiles = parallel_stream(jobs, target, subprocess.DEVNULL, args, environment, progress,
                                       overall_total, overall_offset)
        buckets = split_balanced_jobs(jobs, effective) if effective > 1 else [jobs]
        for index, bucket in enumerate(buckets):
            bucket_target = target if index == len(buckets) - 1 and effective == 1 \
                else target.with_name(f"{target.stem}-{index}.pmtiles")
            scratch = Path(args.scratch_dir)
            scratch = scratch if effective == 1 else scratch / f"compiler-{index}"
            scratch.mkdir(parents=True, exist_ok=True)
            command = [args.tippecanoe, "--force", "--output", str(bucket_target), *shared_flags,
                       "--temporary-directory", str(scratch), "--quiet"]
            if parallel:
                command += ["--layer", f"res{next(iter(resolutions))}"]
                # Tippecanoe reads FlatGeobuf Int64 properties as strings unless their
                # output type is declared. Keep the existing integer MVT contract.
                for key in ("resolution", *PROPERTY_KEYS):
                    command += ["--attribute-type", f"{key}:int"]
                command += [profiles[job[0]]["input_path"] for job in bucket]
            if progress_enabled():
                command.remove("--quiet")
            commands.append(command)
        stdin_stream = subprocess.PIPE if not parallel else subprocess.DEVNULL
        # Track each compiler immediately: a later launch or relay failure must
        # also stop compilers already started by this call.
        for command in commands:
            process = subprocess.Popen(command, stdin=stdin_stream,
                                       stderr=subprocess.PIPE if progress_enabled() else None,
                                       text=True, env=environment)
            processes.append(process)
            relays.append(None)
            if process.stderr:
                relays[-1] = relay_compiler(process.stderr)
        count = 0
        stream_totals = {}
        if parallel:
            if set(profiles) != {job[0] for job in jobs}:
                raise ValueError("Parallel producer did not finish every partition")
            for name, _, _, expected in jobs:
                detail = profiles[name]
                if detail["features"] != expected:
                    raise ValueError(f"Unexpected feature count for {name}")
                count += expected
                for key in ("query_seconds", "feature_encoding_seconds", "pipe_write_seconds",
                            "geojson_bytes", "flatgeobuf_bytes", "metric_cache_hits", "metric_cache_misses"):
                    stream_totals[key] = stream_totals.get(key, 0) + detail[key]
        else:
            for name, resolution, query, expected in jobs:
                part_started = time.perf_counter()
                stream_profile = {}
                def features_progress(done):
                    emit(task="features", phase=f"Stream {name}", completed=done, total=expected,
                         fraction=done / max(1, expected), unit="partition features")
                    emit("work", task="tile-stream", phase="Stream map features", overall=True, scope="phase",
                         completed=overall_offset + count + done, total=overall_total, unit="features streamed")

                emitted = stream_query(connection, query, processes[0].stdin, resolution, indexes,
                                       args.batch_size, progress=features_progress,
                                       omit_zero_metrics=True, profile=stream_profile)
                if emitted != expected:
                    raise ValueError(f"Expected {expected} features, emitted {emitted}")
                count += emitted
                for key, value in stream_profile.items():
                    stream_totals[key] = stream_totals.get(key, 0) + value
                if progress:
                    progress(name, {"features": emitted, "stream_with_backpressure_seconds": time.perf_counter() - part_started,
                                    **stream_profile})
            processes[0].stdin.close()
        if release_indexes:
            # GEOS boundary indexes are large and no longer needed. Give their
            # memory back before the compiler's most memory-intensive phase.
            indexes.clear()
            gc.collect()
        emit("task_end", task="features")
        emit("phase", phase="Compile tile zooms & archive indexes", force=True)
        streamed = time.perf_counter()
        for process in processes:
            if process.wait():
                raise subprocess.CalledProcessError(process.returncode, process.args)
        targets = [target if index == len(buckets) - 1 and effective == 1
                   else target.with_name(f"{target.stem}-{index}.pmtiles")
                   for index in range(len(buckets))]
        for path in targets:
            if not valid_archive(path):
                raise ValueError(f"Invalid PMTiles output: {path}")
        return {"features": count, "seconds": time.perf_counter() - started,
                "stream_with_backpressure_seconds": streamed - started, **stream_totals}
    except BaseException:
        for process in processes:
            process.kill()
            if process.stdin is not None and not parallel:
                with contextlib.suppress(BrokenPipeError):
                    process.stdin.close()
            process.wait()
        for command in commands:
            Path(command[command.index("--output") + 1]).unlink(missing_ok=True)
        raise
    finally:
        if profiles:
            input_paths.update(Path(detail["input_path"]) for detail in profiles.values())
        for path in input_paths:
            path.unlink(missing_ok=True)
        for process, relay in zip(processes, relays):
            if relay:
                relay.join(timeout=2)
                process.stderr.close()


def compile_shard(connection, query: str, resolution: int, expected: int, directory: Path,
                  indexes: dict, args: argparse.Namespace, environment: dict) -> dict:
    target = directory / "part.tmp.pmtiles"
    report = compile_queries(connection, [(directory.name, resolution, query, expected)], target,
                             indexes, args, environment)
    os.replace(target, directory / "part.pmtiles")
    return report


def nonzero_metric_columns(parquet: pq.ParquetFile) -> tuple[str, ...]:
    """Skip reading/sorting columns proven zero for every row, using footer stats.

    Missing statistics, nulls or nonzero values retain the column. This proof
    applies only to the immutable, verified partition read by the tile builder.
    """
    metadata = parquet.metadata
    columns = {name: offset for offset, name in enumerate(parquet.schema.names)}
    retained = []
    for name in METRIC_COLUMNS:
        offset = columns[name]
        all_zero = metadata.num_row_groups > 0
        for group in range(metadata.num_row_groups):
            stats = metadata.row_group(group).column(offset).statistics
            if stats is None or not stats.has_min_max or stats.null_count != 0 or stats.min != 0 or stats.max != 0:
                all_zero = False
                break
        if not all_zero:
            retained.append(name)
    return tuple(retained)


def publish(output: Path, generation: Path) -> None:
    link = output / "current.tmp"
    link.unlink(missing_ok=True)
    link.symlink_to(generation.relative_to(output), target_is_directory=True)
    os.replace(link, output / "current")


@tracked_stage("tiles")
def build(args: argparse.Namespace) -> dict:
    args = copy(args)
    args.output_dir = args.output_dir.resolve()
    if getattr(args, "static_fine", False):
        args.output_dir = args.output_dir / "static"
    args.output_dir.mkdir(parents=True, exist_ok=True)
    # One writer per publication root, released by the OS after a crash.
    with (args.output_dir / ".build.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Another tile build is using this output directory") from exc
        if not getattr(args, "static_fine", False):
            from ark_pipeline.cli.map_serving import prepare_map
            return prepare_map(args)
        return build_locked(args)


def build_locked(args: argparse.Namespace) -> dict:
    if min(args.threads, args.tile_threads, args.batch_size) < 1:
        raise ValueError("Thread counts and batch size must be positive")
    started = time.perf_counter()
    prepared = read_prepared(args.prepared_inputs)
    boundary_paths = {key: getattr(args, key) for key in BOUNDARIES}
    missing = [key for key, path in boundary_paths.items() if not path.is_file()]
    if missing:
        raise ValueError("Missing boundary inputs: " + ", ".join(missing))
    common = {
        "code": code_fingerprint([Path(__file__), ROOT / "ark_pipeline/tiles.py",
                                  ROOT / "ark_pipeline/tile_spatial.py", ROOT / "ark_pipeline/tile_worker_state.py",
                                  ROOT / "ark_pipeline/tile_stream_worker.py",
                                  ROOT / "ark_pipeline/builders/coarse_cache.py", ROOT / "ark_pipeline/builders/fine_metrics.py",
                                  ROOT / "ark_pipeline/spatial/boundaries.py", ROOT / "ark_pipeline/runtime/provenance.py"]),
        "dependencies": {**dependency_identity(), "numpy": version("numpy"), "orjson": version("orjson"),
                         "pyogrio": version("pyogrio")},
        "boundaries": {key: file_record(path) for key, path in boundary_paths.items()},
        "tippecanoe": tool_record(args.tippecanoe),
        "tile_join": tool_record(args.tile_join),
        "tile_threads": args.tile_threads,
        "metric_encoding": "sparse-zero-v1",
    }
    identity = {"schema_version": 1, "prepared": prepared, "compiler": common,
                "checkpoint_shards": args.checkpoint_shards,
                "fine_groups": getattr(args, "fine_groups", 1)}
    generation = args.output_dir / "generations" / identity_digest(identity)
    outputs = ("priorities.pmtiles", "map-metadata.json")
    snapshot_record = prepared["files"].get("coarse_snapshot")
    if snapshot_record:
        outputs += (Path(snapshot_record["path"]).name,)
    current = args.output_dir / "current"
    if current.is_symlink() and reusable(current.resolve(), identity, outputs):
        return {"status": "passed", "reused": True, "current": str(current),
                "seconds": time.perf_counter() - started}
    if reusable(generation, identity, outputs):
        publish(args.output_dir, generation)
        return {"status": "passed", "reused": True, "current": str(args.output_dir / "current"),
                "seconds": time.perf_counter() - started}
    if generation.exists():
        # Never mutate a published bundle, even if it was externally corrupted.
        generation = generation.with_name(generation.name + f"-{time.time_ns()}")
    generation.mkdir(parents=True)
    args.scratch_dir.mkdir(parents=True, exist_ok=True)
    args._parallel_tiles = args.tile_threads > 1 and not args.checkpoint_shards
    args._tile_database = str(prepared["files"]["build_duckdb"]["path"])
    indexes = {} if args._parallel_tiles else {
        key: BoundaryBatchIndex.from_path(path) for key, path in boundary_paths.items()
    }
    environment = {**os.environ, "TIPPECANOE_MAX_THREADS": str(args.tile_threads)}
    report = {"status": "building", "shards": {}, "current": str(args.output_dir / "current")}
    # Detect normal concurrent rebuilds during the export without rereading all
    # source relationships after compiling. Inputs are already checksummed above.
    watched = [Path(record["path"]) for record in prepared["files"].values()]
    watched += [Path(record["path"]) for records in prepared["parts"].values() for record in records.values()]
    watched += list(boundary_paths.values())
    before = {str(path): (path.stat().st_ino, path.stat().st_size, path.stat().st_mtime_ns) for path in watched}
    accepted_groups = []
    def validate_snapshot():
        after = {str(path): (path.stat().st_ino, path.stat().st_size, path.stat().st_mtime_ns)
                 if path.exists() else None for path in watched}
        if before != after:
            # Only receipts accepted by this attempt are revoked. Ordinary
            # compiler/join failures retain already validated group checkpoints.
            for directory in accepted_groups:
                (directory / "receipt.json").unlink(missing_ok=True)
            raise ValueError("An input changed during tile compilation; rerun just data-prepare")

    connection = duckdb.connect(str(prepared["files"]["build_duckdb"]["path"]), read_only=True)
    try:
        connection.execute("SET threads=?", [args.threads])
        connection.execute("SET memory_limit=?", [args.memory_limit])
        connection.execute(f"SET temp_directory={sql_path(args.scratch_dir)}")
        metric_names = ", ".join(f'"{column}"' for column in METRIC_COLUMNS)
        coarse_count = connection.execute("SELECT count(*) FROM h3_res3_agg_all").fetchall()[0][0]
        coarse_query = f"WITH metrics(h3_index, {metric_names}) AS ({wide_aggregate_query(3)}) SELECT * FROM metrics ORDER BY h3_index"
        jobs = [("coarse", 3, coarse_query, coarse_count,
                 prepared["files"]["build_duckdb"])]
        parts = []
        for base, records in sorted(prepared["parts"].items(), key=lambda item: int(item[0])):
            path = Path(records["aggregate"]["path"])
            parts.append(path)
            parquet = pq.ParquetFile(path)
            projection = ", ".join(['h3_index', *(f'"{column}"' for column in nonzero_metric_columns(parquet))])
            # Sort one base cell at a time. No global fine-cell sort or GeoJSON files.
            jobs.append((f"base_{base}", 7,
                         f"SELECT {projection} FROM read_parquet({sql_path(path)}) ORDER BY h3_index",
                         parquet.metadata.num_rows, records["aggregate"]))
        if args.checkpoint_shards:
            shard_paths = []
            for name, resolution, query, count, source in jobs:
                shard_identity = {"compiler": common, "source": source, "resolution": resolution}
                directory = args.output_dir / "shards" / identity_digest(shard_identity)
                reused = reusable(directory, shard_identity, ("part.pmtiles",))
                if reused:
                    detail = json.loads((directory / "receipt.json").read_text())["profile"]
                else:
                    detail = compile_shard(connection, query, resolution, count, directory, indexes, args, environment)
                    write_receipt(directory, shard_identity, ("part.pmtiles",), profile=detail)
                report["shards"][name] = {**detail, "reused": reused}
                shard_paths.append(str(directory / "part.pmtiles"))
                atomic_json(generation / "build-report.json", report)
                print(f"{'Reused' if reused else 'Built'} {name}: {count:,} features", flush=True)
            merge_started = time.perf_counter()
            with (generation / "tile-join.log").open("w") as log:
                subprocess.run([args.tile_join, "--force", "--no-tile-size-limit", "--output",
                                str(generation / "priorities.pmtiles"), *shard_paths], check=True,
                               env=environment, stdout=log, stderr=log)
            report["merge_seconds"] = time.perf_counter() - merge_started
        else:
            def progress(name, detail):
                report["shards"][name] = {**detail, "reused": False}
                atomic_json(generation / "build-report.json", report)
                print(f"Streamed {name}: {detail['features']:,} features", flush=True)

            # Do not push fine cells through zooms 0..7 merely to
            # reach their minzoom. Each resolution starts at its own minzoom;
            # the two archives have disjoint zoom ranges and are then joined.
            report["compilations"] = {}
            compiled_paths = []
            for label, selected in (("coarse", jobs[:1]), ("fine", jobs[1:])):
                fine = label == "fine"
                estimate = min(max(1, getattr(args, "fine_groups", 1)), len(selected))
                effective = estimate if fine and getattr(args, "_parallel_tiles", False) else 1
                output_names = tuple(f"part-{index}.pmtiles" for index in range(effective)) \
                    if effective > 1 else ("part.pmtiles",)
                group_identity = {"compiler": common, "resolution": selected[0][1],
                                  "sources": [job[4] for job in selected],
                                  "group": f"{label}-{effective}"}
                directory = args.output_dir / "shards" / identity_digest(group_identity)
                if reusable(directory, group_identity, output_names):
                    receipt = json.loads((directory / "receipt.json").read_text())
                    detail = receipt["profile"]
                    report["shards"].update({name: {**part, "reused": True}
                                             for name, part in receipt["partitions"].items()})
                    if fine:
                        indexes.clear()
                        gc.collect()
                else:
                    detail = compile_queries(
                        connection, [job[:4] for job in selected], directory / "part.tmp.pmtiles",
                        indexes, args, environment, progress, release_indexes=fine,
                        overall_total=sum(job[3] for job in jobs),
                        overall_offset=coarse_count if fine else 0,
                        groups=estimate if fine else None,
                    )
                    validate_snapshot()
                    for index, name in enumerate(output_names):
                        tmp = directory / (f"part.tmp-{index}.pmtiles" if effective > 1
                                           else "part.tmp.pmtiles")
                        os.replace(tmp, directory / name)
                    write_receipt(directory, group_identity, output_names, profile=detail,
                                  partitions={job[0]: report["shards"][job[0]] for job in selected})
                    accepted_groups.append(directory)
                report["compilations"][label] = detail
                compiled_paths.extend(str(directory / name) for name in output_names)
                atomic_json(generation / "build-report.json", report)
            report["compilation"] = {
                key: sum(detail[key] for detail in report["compilations"].values())
                for key in report["compilations"]["coarse"]
            }
            merge_started = time.perf_counter()
            emit("phase", phase="Join coarse & fine tile archives", force=True)
            with (generation / "tile-join.log").open("w") as log:
                subprocess.run([args.tile_join, "--force", "--no-tile-size-limit", "--output",
                                str(generation / "priorities.pmtiles"), *map(str, compiled_paths)],
                               check=True, env=environment, stdout=log, stderr=log)
            report["merge_seconds"] = time.perf_counter() - merge_started
            if not valid_archive(generation / "priorities.pmtiles"):
                raise ValueError("Joined PMTiles archive is invalid")
        if not valid_archive(generation / "priorities.pmtiles"):
            raise ValueError("Merged PMTiles archive is invalid")
        write_preview_metadata(connection=duckdb.connect(config={"threads": args.threads,
                               "memory_limit": args.memory_limit}),
                               template=Path(prepared["files"]["metadata"]["path"]),
                               target=generation / "map-metadata.json", parts=parts,
                               source_parts_dir=Path(prepared["h3_root"]) / "res7_merged_parts")
        metadata_path = generation / "map-metadata.json"
        metadata = json.loads(metadata_path.read_text())
        metadata.update(tile_metric_encoding="sparse-zero-v1", tile_metric_default=0)
        atomic_json(metadata_path, metadata)
        if snapshot_record:
            shutil.copyfile(verify_record(snapshot_record), generation / Path(snapshot_record["path"]).name)
        report.update(status="passed", reused=False, seconds=time.perf_counter() - started,
                      features=sum(item["features"] for item in report["shards"].values()))
        validate_snapshot()
        write_receipt(generation, identity, outputs)
        atomic_json(generation / "build-report.json", report)
        publish(args.output_dir, generation)
        return report
    except BaseException as exc:
        report.update(status="failed", error=str(exc))
        atomic_json(generation / "build-report.json", report)
        raise
    finally:
        connection.close()


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    commands = root.add_subparsers(dest="command", required=True)
    record = commands.add_parser("record", help="Record a successful preparation; run through data-prepare.")
    for name in ("h3-root", "parts-dir", "build-duckdb", "species", "species-systems", "crosswalk", "metadata-template", "output"):
        record.add_argument("--" + name, type=Path, required=True)
    record.set_defaults(run=record_prepared)
    tiles = commands.add_parser("build")
    for name in ("prepared-inputs", "output-dir", "scratch-dir"):
        tiles.add_argument("--" + name, type=Path, required=True)
    tiles.add_argument("--static-fine", action="store_true", help="Build the optional full fine PMTiles archive under OUTPUT_DIR/static/current; preserve the dynamic serving publication.")
    tiles.add_argument("--tippecanoe", default="tippecanoe")
    tiles.add_argument("--tile-join", default="tile-join")
    tiles.add_argument("--threads", type=positive_int, default=configured_count("TILE_DUCKDB_THREADS", default=1))
    tiles.add_argument("--tile-threads", type=positive_int, default=configured_count("TIPPECANOE_MAX_THREADS"))
    tiles.add_argument("--fine-groups", type=positive_int,
                       default=configured_count("TIPPECANOE_FINE_GROUPS", default=4),
                       help="Concurrent compiler processes for the binary fine compile")
    tiles.add_argument("--memory-limit", default="750MB")
    tiles.add_argument("--batch-size", type=int, default=2048)
    tiles.add_argument("--checkpoint-shards", action="store_true",
                       help="Cache independently compiled base cells instead of resolution groups; both modes use a final tile-join pass.")
    for key, path in BOUNDARIES.items():
        tiles.add_argument("--" + key.replace("_", "-"), type=Path, default=path)
    tiles.set_defaults(run=build)
    return root


def main() -> int:
    # Native faults bypass Python exception handlers; preserve their Python stack.
    faulthandler.enable()
    args = parser().parse_args()
    try:
        report = args.run(args)
        print(json.dumps({key: value for key, value in report.items() if key not in {"parts", "metric_identity"}}, indent=2))
        return 0
    except (OSError, ValueError, KeyError, duckdb.Error, subprocess.CalledProcessError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
