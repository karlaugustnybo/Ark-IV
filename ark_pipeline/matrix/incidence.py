"""Storage of `A` at resolution 7: cell-major partitions of sorted entries.

One Parquet file per H3 base cell. Rows are entries `(cell, species, support)`
sorted by cell, then species; `species` is an index into the artifact's species
dimension and `support` is the entry's source-route bit set. Each resolution-2
parent is one row group, which is the unit of parallel work.

The species-major form of `A` is the per-species cover artifact, so the matrix
is never stored twice (identity note §2.3).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from scipy import sparse

from ark_pipeline.graph.identity import canonical_json
from ark_pipeline.matrix import cells as h3

ENTRY_SCHEMA = pa.schema([("cell", pa.uint64()), ("species", pa.uint32()), ("support", pa.uint8())])
DIMENSION_SCHEMA = pa.schema([("source_id", pa.int64())], metadata={"namespace": "iucn_sis"})
UNKNOWN_SUPPORT = 8  # `species_lists.SOURCE_BITS["unknown"]`
# Parquet splits a row group above 2**26 rows silently. A work unit is one row
# group, so a larger unit is an error rather than two units.
MAX_UNIT_ENTRIES = 1 << 26


@dataclass(frozen=True)
class Block:
    """One work unit of `A` in memory, in compressed-row form."""

    cells: np.ndarray    # uint64, sorted, unique: the rows
    indptr: np.ndarray   # int64, len(cells) + 1
    species: np.ndarray  # uint32 dimension indices, increasing within a row
    support: np.ndarray  # uint8 per entry

    @property
    def row_lengths(self) -> np.ndarray:
        return np.diff(self.indptr)

    def matrix(self, species_count: int) -> sparse.csr_array:
        """Cells × species with unit entries."""
        return sparse.csr_array((np.ones(len(self.species), dtype=np.float64), self.species, self.indptr),
                                shape=(len(self.cells), species_count))


def block_from_entries(cells: np.ndarray, species: np.ndarray, support: np.ndarray) -> Block:
    """Entries sorted by (cell, species) to compressed rows, checking the order claimed."""
    if len(cells) == 0:
        return Block(cells[:0], np.zeros(1, dtype=np.int64), species, support)
    starts = np.flatnonzero(np.concatenate(([True], cells[1:] != cells[:-1])))
    rows = cells[starts]
    same_row = cells[1:] == cells[:-1]
    if np.any(rows[1:] <= rows[:-1]) or np.any(species[1:][same_row] <= species[:-1][same_row]):
        raise ValueError("Matrix entries must be sorted by cell then species, without duplicates")
    return Block(rows, np.append(starts, len(cells)).astype(np.int64), species, support)


class UnitHash:
    """Content hash of a unit table, independent of Parquet encoding (identity note §2.1).

    The digest covers the schema signature and one SHA-256 per column over its
    little-endian values in row order. Hashing per column keeps it streamable.
    """

    def __init__(self, schema: pa.Schema):
        self.signature = [[field.name, str(field.type)] for field in schema]
        self.columns = [hashlib.sha256() for _ in schema]

    def update(self, *arrays: np.ndarray) -> None:
        for hasher, array in zip(self.columns, arrays, strict=True):
            hasher.update(np.ascontiguousarray(array.astype(array.dtype.newbyteorder("<"), copy=False)).data)

    def hexdigest(self) -> str:
        final = hashlib.sha256(canonical_json(self.signature))
        for hasher in self.columns:
            final.update(hasher.digest())
        return final.hexdigest()


class _Rows:
    """Pull exact row counts from a Parquet file without loading it whole."""

    def __init__(self, path: Path, columns: list[str], batch_rows: int = 1 << 20):
        # Without pre-buffering or reader threads the reader holds one batch,
        # not several row groups (590 MB → 140 MB for base cell 69).
        self.batches = pq.ParquetFile(path, pre_buffer=False).iter_batches(
            batch_size=batch_rows, columns=columns, use_threads=False)
        self.columns = columns
        self.pending: list[list[np.ndarray]] = [[] for _ in columns]
        self.available = 0

    def take(self, count: int) -> list[np.ndarray]:
        while self.available < count:
            batch = next(self.batches, None)
            if batch is None:
                raise ValueError("Source support has fewer rows than the membership lists")
            for index, name in enumerate(self.columns):
                self.pending[index].append(batch.column(name).to_numpy(zero_copy_only=False))
            self.available += len(batch)
        taken = []
        for index in range(len(self.columns)):
            joined = np.concatenate(self.pending[index]) if len(self.pending[index]) != 1 else self.pending[index][0]
            taken.append(joined[:count])
            self.pending[index] = [joined[count:]]
        self.available -= count
        return taken

    def exhausted(self) -> bool:
        return self.available == 0 and next(self.batches, None) is None


def _list_batches(path: Path, batch_cells: int) -> Iterator[tuple[np.ndarray, np.ndarray, np.ndarray]]:
    """Yield (cells, row lengths, flat species IDs) from a serving-list part."""
    file = pq.ParquetFile(path, pre_buffer=False)
    for batch in file.iter_batches(batch_size=batch_cells, columns=["h3_cell", "species_ids"], use_threads=False):
        cells, lists = batch.column(0), batch.column(1)
        if cells.null_count or lists.null_count or lists.values.null_count:
            raise ValueError(f"Null cells or species in {path.name}")
        offsets = lists.offsets.to_numpy(zero_copy_only=False).astype(np.int64)
        values = lists.values.to_numpy(zero_copy_only=False)[offsets[0]:offsets[-1]]
        yield (cells.to_numpy(zero_copy_only=False).astype(np.uint64, copy=False), np.diff(offsets),
               values.astype(np.int64, copy=False))


def part_species(path: Path, batch_cells: int = 2048) -> tuple[np.ndarray, int]:
    """Sorted unique species IDs of one serving-list part, and its largest unit's entries.

    The dimension pass reads every list anyway; the unit size it also returns
    sizes the partition build's memory (`build_partition` holds one unit).
    """
    found = np.empty(0, dtype=np.int64)
    sizes: dict[int, int] = {}
    for cells, lengths, species in _list_batches(path, batch_cells):
        found = np.union1d(found, np.unique(species))
        units, inverse = np.unique(h3.parent(cells, h3.UNIT_RESOLUTION), return_inverse=True)
        for unit, entries in zip(units.tolist(), np.bincount(inverse, weights=lengths).tolist()):
            sizes[unit] = sizes.get(unit, 0) + int(entries)
    return found, max(sizes.values(), default=0)


def write_dimension(path: Path, species_ids: np.ndarray) -> None:
    if np.any(species_ids[1:] <= species_ids[:-1]):
        raise ValueError("The species dimension must be sorted and unique")
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table([pa.array(species_ids, pa.int64())], schema=DIMENSION_SCHEMA), path, compression="zstd")


def read_dimension(path: Path) -> np.ndarray:
    return pq.read_table(path).column("source_id").to_numpy()


def build_partition(lists: Path, support: Path | None, dimension: np.ndarray, output: Path,
                    base: int, batch_cells: int = 2048) -> dict:
    """Convert one base cell's serving lists to a matrix partition.

    Checks, while writing, everything the serving-list contract claims: cells
    are resolution 7, in this base cell, strictly increasing; species increase
    within a cell; support rows match the lists entry for entry. `batch_cells`
    bounds memory and never changes the bytes written.

    Peak memory is the list reader's row group plus one unit's entries (13 B
    each), held as pieces and written as one row group without concatenating.
    """
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(output.name + ".tmp")
    hasher = UnitHash(ENTRY_SCHEMA)
    routes = _Rows(support, ["h3_index", "iucn_sis_id", "source_support"]) if support else None
    pending: list[tuple[np.ndarray, np.ndarray, np.ndarray]] = []
    pending_unit, previous_cell = None, None
    counts = {"cells": 0, "nonzeros": 0, "units": 0}

    with pq.ParquetWriter(temporary, ENTRY_SCHEMA, compression="zstd") as writer:
        def flush() -> None:
            if not pending:
                return
            rows = sum(len(piece[0]) for piece in pending)
            if rows > MAX_UNIT_ENTRIES:
                raise ValueError(f"{lists.name}: a work unit exceeds one Parquet row group; raise the unit resolution")
            chunked = [pa.chunked_array(column, type=field.type)
                       for column, field in zip(zip(*pending, strict=True), ENTRY_SCHEMA, strict=True)]
            writer.write_table(pa.table(chunked, schema=ENTRY_SCHEMA), row_group_size=rows)
            for piece in pending:
                hasher.update(*piece)
            counts["units"] += 1
            pending.clear()

        for cells, lengths, species_ids in _list_batches(lists, batch_cells):
            if not len(cells):
                continue
            if (np.any(h3.resolution(cells) != 7) or np.any(h3.base_cell(cells) != base)
                    or np.any(cells[1:] <= cells[:-1]) or (previous_cell is not None and cells[0] <= previous_cell)):
                raise ValueError(f"{lists.name}: cells must be sorted unique resolution-7 cells of base cell {base}")
            previous_cell = cells[-1]
            entry_cells = np.repeat(cells, lengths)
            if not len(entry_cells):
                continue  # only unmapped cells in this batch
            columns = np.searchsorted(dimension, species_ids)
            if np.any(columns >= len(dimension)) or np.any(dimension[columns] != species_ids):
                raise ValueError(f"{lists.name}: species missing from the dimension")
            same_cell = entry_cells[1:] == entry_cells[:-1]
            if np.any(columns[1:][same_cell] <= columns[:-1][same_cell]):
                raise ValueError(f"{lists.name}: species lists must be sorted and unique")
            if routes is None:
                bits = np.full(len(columns), UNKNOWN_SUPPORT, dtype=np.uint8)
            else:
                route_cells, route_species, bits = routes.take(len(columns))
                if np.any(route_cells != entry_cells) or np.any(route_species != species_ids):
                    raise ValueError(f"{lists.name}: source support does not match the membership lists")
                bits = bits.astype(np.uint8)
            counts["cells"] += int(np.count_nonzero(lengths))
            counts["nonzeros"] += len(columns)
            units = h3.parent(entry_cells, h3.UNIT_RESOLUTION)
            edges = np.flatnonzero(units[1:] != units[:-1]) + 1
            for start, stop in zip(np.concatenate(([0], edges)), np.append(edges, len(units))):
                if pending_unit is not None and units[start] != pending_unit:
                    flush()
                pending_unit = units[start]
                pending.append((entry_cells[start:stop].copy(), columns[start:stop].astype(np.uint32),
                                bits[start:stop].copy()))
        flush()
    if routes is not None and not routes.exhausted():
        raise ValueError(f"{lists.name}: source support has more rows than the membership lists")
    temporary.replace(output)
    return {**counts, "unit_hash": hasher.hexdigest()}


def iter_blocks(path: Path) -> Iterator[Block]:
    """One block per work unit (row group), in cell order."""
    file = pq.ParquetFile(path)
    for index in range(file.num_row_groups):
        yield read_block(path, index, file)


def read_block(path: Path, unit: int, file: pq.ParquetFile | None = None) -> Block:
    table = (file or pq.ParquetFile(path)).read_row_group(unit)
    return block_from_entries(*(table.column(name).to_numpy() for name in ("cell", "species", "support")))


def units(path: Path) -> list[tuple[int, int]]:
    """(unit index, entries) for scheduling: largest units first balances workers."""
    metadata = pq.read_metadata(path)
    return [(index, metadata.row_group(index).num_rows) for index in range(metadata.num_row_groups)]


def partition_base(path: Path) -> int:
    return int(path.stem.removeprefix("base_"))


def unit_tasks(matrix_root: Path) -> list[tuple[Path, int]]:
    """Every work unit, in base-cell then cell order: the one reduction order."""
    paths = sorted((matrix_root / "res7").glob("base_*.parquet"), key=partition_base)
    return [(path, unit) for path in paths for unit, _ in units(path)]
