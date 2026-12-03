"""Footprint test for occurrence records outside mapped ranges (redesign §17).

A record's footprint is the disc of its stated uncertainty radius around its
point. Each record of a mapped species is counted once, per species:

- `inside_records`: its stated resolution-7 cell is in the species' mapped
  range `A`;
- `beyond_records`: outside, and the footprint is disjoint from every range
  cell, so the record lies outside the mapped range beyond its stated
  uncertainty (`precise_beyond_records`: those with a radius of at most 1 km);
- `overlapping_records`: outside, but the footprint may reach a range cell.
  This is unresolved, not concordant;
- `untestable_records`: outside, without a usable footprint: no stated
  radius, a radius of 0 or above `MAX_RADIUS_M`, GBIF's invalid-uncertainty
  flag, suspected coarse coordinates or a suspect-coordinate flag (the
  definitions in `gbif`);
- `introduced_outside_records`: outside and marked introduced; never tested,
  since IUCN ranges default to native origin.

The test is conservative, so `beyond` is never claimed for a footprint that
reaches the range: each range cell is replaced by the disc of radius
`CELL_RADIUS_KM` around its centre, and a record is `beyond` only when every
range centre is farther from its point than its radius plus `CELL_RADIUS_KM`.
Distances are great-circle on a sphere of the mean Earth radius. Range cells
are read from the record's work unit and the six units around it; anything
farther is over 130 km away, well beyond `MAX_RADIUS_M` plus a cell.

Records sharing species, point and radius are tested once. Nothing here is
served; outside-range wording needs review first.
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import h3 as h3lib
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from h3ronpy.vector import cells_to_coordinates
from scipy.spatial import cKDTree

from ark_pipeline.matrix import cells as h3
from ark_pipeline.matrix.incidence import read_dimension
from ark_pipeline.matrix.parallel import ordered_map
from ark_pipeline.occurrences.concordance import _entries, _found_in, _keys, _Units
from ark_pipeline.occurrences.gbif import (
    INTRODUCED_MEANS,
    SUSPECT_COORDINATE_ISSUES,
    SUSPECTED_COARSE,
)

MAX_RADIUS_M = 50_000
# Upper bound on a resolution-7 cell's centre-to-vertex distance; the largest
# found over 100,000 random cells and every pentagon neighbourhood is 1.55 km.
CELL_RADIUS_KM = 2.0
EARTH_RADIUS_KM = 6371.0088
PRECISE_RADIUS_M = 1_000
SPECIES_COLUMNS = ("inside_records", "beyond_records", "precise_beyond_records", "overlapping_records",
                   "untestable_records", "introduced_outside_records", "beyond_cells")


def _sql_path(path: Path | str) -> str:
    return str(path).replace("'", "''")


def record_tuples(con: duckdb.DuckDBPyConnection, points: str, mapping: Path, dimension: np.ndarray,
                  output: Path) -> int:
    """Write the distinct (species, cell, point, radius, introduced) records of mapped species, sorted by cell.

    `points` is a Parquet glob of the record-level table; `mapping` has one
    `iucn_sis_id` per `taxon_key`. `species` indexes `dimension`. Point and
    radius are kept only for testable, non-introduced records, so the others
    collapse to one row per cell. Returns the row count.
    """
    con.register("dimension", pa.table({"iucn_sis_id": pa.array(dimension, pa.int64()),
                                        "species": pa.array(np.arange(len(dimension)), pa.uint32())}))
    introduced = ", ".join(f"'{means}'" for means in INTRODUCED_MEANS)
    suspect = ", ".join(repr(flag) for flag in SUSPECT_COORDINATE_ISSUES)
    radius = "coordinateuncertaintyinmeters"
    testable = (f"{radius} > 0 AND {radius} <= {MAX_RADIUS_M} AND NOT {SUSPECTED_COARSE}"
                f" AND NOT coalesce(list_has_any(issue, [{suspect}]), false)"
                " AND NOT coalesce(list_contains(issue, 'COORDINATE_UNCERTAINTY_METERS_INVALID'), false)")
    con.execute(f"""COPY (
        WITH resolved AS (
            SELECT CAST(m.taxon_key AS VARCHAR) AS taxon_key, d.species
            FROM '{_sql_path(mapping)}' m JOIN dimension d ON d.iucn_sis_id = CAST(m.iucn_sis_id AS BIGINT)),
        records AS (
            SELECT r.species, p.cell,
                   coalesce(upper(CAST(p.establishmentmeans AS VARCHAR)) IN ({introduced}), false) AS introduced,
                   coalesce({testable}, false) AS testable, p.decimallatitude, p.decimallongitude, p.{radius}
            FROM '{_sql_path(points)}' p JOIN resolved r ON r.taxon_key = CAST(p.specieskey AS VARCHAR))
        SELECT species, cell, introduced,
               CASE WHEN testable AND NOT introduced THEN decimallatitude END AS latitude,
               CASE WHEN testable AND NOT introduced THEN decimallongitude END AS longitude,
               CAST(CASE WHEN testable AND NOT introduced THEN {radius} END AS FLOAT) AS radius_m,
               CAST(count(*) AS UINTEGER) AS records
        FROM records GROUP BY ALL ORDER BY cell, species)
        TO '{_sql_path(output)}' (FORMAT parquet, COMPRESSION zstd)""")
    return pq.read_metadata(output).num_rows


def unit_cell_range(unit: int) -> tuple[int, int]:
    """The smallest and largest resolution-7 index under a resolution-2 cell (descendants are contiguous)."""
    low = h3lib.str_to_int(h3lib.cell_to_center_child(h3lib.int_to_str(unit), 7))
    return low, low | sum(6 << 3 * (15 - digit) for digit in range(3, 8))


def _vectors(latitude: np.ndarray, longitude: np.ndarray) -> np.ndarray:
    lat, lng = np.radians(latitude), np.radians(longitude)
    return np.stack([np.cos(lat) * np.cos(lng), np.cos(lat) * np.sin(lng), np.sin(lat)], axis=1)


def _chord(kilometres: np.ndarray) -> np.ndarray:
    return 2 * np.sin(kilometres / (2 * EARTH_RADIUS_KM))


def _unit(task: tuple[int, list[tuple[Path, int] | None], str, int]) -> np.ndarray:
    unit, ring, tuples, species_count = task
    low, high = unit_cell_range(unit)
    table = pq.read_table(tuples, filters=[("cell", ">=", low), ("cell", "<=", high)])
    species = table.column("species").to_numpy()
    cells = table.column("cell").to_numpy()
    introduced = table.column("introduced").to_numpy(zero_copy_only=False)
    radius = table.column("radius_m").to_numpy(zero_copy_only=False).astype(np.float64)
    records = table.column("records").to_numpy().astype(np.int64)
    a_cells, a_species, _ = _entries(ring[0])
    inside = _found_in(_keys(species, cells, 7), _keys(a_species, a_cells, 7))
    tested = ~inside & ~introduced & ~np.isnan(radius)
    overlapping = np.zeros(len(species), bool)
    if tested.any():
        rows = np.flatnonzero(tested)
        wanted = np.unique(species[rows])
        # A dense ring holds hundreds of millions of entries, so each unit is
        # filtered to the tested species as it is read, and cell centres are
        # computed per species rather than for the whole ring.
        cell_parts, species_parts = [], []
        for location in [None, *ring[1:]]:
            part_cells, part_species = (a_cells, a_species) if location is None else _entries(location)[:2]
            keep = np.isin(part_species, wanted)
            cell_parts.append(part_cells[keep])
            species_parts.append(part_species[keep])
        range_cells, range_species = np.concatenate(cell_parts), np.concatenate(species_parts)
        del cell_parts, species_parts
        order = np.argsort(range_species, kind="stable")
        range_cells, range_species = range_cells[order], range_species[order]
        del order
        points = _vectors(table.column("latitude").to_numpy(zero_copy_only=False)[rows],
                          table.column("longitude").to_numpy(zero_copy_only=False)[rows])
        reach = _chord(radius[rows] / 1000 + CELL_RADIUS_KM)
        rows_order = np.argsort(species[rows], kind="stable")
        row_species = species[rows][rows_order]
        for value in wanted:
            start, stop = np.searchsorted(range_species, value), np.searchsorted(range_species, value, side="right")
            if start == stop:
                continue  # no range cell within reach: every footprint is beyond
            at = rows_order[np.searchsorted(row_species, value):np.searchsorted(row_species, value, side="right")]
            centres = pa.record_batch(cells_to_coordinates(pa.array(range_cells[start:stop], pa.uint64())))
            tree = cKDTree(_vectors(centres.column("lat").to_numpy(), centres.column("lng").to_numpy()))
            distance, _ = tree.query(points[at], k=1, distance_upper_bound=reach[at].max())
            overlapping[rows[at]] = distance <= reach[at]
    beyond = tested & ~overlapping
    counts = np.zeros((len(SPECIES_COLUMNS), species_count), dtype=np.int64)
    for row, mask in enumerate((inside & ~introduced, beyond, beyond & (radius <= PRECISE_RADIUS_M),
                                tested & overlapping, ~inside & ~introduced & np.isnan(radius),
                                ~inside & introduced)):
        counts[row] = np.bincount(species[mask], weights=records[mask], minlength=species_count).astype(np.int64)
    distinct = np.unique(_keys(species[beyond], cells[beyond], 7))
    counts[6] = np.bincount((distinct >> np.uint64(15)).astype(np.int64), minlength=species_count)
    return counts


def _units_of(tuples: Path) -> list[int]:
    """Resolution-2 units holding records, read one row group at a time."""
    found: set[int] = set()
    parquet = pq.ParquetFile(tuples)
    for index in range(parquet.num_row_groups):
        cells = parquet.read_row_group(index, columns=["cell"]).column("cell").to_numpy()
        found.update(np.unique(h3.parent(cells, h3.UNIT_RESOLUTION)).tolist())
    return sorted(found)


def build_footprint(range_root: Path, tuples: Path, output: Path, *, workers: int = 1) -> dict:
    """Write `output/species.parquet` (one row per species of `A`'s dimension) and return totals.

    `range_root` is `A` (`species.parquet`, `res7/base_<n>.parquet`); `tuples`
    is `record_tuples`' output over the same dimension. Counts are integer sums
    in unit order, so the output does not depend on `workers`.
    """
    dimension = read_dimension(range_root / "species.parquet")
    ranges = _Units.of(range_root)
    tasks = []
    for unit in _units_of(tuples):
        around = [h3lib.str_to_int(cell) for cell in h3lib.grid_disk(h3lib.int_to_str(unit), 1) if
                  h3lib.str_to_int(cell) != unit]
        tasks.append((unit, [ranges.found.get(unit), *(ranges.found.get(cell) for cell in sorted(around))],
                      str(tuples), len(dimension)))
    totals = np.zeros((len(SPECIES_COLUMNS), len(dimension)), dtype=np.int64)
    for _, counts, _ in ordered_map(_unit, tasks, workers):
        totals += counts
    output.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table({"iucn_sis_id": pa.array(dimension, pa.int64()),
                             **{name: pa.array(totals[row], pa.int64()) for row, name in enumerate(SPECIES_COLUMNS)}}),
                   output / "species.parquet", compression="zstd")
    return {"units": len(tasks), **{name: int(totals[row].sum()) for row, name in enumerate(SPECIES_COLUMNS)},
            "species_with_beyond_records": int((totals[1] > 0).sum())}
