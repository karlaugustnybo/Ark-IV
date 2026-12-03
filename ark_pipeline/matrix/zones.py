"""Zone × cell matrices `Z` (redesign §7, identity note §2.4).

One artifact per zone framework, cell-major, with the same partition function
and work units as `A`. The geometry test is today's tile boundary policy,
unchanged: a cell belongs to every zone its polygon intersects, so zones may
overlap and this is cell membership, not an exact area share.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from ark_pipeline.builders.spatial_analytics import mapped_cell_geometries
from ark_pipeline.graph.identity import units_content_hash
from ark_pipeline.matrix.incidence import UnitHash, partition_base, unit_tasks
from ark_pipeline.matrix.parallel import ordered_map
from ark_pipeline.tile_spatial import BoundaryBatchIndex

ZONE_SCHEMA = pa.schema([("cell", pa.uint64()), ("zone", pa.uint32())])
BOUNDARY_POLICY = "tile-any-intersection-antimeridian-safe-v1"
_indexes: dict[str, BoundaryBatchIndex] = {}
_order: dict[str, np.ndarray] = {}


def zone_codes(index: BoundaryBatchIndex) -> list[str]:
    """The framework's zone dimension: its codes, sorted."""
    if not index.codes or any(not code for code in index.codes) or len(set(index.codes)) != len(index.codes):
        raise ValueError("Boundary codes must be nonempty and unique")
    return sorted(index.codes)


def initialize(boundaries: dict[str, Path]) -> None:
    """Load each framework's boundary index once per worker."""
    global _indexes, _order
    _indexes = {name: BoundaryBatchIndex.from_path(path) for name, path in sorted(boundaries.items())}
    _order = {name: np.argsort(np.argsort(np.array(index.codes, dtype=object)))
              for name, index in _indexes.items()}


def unit_zones(task: tuple[Path, int], batch_cells: int = 4096) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Zone memberships of one work unit's mapped cells, per framework, sorted by (cell, zone)."""
    path, unit = task
    cells = np.unique(pq.ParquetFile(path).read_row_group(unit, columns=["cell"]).column(0).to_numpy())
    found: dict[str, tuple[list, list]] = {name: ([], []) for name in _indexes}
    for start in range(0, len(cells), batch_cells):
        batch = cells[start:start + batch_cells]
        geometries = mapped_cell_geometries(batch.tolist())
        for name, index in _indexes.items():
            position = {code: rank for code, rank in zip(index.codes, _order[name], strict=True)}
            for cell, codes in zip(batch, index.codes_for_geometries(geometries), strict=True):
                for zone in sorted({position[code] for code in codes}):
                    found[name][0].append(cell)
                    found[name][1].append(zone)
    return {name: (np.array(cells_, dtype=np.uint64), np.array(zones, dtype=np.uint32))
            for name, (cells_, zones) in found.items()}


class ZoneWriter:
    """Write one framework's partition; one row group per nonempty work unit."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path, self.temporary = path, path.with_name(path.name + ".tmp")
        self.writer = pq.ParquetWriter(self.temporary, ZONE_SCHEMA, compression="zstd")
        self.hasher, self.rows = UnitHash(ZONE_SCHEMA), 0

    def write(self, cells: np.ndarray, zones: np.ndarray) -> None:
        if len(cells):
            self.writer.write_table(pa.table([cells, zones], schema=ZONE_SCHEMA), row_group_size=len(cells))
            self.hasher.update(cells, zones)
            self.rows += len(cells)

    def close(self) -> dict:
        self.writer.close()
        self.temporary.replace(self.path)
        return {"memberships": self.rows, "unit_hash": self.hasher.hexdigest()}


def read_zones(path: Path, first_cell: int, last_cell: int) -> tuple[np.ndarray, np.ndarray]:
    """Memberships of cells in [first_cell, last_cell]; row-group statistics prune the read."""
    if not path.is_file():
        return np.empty(0, dtype=np.uint64), np.empty(0, dtype=np.uint32)
    table = pq.read_table(path, filters=[("cell", ">=", first_cell), ("cell", "<=", last_cell)])
    return table.column("cell").to_numpy(), table.column("zone").to_numpy()


def build_zones(matrix_root: Path, boundaries: dict[str, Path], output: Path, *, workers: int = 1,
                spans=None) -> dict:
    """Write `output/<framework>/zones.parquet` and `base_<n>.parquet` for the matrix's mapped cells."""
    if not boundaries:
        raise ValueError("No boundary catalogues")
    hashes, counts = {}, {"memberships": 0, "units": 0}
    for name, path in sorted(boundaries.items()):
        codes = zone_codes(BoundaryBatchIndex.from_path(path))
        (output / name).mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.table({"code": pa.array(codes, pa.string())}), output / name / "zones.parquet",
                       compression="zstd")
        hashes[f"{name}:zones"] = units_content_hash(enumerate_codes(codes))
    writers: dict[str, ZoneWriter] = {}
    current = None

    def close() -> None:
        for name, writer in writers.items():
            done = writer.close()
            counts["memberships"] += done["memberships"]
            hashes[f"{name}:base:{current}"] = done["unit_hash"]
        writers.clear()

    for (path, unit), found, seconds in ordered_map(unit_zones, unit_tasks(matrix_root), workers,
                                                    initializer=initialize, initargs=(boundaries,)):
        base = partition_base(path)
        if base != current:
            close()
            current = base
            writers.update({name: ZoneWriter(output / name / f"base_{base}.parquet") for name in sorted(boundaries)})
        for name, (cells, zones) in found.items():
            writers[name].write(cells, zones)
        counts["units"] += 1
        if spans is not None:
            spans.unit(f"{path.stem}:{unit}", seconds)
    close()
    return {**counts, "boundary_policy": BOUNDARY_POLICY, "units_hash": units_content_hash(hashes.items()),
            "unit_hashes": hashes}


def enumerate_codes(codes: list[str]) -> list[tuple[str, str]]:
    return [(str(position), code) for position, code in enumerate(codes)]
