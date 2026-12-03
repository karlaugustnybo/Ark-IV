"""Per-cell expected phylogenetic gap for the map's default score.

For a cell `c` and ecosystem system `y`:

    gap(c, y)    = Σ_s A[c,s] · in_y(s) · p(cat_s) · share_s
    gap_rr(c, y) = Σ_s A[c,s] · in_y(s) · p(cat_s) · share_s / cells_s

`share_s` is the species' fair-share upper-bound gap (`gap_share_upper_myr`):
unsequenced branch length split evenly between the species below each branch,
so summing it over the species in a cell never counts one branch twice.
`p` is the EDGE2 extinction probability of the species' Red List category.
`cells_s` is the species' global count of mapped resolution-7 cells from the
same dataset's range analytics. Range rarity leaves out point-only species,
whose cell counts understate their ranges, and species without a count.
Species without a fair share (no safe tree placement) add nothing; missing
evidence is not zero evidence, so the map never presents such cells as
"no gap", it presents them as the gap of their scored species.

Resolution 3 uses the species *union* over child cells (`ops.coarsen`), as the
count metrics do, so a species adds its share once per coarse cell.

Outputs, under one generation directory:
  res7/base_<n>.parquet  h3_index plus `gap__<system>`, `gap_rr__<system>`
  res3.arrow             the same columns at resolution 3, for the coarse view
  gap.json               score domains and counts; the backend merges it into
                         map metadata
Values are float32: they only colour cells, and float32 keeps 7 significant
digits, far finer than any colour class.
"""

from __future__ import annotations

import json
from pathlib import Path

import h3ronpy
import numpy as np
import pyarrow as pa
import pyarrow.feather as feather
import pyarrow.parquet as pq

from ark_pipeline.aggregation.metrics import METRIC_NAMES
from ark_pipeline.graph.identity import file_sha256
from ark_pipeline.matrix import ops
from ark_pipeline.matrix.incidence import (
    partition_base,
    read_block,
    read_dimension,
    unit_tasks,
    units,
)
from ark_pipeline.matrix.metrics import metric_flags
from ark_pipeline.matrix.parallel import ordered_map

SYSTEMS = ("all", "terrestrial", "freshwater", "marine")
MEASURES = ("gap", "gap_rr")
COLUMNS = tuple(f"{measure}__{system}" for measure in MEASURES for system in SYSTEMS)
SCHEMA = pa.schema([("h3_index", pa.string()), *((name, pa.float32()) for name in COLUMNS)])
# EDGE2 extinction probabilities per Red List category (Gumbs et al. 2023);
# the species table uses the same values (`backend.store.EXTINCTION_PROBABILITY`).
EXTINCTION_PROBABILITY = {"CR": 0.969488, "EN": 0.487548, "VU": 0.237338, "NT": 0.126919,
                          "DD": 0.232426, "LC": 0.05631}

# Peak physical footprint of one unit: a worker's baseline plus, per entry,
# the unit as read; per-parent temporaries are bounded by `parent_slices`.
# Measured on the production matrix: the 46-million-entry unit of base cell
# 52 adds ~1.1 GB, and one in-process worker peaks at 3.1 GB in total.
WORKER_BYTES = 150 * 2**20
UNIT_BYTES_PER_ENTRY = 24

_weights: np.ndarray | None = None


def species_weights(dimension: np.ndarray, species: Path, systems: Path, priorities: Path,
                    ranges: Path) -> tuple[np.ndarray, dict]:
    """Species × (gap columns, then one species-count column per system).

    The counts give the species-normalized domains without a second pass.
    """
    flags, unknown = metric_flags(dimension, species, systems)
    members = np.column_stack([flags[:, [METRIC_NAMES.index(f"total_species__{system}")]].toarray()[:, 0]
                               for system in SYSTEMS])
    table = pq.read_table(priorities, columns=["iucn_sis_id", "redlist_category", "gap_share_upper_myr"])
    ids = np.array([int(value) for value in table.column("iucn_sis_id").to_pylist()], dtype=np.int64)
    probability = np.array([EXTINCTION_PROBABILITY.get(code, np.nan)
                            for code in table.column("redlist_category").to_pylist()])
    share = table.column("gap_share_upper_myr").to_numpy(zero_copy_only=False).astype(np.float64)
    expected = _align(dimension, ids, probability * share)

    ranged = pq.read_table(ranges, columns=["iucn_sis_id", "global_cell_count", "point_only"])
    cells = _align(dimension, ranged.column(0).to_numpy().astype(np.int64),
                   ranged.column(1).to_numpy().astype(np.float64))
    point = _align(dimension, ranged.column(0).to_numpy().astype(np.int64),
                   ranged.column(2).fill_null(False).to_numpy(zero_copy_only=False).astype(np.float64))
    scored = np.isfinite(expected) & (expected >= 0)
    rare = scored & np.isfinite(cells) & (cells > 0) & (point != 1)
    gap = np.where(scored, expected, 0.0)
    rarity = np.where(rare, gap / np.where(rare, cells, 1.0), 0.0)
    weights = np.column_stack([members * gap[:, None], members * rarity[:, None], members])
    counts = {"species": len(dimension), "species_without_metadata": unknown,
              "scored_species": int(scored.sum()), "range_rarity_species": int(rare.sum()),
              "point_only_species": int((scored & (point == 1)).sum())}
    return weights, counts


def _align(dimension: np.ndarray, ids: np.ndarray, values: np.ndarray) -> np.ndarray:
    """`values` by species id, reindexed to the matrix dimension; NaN where absent."""
    if len(np.unique(ids)) != len(ids):
        raise ValueError("Duplicate species rows")
    order = np.argsort(ids)
    ids, values = ids[order], values[order]
    position = np.searchsorted(ids, dimension)
    found = position < len(ids)
    found[found] = ids[position[found]] == dimension[found]
    result = np.full(len(dimension), np.nan)
    result[found] = values[position[found]]
    return result


def _initialize(weights: np.ndarray) -> None:
    global _weights
    _weights = weights


def _unit(task: tuple[Path, int]) -> tuple[pa.Table, pa.Table, np.ndarray]:
    assert _weights is not None
    fine_tables, coarse_tables = [], []
    low = high = np.full((len(COLUMNS), 2), np.nan)
    # One resolution-3 parent at a time: a unit holds several, and the largest
    # units (46 million entries) would otherwise peak above 2 GB.
    for fine in ops.parent_slices(read_block(*task), 3):
        for block, tables in ((fine, fine_tables), (ops.coarsen(fine, 3), coarse_tables)):
            values = np.asarray(ops.cell_scores(block, _weights))
            tables.append(_table(block.cells, values[:, :len(COLUMNS)]))
            domains = _domains(values)
            low, high = np.fmin(low, domains[:, [0, 2]]), np.fmax(high, domains[:, [1, 3]])
    return (pa.concat_tables(fine_tables).combine_chunks(), pa.concat_tables(coarse_tables).combine_chunks(),
            np.column_stack([low[:, 0], high[:, 0], low[:, 1], high[:, 1]]))


def _table(cells: np.ndarray, values: np.ndarray) -> pa.Table:
    return pa.Table.from_arrays(
        [pa.array(h3ronpy.cells_to_string(pa.array(cells, pa.uint64()))),
         *(pa.array(column.astype(np.float32)) for column in values.T)], schema=SCHEMA)


def _domains(values: np.ndarray) -> np.ndarray:
    """Per column: (min, max, normalized min, normalized max) over cells with species in the system.

    NaN where no cell has a species in that system.
    """
    result = np.full((len(COLUMNS), 4), np.nan)
    counts = values[:, len(COLUMNS):]
    for index, name in enumerate(COLUMNS):
        system = SYSTEMS.index(name.split("__")[1])
        present = counts[:, system] > 0
        if present.any():
            column = values[present, index]
            normalized = column / counts[present, system]
            result[index] = column.min(), column.max(), normalized.min(), normalized.max()
    return result


def build_gap(matrix_root: Path, species: Path, systems: Path, priorities: Path, ranges: Path, output: Path, *,
              workers: int = 1, spans=None, memory: int | None = None) -> dict:
    """Write the gap generation for one membership matrix; returns `gap.json`'s counts.

    Domains span resolutions 3 and 7, as the count metrics' map domains do
    (`coarse_cache`, then `fine_metrics.write_preview_metadata`). `memory`
    (bytes) bounds the estimated peak of the units in flight.
    """
    dimension = read_dimension(matrix_root / "species.parquet")
    weights, counts = species_weights(dimension, species, systems, priorities, ranges)
    fine_root = output / "res7"
    fine_root.mkdir(parents=True, exist_ok=True)
    for stale in fine_root.glob("base_*.parquet"):
        stale.unlink()
    domains = np.full((len(COLUMNS), 4), np.nan)
    coarse_parts: list[pa.Table] = []
    writer, current, counts["cells"] = None, None, 0
    tasks = unit_tasks(matrix_root)
    entries = {(path, unit): size for path in {path for path, _ in tasks} for unit, size in units(path)}
    try:
        for (path, unit), (fine, coarse, unit_domains), seconds in ordered_map(
                _unit, tasks, workers, initializer=_initialize, initargs=(weights,), budget=memory,
                cost=None if memory is None else lambda task: WORKER_BYTES + UNIT_BYTES_PER_ENTRY * entries[task]):
            if path != current:
                if writer is not None:
                    writer.close()
                writer = pq.ParquetWriter(fine_root / f"base_{partition_base(path)}.parquet", SCHEMA,
                                          compression="zstd")
                current = path
            writer.write_table(fine)
            coarse_parts.append(coarse)
            counts["cells"] += len(fine)
            domains[:, [0, 2]] = np.fmin(domains[:, [0, 2]], unit_domains[:, [0, 2]])
            domains[:, [1, 3]] = np.fmax(domains[:, [1, 3]], unit_domains[:, [1, 3]])
            if spans is not None:
                spans.unit(f"{path.stem}:{unit}", seconds, cells=len(fine))
    finally:
        if writer is not None:
            writer.close()
    # One record batch: per-unit parts left thousands of tiny batches, which made
    # the browser's row reads of the coarse layer take seconds.
    coarse_table = (
        pa.concat_tables(coarse_parts).combine_chunks() if coarse_parts else SCHEMA.empty_table()
    )
    feather.write_feather(coarse_table, output / "res3.arrow", compression="uncompressed")
    counts["res3_cells"] = len(coarse_table)

    def domain(index: int, offset: int) -> dict[str, float]:
        low, high = domains[index, offset], domains[index, offset + 1]
        # An extract can have no species in a system.
        return {"min": float(low) if np.isfinite(low) else 0.0, "max": float(high) if np.isfinite(high) else 0.0}

    summary = {
        "schema_version": 1,
        "measures": list(MEASURES), "systems": list(SYSTEMS), "columns": list(COLUMNS),
        "score_domains": {measure: {system: domain(COLUMNS.index(f"{measure}__{system}"), 0) for system in SYSTEMS}
                          for measure in MEASURES},
        "species_normalized_score_domains": {
            measure: {system: domain(COLUMNS.index(f"{measure}__{system}"), 2) for system in SYSTEMS}
            for measure in MEASURES},
        "res3": {"file": "res3.arrow", "cells": len(coarse_table), "sha256": file_sha256(output / "res3.arrow")},
        "counts": counts,
    }
    (output / "gap.json").write_text(json.dumps(summary, indent=2) + "\n")
    return counts
