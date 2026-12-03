"""Assemble `A` from a serving-list generation and derive resolution 3.

Step 2 of the migration builds the matrix from today's memberships. Step 3
replaces this input with per-species covers; the stored matrix does not change.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from ark_pipeline.aggregation.pairs import LIST_SCHEMA
from ark_pipeline.graph.identity import digest, file_sha256, unit_key, units_content_hash
from ark_pipeline.graph.records import atomic_write_json
from ark_pipeline.matrix import ops
from ark_pipeline.matrix.incidence import (
    ENTRY_SCHEMA,
    UnitHash,
    build_partition,
    part_species,
    read_block,
    read_dimension,
    unit_tasks,
    write_dimension,
)
from ark_pipeline.matrix.parallel import ordered_map

# Peak physical footprint of one partition build (macOS `phys_footprint`,
# which RSS understates under memory pressure): a worker's baseline plus, per
# entry of the largest unit, the held unit and the list reader's row group.
# Base cell 69, whose largest unit has 22 million entries, peaks at 1.3 GB.
WORKER_BYTES = 150 * 2**20
PARTITION_BYTES_PER_ENTRY = 60


def list_parts(generation: Path) -> list[tuple[int, Path, Path | None]]:
    """(base cell, lists, support or None) of a serving-list generation, by base cell."""
    parts = []
    for path in (generation / "res7_merged_parts").glob("base_*.parquet"):
        match = re.fullmatch(r"base_(\d+)\.parquet", path.name)
        if not match or not 0 <= int(match.group(1)) <= 121:
            raise ValueError(f"Unexpected membership partition: {path.name}")
        support = generation / "source_support" / path.name
        parts.append((int(match.group(1)), path, support if support.is_file() else None))
    if not parts:
        raise ValueError("No resolution-7 membership partitions")
    if len({support is None for _, _, support in parts}) != 1:
        raise ValueError("Source support must cover every partition or none")
    return sorted(parts)


def _build_partition(task: tuple) -> dict:
    base, lists, support, dimension_path, output = task
    return build_partition(lists, support, read_dimension(dimension_path), output, base)


def build_matrix(generation: Path, output: Path, *, workers: int = 1, spans=None, prefix: str | None = None,
                 memory: int | None = None) -> dict:
    """Write `output/species.parquet` and `output/res7/base_<n>.parquet`.

    Returns counts and the unit hashes; the artifact's content hash is defined
    over (unit, hash) pairs, so it does not depend on Parquet encoding.

    With `prefix` (the stage's key prefix) each finished partition is recorded
    in `output/units.json` under its unit key. A later call computes only the
    partitions whose key is missing or whose file no longer matches, so an
    interrupted build loses at most the partitions in flight. The index is a
    checkpoint, not an output.

    `memory` (bytes) bounds the estimated peak of the partitions in flight, so
    `workers` is a ceiling: large base cells run with fewer neighbours.
    """
    parts = list_parts(generation)
    dimension = np.empty(0, dtype=np.int64)
    largest: dict[Path, int] = {}
    for lists, (found, unit_entries), _ in ordered_map(part_species, [lists for _, lists, _ in parts], workers):
        dimension = np.union1d(dimension, found)
        largest[lists] = unit_entries
    dimension_path = output / "species.parquet"
    write_dimension(dimension_path, dimension)
    dimension_hash = UnitHash(pa.schema([("source_id", pa.int64())]))
    dimension_hash.update(dimension)
    hashes = {"species": dimension_hash.hexdigest()}
    counts = {"species": len(dimension), "cells": 0, "nonzeros": 0, "units": 0, "partitions": len(parts),
              "partitions_reused": 0}
    index_path = output / "units.json"
    index: dict[str, dict] = {}
    if prefix and index_path.is_file():
        index = json.loads(index_path.read_text(encoding="utf-8"))
    wanted = {f"base_{base}.parquet" for base, _, _ in parts}
    for stale in (output / "res7").glob("*"):
        if stale.name not in wanted:
            stale.unlink()
    done: dict[int, dict] = {}
    tasks, keys = [], {}
    for base, lists, support in parts:
        target = output / "res7" / f"base_{base}.parquet"
        if prefix:
            keys[base] = unit_key(prefix, f"base:{base}", digest(
                [file_sha256(lists), file_sha256(support) if support else None, hashes["species"]]))
            known = index.get(keys[base])
            if (known and target.is_file() and target.stat().st_size == known["bytes"]
                    and file_sha256(target) == known["sha256"]):
                done[base] = known["part"]
                counts["partitions_reused"] += 1
                continue
        tasks.append((base, lists, support, dimension_path, target))
    index = {keys[base]: index[keys[base]] for base in done} if prefix else {}
    for task, part, seconds in ordered_map(
            _build_partition, tasks, workers, budget=memory,
            cost=None if memory is None else lambda task: WORKER_BYTES + PARTITION_BYTES_PER_ENTRY * largest[task[1]]):
        base, target = task[0], task[4]
        done[base] = part
        if prefix:
            index[keys[base]] = {"part": part, "bytes": target.stat().st_size, "sha256": file_sha256(target)}
            atomic_write_json(index_path, index)
        if spans is not None:
            spans.unit(f"base_{base}", seconds, nonzeros=part["nonzeros"])
    for base in sorted(done):
        hashes[f"base:{base}"] = done[base]["unit_hash"]
        for name in ("cells", "nonzeros", "units"):
            counts[name] += done[base][name]
    return {**counts, "units_hash": units_content_hash(hashes.items()), "unit_hashes": hashes}


def _coarsen(task: tuple[Path, int]):
    block = ops.coarsen(read_block(*task), 3)
    return block.cells, block.indptr, block.species, block.support


def derive_res3(matrix_root: Path, output: Path, *, workers: int = 1) -> dict:
    """Resolution-3 membership as the species union of resolution 7.

    A resolution-3 cell lies inside one work unit, so units never share a
    coarse row and their results simply concatenate in order. Writes the matrix
    form (`res3.parquet`) and today's list form for comparison and for the
    stages that still read lists.
    """
    dimension = read_dimension(matrix_root / "species.parquet")
    output.mkdir(parents=True, exist_ok=True)
    hasher, counts, previous = UnitHash(ENTRY_SCHEMA), {"cells": 0, "nonzeros": 0}, None
    with pq.ParquetWriter(output / "res3.parquet", ENTRY_SCHEMA, compression="zstd") as entries, \
            pq.ParquetWriter(output / "h3_res3_species_global_merged.parquet", LIST_SCHEMA,
                             compression="zstd") as lists:
        for _, (cells, indptr, species, support), _ in ordered_map(_coarsen, unit_tasks(matrix_root), workers):
            if previous is not None and cells[0] <= previous:
                raise ValueError("Resolution-3 cells crossed a work unit: the union would be wrong")
            previous = cells[-1]
            entry_cells = np.repeat(cells, np.diff(indptr))
            entries.write_table(pa.table([entry_cells, species, support], schema=ENTRY_SCHEMA))
            hasher.update(entry_cells, species, support)
            members = pa.ListArray.from_arrays(pa.array(indptr.astype(np.int32)), pa.array(dimension[species]),
                                               type=LIST_SCHEMA.field("species_ids").type)
            lists.write_table(pa.table([cells, members], schema=LIST_SCHEMA))
            counts["cells"] += len(cells)
            counts["nonzeros"] += len(species)
    return {**counts, "unit_hash": hasher.hexdigest()}
