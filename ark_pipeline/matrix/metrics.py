"""Per-cell metric counts as `A·F` (redesign §9: bucket joint counts).

`F` is species × metric flags, evaluated once per species by the same SQL
predicates the serving metrics use, so NULL semantics are unchanged. Counts are
integers, so the result equals `aggregation.metrics.aggregate_species_lists`
exactly: same columns, same rows, same cell order within a base cell.
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import h3ronpy
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from scipy import sparse

from ark_pipeline.aggregation.metrics import METRIC_NAMES, METRIC_SCHEMA, species_metric_lookup
from ark_pipeline.builders.fine_metrics import prepare_species
from ark_pipeline.matrix.incidence import partition_base, read_block, read_dimension, unit_tasks
from ark_pipeline.matrix.parallel import ordered_map

_flags: sparse.csr_array | None = None


def metric_flags(dimension: np.ndarray, species: Path, systems: Path) -> tuple[sparse.csr_array, int]:
    """Species × metrics flag matrix aligned to the matrix dimension.

    Returns the matrix and how many dimension species have no metadata row;
    those contribute to no metric, as in the list reduction.
    """
    with duckdb.connect() as connection:
        prepare_species(connection, species, systems)
        keys, flags = species_metric_lookup(connection)
    position = np.searchsorted(keys, dimension)
    known = position < len(keys)
    known[known] = keys[position[known]] == dimension[known]
    position[~known] = len(keys)  # the lookup's final all-zero row
    dense = np.column_stack([column[position] for column in flags]).astype(np.float64)
    return sparse.csr_array(dense), int((~known).sum())


def _initialize(flags: sparse.csr_array) -> None:
    global _flags
    _flags = flags


def _unit_metrics(task: tuple[Path, int]) -> pa.Table:
    assert _flags is not None
    block = read_block(*task)
    counts = np.rint((block.matrix(_flags.shape[0]) @ _flags).toarray()).astype(np.int32)
    return pa.Table.from_arrays(
        [pa.array(h3ronpy.cells_to_string(pa.array(block.cells, pa.uint64()))), *(pa.array(column) for column in counts.T)],
        schema=METRIC_SCHEMA)


def build_metrics(matrix_root: Path, species: Path, systems: Path, output: Path, *, workers: int = 1,
                  spans=None) -> dict:
    """Write `output/base_<n>.parquet` in the serving metric schema."""
    dimension = read_dimension(matrix_root / "species.parquet")
    flags, unknown = metric_flags(dimension, species, systems)
    output.mkdir(parents=True, exist_ok=True)
    writer, current, counts = None, None, {"cells": 0, "partitions": 0, "species_without_metadata": unknown}
    try:
        for (path, unit), table, seconds in ordered_map(_unit_metrics, unit_tasks(matrix_root), workers,
                                                        initializer=_initialize, initargs=(flags,)):
            if path != current:
                if writer is not None:
                    writer.close()
                writer = pq.ParquetWriter(output / f"base_{partition_base(path)}.parquet", METRIC_SCHEMA,
                                          compression="zstd")
                current = path
                counts["partitions"] += 1
            writer.write_table(table)
            counts["cells"] += len(table)
            if spans is not None:
                spans.unit(f"{path.stem}:{unit}", seconds, cells=len(table))
    finally:
        if writer is not None:
            writer.close()
    if len(METRIC_NAMES) + 1 != len(METRIC_SCHEMA):
        raise ValueError("Metric schema and metric names disagree")
    return counts
