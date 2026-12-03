"""GBIF-only and combined membership matrices for the map's source toggle.

Redesign §17 keeps occurrences a separate evidence layer: `A` (IUCN ranges)
is never edited. These views are separate matrices, built beside `A` and
served as their own datasets, so every downstream stage runs unchanged:

- `gbif`: the cells of `G` with at least one filtered record (`RECORD`),
  leaving out cells whose records GBIF marks introduced, invasive, naturalised
  or managed (`INTRODUCED`). IUCN's default origin is native, so this keeps
  the two views comparable. A record counts at its stated cell; no buffer.
- `combined`: `A ∪ gbif`. An entry keeps its IUCN route bits and gains
  `occurrence` where a record supports it too.

Occurrence entries carry `SOURCE_BITS["occurrence"]`. Both views keep `A`'s
species dimension, so species without an IUCN range cannot appear: `G` never
maps records to them (`presence.unresolved`, reason `no-range`).
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from ark_pipeline.aggregation.species_lists import SOURCE_BITS
from ark_pipeline.matrix import cells as h3
from ark_pipeline.matrix.incidence import (
    ENTRY_SCHEMA,
    MAX_UNIT_ENTRIES,
    UnitHash,
    partition_base,
    read_dimension,
    write_dimension,
)
from ark_pipeline.occurrences.presence import INTRODUCED, RECORD

SOURCES = ("gbif", "combined")
OCCURRENCE = SOURCE_BITS["occurrence"]


def _units(path: Path | None) -> dict[int, tuple[pq.ParquetFile, int]]:
    """Resolution-2 parent -> (file, row group) for one partition."""
    if path is None or not path.is_file():
        return {}
    file = pq.ParquetFile(path)
    result = {}
    for index in range(file.num_row_groups):
        first = file.read_row_group(index, columns=["cell"]).column(0)[0].as_py()
        parent = int(h3.parent(np.array([first], dtype=np.uint64), 2)[0])
        if parent in result:
            raise ValueError(f"{path.name}: two row groups share one resolution-2 unit")
        result[parent] = (file, index)
    return result


def _entries(unit: tuple[pq.ParquetFile, int] | None) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    if unit is None:
        empty = np.zeros(0, dtype=np.uint64)
        return empty, empty.astype(np.uint32), empty.astype(np.uint8)
    table = unit[0].read_row_group(unit[1])
    return tuple(table.column(name).to_numpy() for name in ("cell", "species", "support"))


def occurrence_entries(cells: np.ndarray, species: np.ndarray, support: np.ndarray):
    """`G` entries that enter a membership view, with occurrence support."""
    keep = ((support & RECORD) != 0) & ((support & INTRODUCED) == 0)
    return cells[keep], species[keep], np.full(int(keep.sum()), OCCURRENCE, dtype=np.uint8)


def union(first, second):
    """Entries of two sorted entry sets, deduplicated with support ORed; sorted by (cell, species)."""
    cells = np.concatenate([first[0], second[0]])
    species = np.concatenate([first[1], second[1]])
    support = np.concatenate([first[2], second[2]])
    order = np.lexsort((species, cells))
    cells, species, support = cells[order], species[order], support[order]
    if not len(cells):
        return cells, species, support
    start = np.flatnonzero(np.concatenate(([True], (cells[1:] != cells[:-1]) | (species[1:] != species[:-1]))))
    return cells[start], species[start], np.bitwise_or.reduceat(support, start).astype(np.uint8)


def build_membership(matrix_root: Path, presence_root: Path, output: Path, source: str) -> dict:
    """Write `output/species.parquet` and `output/res7/base_<n>.parquet` in `A`'s layout.

    Each output row group is one resolution-2 unit, as in `A`, so every
    matrix stage reads the view as it reads `A`.
    """
    if source not in SOURCES:
        raise ValueError(f"Unknown membership source: {source}")
    dimension = read_dimension(matrix_root / "species.parquet")
    if not np.array_equal(read_dimension(presence_root / "species.parquet"), dimension):
        raise ValueError("G must use A's species dimension")
    target = output / "res7"
    target.mkdir(parents=True, exist_ok=True)
    for stale in target.glob("base_*.parquet*"):
        stale.unlink()
    write_dimension(output / "species.parquet", dimension)
    bases = sorted({partition_base(path) for root in (matrix_root, presence_root)
                    for path in (root / "res7").glob("base_*.parquet")})
    counts = {"source": source, "cells": 0, "nonzeros": 0, "units": 0, "occurrence_entries": 0,
              "occurrence_only_entries": 0, "partitions": 0}
    for base in bases:
        name = f"base_{base}.parquet"
        ranges = _units(matrix_root / "res7" / name) if source == "combined" else {}
        records = _units(presence_root / "res7" / name)
        hasher = UnitHash(ENTRY_SCHEMA)
        temporary = target / f"{name}.tmp"
        writer = None
        try:
            for parent in sorted(set(ranges) | set(records)):
                occurrences = occurrence_entries(*_entries(records.get(parent)))
                iucn = _entries(ranges.get(parent))
                cells, species, support = union(iucn, occurrences)
                if not len(cells):
                    continue
                if len(cells) > MAX_UNIT_ENTRIES:
                    raise ValueError(f"{name}: a unit exceeds {MAX_UNIT_ENTRIES} entries")
                table = pa.table([cells, species, support], schema=ENTRY_SCHEMA)
                if writer is None:
                    writer = pq.ParquetWriter(temporary, ENTRY_SCHEMA, compression="zstd")
                writer.write_table(table, row_group_size=len(table))
                hasher.update(cells, species, support)
                counts["units"] += 1
                counts["nonzeros"] += len(cells)
                counts["cells"] += int(np.count_nonzero(np.concatenate(([True], cells[1:] != cells[:-1]))))
                counts["occurrence_entries"] += len(occurrences[0])
                counts["occurrence_only_entries"] += int(np.count_nonzero(support == OCCURRENCE))
        finally:
            if writer is not None:
                writer.close()
        if writer is not None:
            temporary.replace(target / name)
            counts["partitions"] += 1
            counts[f"base:{base}"] = hasher.hexdigest()
    return counts
