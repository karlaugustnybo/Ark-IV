"""GBIF occurrences to the wide species × resolution-7 table (redesign §17).

Route: the monthly GBIF Parquet snapshot on public AWS is queried in place
from a cloud sandbox with DuckDB, reading only `COLUMNS`; no raw copy is
kept. A build names its snapshot date in the profile and cites the snapshot's
DOI from `citation.txt`.

`extract` streams the filtered records once, adds the resolution-7 cell and
writes them partitioned by class, so a class (birds, while §18 excludes them)
can be added later without touching the others. These points are the private
record-level table: they keep each record's exact coordinates, uncertainty,
precision and issue flags, so a later footprint test or joint filter never
needs the snapshot again. It works through the
snapshot's files in chunks, each in its own process with a deadline: a
finished chunk is never read again, and a chunk that fails or stalls (a remote
read can hang without an error) is killed and retried. `aggregate` collapses each
class to the wide table, in species-key buckets for large classes: the per-cell
dataset-key list is an aggregate state DuckDB cannot spill. The filters drop only what cannot be a located
presence; everything else is kept and counted, so later choices (uncertainty,
introductions, basis of record) are filters on the wide table, not rebuilds.
"""

from __future__ import annotations

import glob
import json
import multiprocessing
import multiprocessing.connection
import shutil
import time
from dataclasses import dataclass
from multiprocessing.process import BaseProcess
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from h3ronpy.vector import coordinates_to_cells

SNAPSHOT = "s3://gbif-open-data-{region}/occurrence/{date}/occurrence.parquet"
COLUMNS = ("gbifid", "kingdom", "class", "specieskey", "species", "decimallatitude", "decimallongitude",
           "coordinateuncertaintyinmeters", "coordinateprecision", "basisofrecord", "establishmentmeans", "license",
           "year", "month", "datasetkey", "issue")
# Derived per record at extract time, beside `COLUMNS`.
DERIVED = "coalesce(len(mediatype), 0) > 0 AS has_media"
# Issue flags that make the coordinates unusable as a location.
FATAL_ISSUES = ("ZERO_COORDINATE", "COORDINATE_OUT_OF_RANGE", "COORDINATE_INVALID", "COUNTRY_COORDINATE_MISMATCH")
# Fossils are not current presences; living specimens are zoos and gardens.
EXCLUDED_BASIS = ("FOSSIL_SPECIMEN", "LIVING_SPECIMEN")
# Flags that leave a usable location but cast doubt on it, or on the name match.
SUSPECT_COORDINATE_ISSUES = ("CONTINENT_COORDINATE_MISMATCH", "PRESUMED_SWAPPED_COORDINATE", "PRESUMED_NEGATED_LATITUDE",
                             "PRESUMED_NEGATED_LONGITUDE", "COORDINATE_REPROJECTION_FAILED",
                             "COORDINATE_REPROJECTION_SUSPICIOUS", "FOOTPRINT_WKT_MISMATCH")
FUZZY_TAXON_ISSUES = ("TAXON_MATCH_FUZZY", "TAXON_MATCH_HIGHERRANK")
# Upper edges (m) of the uncertainty bands; the last band is everything above. 1 km is about a resolution-7 cell,
# 10 km and 100 km bracket the resolution-5 and resolution-3 neighbourhoods the concordance uses.
UNCERTAINTY_BANDS_M = (1_000, 10_000, 100_000)
# Suspected coarse coordinates: declared precision of 0.1° or coarser, or both coordinates on a 0.1° grid
# (about 11 km). Decimal patterns suggest rounding; they do not measure accuracy.
SUSPECTED_COARSE = ("(coalesce(coordinateprecision >= 0.1, false) OR (abs(decimallatitude * 10 - round(decimallatitude * 10)) < 1e-6"
                    " AND abs(decimallongitude * 10 - round(decimallongitude * 10)) < 1e-6))")
# Compressed points per aggregation bucket. List aggregates stay in memory: the 4.7 GB of Insecta points in one
# pass exceeded a 20 GB limit, so a bucket this size should peak near 4 GB.
BUCKET_BYTES = 1024**3
# GBIF COORDINATE_ROUNDED means GBIF itself rounded to 5 decimals, so it says nothing about precision.
# The snapshot writes vocabulary concepts in lower case (`native`, `introduced`); compare case-insensitively.
INTRODUCED_MEANS = ("INTRODUCED", "INVASIVE", "NATURALISED", "MANAGED")
# Licence class per record: 0 CC0, 1 CC BY, 2 anything else (CC BY-NC or unknown), so max() is the most restrictive.
LICENCE_CLASS = "CASE license WHEN 'CC0_1_0' THEN 0 WHEN 'CC_BY_4_0' THEN 1 ELSE 2 END"


@dataclass(frozen=True)
class Settings:
    """The profile's `[occurrences]` table."""

    source: str = "off"
    snapshot: str | None = None
    region: str = "us-east-1"
    excluded_classes: tuple[str, ...] = ("Aves",)
    # `G`'s PRECISE bit reads `precise_records`, which the wide table counts at 1 km only.
    precise_uncertainty_m: float = float(UNCERTAINTY_BANDS_M[0])

    @classmethod
    def of(cls, profile: dict[str, Any]) -> Settings:
        table = dict(profile.get("occurrences", {}))
        settings = cls(**{**table, "excluded_classes": tuple(table.get("excluded_classes", cls.excluded_classes))})
        if settings.source not in {"off", "gbif"}:
            raise ValueError("[occurrences] source is 'off' or 'gbif'")
        if settings.source == "gbif" and not settings.snapshot:
            raise ValueError("[occurrences] source = 'gbif' needs a snapshot date (YYYY-MM-DD)")
        if settings.precise_uncertainty_m != UNCERTAINTY_BANDS_M[0]:
            # The record-level predicate is aggregated once; other thresholds cannot be derived from counts.
            raise ValueError(f"[occurrences] precise_uncertainty_m must be {UNCERTAINTY_BANDS_M[0]}: "
                             "`precise_records` is counted at that threshold")
        return settings

    @property
    def url(self) -> str:
        return SNAPSHOT.format(region=self.region, date=self.snapshot)


def connect(spill: Path, *, memory_limit: str, threads: int, region: str | None = None) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute("INSTALL httpfs; LOAD httpfs; SET http_retries=8; SET http_timeout=120000")
    con.execute("SET enable_progress_bar=false")  # it writes to stdout, which carries step JSON
    con.execute(f"SET threads={threads}; SET memory_limit='{memory_limit}'; SET preserve_insertion_order=false")
    con.execute(f"SET temp_directory='{spill}'")
    if region:
        con.execute(f"SET s3_region='{region}'")
    return con


def parquet_source(files: list[str]) -> str:
    """`read_parquet` over a file list, as SQL."""
    return "read_parquet([" + ", ".join("'" + name.replace("'", "''") + "'" for name in files) + "])"


def kept_records(source: str, excluded_classes: tuple[str, ...]) -> str:
    """The record filter as SQL over `source`, a table expression such as `parquet_source(files)`."""
    fatal = " OR ".join(f"list_contains(issue, '{flag}')" for flag in FATAL_ISSUES)
    excluded = ", ".join(f"'{name}'" for name in excluded_classes) or "NULL"
    return f"""SELECT {', '.join(COLUMNS)}, {DERIVED} FROM {source}
        WHERE specieskey IS NOT NULL AND decimallatitude IS NOT NULL AND decimallongitude IS NOT NULL
          AND occurrencestatus = 'PRESENT' AND NOT coalesce({fatal}, false)
          AND basisofrecord NOT IN ({', '.join(f"'{b}'" for b in EXCLUDED_BASIS)})
          AND class IS NOT NULL AND class NOT IN ({excluded})"""


def extract(files: list[str], output: Path, excluded_classes: tuple[str, ...], connection: dict[str, Any], *,
            chunk_files: int = 400, batch_rows: int = 2_000_000, deadline_s: float = 1800,
            attempts: int = 3, parallel: int = 1) -> dict[str, int]:
    """Kept records with their resolution-7 `cell`, as `output/<class>/<chunk>.parquet`. Returns rows per class.

    `connection` holds `connect`'s keyword arguments for each chunk process;
    up to `parallel` chunks run at once, so their memory limits add up. Chunk
    `n` covers `files[n * chunk_files:(n + 1) * chunk_files]`; it is done once
    `output/.chunks/<n>.json` exists, so a rerun with the same files resumes.
    """
    (output / ".chunks").mkdir(parents=True, exist_ok=True)
    context = multiprocessing.get_context("spawn")
    chunks = [files[start:start + chunk_files] for start in range(0, len(files), chunk_files)]
    pending = [number for number in range(len(chunks)) if not _marker(output, number).is_file()]
    tries = dict.fromkeys(pending, 0)
    running: dict[int, tuple[BaseProcess, float]] = {}
    try:
        while pending or running:
            while pending and len(running) < parallel:
                number = pending.pop(0)
                for stale in output.glob(f"*/{number:05d}.parquet.tmp"):
                    stale.unlink()
                job = context.Process(target=_extract_chunk, args=(chunks[number], output, number,
                                                                   excluded_classes, connection, batch_rows))
                job.start()
                tries[number] += 1
                running[number] = (job, time.monotonic())
            multiprocessing.connection.wait([job.sentinel for job, _ in running.values()], timeout=5)
            for number, (job, started) in list(running.items()):
                if job.is_alive() and time.monotonic() - started < deadline_s:
                    continue
                if job.is_alive():  # a remote read can hang without an error
                    job.kill()
                job.join()
                del running[number]
                if _marker(output, number).is_file():
                    continue
                if tries[number] >= attempts:
                    raise RuntimeError(f"GBIF chunk {number} failed or stalled {attempts} times")
                pending.append(number)
    finally:
        for job, _ in running.values():
            job.kill()
            job.join()
    rows: dict[str, int] = {}
    for number in range(len(chunks)):
        for name, count in json.loads(_marker(output, number).read_text()).items():
            rows[name] = rows.get(name, 0) + count
    return rows


def _marker(output: Path, number: int) -> Path:
    return output / ".chunks" / f"{number:05d}.json"


def _extract_chunk(files: list[str], output: Path, number: int, excluded_classes: tuple[str, ...],
                   connection: dict[str, Any], batch_rows: int) -> None:
    """One chunk: write every class's part as `.tmp`, rename them all, then mark the chunk done."""
    tag = f"{number:05d}"
    con = connect(**{**connection, "spill": Path(connection["spill"]) / tag})  # parallel chunks never share spill files
    writers: dict[str, pq.ParquetWriter] = {}
    rows: dict[str, int] = {}
    reader = con.sql(kept_records(parquet_source(files), excluded_classes)).to_arrow_reader(batch_rows)
    try:
        for batch in reader:
            cells = np.asarray(coordinates_to_cells(batch.column("decimallatitude"), batch.column("decimallongitude"), 7))
            batch = batch.append_column("cell", pa.array(cells, pa.uint64()))
            # Group each batch by class; the snapshot is not ordered by class and a global sort would spill.
            classes = batch.column("class").to_numpy(zero_copy_only=False).astype(str)
            order = np.argsort(classes, kind="stable")
            batch, classes = batch.take(pa.array(order)), classes[order]
            edges = np.flatnonzero(classes[1:] != classes[:-1]) + 1
            for start, stop in zip(np.concatenate(([0], edges)), np.append(edges, len(classes))):
                name = str(classes[start])
                part = batch.slice(start, stop - start).drop_columns(["class"])
                if name not in writers:
                    (output / _file_name(name)).mkdir(exist_ok=True)
                    writers[name] = pq.ParquetWriter(output / _file_name(name) / f"{tag}.parquet.tmp", part.schema,
                                                     compression="zstd")
                writers[name].write_batch(part)
                rows[name] = rows.get(name, 0) + part.num_rows
    finally:
        for writer in writers.values():
            writer.close()
    for name in writers:
        (output / _file_name(name) / f"{tag}.parquet.tmp").replace(output / _file_name(name) / f"{tag}.parquet")
    marker = _marker(output, number)
    marker.with_suffix(".tmp").write_text(json.dumps(rows, sort_keys=True))
    marker.with_suffix(".tmp").replace(marker)


def _file_name(name: str) -> str:
    return "".join(character if character.isalnum() else "_" for character in name)


def class_points(output: Path) -> dict[str, str]:
    """Each extracted class directory as a Parquet glob, by directory name."""
    return {path.name: str(path / "*.parquet") for path in sorted(output.iterdir())
            if path.is_dir() and not path.name.startswith(".")}


def aggregate(con: duckdb.DuckDBPyConnection, points: str, output: Path,
              bucket_bytes: int = BUCKET_BYTES) -> dict[str, int]:
    """The wide table for one class's points (a Parquet glob): one row per (taxon_key, cell), sorted.

    Points over `bucket_bytes` are grouped one species-key hash bucket at a time (a group never spans buckets),
    then merged by a sort, which spills.
    """
    months = ", ".join(f"count(*) FILTER (month = {month})" for month in range(1, 13))
    introduced = ", ".join(f"'{means}'" for means in INTRODUCED_MEANS)
    uncertainty = "coordinateuncertaintyinmeters"
    edges = (0, *UNCERTAINTY_BANDS_M)
    bands = ",\n".join(f"CAST(count(*) FILTER ({uncertainty} > {low} AND {uncertainty} <= {high}) AS UINTEGER) "
                        f"AS uncertainty_{high // 1000}km" for low, high in zip(edges, edges[1:]))
    suspect = f"list_has_any(issue, [{', '.join(repr(flag) for flag in SUSPECT_COORDINATE_ISSUES)}])"
    fuzzy = f"list_has_any(issue, [{', '.join(repr(flag) for flag in FUZZY_TAXON_ISSUES)}])"
    precise = (f"{uncertainty} > 0 AND {uncertainty} <= {UNCERTAINTY_BANDS_M[0]} AND NOT {SUSPECTED_COARSE}"
               f" AND NOT coalesce({suspect}, false)")
    output.parent.mkdir(parents=True, exist_ok=True)
    buckets = max(1, -(-sum(Path(path).stat().st_size for path in glob.glob(points)) // bucket_bytes))
    grouped = f"""
        SELECT CAST(specieskey AS VARCHAR) AS taxon_key, cell,
               CAST(count(*) AS UINTEGER) AS records,
               CAST(min(year) AS USMALLINT) AS first_year, CAST(max(year) AS USMALLINT) AS last_year,
               CAST([{months}] AS UINTEGER[]) AS month_records,
               CAST(count(*) FILTER (basisofrecord = 'HUMAN_OBSERVATION') AS UINTEGER) AS human_observation,
               CAST(count(*) FILTER (basisofrecord IN ('PRESERVED_SPECIMEN', 'MATERIAL_SAMPLE', 'MATERIAL_CITATION'))
                    AS UINTEGER) AS specimen,
               CAST(count(*) FILTER (basisofrecord = 'MACHINE_OBSERVATION') AS UINTEGER) AS machine_observation,
               CAST(count(*) FILTER (upper(CAST(establishmentmeans AS VARCHAR)) IN ({introduced})) AS UINTEGER) AS introduced,
               CAST(count(*) FILTER (upper(CAST(establishmentmeans AS VARCHAR)) = 'NATIVE') AS UINTEGER) AS native,
               CAST(min(coordinateuncertaintyinmeters) AS FLOAT) AS best_uncertainty_m,
               CAST(count(*) FILTER (coordinateuncertaintyinmeters IS NULL) AS UINTEGER) AS records_without_uncertainty,
               CAST(max(coordinateuncertaintyinmeters) AS FLOAT) AS worst_uncertainty_m,
               CAST(count(*) FILTER ({uncertainty} = 0) AS UINTEGER) AS records_zero_uncertainty,
               {bands},
               CAST(count(*) FILTER ({uncertainty} > {UNCERTAINTY_BANDS_M[-1]}) AS UINTEGER)
                    AS uncertainty_over_{UNCERTAINTY_BANDS_M[-1] // 1000}km,
               CAST(count(*) FILTER (list_contains(issue, 'COORDINATE_UNCERTAINTY_METERS_INVALID')) AS UINTEGER)
                    AS uncertainty_invalid,
               CAST(count(*) FILTER ({SUSPECTED_COARSE}) AS UINTEGER) AS suspected_coarse,
               CAST(count(*) FILTER ({suspect}) AS UINTEGER) AS suspect_coordinate,
               CAST(count(*) FILTER ({fuzzy}) AS UINTEGER) AS fuzzy_taxon_match,
               CAST(count(*) FILTER ({precise}) AS UINTEGER) AS precise_records,
               CAST(count(*) FILTER (has_media) AS UINTEGER) AS with_media,
               CAST(count(DISTINCT datasetkey) AS USMALLINT) AS datasets,
               list(DISTINCT datasetkey ORDER BY datasetkey) AS dataset_keys,
               CAST(max({LICENCE_CLASS}) AS UTINYINT) AS licence_class
        FROM '{points}' {{where}} GROUP BY ALL"""
    if buckets == 1:
        con.execute(f"COPY ({grouped.replace('{where}', '')} ORDER BY taxon_key, cell) TO '{output}' "
                    "(FORMAT parquet, COMPRESSION zstd)")
    else:
        parts = output.with_name(output.stem + ".parts")
        shutil.rmtree(parts, ignore_errors=True)
        parts.mkdir()
        for bucket in range(buckets):
            con.execute(f"COPY ({grouped.replace('{where}', f'WHERE hash(specieskey) % {buckets} = {bucket}')}) "
                        f"TO '{parts / f'{bucket}.parquet'}' (FORMAT parquet)")
        con.execute(f"COPY (SELECT * FROM '{parts}/*.parquet' ORDER BY taxon_key, cell) TO '{output}' "
                    "(FORMAT parquet, COMPRESSION zstd)")
        shutil.rmtree(parts)
    rows, taxa = con.execute(f"SELECT count(*), count(DISTINCT taxon_key) FROM '{output}'").fetchall()[0]
    return {"rows": rows, "taxa": taxa, "bytes": output.stat().st_size}


def taxon_names(con: duckdb.DuckDBPyConnection, points: str) -> pa.Table:
    """GBIF's accepted species name and kingdom per taxon key in one class's points, for the ARK mapping."""
    return con.sql(f"SELECT CAST(specieskey AS VARCHAR) AS taxon_key, any_value(species) AS species, "
                       f"any_value(kingdom) AS kingdom, "
                       f"CAST(count(*) AS BIGINT) AS records FROM '{points}' GROUP BY 1 ORDER BY 1").to_arrow_table()
