"""Concordance of mapped ranges `A` and occurrence presence `G` (redesign §17).

Both matrices share a species dimension and the partition layout, so every
comparison runs per resolution-2 work unit and is summed in unit order.

Per species:

- `range_cells`: |A_s|; `occurrence_cells`: |G_s|;
- `concordant_cells`: |A_s ∩ G_s|, occurrence cells inside the mapped range;
- `outside_cells`: |G_s \\ A_s|, split by how near the mapped range they are,
  measured by shared H3 parents rather than distance: `outside_same_res5`
  (a range cell has the same resolution-5 parent, edge about 8.5 km),
  `outside_same_res3` (same resolution-3 parent, edge about 60 km, but not the
  same resolution-5 parent) and `outside_farther`. Shared parents are coarse
  bins, not distances: a cell just across a parent's edge counts as farther.
  A shared parent at resolution 3 or 5 implies the same resolution-2 unit, so
  the per-unit test is exact;
- the same three outside counts restricted to `PRECISE` entries, and outside
  cells whose only evidence is `INTRODUCED`-flagged is counted separately.

Wording, per the concordance proposal: an outside cell is a record outside the
mapped range, which may be an error, a vagrant, an introduction or a real range
gap; a range cell without records is "no records", never absence.

Per resolution-3 cell: species with occurrence evidence, with concordant
evidence, and with evidence outside their mapped range.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from ark_pipeline.matrix import cells as h3
from ark_pipeline.matrix.incidence import read_dimension
from ark_pipeline.matrix.parallel import ordered_map
from ark_pipeline.occurrences.presence import INTRODUCED, PRECISE

SPECIES_COLUMNS = ("range_cells", "occurrence_cells", "concordant_cells", "outside_same_res5", "outside_same_res3",
                   "outside_farther", "precise_outside_same_res5", "precise_outside_same_res3",
                   "precise_outside_farther", "outside_with_introduced_record")
# Digits below the resolution-2 unit: resolutions 3-7 (15 bits), 3-5 (9 bits), 3 (3 bits).
_DIGITS = {7: (24, 15), 5: (30, 9), 3: (36, 3)}


def _local(cells: np.ndarray, resolution: int) -> np.ndarray:
    shift, bits = _DIGITS[resolution]
    return (cells >> np.uint64(shift)) & np.uint64((1 << bits) - 1)


def _keys(species: np.ndarray, cells: np.ndarray, resolution: int) -> np.ndarray:
    return (species.astype(np.uint64) << np.uint64(_DIGITS[resolution][1])) | _local(cells, resolution)


@dataclass
class _Units:
    """Work units of one matrix: resolution-2 unit cell to (file, row group)."""

    found: dict[int, tuple[Path, int]] = field(default_factory=dict)

    @classmethod
    def of(cls, root: Path) -> _Units:
        units = cls()
        for path in sorted((root / "res7").glob("base_*.parquet")):
            metadata = pq.read_metadata(path)
            for index in range(metadata.num_row_groups):
                first = metadata.row_group(index).column(0).statistics.min
                units.found[int(h3.parent(np.array([first], np.uint64), h3.UNIT_RESOLUTION)[0])] = (path, index)
        return units


def _entries(location: tuple[Path, int] | None) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    if location is None:
        return np.empty(0, np.uint64), np.empty(0, np.uint32), np.empty(0, np.uint8)
    table = pq.ParquetFile(location[0]).read_row_group(location[1], columns=["cell", "species", "support"])
    return tuple(table.column(name).to_numpy() for name in ("cell", "species", "support"))


def _found_in(keys: np.ndarray, reference: np.ndarray) -> np.ndarray:
    """Which of `keys` occur in `reference`, searching the (small) distinct keys rather than sorting `reference`."""
    distinct, inverse = np.unique(keys, return_inverse=True)
    found = np.zeros(len(distinct), bool)
    if len(distinct) and len(reference):
        at = np.minimum(np.searchsorted(distinct, reference), len(distinct) - 1)
        found[at[distinct[at] == reference]] = True
    return found[inverse]


def _unit(range_location, occurrence_location, species_count: int) -> tuple[np.ndarray, pa.Table]:
    a_cells, a_species, _ = _entries(range_location)
    g_cells, g_species, g_support = _entries(occurrence_location)
    counts = np.zeros((len(SPECIES_COLUMNS), species_count), dtype=np.int64)
    counts[0] = np.bincount(a_species, minlength=species_count)
    counts[1] = np.bincount(g_species, minlength=species_count)
    # Only range entries of species with records in this unit can match; G is far sparser than A.
    recorded = np.zeros(species_count, bool)
    recorded[g_species] = True
    keep = recorded[a_species]
    a_cells, a_species = a_cells[keep], a_species[keep]
    inside = _found_in(_keys(g_species, g_cells, 7), _keys(a_species, a_cells, 7))
    near5 = _found_in(_keys(g_species, g_cells, 5), _keys(a_species, a_cells, 5)) & ~inside
    near3 = _found_in(_keys(g_species, g_cells, 3), _keys(a_species, a_cells, 3)) & ~inside & ~near5
    farther = ~inside & ~near5 & ~near3
    precise = (g_support & PRECISE) != 0
    introduced = (g_support & INTRODUCED) != 0
    for row, mask in enumerate((inside, near5, near3, farther, near5 & precise, near3 & precise, farther & precise,
                                ~inside & introduced), start=2):
        counts[row] = np.bincount(g_species[mask], minlength=species_count)

    # Resolution-3 layer: distinct species per resolution-3 cell for each kind of evidence.
    parents = h3.parent(g_cells, 3)
    layer = {}
    for name, mask in (("occurrence_species", np.ones(len(g_cells), bool)), ("concordant_species", inside),
                       ("outside_species", ~inside)):
        pairs = np.unique(np.stack([parents[mask], g_species[mask].astype(np.uint64)]), axis=1)
        layer[name] = pairs[0]
    cells = np.unique(layer["occurrence_species"])
    columns = {"h3_cell": pa.array(cells, pa.uint64())}
    for name, owners in layer.items():
        columns[name] = pa.array(np.searchsorted(owners, cells, side="right") - np.searchsorted(owners, cells, side="left"),
                                 pa.uint32())
    return counts, pa.table(columns)


def _batch(task: tuple[list[tuple], int]) -> tuple[np.ndarray, list[pa.Table]]:
    """Sum a run of units in one worker, so each worker returns one species-length array, not one per unit."""
    pairs, species_count = task
    totals = np.zeros((len(SPECIES_COLUMNS), species_count), dtype=np.int64)
    layers = []
    for range_location, occurrence_location in pairs:
        counts, layer = _unit(range_location, occurrence_location, species_count)
        totals += counts
        if layer.num_rows:
            layers.append(layer)
    return totals, layers


def build_concordance(range_root: Path, occurrence_root: Path, output: Path, *, workers: int = 1) -> dict:
    """Write `output/species.parquet` and `output/res3.parquet`; return totals.

    Both roots hold `species.parquet` and `res7/base_<n>.parquet` with the same
    species dimension. Units run in `workers` processes; counts are integer
    sums and the layer is sorted by cell, so the output does not depend on it.
    """
    dimension = read_dimension(range_root / "species.parquet")
    if not np.array_equal(dimension, read_dimension(occurrence_root / "species.parquet")):
        raise ValueError("A and G must share one species dimension")
    ranges, occurrences = _Units.of(range_root), _Units.of(occurrence_root)
    pairs = [(ranges.found.get(unit), occurrences.found.get(unit)) for unit in sorted(set(ranges.found) | set(occurrences.found))]
    size = max(1, -(-len(pairs) // (workers * 8)))
    batches = [(pairs[start:start + size], len(dimension)) for start in range(0, len(pairs), size)]
    totals = np.zeros((len(SPECIES_COLUMNS), len(dimension)), dtype=np.int64)
    layers = []
    for _, (counts, batch_layers), _ in ordered_map(_batch, batches, workers):
        totals += counts
        layers.extend(batch_layers)
    output.mkdir(parents=True, exist_ok=True)
    species = pa.table({"iucn_sis_id": pa.array(dimension, pa.int64()),
                        **{name: pa.array(totals[row], pa.int64()) for row, name in enumerate(SPECIES_COLUMNS)}})
    pq.write_table(species, output / "species.parquet", compression="zstd")
    res3 = pa.concat_tables(layers) if layers else pa.table({"h3_cell": pa.array([], pa.uint64())})
    if layers:
        # A resolution-3 cell lies in one unit, so units never repeat a cell; order is unit order.
        res3 = res3.sort_by("h3_cell")
    pq.write_table(res3, output / "res3.parquet", compression="zstd")
    with_records = totals[1] > 0
    return {"species": len(dimension), "species_with_occurrences": int(with_records.sum()),
            "species_with_range_and_occurrences": int((with_records & (totals[0] > 0)).sum()),
            **{name: int(totals[row].sum()) for row, name in enumerate(SPECIES_COLUMNS)},
            "res3_cells": res3.num_rows}
