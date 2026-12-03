"""A partitioned artifact as an index plus packs (identity note §2.1).

A unit is the smallest reusable piece (one species' cover, one basin's cover).
Units are stored many to a pack, one Parquet row group each; the index names,
for every unit, its key, its content hash and where its rows are. The
artifact's content hash covers the sorted (unit ID, unit content hash) pairs
only, so a clean build and an incremental build agree whatever their packs.

A partial index is a valid index: an interrupted build is resumed by the
normal key lookup against whatever the index already names.
"""

from __future__ import annotations

import os
import shutil
import time
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from ark_pipeline.graph.identity import file_sha256, units_content_hash
from ark_pipeline.matrix.incidence import UnitHash

INDEX_SCHEMA = pa.schema([("unit_id", pa.string()), ("unit_key", pa.string()), ("content_hash", pa.string()),
                          ("pack", pa.string()), ("row_group", pa.int32()), ("row_groups", pa.int32()),
                          ("rows", pa.int64())])
# Parquet caps a row group at 2**26 rows and splits larger writes silently, so a
# large unit is written as several whole groups and the index says how many.
GROUP_ROWS = 1 << 25
INDEX_NAME = "index.parquet"


@dataclass(frozen=True)
class Entry:
    unit_id: str
    unit_key: str
    content_hash: str
    pack: str        # file name under `packs/`; empty for a unit without rows
    row_group: int   # first row group of the unit
    row_groups: int
    rows: int


def read_index(root: Path) -> list[Entry]:
    path = root / INDEX_NAME
    if not path.is_file():
        return []
    return [Entry(**row) for row in pq.read_table(path).to_pylist()]


def _write_index(root: Path, entries: list[Entry]) -> None:
    ordered = sorted(entries, key=lambda entry: entry.unit_id)
    table = pa.table({field.name: pa.array([getattr(entry, field.name) for entry in ordered], field.type)
                      for field in INDEX_SCHEMA}, schema=INDEX_SCHEMA)
    temporary = root / (INDEX_NAME + ".tmp")
    pq.write_table(table, temporary, compression="zstd")
    temporary.replace(root / INDEX_NAME)


def read_unit(root: Path, entry: Entry, file: pq.ParquetFile | None = None) -> list[np.ndarray]:
    """The unit's columns in stored order; empty arrays for a unit without rows."""
    if not entry.pack:
        return []
    file = file or pq.ParquetFile(root / "packs" / entry.pack)
    table = file.read_row_groups(list(range(entry.row_group, entry.row_group + entry.row_groups)))
    if len(table) != entry.rows:
        raise ValueError(f"{entry.unit_id}: the pack holds {len(table)} rows, the index says {entry.rows}")
    return [table.column(index).to_numpy() for index in range(table.num_columns)]


class UnitStore:
    """Collect one build's units under `root`, reusing units by key.

    `priors` are other artifacts of the same kind (retained builds). A unit
    whose key is found there, or in `root`'s own index from an interrupted
    run, is referenced in its existing pack instead of being recomputed.
    Packs are flushed by size, unit count or age, whichever comes first, and
    the index is replaced atomically after each flush, so a stopped build
    loses only the units computed since the last flush.

    `sidecar` rows (audit records) travel with each unit's pack.
    """

    def __init__(self, root: Path, schema: pa.Schema, *, priors: tuple[Path, ...] = (),
                 sidecar: pa.Schema | None = None, flush_rows: int = 1 << 26, flush_units: int = 4096,
                 flush_seconds: float = 300.0, group_rows: int = GROUP_ROWS):
        self.root, self.schema, self.sidecar, self.group_rows = root, schema, sidecar, group_rows
        self.flush_rows, self.flush_units, self.flush_seconds = flush_rows, flush_units, flush_seconds
        (root / "packs").mkdir(parents=True, exist_ok=True)
        for stale in (root / "packs").glob("*.tmp"):
            stale.unlink()
        self.known: dict[str, tuple[Path, Entry]] = {}
        for directory in (*priors, root):       # the build's own index wins
            for entry in read_index(directory):
                self.known[entry.unit_key] = (directory, entry)
        self.entries: dict[str, Entry] = {}
        self.pending: list[tuple[str, str, str, list[np.ndarray], list[dict]]] = []
        self.pending_rows = 0
        self.flushed_at = time.monotonic()
        self.computed = self.reused = 0

    def reuse(self, unit_id: str, unit_key: str) -> bool:
        """Reference the unit in an existing pack when its key is known."""
        found = self.known.get(unit_key)
        if found is None:
            return False
        directory, entry = found
        if entry.pack and directory != self.root:
            for name in (entry.pack, self._sidecar_name(entry.pack)):
                source, target = directory / "packs" / name, self.root / "packs" / name
                if source.is_file() and not target.is_file():
                    try:
                        os.link(source, target)
                    except OSError:
                        shutil.copyfile(source, target)
        if entry.pack and not (self.root / "packs" / entry.pack).is_file():
            return False     # the pack is gone; recompute rather than trust the index
        self.entries[unit_id] = replace(entry, unit_id=unit_id)
        self.reused += 1
        return True

    def add(self, unit_id: str, unit_key: str, arrays: list[np.ndarray], sidecar_rows: list[dict] | None = None) -> None:
        hasher = UnitHash(self.schema)
        hasher.update(*arrays)
        self.pending.append((unit_id, unit_key, hasher.hexdigest(), arrays, sidecar_rows or []))
        self.pending_rows += len(arrays[0])
        self.computed += 1
        if (self.pending_rows >= self.flush_rows or len(self.pending) >= self.flush_units
                or time.monotonic() - self.flushed_at >= self.flush_seconds):
            self.flush()

    @staticmethod
    def _sidecar_name(pack: str) -> str:
        return pack.removesuffix(".parquet") + ".audit.parquet"

    def flush(self) -> None:
        """Write pending units as one pack, then name them in the index."""
        self.flushed_at = time.monotonic()
        if not self.pending:
            return
        self.pending.sort(key=lambda unit: unit[0])
        temporary = self.root / "packs" / "pack.tmp"
        placed: list[tuple[str, str, str, int, int, int]] = []
        group = 0
        with pq.ParquetWriter(temporary, self.schema, compression="zstd",
                              column_encoding={self.schema.names[0]: "DELTA_BINARY_PACKED"},
                              use_dictionary=self.schema.names[1:]) as writer:
            for unit_id, key, content, arrays, _ in self.pending:
                rows = len(arrays[0])
                groups = -(-rows // self.group_rows)
                for start in range(0, rows, self.group_rows):
                    writer.write_table(pa.table([array[start:start + self.group_rows] for array in arrays],
                                                schema=self.schema), row_group_size=self.group_rows)
                placed.append((unit_id, key, content, group if rows else -1, groups, rows))
                group += groups
        name = ""
        if group:
            name = f"pack-{file_sha256(temporary)}.parquet"
            temporary.replace(self.root / "packs" / name)
            audit = [row for *_, rows in self.pending for row in rows]
            if self.sidecar is not None and audit:
                side = self.root / "packs" / (self._sidecar_name(name) + ".tmp")
                pq.write_table(pa.Table.from_pylist(audit, schema=self.sidecar), side, compression="zstd")
                side.replace(self.root / "packs" / self._sidecar_name(name))
        else:
            temporary.unlink()
        if group and pq.read_metadata(self.root / "packs" / name).num_row_groups != group:
            raise ValueError("A pack's row groups do not match its units")
        for unit_id, key, content, row_group, groups, rows in placed:
            entry = Entry(unit_id, key, content, name if rows else "", row_group, groups, rows)
            self.entries[unit_id] = entry
            self.known[key] = (self.root, entry)
        self.pending, self.pending_rows = [], 0
        # Units of an interrupted run that this build has not reached stay named.
        own = {entry.unit_id: entry for directory, entry in self.known.values() if directory == self.root}
        _write_index(self.root, list({**own, **self.entries}.values()))

    def finish(self, unit_ids: set[str]) -> dict:
        """Close the build: exactly `unit_ids` remain, unreferenced packs are removed."""
        self.flush()
        missing = unit_ids - set(self.entries)
        if missing:
            raise ValueError(f"{len(missing)} units were never stored, for example {sorted(missing)[:3]}")
        entries = [entry for unit_id, entry in self.entries.items() if unit_id in unit_ids]
        _write_index(self.root, entries)
        used = {entry.pack for entry in entries if entry.pack}
        used |= {self._sidecar_name(pack) for pack in used}
        for path in (self.root / "packs").iterdir():
            if path.name not in used:
                path.unlink()
        return {"units": len(entries), "units_computed": self.computed, "units_reused": self.reused,
                "rows": sum(entry.rows for entry in entries), "packs": len({entry.pack for entry in entries if entry.pack}),
                "units_hash": units_content_hash((entry.unit_id, entry.content_hash) for entry in entries)}
