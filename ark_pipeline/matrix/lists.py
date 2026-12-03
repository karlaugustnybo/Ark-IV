"""Today's serving-list generation, written from `A` (redesign §12, step 4).

The serving stages, the tile builder and the backend still read a membership
generation: `res7_merged_parts/base_<n>.parquet` (`LIST_SCHEMA`, species IDs
ascending), the resolution-3 lists, per-base source support at both
resolutions and a `receipt.json` naming every file by checksum. This module
writes exactly that layout from the matrix, so `A` is the only spatial
membership and the list form is a derived view. Building `A` from this export
returns the same unit hashes (tested), which is the losslessness claim.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from ark_pipeline.aggregation.pairs import LIST_SCHEMA
from ark_pipeline.aggregation.species_lists import RES3_FILENAME, SUPPORT_SCHEMA, write_receipt
from ark_pipeline.graph.identity import file_sha256
from ark_pipeline.matrix import ops
from ark_pipeline.matrix.incidence import Block, iter_blocks, partition_base, read_dimension
from ark_pipeline.matrix.parallel import ordered_map

LIST_TYPE = LIST_SCHEMA.field("species_ids").type


def _lists(block: Block, dimension: np.ndarray) -> pa.Table:
    members = pa.ListArray.from_arrays(pa.array(block.indptr.astype(np.int32)), pa.array(dimension[block.species]),
                                       type=LIST_TYPE)
    return pa.table([pa.array(block.cells, pa.uint64()), members], schema=LIST_SCHEMA)


def _support(block: Block, dimension: np.ndarray) -> pa.Table:
    return pa.table([np.repeat(block.cells, block.row_lengths), dimension[block.species], block.support],
                    schema=SUPPORT_SCHEMA)


def _export_partition(task: tuple[Path, Path, Path]) -> dict:
    """Write one base cell's lists and support at resolutions 7 and 3; return its counts."""
    source, dimension_path, generation = task
    dimension = read_dimension(dimension_path)
    base = partition_base(source)
    targets = {
        "lists": generation / "res7_merged_parts" / f"base_{base}.parquet",
        "support": generation / "source_support" / f"base_{base}.parquet",
        "res3_lists": generation / "res3_parts" / f"base_{base}.parquet",
        "res3_support": generation / "source_support" / f"res3_base_{base}.parquet",
    }
    schemas = {"lists": LIST_SCHEMA, "support": SUPPORT_SCHEMA, "res3_lists": LIST_SCHEMA,
               "res3_support": SUPPORT_SCHEMA}
    writers = {name: pq.ParquetWriter(path.with_suffix(".parquet.tmp"), schemas[name], compression="zstd")
               for name, path in targets.items()}
    counts = {"res7_cells": 0, "res7_relationships": 0, "res3_cells": 0, "res3_relationships": 0}
    try:
        for block in iter_blocks(source):
            # A resolution-3 cell lies inside one work unit, so per-unit unions are final.
            coarse = ops.coarsen(block, 3)
            for resolution, part, lists, support in ((7, block, "lists", "support"),
                                                     (3, coarse, "res3_lists", "res3_support")):
                writers[lists].write_table(_lists(part, dimension))
                writers[support].write_table(_support(part, dimension))
                counts[f"res{resolution}_cells"] += len(part.cells)
                counts[f"res{resolution}_relationships"] += len(part.species)
    finally:
        for writer in writers.values():
            writer.close()
    for path in targets.values():
        path.with_suffix(".parquet.tmp").replace(path)
    return {"base": base, **counts}


def export_lists(matrix_root: Path, generation: Path, *, profile_id: str, workers: int = 1, spans=None) -> dict:
    """Write a complete membership generation for `A` at `matrix_root` into `generation`.

    `profile_id` is the spatial profile `A` was built with; consumers that pin
    a profile compare it with the receipt. The receipt's identity names `A` by
    the content hash of its partitions, so a new matrix is a new generation.
    """
    dimension_path = matrix_root / "species.parquet"
    sources = sorted((matrix_root / "res7").glob("base_*.parquet"), key=partition_base)
    if not sources:
        raise ValueError("The matrix has no resolution-7 partitions")
    for directory in ("res7_merged_parts", "source_support", "res3_parts"):
        (generation / directory).mkdir(parents=True, exist_ok=True)
    totals = {"res7_cells": 0, "res7_relationships": 0, "res3_cells": 0, "res3_relationships": 0}
    outputs: dict[str, Path] = {}
    for _, counts, seconds in ordered_map(_export_partition, [(path, dimension_path, generation) for path in sources],
                                          workers):
        base = counts.pop("base")
        for name in totals:
            totals[name] += counts[name]
        outputs[f"base_{base}"] = generation / "res7_merged_parts" / f"base_{base}.parquet"
        outputs[f"support_base_{base}"] = generation / "source_support" / f"base_{base}.parquet"
        outputs[f"support_res3_base_{base}"] = generation / "source_support" / f"res3_base_{base}.parquet"
        if spans is not None:
            spans.unit(f"base_{base}", seconds, nonzeros=counts["res7_relationships"])
    # H3 orders cells of one resolution by base cell first, so base order is cell order.
    res3 = generation / RES3_FILENAME
    with pq.ParquetWriter(res3.with_suffix(".parquet.tmp"), LIST_SCHEMA, compression="zstd") as writer:
        for path in sources:
            writer.write_table(pq.read_table(generation / "res3_parts" / path.name))
    res3.with_suffix(".parquet.tmp").replace(res3)
    outputs["res3"] = res3
    totals["source_support_bytes"] = sum(path.stat().st_size for name, path in outputs.items()
                                         if name.startswith("support_"))
    identity = {
        "matrix": {"species_sha256": file_sha256(dimension_path),
                   "partitions": {path.name: file_sha256(path) for path in sources}},
        "relations": {"semantic_profile": {"id": profile_id}, "source": "matrix"},
    }
    write_receipt(generation / "receipt.json", identity, outputs, totals)
    return totals
