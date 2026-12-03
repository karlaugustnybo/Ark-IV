"""Cover each unit with the unchanged kernel, reusing units by key.

A unit's output is its sorted unique `(cell, attribute code)` rows. Polygons go
through `spatial_sources`' worker entry point, so the kernel, its repair and
simplification decisions, tile parallelism and the compact transport of large
results are today's. Points are the cell containing the coordinate.

Only rows of units whose key is unknown reach the kernel. A source with no
such row is not opened.

A unit is one species across every source, so its rows can arrive far apart
(points first, then several archives, rows interleaved within one). Partial
covers of units still waiting for rows are held in memory up to `spill_bytes`,
then moved to append-only scratch files beside the output and read back when
the unit closes. Parent memory is then bounded by that budget plus the largest
single unit, as it was bounded by the largest row in today's pair writer.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import multiprocessing
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from h3ronpy.vector import coordinates_to_cells

from ark_pipeline.cli.spatial_sources import (
    GeometryWorkerFailure,
    _initialize_worker,
    _process_tagged_bounded,
)
from ark_pipeline.covers.rows import Batch, Source, unit_inputs
from ark_pipeline.covers.units import UnitStore
from ark_pipeline.graph.identity import unit_key
from ark_pipeline.spatial.coverage import GeometryCoverageError, SpatialProfile

COVER_SCHEMA = pa.schema([("cell", pa.uint64()), ("code", pa.uint32())])
AUDIT_SCHEMA = pa.schema([
    ("unit_id", pa.string()), ("source", pa.string()), ("layer", pa.string()), ("row", pa.int64()),
    ("code", pa.uint32()), ("original_valid", pa.bool_()), ("repair_method", pa.string()),
    ("validity_issue", pa.string()), ("relative_planar_area_change", pa.float64()),
    ("candidate_cells", pa.int64()), ("output_cells", pa.int64()), ("kernel_seconds", pa.float64()),
    ("decision_simplification_applied", pa.bool_()), ("decision_simplification_bound_metres", pa.float64()),
    ("decision_simplification_audit", pa.string())])


class _Open:
    """A unit whose rows are still arriving."""

    def __init__(self, remaining: int):
        self.remaining, self.cells, self.codes, self.audit = remaining, [], [], []
        self.spilled: list[tuple[int, int]] = []  # (first row, rows) in the spill files

    @property
    def held_bytes(self) -> int:
        return sum(array.nbytes for array in self.cells) + sum(array.nbytes for array in self.codes)


class _Spill:
    """Append-only scratch files of partial covers, read back by row range."""

    def __init__(self, directory: Path):
        self.paths = directory / "cells.bin", directory / "codes.bin"
        self.files = [path.open("w+b") for path in self.paths]
        self.rows = 0

    def write(self, cells: np.ndarray, codes: np.ndarray) -> tuple[int, int]:
        cells.astype(np.uint64, copy=False).tofile(self.files[0])
        codes.astype(np.uint32, copy=False).tofile(self.files[1])
        start, self.rows = self.rows, self.rows + len(cells)
        return start, len(cells)

    def read(self, start: int, rows: int) -> tuple[np.ndarray, np.ndarray]:
        for file in self.files:
            file.flush()
        return (np.fromfile(self.paths[0], dtype=np.uint64, count=rows, offset=start * 8),
                np.fromfile(self.paths[1], dtype=np.uint32, count=rows, offset=start * 4))

    def close(self) -> None:
        for file in self.files:
            file.close()


CODE_BITS = 25  # route bit 24 and three attribute bytes (`rows.attribute_codes`)


def _sorted_unique(cells: np.ndarray, codes: np.ndarray, resolution: int) -> list[np.ndarray]:
    """Rows ordered by (cell, code) without duplicates.

    Every unit passes through here in the one parent process, so it is kept
    cheap. One code over ascending cells, the shape of a single polygon's
    kernel output, needs no sort. Otherwise the 7 + 3r bits in which cells of
    resolution r differ (base cell and digits) and the code form one integer,
    which sorts several times faster than a two-key `lexsort`; the cell's
    fixed header and trailing unused digits are put back afterwards.
    """
    if len(cells) and codes.min() == codes.max() and np.all(cells[1:] > cells[:-1]):
        return [cells, codes]
    variable = 7 + 3 * resolution
    if variable + CODE_BITS > 64 or (len(codes) and int(codes.max()) >> CODE_BITS):
        order = np.lexsort((codes, cells))
        cells, codes = cells[order], codes[order]
        keep = np.ones(len(cells), dtype=bool)
        keep[1:] = (cells[1:] != cells[:-1]) | (codes[1:] != codes[:-1])
        return [cells[keep], codes[keep]]
    trailing = np.uint64(3 * (15 - resolution))
    fixed = np.uint64((1 << 59) | (resolution << 52) | ((1 << int(trailing)) - 1))
    keys = ((cells >> trailing) & np.uint64((1 << variable) - 1)) << np.uint64(CODE_BITS)
    keys |= codes.astype(np.uint64)
    keys.sort()
    keep = np.ones(len(keys), dtype=bool)
    keep[1:] = keys[1:] != keys[:-1]
    keys = keys[keep]
    return [((keys >> np.uint64(CODE_BITS)) << trailing) | fixed,
            (keys & np.uint64((1 << CODE_BITS) - 1)).astype(np.uint32)]


def build_covers(sources: list[Source], rows_path: Path, output: Path, profile: SpatialProfile, prefix: str, *,
                 workers: int = 1, priors: tuple[Path, ...] = (), spans=None, spill_bytes: int = 2 << 30,
                 **store_options) -> dict:
    """Write the cover artifact at `output` for the rows ingested at `rows_path`.

    `sources` must be the ones that were ingested, in the same order: every
    row sent to the kernel is checked against its recorded geometry hash.
    Returns counts and `units_hash`, the artifact's content hash.
    """
    rows = pq.read_table(rows_path)
    inputs = unit_inputs(rows)
    store = UnitStore(output, COVER_SCHEMA, priors=priors, sidecar=AUDIT_SCHEMA, **store_options)
    keys = {unit_id: unit_key(prefix, unit_id, input_hash) for unit_id, (input_hash, _) in inputs.items()}
    open_units = {unit_id: _Open(inputs[unit_id][1]) for unit_id in inputs if not store.reuse(unit_id, keys[unit_id])}
    expected: dict[str, tuple[list[str], np.ndarray, list[bytes]]] = {}
    names = rows["source"].to_pylist()
    for source in dict.fromkeys(names):
        part = rows.filter(pa.compute.equal(rows["source"], source))
        expected[source] = (part["namespace"].to_pylist(), part["source_id"].to_numpy(),
                            part["geometry_sha256"].to_pylist())
    kernel_seconds = 0.0
    held = {"bytes": 0, "spilled_rows": 0}
    scratch = tempfile.TemporaryDirectory(dir=output.parent, prefix=f".{output.name}-spill-")
    spill = _Spill(Path(scratch.name))

    def close(unit_id: str) -> None:
        unit = open_units.pop(unit_id)
        held["bytes"] -= unit.held_bytes
        pieces = [spill.read(start, rows) for start, rows in unit.spilled] + list(zip(unit.cells, unit.codes))
        cells = np.concatenate([piece[0] for piece in pieces]) if pieces else np.empty(0, dtype=np.uint64)
        codes = np.concatenate([piece[1] for piece in pieces]) if pieces else np.empty(0, dtype=np.uint32)
        store.add(unit_id, keys[unit_id], _sorted_unique(cells, codes, profile.resolution), unit.audit)

    def spill_open_units() -> None:
        for unit in open_units.values():
            if unit.cells:
                unit.spilled.append(spill.write(np.concatenate(unit.cells), np.concatenate(unit.codes)))
                held["spilled_rows"] += unit.spilled[-1][1]
                unit.cells, unit.codes = [], []
        held["bytes"] = 0

    def accept(unit_id: str, cells: np.ndarray, code: int, audit: dict) -> None:
        unit = open_units[unit_id]
        unit.cells.append(cells)
        unit.codes.append(np.full(len(cells), code, dtype=np.uint32))
        held["bytes"] += cells.nbytes + unit.codes[-1].nbytes
        unit.audit.append({"unit_id": unit_id, "output_cells": len(cells), **audit})
        unit.remaining -= 1
        if not unit.remaining:
            close(unit_id)
        elif held["bytes"] > spill_bytes:
            spill_open_units()

    def wanted(source: Source):
        """(batch, row index, unit ID) for every row of a unit that must be computed."""
        namespaces, ids, hashes = expected.get(source.name, ([], np.empty(0, dtype=np.int64), []))
        if not any(f"{namespace}:{int(source_id)}" in open_units for namespace, source_id in zip(namespaces, ids)):
            return
        position = 0
        for batch in source.batches():
            size = len(batch.ids)
            if position + size > len(ids) or not np.array_equal(batch.ids, ids[position:position + size]):
                raise ValueError(f"{source.name} no longer matches its ingested rows")
            selected = [(index, f"{batch.namespace}:{int(batch.ids[index])}") for index in range(size)]
            selected = [(index, unit_id) for index, unit_id in selected if unit_id in open_units]
            yield batch, position, selected
            position += size
        if position != len(ids):
            raise ValueError(f"{source.name} has fewer rows than were ingested")

    def audit_base(batch: Batch, index: int, code: int) -> dict:
        return {"source": batch.source, "layer": batch.layer, "row": int(batch.rows[index]), "code": code}

    def polygon_work():
        for source in sources:
            if source.kind != "polygon":
                continue
            for batch, position, selected in wanted(source):
                codes = batch.codes()
                tasks = []
                for index, unit_id in selected:
                    wkb = batch.wkb[index]
                    if hashlib.sha256(wkb).digest() != expected[source.name][2][position + index]:
                        raise ValueError(f"{source.name} row {int(batch.rows[index])} changed since ingest")
                    tasks.append(((unit_id, audit_base(batch, index, int(codes[index]))),
                                  (wkb, {"id": unit_id, "source_kind": batch.namespace})))
                # Start expensive geometry preparation before small jobs drain.
                tasks.sort(key=lambda task: len(task[1][0]), reverse=True)
                yield from tasks

    for source in sources:
        if source.kind == "point":
            for batch, _, selected in wanted(source):
                if not selected:
                    continue
                codes = batch.codes()
                pick = np.array([index for index, _ in selected])
                cells = np.asarray(coordinates_to_cells(pa.array(batch.points[pick, 0]), pa.array(batch.points[pick, 1]),
                                                        profile.resolution), dtype=np.uint64)
                for (index, unit_id), cell in zip(selected, cells, strict=True):
                    accept(unit_id, np.array([cell], dtype=np.uint64), int(codes[index]),
                           audit_base(batch, index, int(codes[index])))

    context = multiprocessing.get_context("spawn")
    needs_kernel = bool(open_units)
    with contextlib.ExitStack() as stack:
        stack.callback(scratch.cleanup)
        stack.callback(spill.close)
        executor = None
        if needs_kernel and workers > 1:
            manager = stack.enter_context(context.Manager())
            executor = stack.enter_context(ProcessPoolExecutor(
                max_workers=workers, mp_context=context, initializer=_initialize_worker,
                initargs=(profile, context.BoundedSemaphore(workers), workers, manager.dict())))
        elif needs_kernel:
            _initialize_worker(profile)
        try:
            for (unit_id, audit), result in (_process_tagged_bounded(executor, polygon_work()) if needs_kernel else ()):
                if isinstance(result, GeometryWorkerFailure):
                    raise GeometryCoverageError(
                        f"{audit['source']} row {audit['row']} ({unit_id}) failed: {result.message}")
                coverage = result.coverage
                kernel_seconds += result.wall_seconds
                if spans is not None and result.wall_seconds >= 1.0:
                    spans.unit(f"{unit_id}:{audit['row']}", result.wall_seconds, cells=int(coverage.cells.size))
                accept(unit_id, np.asarray(coverage.cells, dtype=np.uint64), audit["code"], {
                    **audit, "original_valid": coverage.repair.original_valid,
                    "repair_method": coverage.repair.method,
                    "validity_issue": coverage.repair.original_validity_issue,
                    "relative_planar_area_change": coverage.repair.relative_planar_area_change,
                    "candidate_cells": coverage.candidate_cells, "kernel_seconds": result.wall_seconds,
                    "decision_simplification_applied": coverage.decision_simplification_applied,
                    "decision_simplification_bound_metres": coverage.decision_simplification_bound_metres,
                    "decision_simplification_audit": json.dumps(coverage.decision_simplification_audit)})
        finally:
            # Whatever stopped the run, finished units stay reusable.
            store.flush()
    if open_units:
        raise ValueError(f"{len(open_units)} units did not receive all their rows")
    return {**store.finish(set(inputs)), "source_rows": len(rows), "kernel_seconds": kernel_seconds,
            "spilled_rows": held["spilled_rows"]}
