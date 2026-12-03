"""Assemble `A` from covers (redesign §6): the transpose of the cover artifact.

Covers are species-major; `A` is cell-major. Each unit's cells are first
reduced to `(cell, route bits)`, basin cells are expanded through the
species-to-basin relationships, and the entries are spilled by work unit
(resolution-2 parent). Each work unit is then sorted and deduplicated on its
own, which replaces today's global pair sort. The result is the matrix
`matrix.build` writes from serving lists, with the same unit hashes.

Inside a work unit an entry is one uint64: the cell's five finest digits, the
species index and the support bits. Sorting those integers sorts by cell, then
species, and equal `(cell, species)` entries OR their support.
"""

from __future__ import annotations

import json
import os
import shutil
import struct
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from ark_pipeline.covers.rows import BASIN, SPECIES, code_routes
from ark_pipeline.covers.units import Entry, read_index, read_unit
from ark_pipeline.graph.identity import digest, file_sha256, unit_key, units_content_hash
from ark_pipeline.graph.records import atomic_write_json
from ark_pipeline.matrix import cells as h3
from ark_pipeline.matrix.incidence import ENTRY_SCHEMA, MAX_UNIT_ENTRIES, UnitHash, write_dimension
from ark_pipeline.matrix.parallel import ordered_map

# A resolution-7 index keeps digits 3–7 in bits 24–38; everything above is the work unit.
_LOW_SHIFT, _LOW_MASK = np.uint64(24), np.uint64((1 << 15) - 1)
_SPECIES_SHIFT, _CELL_SHIFT = np.uint64(4), np.uint64(36)
_FLUSH_BUCKET, _FLUSH_TOTAL = 1 << 22, 1 << 25      # entries buffered per work unit and per worker

_state: dict | None = None


def _initialize(state: dict) -> None:
    global _state
    _state = state


class _Spill:
    """Per-process append-only files of delta-encoded, compressed entry keys, one per work unit."""

    def __init__(self, root: Path):
        self.root, self.buffers, self.sizes, self.total = root, {}, {}, 0

    def add(self, prefix: int, keys: np.ndarray) -> None:
        self.buffers.setdefault(prefix, []).append(keys)
        self.sizes[prefix] = self.sizes.get(prefix, 0) + len(keys)
        self.total += len(keys)
        if self.sizes[prefix] >= _FLUSH_BUCKET:
            self.flush(prefix)
        elif self.total >= _FLUSH_TOTAL:
            self.flush_all()

    def flush(self, prefix: int) -> None:
        keys = np.concatenate(self.buffers.pop(prefix))
        self.total -= self.sizes.pop(prefix)
        packed = pa.compress(np.diff(keys, prepend=np.uint64(0)).tobytes(), codec="zstd", asbytes=True)
        directory = self.root / str((prefix >> 45) & 127)
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / f"{prefix:016x}.{os.getpid()}.bin").open("ab") as stream:
            stream.write(struct.pack("<QQ", len(keys), len(packed)))
            stream.write(packed)

    def flush_all(self) -> None:
        for prefix in list(self.buffers):
            self.flush(prefix)


def _read_spill(path: Path) -> list[np.ndarray]:
    found = []
    with path.open("rb") as stream:
        while header := stream.read(16):
            count, size = struct.unpack("<QQ", header)
            raw = pa.decompress(stream.read(size), decompressed_size=count * 8, codec="zstd", asbytes=True)
            found.append(np.cumsum(np.frombuffer(raw, dtype=np.uint64), dtype=np.uint64))
    return found


def _spill_pack(task: tuple[str, list[Entry]]) -> int:
    """Phase 1 for one pack: every unit's entries, keyed and spilled by work unit."""
    assert _state is not None
    pack, entries = task
    covers, dimension, basins, skip = (_state[name] for name in ("covers", "dimension", "basins", "skip"))
    spill = _Spill(_state["spill"])
    file = pq.ParquetFile(covers / "packs" / pack)
    emitted = 0
    for entry in entries:
        cells, codes = read_unit(covers, entry, file)
        if np.any(h3.resolution(cells) != 7):
            raise ValueError(f"{entry.unit_id}: covers must hold resolution-7 cells")
        starts = np.flatnonzero(np.concatenate(([True], cells[1:] != cells[:-1])))
        cells, support = cells[starts], np.bitwise_or.reduceat(code_routes(codes), starts)
        namespace, source_id = entry.unit_id.split(":")
        if namespace == SPECIES:
            species = np.searchsorted(dimension, np.array([int(source_id)]))
        else:
            species = basins.get(int(source_id), np.empty(0, dtype=np.int64))
        if not len(species):
            continue
        prefixes = cells & ~(_LOW_MASK << _LOW_SHIFT)
        partial = (((cells >> _LOW_SHIFT) & _LOW_MASK) << _CELL_SHIFT) | support.astype(np.uint64)
        shifted = species.astype(np.uint64) << _SPECIES_SHIFT
        edges = np.flatnonzero(prefixes[1:] != prefixes[:-1]) + 1
        for start, stop in zip(np.concatenate(([0], edges)), np.append(edges, len(cells))):
            prefix = int(prefixes[start])
            if (prefix >> 45) & 127 in skip:
                continue
            keys = (partial[start:stop][None, :] | shifted[:, None]).ravel()
            spill.add(prefix, keys)
            emitted += len(keys)
    spill.flush_all()
    return emitted


def _assemble_base(task: tuple[int, Path]) -> dict:
    """Phase 2 for one base cell: sort and deduplicate each work unit, write the partition."""
    assert _state is not None
    base, target = task
    directory = _state["spill"] / str(base)
    by_prefix: dict[int, list[Path]] = {}
    for path in directory.glob("*.bin"):
        by_prefix.setdefault(int(path.name.split(".")[0], 16), []).append(path)
    hasher = UnitHash(ENTRY_SCHEMA)
    counts = {"cells": 0, "nonzeros": 0, "units": 0, "spilled": 0}
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    with pq.ParquetWriter(temporary, ENTRY_SCHEMA, compression="zstd") as writer:
        for prefix in sorted(by_prefix):
            keys = np.concatenate([part for path in sorted(by_prefix[prefix]) for part in _read_spill(path)])
            counts["spilled"] += len(keys)
            keys.sort()
            pairs = keys >> _SPECIES_SHIFT
            starts = np.flatnonzero(np.concatenate(([True], pairs[1:] != pairs[:-1])))
            support = np.bitwise_or.reduceat((keys & np.uint64(15)).astype(np.uint8), starts)
            pairs = pairs[starts]
            low = pairs >> np.uint64(32)
            cells = np.uint64(prefix) | (low << _LOW_SHIFT)
            species = (pairs & np.uint64(0xFFFFFFFF)).astype(np.uint32)
            if len(cells) > MAX_UNIT_ENTRIES:
                raise ValueError(f"Work unit {prefix:x} exceeds one Parquet row group; raise the unit resolution")
            writer.write_table(pa.table([cells, species, support], schema=ENTRY_SCHEMA), row_group_size=len(cells))
            hasher.update(cells, species, support)
            counts["cells"] += 1 + int(np.count_nonzero(low[1:] != low[:-1]))
            counts["nonzeros"] += len(cells)
            counts["units"] += 1
    temporary.replace(target)
    shutil.rmtree(directory)
    return {**counts, "unit_hash": hasher.hexdigest()}


def assemble_matrix(covers: Path, relations: Path | None, output: Path, *, workers: int = 1, spans=None,
                    prefix: str | None = None) -> dict:
    """Write `output/species.parquet` and `output/res7/base_<n>.parquet` from a cover artifact.

    `relations` is the species-to-basin table (`hybas_id`, `iucn_sis_id`);
    basins without a cover (no acquired geometry) contribute nothing. Returns
    the counts and unit hashes `matrix.build.build_matrix` returns.

    With `prefix`, finished partitions are recorded in `output/units.json`
    against the inputs' hash; a rerun over the same inputs rewrites only the
    partitions that are missing or changed.
    """
    entries = read_index(covers)
    if not entries:
        raise ValueError("The cover artifact has no units")
    covered = {entry.unit_id for entry in entries if entry.rows}
    species_ids = [int(unit_id.split(":")[1]) for unit_id in covered if unit_id.startswith(SPECIES + ":")]
    basins: dict[int, np.ndarray] = {}
    if relations is not None:
        table = pq.read_table(relations, columns=["hybas_id", "iucn_sis_id"])
        hybas, related = table["hybas_id"].to_numpy(), table["iucn_sis_id"].to_numpy()
        keep = np.array([f"{BASIN}:{int(value)}" in covered for value in hybas], dtype=bool)
        hybas, related = hybas[keep], related[keep]
        species_ids += related.tolist()
    dimension = np.unique(np.array(species_ids, dtype=np.int64))
    if not len(dimension):
        raise ValueError("No covered species")
    if relations is not None:
        order = np.argsort(hybas, kind="stable")
        hybas, indexes = hybas[order], np.searchsorted(dimension, related[order])
        edges = np.flatnonzero(hybas[1:] != hybas[:-1]) + 1
        for start, stop in zip(np.concatenate(([0], edges)), np.append(edges, len(hybas))):
            if stop > start:
                basins[int(hybas[start])] = np.unique(indexes[start:stop])
    write_dimension(output / "species.parquet", dimension)
    dimension_hash = UnitHash(pa.schema([("source_id", pa.int64())]))
    dimension_hash.update(dimension)
    hashes = {"species": dimension_hash.hexdigest()}

    inputs = digest([units_content_hash((entry.unit_id, entry.content_hash) for entry in entries),
                     file_sha256(relations) if relations is not None else None])
    index_path = output / "units.json"
    index: dict = {}
    if prefix and index_path.is_file():
        index = json.loads(index_path.read_text(encoding="utf-8"))
    done: dict[int, dict] = {}
    for base in range(122):
        known = index.get(unit_key(prefix, f"base:{base}", inputs)) if prefix else None
        target = output / "res7" / f"base_{base}.parquet"
        if (known and target.is_file() and target.stat().st_size == known["bytes"]
                and file_sha256(target) == known["sha256"]):
            done[base] = known["part"]
    complete_key = unit_key(prefix, "complete", inputs) if prefix else None
    if not (complete_key and index.get(complete_key) == sorted(done)):
        spill = output / "spill"
        shutil.rmtree(spill, ignore_errors=True)
        by_pack: dict[str, list[Entry]] = {}
        for entry in entries:
            if entry.rows:
                by_pack.setdefault(entry.pack, []).append(entry)
        state = {"covers": covers, "dimension": dimension, "basins": basins, "skip": set(done), "spill": spill}
        spilled = sum(count for _, count, _ in ordered_map(
            _spill_pack, sorted(by_pack.items()), workers, initializer=_initialize, initargs=(state,), window=4))
        bases = sorted(int(path.name) for path in spill.iterdir()) if spill.is_dir() else []
        index = {unit_key(prefix, f"base:{base}", inputs): index[unit_key(prefix, f"base:{base}", inputs)]
                 for base in done} if prefix else {}
        merged = 0
        for (base, target), part, seconds in ordered_map(
                _assemble_base, [(base, output / "res7" / f"base_{base}.parquet") for base in bases], workers,
                initializer=_initialize, initargs=(state,), window=4):
            merged += part.pop("spilled")
            done[base] = part
            if prefix:
                index[unit_key(prefix, f"base:{base}", inputs)] = {
                    "part": part, "bytes": target.stat().st_size, "sha256": file_sha256(target)}
                atomic_write_json(index_path, index)
            if spans is not None:
                spans.unit(f"base_{base}", seconds, nonzeros=part["nonzeros"])
        if merged != spilled:
            raise ValueError("Spilled and merged entry counts disagree")
        shutil.rmtree(spill, ignore_errors=True)
        if prefix:
            index[complete_key] = sorted(done)
            atomic_write_json(index_path, index)
    wanted = {f"base_{base}.parquet" for base in done}
    for stale in (output / "res7").glob("*"):
        if stale.name not in wanted:
            stale.unlink()
    counts = {"species": len(dimension), "cells": 0, "nonzeros": 0, "units": 0, "partitions": len(done)}
    for base in sorted(done):
        hashes[f"base:{base}"] = done[base]["unit_hash"]
        for name in ("cells", "nonzeros", "units"):
            counts[name] += done[base][name]
    return {**counts, "units_hash": units_content_hash(hashes.items()), "unit_hashes": hashes}
