"""Eligible source rows and their unit input hashes (identity note §2.2).

A row source yields the rows the kernel will be given, in one fixed order:
range polygons and points keyed by IUCN SIS ID, basin polygons keyed by
HYBAS_ID. The ingest step records, per row, its attributes and the SHA-256 of
its geometry exactly as the reader returned it. A unit's input hash covers its
sorted rows, so an unchanged species has an unchanged key whatever else an
archive release changed, and the profile's row policy enters only through
which rows exist.

Row eligibility is today's (`spatial_sources`), unchanged: the same exclusion
order for polygons and the same masks for points and basin relationships.
"""

from __future__ import annotations

import hashlib
import struct
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Protocol

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import pyogrio

from ark_pipeline.aggregation.species_lists import SOURCE_BITS
from ark_pipeline.cli.spatial_sources import (
    HYDROBASIN_REGION_CODES,
    _hybas_region_level,
    _iter_zipped_csv_batches,
    _policy_mask,
    all_pair_files,
    exclusion_reason_values,
    hydrobasin_files,
    hydrobasin_records_by_code,
    iter_arrow_batches,
    load_acquisition_manifest,
    resolve_hydrobasin_id_field,
)
from ark_pipeline.spatial.coverage import GeometryCoverageError, SpatialProfile

SPECIES, BASIN = "iucn_sis", "hybas"
NULL = -1
ROWS_SCHEMA = pa.schema([
    ("source", pa.string()), ("layer", pa.string()), ("row", pa.int64()),
    ("namespace", pa.string()), ("source_id", pa.int64()),
    ("presence", pa.int16()), ("origin", pa.int16()), ("seasonal", pa.int16()),
    ("route", pa.uint8()), ("geometry_sha256", pa.binary(32))])
EXCLUDED_SCHEMA = pa.schema([
    ("source", pa.string()), ("layer", pa.string()), ("row", pa.int64()), ("source_id", pa.int64()),
    ("presence", pa.int64()), ("origin", pa.int64()), ("seasonal", pa.int64()), ("decision", pa.string())])
RELATION_SCHEMA = pa.schema([
    ("source_archive", pa.string()), ("hybas_id", pa.int64()), ("iucn_sis_id", pa.int64()),
    ("presence", pa.int16()), ("origin", pa.int16()), ("seasonal", pa.int16())])
MISSING_SCHEMA = pa.schema([("source_archive", pa.string()), ("hybas_id", pa.int64()),
                            ("iucn_sis_id", pa.int64()), ("reason", pa.string())])


def attribute_codes(route: int, presence: np.ndarray, origin: np.ndarray, seasonal: np.ndarray) -> np.ndarray:
    """One uint32 per row: route bit, presence, origin, seasonality; 255 where a value is absent.

    A pure function of the row, so a unit's rows mean the same in every build.
    """
    def byte(values: np.ndarray) -> np.ndarray:
        if np.any((values < NULL) | (values > 254)):
            raise ValueError("Row attributes must fit one byte")
        return np.where(values == NULL, 255, values).astype(np.uint32)

    return (np.uint32(route) << np.uint32(24)) | (byte(presence) << np.uint32(16)) \
        | (byte(origin) << np.uint32(8)) | byte(seasonal)


def code_routes(codes: np.ndarray) -> np.ndarray:
    return (codes >> np.uint32(24)).astype(np.uint8)


def _small(values: list) -> np.ndarray:
    return np.array([NULL if value is None else value for value in values], dtype=np.int16)


@dataclass
class Batch:
    """Eligible rows of one source layer, in source order."""

    source: str
    layer: str
    namespace: str
    route: int
    ids: np.ndarray                       # int64 source IDs
    rows: np.ndarray                      # int64 row within the source, for audit
    presence: np.ndarray                  # int16, NULL where the source has none
    origin: np.ndarray
    seasonal: np.ndarray
    wkb: list[bytes] | None = None        # polygons, as the reader returned them
    points: np.ndarray | None = None      # (n, 2) float64 latitude, longitude

    def geometry_hashes(self) -> list[bytes]:
        if self.wkb is not None:
            return [hashlib.sha256(value).digest() for value in self.wkb]
        return [hashlib.sha256(struct.pack("<dd", latitude, longitude)).digest()
                for latitude, longitude in self.points.tolist()]

    def codes(self) -> np.ndarray:
        return attribute_codes(self.route, self.presence, self.origin, self.seasonal)


class Source(Protocol):
    name: str
    kind: str          # "polygon" (kernel) or "point"
    excluded: list[dict]
    decisions: Counter

    def batches(self) -> Iterator[Batch]: ...


class SampleSource:
    """The benchmark fixture: selected polygons of the stratified sample file."""

    kind = "polygon"

    def __init__(self, path: Path, selected: set[int], batch_rows: int):
        self.name, self.path, self.selected, self.batch_rows = "benchmark-sample", path, selected, batch_rows
        self.excluded: list[dict] = []
        self.decisions: Counter = Counter()

    def batches(self) -> Iterator[Batch]:
        columns = ["sample_id", "logical_name", "source_layer", "source_row", "iucn_sis_id", "presence", "origin",
                   "seasonal", "geometry_wkb"]
        for batch in pq.ParquetFile(self.path).iter_batches(batch_size=self.batch_rows, columns=columns):
            rows = [row for row in batch.to_pylist() if row["sample_id"] in self.selected]
            self.decisions["included"] += len(rows)
            # One layer label per batch keeps the batch homogeneous; the row ID is the sample's.
            if rows:
                yield Batch(self.name, "sample", SPECIES, SOURCE_BITS["polygon"],
                            np.array([row["iucn_sis_id"] for row in rows], dtype=np.int64),
                            np.array([row["sample_id"] for row in rows], dtype=np.int64),
                            _small([row["presence"] for row in rows]), _small([row["origin"] for row in rows]),
                            _small([row["seasonal"] for row in rows]), wkb=[row["geometry_wkb"] for row in rows])


class PolygonArchive:
    """One IUCN range archive, with today's exclusion order."""

    kind = "polygon"

    def __init__(self, record: dict[str, Any], profile: SpatialProfile):
        self.name, self.record, self.profile = record["logical_name"], record, profile
        self.excluded: list[dict] = []
        self.decisions: Counter = Counter()

    def batches(self) -> Iterator[Batch]:
        for layer, geometry_name, fid_name, batch in iter_arrow_batches(
                self.record["resolved_path"], self.profile.geometry_batch_rows):
            columns = {name: batch[name].to_pylist() for name in ("id_no", "presence", "origin", "seasonal")}
            fids, geometries = batch[fid_name].to_pylist(), batch[geometry_name].to_pylist()
            kept = []
            for index in range(batch.num_rows):
                values = {name: column[index] for name, column in columns.items()}
                reason = exclusion_reason_values(values["id_no"], geometries[index], values["presence"],
                                                 values["origin"], self.profile, seasonal=values["seasonal"])
                self.decisions[reason or "included"] += 1
                if reason is None:
                    kept.append(index)
                else:
                    self.excluded.append({"source": self.name, "layer": layer, "row": int(fids[index]),
                                          "source_id": values["id_no"], "presence": values["presence"],
                                          "origin": values["origin"], "seasonal": values["seasonal"],
                                          "decision": reason})
            if kept:
                yield Batch(self.name, layer, SPECIES, SOURCE_BITS["polygon"],
                            np.array([columns["id_no"][index] for index in kept], dtype=np.int64),
                            np.array([fids[index] for index in kept], dtype=np.int64),
                            *(_small([columns[name][index] for index in kept])
                              for name in ("presence", "origin", "seasonal")),
                            wkb=[geometries[index] for index in kept])


class PointArchive:
    """One IUCN point table: each eligible point is the cell containing it."""

    kind = "point"

    def __init__(self, record: dict[str, Any], profile: SpatialProfile):
        self.name, self.record, self.profile = record["logical_name"], record, profile
        self.excluded: list[dict] = []
        self.decisions: Counter = Counter()

    def batches(self) -> Iterator[Batch]:
        seen: Counter = Counter()
        for member, batch in _iter_zipped_csv_batches(
                self.record, ["id_no", "presence", "origin", "seasonal", "dec_lat", "dec_long"],
                max(self.profile.geometry_batch_rows * 64, 8192)):
            latitude, longitude = batch["dec_lat"], batch["dec_long"]
            mask, decisions = _policy_mask(batch, self.profile, [
                ("null_iucn_sis_id", pc.is_valid(batch["id_no"])),
                ("null_coordinate", pc.and_(pc.is_valid(latitude), pc.is_valid(longitude))),
                ("coordinate_out_of_range", pc.and_(
                    pc.and_(pc.greater_equal(latitude, -90), pc.less_equal(latitude, 90)),
                    pc.and_(pc.greater_equal(longitude, -180), pc.less_equal(longitude, 180))))])
            self.decisions.update(decisions)
            keep = np.flatnonzero(np.asarray(mask, dtype=bool))
            first = seen[member]
            seen[member] += batch.num_rows
            if len(keep):
                included = batch.take(pa.array(keep))
                yield Batch(self.name, member, SPECIES, SOURCE_BITS["point"],
                            included["id_no"].to_numpy(zero_copy_only=False).astype(np.int64),
                            keep.astype(np.int64) + first,
                            *(_small(included[name].to_pylist()) for name in ("presence", "origin", "seasonal")),
                            points=np.column_stack([included["dec_lat"].to_numpy(zero_copy_only=False),
                                                    included["dec_long"].to_numpy(zero_copy_only=False)]))


def basin_relations(records: list[dict[str, Any]], profile: SpatialProfile) -> tuple[pa.Table, dict[str, Counter]]:
    """Distinct eligible species-to-basin relationships of every relation archive, sorted."""
    tables, decisions = [], {}
    for record in records:
        archive = Path(record["logical_name"]).stem
        decisions[record["logical_name"]] = Counter()
        for _, batch in _iter_zipped_csv_batches(record, ["hybas_id", "id_no", "presence", "origin", "seasonal"],
                                                 max(profile.geometry_batch_rows * 128, 16384)):
            mask, found = _policy_mask(batch, profile, [
                ("null_iucn_sis_id", pc.is_valid(batch["id_no"])),
                ("null_hybas_id", pc.and_(pc.is_valid(batch["hybas_id"]), pc.greater(batch["hybas_id"], 0)))])
            decisions[record["logical_name"]].update(found)
            included = batch.filter(mask)
            tables.append(pa.table({
                "source_archive": pa.repeat(pa.scalar(archive), included.num_rows),
                "hybas_id": included["hybas_id"], "iucn_sis_id": included["id_no"],
                **{name: included[name].cast(pa.int16()) for name in ("presence", "origin", "seasonal")}},
                schema=RELATION_SCHEMA))
    if not tables:
        return RELATION_SCHEMA.empty_table(), decisions
    table = pa.concat_tables(tables).group_by(RELATION_SCHEMA.names, use_threads=False).aggregate([])
    return table.select(RELATION_SCHEMA.names).sort_by([(name, "ascending") for name in RELATION_SCHEMA.names]), decisions


class BasinGeometries:
    """Referenced HydroBASINS polygons, each covered once.

    Sources are resolved as today: lake layers first, the standard layer as
    fallback, IUCN's island layer for its own ID range. `missing` holds the
    referenced IDs no acquired layer has; whether that is an error is the
    profile's `missing_geometry_policy`.
    """

    kind = "polygon"

    def __init__(self, records: list[dict[str, Any]], requested: list[int], profile: SpatialProfile):
        self.name, self.profile = "hydrobasins", profile
        self.excluded: list[dict] = []
        self.decisions: Counter = Counter()
        by_region_level: dict[tuple[int, int], set[int]] = {}
        for hybas_id in requested:
            by_region_level.setdefault(_hybas_region_level(hybas_id), set()).add(hybas_id)
        by_code = hydrobasin_records_by_code(records)
        required = {HYDROBASIN_REGION_CODES[region] if region else "islands" for region, _ in by_region_level}
        absent = sorted(code for code in required if not by_code.get(code))
        if absent:
            raise ValueError("missing HydroBASINS regions: " + ", ".join(absent))
        unresolved = set(requested)
        self.plan: list[tuple[Path, str, str, np.ndarray]] = []
        for (region, level), wanted in sorted(by_region_level.items()):
            code = HYDROBASIN_REGION_CODES[region] if region else "islands"
            for record in by_code[code]:
                remaining = wanted & unresolved
                if not remaining:
                    break
                prefix = "hybas_lake" if "hybas_lake_" in record["logical_name"].lower() else "hybas"
                layer = Path(record["logical_name"]).stem if not region else f"{prefix}_{code}_lev{level:02d}_v1c"
                path = record["resolved_path"]
                id_column = resolve_hydrobasin_id_field(pyogrio.read_info(path, layer=layer)["fields"], layer=layer)
                metadata, identifiers = pyogrio.read_arrow(path, layer=layer, columns=[id_column],
                                                           read_geometry=False, return_fids=True)
                selected = pc.is_in(identifiers[id_column],
                                    value_set=pa.array(sorted(remaining), type=identifiers[id_column].type))
                matched = identifiers[id_column].filter(selected).to_pylist()
                if len(matched) != len(set(matched)):
                    raise ValueError(f"{layer}: duplicate HYBAS_ID values in geometry source")
                unresolved.difference_update(matched)
                fids = identifiers[metadata["fid_column"]].filter(selected).to_numpy(zero_copy_only=False)
                if len(fids):
                    self.plan.append((path, layer, id_column, fids))
        self.missing = sorted(unresolved)
        partial = profile.raw.get("hydrobasin_coverage", {}).get("missing_geometry_policy", "error") == "exclude-with-audit"
        if self.missing and not partial:
            sample = ", ".join(map(str, self.missing[:10]))
            raise ValueError(f"{len(self.missing)} referenced HYBAS_ID values are absent from acquired basin "
                             f"geometries; sample: {sample}. Reconcile inputs before running H3 coverage.")

    def batches(self) -> Iterator[Batch]:
        size = self.profile.geometry_batch_rows
        for path, layer, id_column, fids in self.plan:
            for start in range(0, len(fids), size):
                _, table = pyogrio.read_arrow(path, layer=layer, columns=[id_column], fids=fids[start:start + size],
                                              return_fids=False)
                ids = table[id_column].to_numpy(zero_copy_only=False).astype(np.int64)
                wkb = table["wkb_geometry"].to_pylist()
                if None in wkb:
                    # The selected layer wins even when its geometry is unusable; never fall back.
                    raise GeometryCoverageError(f"{layer}: HYBAS_ID {ids[wkb.index(None)]} has no geometry")
                absent = np.full(len(ids), NULL, dtype=np.int16)
                self.decisions["included"] += len(ids)
                yield Batch(self.name, layer, BASIN, SOURCE_BITS["hydrobasin"], ids, fids[start:start + size].astype(np.int64),
                            absent, absent, absent, wkb=wkb)


def missing_relationships(relations: pa.Table, missing: list[int]) -> pa.Table:
    """Today's omission table: every relationship whose basin has no geometry."""
    omitted = relations.filter(pc.is_in(relations["hybas_id"], value_set=pa.array(missing, pa.int64())))
    pairs = omitted.select(["source_archive", "hybas_id", "iucn_sis_id"]).group_by(
        ["source_archive", "hybas_id", "iucn_sis_id"], use_threads=False).aggregate([])
    pairs = pairs.sort_by([(name, "ascending") for name in ("source_archive", "hybas_id", "iucn_sis_id")])
    return pairs.append_column("reason", pa.repeat(pa.scalar("missing_geometry"), len(pairs))).cast(MISSING_SCHEMA)


@dataclass
class Inputs:
    """Everything coverage reads: row sources in scan order and the basin relationships."""

    sources: list[Source]
    relations: pa.Table | None = None
    missing: pa.Table | None = None
    relation_decisions: dict[str, Counter] | None = None


def production_inputs(data_root: Path, profile: SpatialProfile) -> Inputs:
    """The registered IUCN ranges, points and basin relationships of a data root.

    Points come first: a species with both points and polygons then waits for
    its polygons holding only a few point cells.
    """
    manifest = load_acquisition_manifest(data_root)
    records = all_pair_files(data_root, manifest)
    sources: list[Source] = [PointArchive(record, profile) for record in records if record["format"] == "point"]
    sources += [PolygonArchive(record, profile) for record in records if record["format"] == "polygon"]
    relation_records = [record for record in records if record["format"] == "hydrobasin"]
    if not relation_records:
        return Inputs(sources)
    relations, decisions = basin_relations(relation_records, profile)
    requested = sorted(set(relations["hybas_id"].to_pylist()))
    if not requested:
        raise ValueError("eligible HydroBASINS relationship tables contain no basin IDs")
    basins = BasinGeometries(hydrobasin_files(data_root, manifest), requested, profile)
    return Inputs([*sources, basins], relations, missing_relationships(relations, basins.missing), decisions)


def ingest(inputs: Inputs, output: Path) -> dict:
    """Scan every source once; write `rows.parquet`, `excluded.parquet` and the basin tables."""
    sources = inputs.sources
    output.mkdir(parents=True, exist_ok=True)
    counts: dict[str, Any] = {"rows": 0, "decisions": {}}
    for name, table in (("basin_species", inputs.relations), ("missing_relationships", inputs.missing)):
        (output / f"{name}.parquet").unlink(missing_ok=True)
        if table is not None:
            pq.write_table(table, output / f"{name}.parquet", compression="zstd")
            counts[name] = len(table)
    for name, found in (inputs.relation_decisions or {}).items():
        counts["decisions"][name] = dict(sorted(found.items()))
    with pq.ParquetWriter(output / "rows.parquet.tmp", ROWS_SCHEMA, compression="zstd") as writer:
        for source in sources:
            for batch in source.batches():
                size = len(batch.ids)
                writer.write_table(pa.table({
                    "source": pa.repeat(pa.scalar(batch.source), size), "layer": pa.repeat(pa.scalar(batch.layer), size),
                    "row": batch.rows, "namespace": pa.repeat(pa.scalar(batch.namespace), size),
                    "source_id": batch.ids, "presence": batch.presence, "origin": batch.origin,
                    "seasonal": batch.seasonal, "route": np.full(size, batch.route, dtype=np.uint8),
                    "geometry_sha256": pa.array(batch.geometry_hashes(), pa.binary(32))}, schema=ROWS_SCHEMA))
                counts["rows"] += size
            counts["decisions"][source.name] = dict(sorted(source.decisions.items()))
    (output / "rows.parquet.tmp").replace(output / "rows.parquet")
    excluded = [row for source in sources for row in source.excluded]
    pq.write_table(pa.Table.from_pylist(excluded, schema=EXCLUDED_SCHEMA), output / "excluded.parquet",
                   compression="zstd")
    counts["excluded"] = len(excluded)
    return counts


_RECORD = np.dtype([("presence", "<i2"), ("origin", "<i2"), ("seasonal", "<i2"), ("route", "u1"),
                    ("geometry", np.uint8, 32)])


def unit_inputs(rows: pa.Table) -> dict[str, tuple[str, int]]:
    """Unit ID → (input hash, row count). The hash covers the unit's sorted rows."""
    keys = ["namespace", "source_id", "presence", "origin", "seasonal", "route", "geometry_sha256"]
    ordered = rows.select(keys).sort_by([(name, "ascending") for name in keys])
    records = np.empty(len(ordered), dtype=_RECORD)
    for name in ("presence", "origin", "seasonal", "route"):
        records[name] = ordered[name].to_numpy()
    geometry = ordered["geometry_sha256"].combine_chunks()
    records["geometry"] = np.frombuffer(geometry.buffers()[1], dtype=np.uint8,
                                        count=32 * len(ordered), offset=32 * geometry.offset).reshape(-1, 32)
    namespaces, ids = ordered["namespace"].to_pylist(), ordered["source_id"].to_numpy()
    result: dict[str, tuple[str, int]] = {}
    start = 0
    for stop in range(1, len(ordered) + 1):
        if stop == len(ordered) or ids[stop] != ids[start] or namespaces[stop] != namespaces[start]:
            hasher = hashlib.sha256(b"cover-rows-v1")
            hasher.update(records[start:stop].tobytes())
            result[f"{namespaces[start]}:{int(ids[start])}"] = (hasher.hexdigest(), stop - start)
            start = stop
    return result
