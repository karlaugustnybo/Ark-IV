"""Range denominators, stewardship and rarity sums as matrix operations.

Writes the same files, columns and row order as
`builders.spatial_analytics.build_spatial_analytics`, so the two can be compared
file by file. Integer columns are exactly equal. Float sums are accumulated in
one fixed order (cell order within a work unit, then unit order), which differs
from the SQL engine's order in the last bits; the equality gate therefore
compares float columns with a stated relative tolerance.

Species classification stays SQL: it is tabular work over ~10⁵ rows.

Resolution-7 rarity sums have billions of rows, so they are the one output
written as a directory, `rarity_sums_res7/base_<n>.parquet`: each worker
encodes and writes its own partition, one row group per work unit. Rows are in
the SQL builder's order within a partition, and partitions in base-cell order.
"""

from __future__ import annotations

import shutil
import time
from dataclasses import dataclass
from pathlib import Path

import duckdb
import h3ronpy
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from scipy import sparse

from ark_pipeline.aggregation.species_lists import SOURCE_BITS, sql_path
from ark_pipeline.builders.spatial_analytics import classify_rarity_species
from ark_pipeline.matrix import cells as h3
from ark_pipeline.matrix import ops
from ark_pipeline.matrix.incidence import (
    Block,
    partition_base,
    read_block,
    read_dimension,
    unit_tasks,
)
from ark_pipeline.matrix.parallel import ordered_map
from ark_pipeline.matrix.zones import read_zones

DENOMINATOR = "global-res7-distinct-mapped-cells-v1"
_LABELS = ("spatial_profile", "membership_generation", "coverage_status", "denominator")


@dataclass(frozen=True)
class Zones:
    """Every framework's zones in one index space, ordered by (framework, code)."""

    roots: dict[str, Path]          # framework -> directory of base_<n>.parquet and zones.parquet
    offsets: dict[str, int]
    frameworks: np.ndarray          # per global zone index
    codes: np.ndarray

    @classmethod
    def load(cls, roots: dict[str, Path]) -> Zones:
        offsets, frameworks, codes = {}, [], []
        for name in sorted(roots):
            offsets[name] = len(codes)
            own = pq.read_table(roots[name] / "zones.parquet").column("code").to_pylist()
            if own != sorted(own):
                raise ValueError(f"Zone dimension is not sorted: {name}")
            frameworks += [name] * len(own)
            codes += own
        return cls(roots, offsets, np.array(frameworks, dtype=object), np.array(codes, dtype=object))

    def memberships(self, base: int, block: Block) -> tuple[np.ndarray, np.ndarray]:
        found = [read_zones(self.roots[name] / f"base_{base}.parquet", int(block.cells[0]), int(block.cells[-1]))
                 for name in sorted(self.roots)]
        return (np.concatenate([cells for cells, _ in found]),
                np.concatenate([zones.astype(np.int64) + self.offsets[name]
                                for name, (_, zones) in zip(sorted(self.roots), found, strict=True)]))


@dataclass
class _State:
    species_count: int
    zones: Zones | None = None
    buckets: sparse.csr_array | None = None    # species × 2B: rarity columns, then point-only columns
    scored: np.ndarray | None = None           # per species: weight / N, NaN when unscored
    bucket_names: tuple = ()                   # per label column: (dictionary, index per bucket)
    labels: dict | None = None
    fine_sums: Path | None = None              # directory for rarity_sums_res7 partitions


_state: _State | None = None


def _initialize(state: _State) -> None:
    global _state
    _state = state


def _areas(cells: np.ndarray) -> np.ndarray:
    return np.asarray(h3ronpy.cells_area_km2(pa.array(cells, pa.uint64())))


def _denominators(task: tuple[Path, int]) -> dict:
    """Pass 1 for one unit: Aᵀ·1, Aᵀ·area, support, and Z·A where zones exist."""
    assert _state is not None
    path, unit = task
    block = read_block(path, unit)
    count = _state.species_count
    areas = _areas(block.cells)
    counts = ops.species_counts(block, count)
    present = np.flatnonzero(counts)
    result = {"cells": len(block.cells), "nonzeros": len(block.species), "species": present,
              "counts": counts[present], "areas": ops.species_totals(block, count, areas)[present],
              "support": ops.species_support(block, count)[present]}
    if _state.zones is not None:
        zone_cells, zone_ids = _state.zones.memberships(partition_base(path), block)
        by_zone = ops.zone_matrix(block, zone_cells, zone_ids, len(_state.zones.codes))
        result["zone_cells"] = ops.zone_species(block, by_zone, count)
        result["zone_areas"] = ops.zone_species(block, by_zone, count, areas)
    return result


def _cell_sums(block: Block) -> dict:
    """Pass 2 for one unit: A·S per cell and its resolution-3 sums, as output columns."""
    assert _state is not None
    incidence = block.matrix(_state.species_count)
    parents = h3.parent(block.cells, 3)
    starts = np.flatnonzero(np.concatenate(([True], parents[1:] != parents[:-1])))
    result: dict = {}
    if _state.buckets is not None:
        half = _state.buckets.shape[1] // 2
        dense = (incidence @ _state.buckets).toarray()
        for name, cells, values in (("fine", block.cells, dense),
                                    ("coarse", parents[starts], np.add.reduceat(dense, starts, axis=0))):
            rows, columns = np.nonzero((values[:, :half] != 0) | (values[:, half:] != 0))
            result[name] = (cells[rows], columns, values[rows, columns], values[rows, columns + half])
    if _state.scored is not None:
        known = ~np.isnan(_state.scored)
        rarity = incidence @ np.where(known, _state.scored, 0.0)
        scored = np.rint(incidence @ known.astype(np.float64)).astype(np.int64)
        total = block.row_lengths
        coarse_scored = np.add.reduceat(scored, starts)
        result["weighted_fine"] = (block.cells, rarity, scored, total - scored)
        result["weighted_coarse"] = (parents[starts], np.add.reduceat(rarity, starts),
                                     coarse_scored, np.add.reduceat(total, starts) - coarse_scored)
    return result


def _partition_sums(path: Path) -> dict:
    """Pass 2 for one partition: write its resolution-7 rarity sums, return the small outputs.

    The billions of fine rarity rows never leave the worker; only resolution-3
    sums and the one-row-per-cell weighted sums go back to the coordinator.
    """
    assert _state is not None
    file = pq.ParquetFile(path)
    writer = _Writer(_state.fine_sums / path.name) if _state.fine_sums is not None else None
    parts: dict[str, list] = {}
    seconds, rows = [], 0
    for unit in range(file.num_row_groups):
        started = time.perf_counter()
        sums = _cell_sums(read_block(path, unit, file))
        fine = sums.pop("fine", None)
        if writer is not None and fine is not None and len(fine[0]):
            writer.write(_rarity_table(fine, _state.bucket_names, _state.labels))
            rows += len(fine[0])
        for key, columns in sums.items():
            parts.setdefault(key, []).append(columns)
        seconds.append(time.perf_counter() - started)
    if writer is not None:
        writer.close()
    return {"seconds": seconds, "fine_rows": rows,
            **{key: tuple(np.concatenate(column) for column in zip(*found, strict=True))
               for key, found in parts.items()}}


def _constant(value: str, rows: int) -> pa.DictionaryArray:
    return pa.DictionaryArray.from_arrays(pa.array(np.zeros(rows, dtype=np.int8)), pa.array([value], pa.string()))


def _labelled(columns: list[tuple[str, pa.Array]], labels: dict[str, str]) -> pa.Table:
    """Like `_with_labels`, with constant labels dictionary-encoded for large outputs."""
    rows = len(columns[0][1])
    columns = [*columns, *[(name, _constant(labels[name], rows)) for name in _LABELS]]
    return pa.table([array for _, array in columns], names=[name for name, _ in columns])


def _rarity_table(part: tuple, bucket_names: tuple, labels: dict[str, str]) -> pa.Table:
    cells, columns, rarity, point_only = part
    return _labelled([
        ("h3_index", pa.array(cells, pa.uint64())),
        *[(name, pa.DictionaryArray.from_arrays(pa.array(index[columns]), dictionary))
          for name, (dictionary, index) in zip(("system", "threat", "dna"), bucket_names, strict=True)],
        ("rarity", pa.array(rarity)), ("point_only_rarity", pa.array(point_only))], labels)


def _with_labels(columns: list[tuple[str, pa.Array]], labels: dict[str, str]) -> pa.Table:
    rows = len(columns[0][1])
    columns = [*columns, *[(name, pa.repeat(pa.scalar(labels[name], pa.string()), rows)) for name in _LABELS]]
    return pa.table([array for _, array in columns], names=[name for name, _ in columns])


def _sum_in_order(parts: list[sparse.csr_array]) -> sparse.csr_array:
    total = parts[0]
    for part in parts[1:]:
        total = total + part
    total = total.tocsr()
    total.sort_indices()
    return total


class _Writer:
    """Parquet writer whose schema comes from the first table; keeps an atomic rename.

    Label columns arrive dictionary-encoded and are stored as plain Parquet
    strings (`store_schema=False`), so readers see the SQL builder's types.
    Only the cell column keeps statistics: they prune reads by cell.
    """

    def __init__(self, path: Path):
        self.path, self.writer = path, None

    def write(self, table: pa.Table) -> None:
        if self.writer is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.writer = pq.ParquetWriter(self.path.with_name(self.path.name + ".tmp"), table.schema,
                                           compression="zstd", store_schema=False,
                                           write_statistics=["h3_index"])
        if len(table):
            self.writer.write_table(table, row_group_size=len(table))

    def close(self) -> None:
        if self.writer is not None:
            self.writer.close()
            self.path.with_name(self.path.name + ".tmp").replace(self.path)


def build(matrix_root: Path, output: Path, *, profile: str, membership_generation: str, coverage_status: str,
          zone_roots: dict[str, Path] | None = None, weights: Path | None = None, omissions: Path | None = None,
          species: tuple[Path, Path] | None = None, workers: int = 1, spans=None) -> dict:
    """Compute every analytical output from the matrix at `matrix_root`.

    `spans` is an optional `graph.profiling.Profile`; phases and per-unit
    timings are recorded on it. Results never depend on `workers`.
    """
    if coverage_status not in ("complete", "partial", "unknown") or not profile or not membership_generation:
        raise ValueError("Require explicit profile, generation and coverage status")
    tasks = unit_tasks(matrix_root)
    if not tasks:
        raise ValueError("No matrix partitions")
    output.mkdir(parents=True, exist_ok=True)
    dimension = read_dimension(matrix_root / "species.parquet")
    count = len(dimension)
    labels = {"spatial_profile": profile, "membership_generation": membership_generation,
              "coverage_status": coverage_status, "denominator": DENOMINATOR}
    zones = Zones.load(zone_roots) if zone_roots else None
    span = spans.span if spans is not None else _no_span
    record = spans.unit if spans is not None else (lambda *args, **counts: None)

    cell_counts = np.zeros(count, dtype=np.int64)
    areas = np.zeros(count, dtype=np.float64)
    support = np.zeros(count, dtype=np.uint8)
    zone_parts: dict[str, list] = {"zone_cells": [], "zone_areas": []}
    partition_parts: dict[str, list] = {"zone_cells": [], "zone_areas": []}
    totals = {"cells": 0, "nonzeros": 0}
    with span("denominators", units=len(tasks)) as node:
        current = None
        for (path, unit), part, seconds in ordered_map(_denominators, tasks, workers, initializer=_initialize,
                                                       initargs=(_State(count, zones),), window=4):
            record(f"{path.stem}:{unit}", seconds, nonzeros=part["nonzeros"])
            if zones is not None and current is not None and path != current:
                for name in zone_parts:
                    zone_parts[name].append(_sum_in_order(partition_parts[name]))
                    partition_parts[name] = []
            current = path
            cell_counts[part["species"]] += part["counts"]
            areas[part["species"]] += part["areas"]
            support[part["species"]] |= part["support"]
            totals["cells"] += part["cells"]
            totals["nonzeros"] += part["nonzeros"]
            for name in partition_parts:
                if zones is not None:
                    partition_parts[name].append(part[name])
        if zones is not None:
            for name in zone_parts:
                zone_parts[name].append(_sum_in_order(partition_parts[name]))
        node.update(totals)
    mapped = np.flatnonzero(cell_counts)
    if totals["nonzeros"] != int(cell_counts.sum()):
        raise ValueError("Species cell counts do not reconcile with matrix nonzeros")

    with duckdb.connect() as connection, span("species ranges", species=len(mapped)):
        ids = dimension[mapped]
        missing = pa.nulls(len(mapped), pa.int64())
        affected = pa.nulls(len(mapped), pa.bool_())
        if omissions:
            # Preserve affected species even when none of their basins were mapped.
            omitted_path = output / "omitted_species.parquet"
            connection.execute(f"""COPY (SELECT iucn_sis_id::BIGINT AS iucn_sis_id,
                count(DISTINCT hybas_id)::BIGINT AS missing_basin_relationships
                FROM read_parquet({sql_path(omissions)})
                WHERE reason='missing_geometry' GROUP BY 1 ORDER BY 1)
                TO {sql_path(omitted_path)} (FORMAT PARQUET, COMPRESSION ZSTD)""")
            omitted = pq.read_table(omitted_path)
            omitted_ids = omitted.column(0).to_numpy()
            position = np.searchsorted(omitted_ids, ids)
            found = position < len(omitted_ids)
            found[found] = omitted_ids[position[found]] == ids[found]
            relationships = np.zeros(len(ids), dtype=np.int64)
            relationships[found] = omitted.column(1).to_numpy()[position[found]]
            missing, affected = pa.array(relationships), pa.array(found)
        # Point-only: no polygon or basin supplied any mapped cell, only point
        # ranges or occurrence records, whose cell counts understate a range.
        # An unknown route leaves the flag unknown rather than false.
        mask = support[mapped]
        unknown = (mask & SOURCE_BITS["unknown"]) != 0
        point_only = pa.array((mask & (SOURCE_BITS["polygon"] | SOURCE_BITS["hydrobasin"])) == 0, mask=unknown)
        table = _with_labels([("iucn_sis_id", pa.array(ids)), ("global_cell_count", pa.array(cell_counts[mapped])),
                              ("global_mapped_area_km2", pa.array(areas[mapped]))], labels)
        for name, array in (("missing_basin_relationships", missing), ("affected_by_missing_basins", affected),
                            ("point_only", point_only)):
            table = table.append_column(name, array)
        ranges = output / "species_ranges.parquet"
        pq.write_table(table, ranges, compression="zstd")
    result = {"species": len(mapped), "range_bytes": ranges.stat().st_size,
              "membership_strategy": "matrix", "coverage_status": coverage_status,
              "spatial_profile": profile, "membership_generation": membership_generation, **totals}

    if zones is not None:
        with span("stewardship") as node:
            local_cells, local_areas = (_sum_in_order(zone_parts[name]) for name in ("zone_cells", "zone_areas"))
            if not (np.array_equal(local_cells.indptr, local_areas.indptr)
                    and np.array_equal(local_cells.indices, local_areas.indices)):
                raise ValueError("Stewardship counts and areas disagree on which pairs exist")
            rows = np.repeat(np.arange(count), np.diff(local_cells.indptr))
            jurisdiction_cells = np.rint(local_cells.data).astype(np.int64)
            stewardship = pa.table({
                "iucn_sis_id": dimension[rows], "framework": pa.array(zones.frameworks[local_cells.indices], pa.string()),
                "code": pa.array(zones.codes[local_cells.indices], pa.string()),
                "jurisdiction_cells": jurisdiction_cells,
                "mapped_cell_fraction": jurisdiction_cells / cell_counts[rows],
                "mapped_area_fraction": local_areas.data / areas[rows],
                "global_cell_count": cell_counts[rows],
                **{name: pa.repeat(pa.scalar(labels[name], pa.string()), len(rows))
                   for name in ("coverage_status", "spatial_profile", "membership_generation")}})
            if len(rows) and int(jurisdiction_cells.max()) > int(cell_counts.max()):
                raise ValueError("A jurisdiction holds more cells than a species' global range")
            pq.write_table(stewardship, output / "stewardship.parquet", compression="zstd")
            node["jurisdiction_species"] = len(rows)

    state = _State(count)
    bucket_labels: list[tuple[str, str, str]] = []
    if weights:
        table = pq.read_table(weights, columns=["iucn_sis_id", "weight"])
        weight_ids = table.column(0).to_numpy()
        values = table.column(1).to_numpy(zero_copy_only=False).astype(np.float64)
        if len(np.unique(weight_ids)) != len(weight_ids):
            raise ValueError("Duplicate species weights")
        given = ~np.asarray(table.column(1).is_null())
        if not np.all(np.isfinite(values[given])) or np.any(values[given] < 0):
            raise ValueError("Weights must be finite and nonnegative")
        state.scored = np.full(count, np.nan)
        position = np.searchsorted(dimension, weight_ids[given])
        inside = position < count
        inside[inside] = dimension[position[inside]] == weight_ids[given][inside]
        scored = position[inside]
        state.scored[scored] = values[given][inside] / np.where(cell_counts[scored] > 0, cell_counts[scored], 1)
    if species:
        with duckdb.connect() as connection:
            classify_rarity_species(connection, ranges, *species)
            classified = connection.sql(
                "SELECT iucn_sis_id, system, threat, dna, share, point_only FROM rarity_species").to_arrow_table()
        result["rarity_species"] = len(np.unique(classified.column(0).to_numpy()))
        # Each (species, system) row spreads one unit over its cells, so every
        # resolution's rarity plus point-only rarity must total this count.
        result["rarity_units"] = len(classified)
        triples = list(zip(*(classified.column(name).to_pylist() for name in ("system", "threat", "dna")), strict=True))
        bucket_labels = sorted(set(triples))
        index = {triple: position for position, triple in enumerate(bucket_labels)}
        columns = np.array([index[triple] for triple in triples], dtype=np.int64)
        columns += len(bucket_labels) * classified.column("point_only").to_numpy(zero_copy_only=False).astype(np.int64)
        rows = np.searchsorted(dimension, classified.column(0).to_numpy())
        state.buckets = sparse.csr_array((classified.column("share").to_numpy(), (rows, columns)),
                                         shape=(count, 2 * len(bucket_labels)))
        state.buckets.sum_duplicates()
    if state.buckets is None and state.scored is None:
        return result

    state.labels = labels
    fine_sums = output / "rarity_sums_res7"
    shutil.rmtree(fine_sums, ignore_errors=True)   # no partition of an earlier build may survive
    if state.buckets is not None:
        names = np.array(bucket_labels, dtype=object).reshape(-1, 3)
        found = [np.unique(names[:, position], return_inverse=True) for position in range(3)]
        state.bucket_names = tuple((pa.array(values.tolist(), pa.string()), index.astype(np.int8))
                                   for values, index in found)
        state.fine_sums = fine_sums
        fine_sums.mkdir()
    writers = {key: _Writer(output / filename) for key, filename in (
        ("coarse", "rarity_sums_res3.parquet"),
        ("weighted_fine", "range_rarity_res7.parquet"), ("weighted_coarse", "range_rarity_res3.parquet"))}
    partitions = list(dict.fromkeys(path for path, _ in tasks))
    with span("cell sums", units=len(tasks)) as node:
        fine_rows = 0
        # Partitions are uneven and their returned sums small, so keep a wide window.
        for path, part, _ in ordered_map(_partition_sums, partitions, workers, initializer=_initialize,
                                         initargs=(state,), window=4):
            for unit, seconds in enumerate(part["seconds"]):
                record(f"{path.stem}:{unit}", seconds)
            fine_rows += part["fine_rows"]
            if "coarse" in part and len(part["coarse"][0]):
                writers["coarse"].write(_rarity_table(part["coarse"], state.bucket_names, labels))
            for key, suffix in (("weighted_fine", "species"), ("weighted_coarse", "memberships")):
                if key in part:
                    cells, rarity, scored, unscored = part[key]
                    writers[key].write(_labelled([
                        ("h3_index", pa.array(cells, pa.uint64())),
                        # No scored species means no sum, not a zero score.
                        ("range_rarity", pa.array(rarity, mask=scored == 0)),
                        (f"scored_{suffix}", pa.array(scored)), (f"unscored_{suffix}", pa.array(unscored))], labels))
        node["rarity_rows"] = fine_rows
    for writer in writers.values():
        writer.close()
    if state.buckets is not None:
        result["rarity_rows"] = fine_rows
    return result


def write_jurisdictions(zone_roots: dict[str, Path], path: Path) -> int:
    """`Z` in today's (h3_index, framework, code) form, for consumers that still read it."""
    schema = pa.schema([("h3_index", pa.uint64()), ("framework", pa.string()), ("code", pa.string())])
    rows = 0
    with pq.ParquetWriter(path, schema, compression="zstd") as writer:
        for name in sorted(zone_roots):
            codes = np.array(pq.read_table(zone_roots[name] / "zones.parquet").column("code").to_pylist(), dtype=object)
            for part in sorted(zone_roots[name].glob("base_*.parquet"), key=partition_base):
                table = pq.read_table(part)
                writer.write_table(pa.table([table.column("cell"), pa.repeat(pa.scalar(name), len(table)),
                                             pa.array(codes[table.column("zone").to_numpy()], pa.string())],
                                            schema=schema))
                rows += len(table)
    return rows


class _no_span:
    """Stand-in when no profile is attached."""

    def __init__(self, *args, **counts):
        self.node: dict = {}

    def __enter__(self) -> dict:
        return self.node

    def __exit__(self, *error) -> None:
        return None
