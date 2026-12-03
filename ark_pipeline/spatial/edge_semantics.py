"""Planar versus geodesic edge semantics, measured on a fixture (redesign research stages).

The coverage kernel reads a polygon edge as a straight line in longitude and
latitude (planar). A geodesic reading takes the same two vertices as a great
circle arc. The two agree for short edges and diverge for long edges away from
the equator, where the arc bows poleward.

The geodesic reading is emulated without a new kernel: every source edge is
densified along its great circle to segments of at most `max_segment_m`, and
the unchanged planar kernel covers the result. At a 100 m segment the
remaining chord error is below a metre at any latitude below 89°, against
resolution-7 edges of about 1.2 km. H3 cell edges are themselves arcs; at
resolution 7 the planar reading of a cell edge is off by well under a metre
except at the poles, so they are left as the kernel draws them.

`python -m ark_pipeline.spatial.edge_semantics fixture [profile]` prints one
JSON object per fixture polygon. `... census <data root> [profile [sample workers]]` measures,
over a data root's eligible IUCN range polygons, how far each polygon's
longest-bowing edge would move under the geodesic reading, and with a
sample covers rows of each bin from 100 m up both ways; it prints counts
only. This module changes no default: planar remains the only implemented
profile value.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import shapely
from shapely.geometry import MultiPolygon, Polygon
from shapely.geometry.base import BaseGeometry

from ark_pipeline.spatial.coverage import exact_intersecting_cells_native, load_spatial_profile

EARTH_RADIUS_M = 6_371_008.8
DEFAULT_PROFILE = Path(__file__).resolve().parents[2] / "config/profiles/any-touch-v2.toml"


def _unit(lon: np.ndarray, lat: np.ndarray) -> np.ndarray:
    lon, lat = np.radians(lon), np.radians(lat)
    return np.stack([np.cos(lat) * np.cos(lon), np.cos(lat) * np.sin(lon), np.sin(lat)], axis=-1)


def _lonlat(vectors: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    return np.degrees(np.arctan2(vectors[..., 1], vectors[..., 0])), np.degrees(np.arcsin(np.clip(vectors[..., 2], -1, 1)))


def great_circle_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    u, v = _unit(np.array([a[0], b[0]]), np.array([a[1], b[1]]))
    return float(EARTH_RADIUS_M * np.arctan2(np.linalg.norm(np.cross(u, v)), np.dot(u, v)))


def _arc(a: tuple[float, float], b: tuple[float, float], max_segment_m: float) -> list[tuple[float, float]]:
    """Points from `a` towards `b` along the great circle, `b` excluded, longitudes continuous from `a`."""
    pieces = int(np.ceil(great_circle_m(a, b) / max_segment_m))
    if pieces <= 1:
        return [a]
    u, v = _unit(np.array([a[0], b[0]]), np.array([a[1], b[1]]))
    angle = np.arctan2(np.linalg.norm(np.cross(u, v)), np.dot(u, v))
    t = np.arange(pieces)[:, None] / pieces
    points = (np.sin((1 - t) * angle) * u + np.sin(t * angle) * v) / np.sin(angle)
    lon, lat = _lonlat(points)
    lon = a[0] + (lon - a[0] + 180) % 360 - 180
    return list(zip(lon.tolist(), lat.tolist(), strict=True))


def _ring(coords, max_segment_m: float) -> list[tuple[float, float]]:
    points = [(float(x), float(y)) for x, y, *_ in coords]
    dense: list[tuple[float, float]] = []
    for a, b in zip(points[:-1], points[1:], strict=True):
        dense.extend(_arc(a, b, max_segment_m))
    dense.append(points[-1])
    return dense


def geodesic_densify(geometry: BaseGeometry, max_segment_m: float = 100.0) -> BaseGeometry:
    """The polygon whose edges follow great circles between the source vertices."""
    def polygon(part: Polygon) -> Polygon:
        return Polygon(_ring(part.exterior.coords, max_segment_m),
                       [_ring(hole.coords, max_segment_m) for hole in part.interiors])
    if isinstance(geometry, Polygon):
        return polygon(geometry)
    if isinstance(geometry, MultiPolygon):
        return MultiPolygon([polygon(part) for part in geometry.geoms])
    raise TypeError("Edge semantics compares polygonal geometries only")


def max_edge_deviation_m(geometry: BaseGeometry) -> float:
    """Largest distance between an edge's planar and great-circle midpoints."""
    rings = [ring for part in getattr(geometry, "geoms", [geometry]) for ring in (part.exterior, *part.interiors)]
    worst = 0.0
    for ring in rings:
        points = [(float(x), float(y)) for x, y, *_ in ring.coords]
        for a, b in zip(points[:-1], points[1:], strict=True):
            planar = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
            middle = _unit(np.array([a[0], b[0]]), np.array([a[1], b[1]])).sum(axis=0)
            middle = _lonlat(middle / np.linalg.norm(middle))
            worst = max(worst, great_circle_m(planar, (float(middle[0]), float(middle[1]))))
    return worst


def edge_deviations(geometries: np.ndarray) -> np.ndarray:
    """Per geometry, `max_edge_deviation_m` vectorized over every ring edge.

    Edges spanning more than 180° of longitude are antimeridian seams of a
    split polygon, not edges, and are skipped.
    """
    parts, part_owner = shapely.get_parts(geometries, return_index=True)
    rings, ring_part = shapely.get_rings(parts, return_index=True)
    owner = part_owner[ring_part]
    coords, ring = shapely.get_coordinates(rings, return_index=True)
    edge = (ring[1:] == ring[:-1]) & (np.abs(np.diff(coords[:, 0])) <= 180)
    a, b = coords[:-1][edge], coords[1:][edge]
    middle = _unit(a[:, 0], a[:, 1]) + _unit(b[:, 0], b[:, 1])
    lon, lat = _lonlat(middle / np.linalg.norm(middle, axis=1, keepdims=True))
    u, v = _unit((a[:, 0] + b[:, 0]) / 2, (a[:, 1] + b[:, 1]) / 2), _unit(lon, lat)
    distance = EARTH_RADIUS_M * np.arctan2(np.linalg.norm(np.cross(u, v), axis=1), np.einsum("ij,ij->i", u, v))
    result = np.zeros(len(geometries))
    np.maximum.at(result, owner[ring[:-1][edge]], distance)
    return result


DEVIATION_BINS_M = (10.0, 100.0, 1_000.0, 10_000.0)
DEVIATION_LABELS = ("<10 m", "10-100 m", "100 m-1 km", "1-10 km", ">=10 km")


def census(data_root: Path, profile, sample_per_bin: int = 0, seed: int = 0) -> tuple[dict, dict[str, list[bytes]]]:
    """(counts, samples): eligible IUCN range polygons and species by their largest edge deviation.

    With `sample_per_bin`, `samples` holds a seeded reservoir sample of WKB rows
    from each bin of 100 m and above, for `sample_changes`.
    """
    from ark_pipeline.covers.rows import PolygonArchive, production_inputs

    rng = np.random.default_rng(seed)
    rows, species = np.zeros(len(DEVIATION_LABELS), np.int64), {}
    reservoirs: dict[int, list[bytes]] = {b: [] for b in range(2, len(DEVIATION_LABELS))}
    for source in production_inputs(data_root, profile).sources:
        if not isinstance(source, PolygonArchive):
            continue
        for batch in source.batches():
            wkb = np.asarray(batch.wkb, dtype=object)
            deviation = edge_deviations(shapely.from_wkb(wkb))
            bins = np.searchsorted(DEVIATION_BINS_M, deviation)
            if sample_per_bin:
                for position in np.flatnonzero(bins >= 2):
                    seen, reservoir = rows[bins[position]] + 1, reservoirs[int(bins[position])]
                    if len(reservoir) < sample_per_bin:
                        reservoir.append(wkb[position])
                    elif (slot := rng.integers(seen)) < sample_per_bin:
                        reservoir[slot] = wkb[position]
                    rows[bins[position]] += 1
                rows += np.bincount(bins[bins < 2], minlength=len(rows))
            else:
                rows += np.bincount(bins, minlength=len(rows))
            for identifier, value in zip(batch.ids.tolist(), deviation.tolist(), strict=True):
                species[identifier] = max(species.get(identifier, 0.0), value)
    per_species = np.bincount(np.searchsorted(DEVIATION_BINS_M, np.array(list(species.values()))), minlength=len(rows))
    result = {"rows": dict(zip(DEVIATION_LABELS, rows.tolist(), strict=True)),
              "species": dict(zip(DEVIATION_LABELS, per_species.tolist(), strict=True)), "species_total": len(species)}
    return result, {DEVIATION_LABELS[b]: reservoir for b, reservoir in reservoirs.items() if reservoir}


def _compare_wkb(item: tuple[bytes, object]) -> dict:
    return compare(shapely.from_wkb(item[0]), item[1])


def sample_changes(reservoir: list[bytes], profile, workers: int) -> dict:
    """Cover each sampled row both ways; summed cell changes for the bin.

    A continental range covered twice at resolution 7 can exhaust a worker's
    memory and break the pool. The unfinished rows are then retried one process
    at a time. A row that fails alone, or raises, is counted in `failed_rows`.
    """
    from concurrent.futures import ProcessPoolExecutor
    from concurrent.futures.process import BrokenProcessPool

    # By its importable module: run as `__main__`, this module's own functions don't pickle.
    from ark_pipeline.spatial import edge_semantics

    found, failed, pending, width = [], 0, list(reservoir), max(1, workers)
    while pending:
        with ProcessPoolExecutor(width) as pool:
            futures = [pool.submit(edge_semantics._compare_wkb, (wkb, profile)) for wkb in pending]
            unfinished = []
            for wkb, future in zip(pending, futures, strict=True):
                try:
                    found.append(future.result())
                except BrokenProcessPool:
                    unfinished.append(wkb)
                except Exception:  # noqa: BLE001  (a row the cover rejects, e.g. MemoryError, is counted, not fatal)
                    failed += 1
        if unfinished and width == 1:
            failed += 1
            unfinished = unfinished[1:]  # the row that broke a single-worker pool
        pending, width = unfinished, 1
    planar = sum(item["planar_cells"] for item in found)
    changed = sum(item["only_planar"] + item["only_geodesic"] for item in found)
    shares = sorted(item["changed_share"] for item in found)
    return {"rows": len(found), "failed_rows": failed, "planar_cells": planar, "changed_cells": changed,
            "changed_share": round(changed / max(planar, 1), 6),
            "median_row_changed_share": shares[len(shares) // 2] if shares else None,
            "max_row_changed_share": shares[-1] if shares else None}


def compare(geometry: BaseGeometry, profile, max_segment_m: float = 100.0) -> dict:
    planar = exact_intersecting_cells_native(geometry, profile).cells
    geodesic = exact_intersecting_cells_native(geodesic_densify(geometry, max_segment_m), profile).cells
    planar, geodesic = np.asarray(planar, np.uint64), np.asarray(geodesic, np.uint64)
    only_planar, only_geodesic = np.setdiff1d(planar, geodesic), np.setdiff1d(geodesic, planar)
    return {"planar_cells": len(planar), "geodesic_cells": len(geodesic), "only_planar": len(only_planar),
            "only_geodesic": len(only_geodesic),
            "changed_share": round((len(only_planar) + len(only_geodesic)) / max(len(planar), 1), 6),
            "max_edge_deviation_m": round(max_edge_deviation_m(geometry), 1)}


def fixture() -> dict[str, Polygon]:
    """Thin polygons with long edges from the equator to near the pole, and one short-edged control.

    Thin, so each stays a few thousand resolution-7 cells and the comparison
    runs on a laptop; the edge effect lives along the long sides regardless.
    """
    def strip(latitude: float, length: float, width: float = 0.05) -> Polygon:
        return Polygon([(0, latitude), (length, latitude), (length, latitude + width), (0, latitude + width)])

    shapes = {f"strip-{lat:g}N-{length:g}deg": strip(lat, length)
              for lat, length in ((0, 20), (30, 20), (60, 10), (75, 5), (85, 2))}
    shapes["sliver-60N"] = Polygon([(0, 60), (10, 60.4), (10, 60.45), (0, 60.05)])
    shapes["control-60N-dense"] = geodesic_densify(strip(60, 0.5), 500.0)
    return shapes


def main(argv: list[str]) -> None:
    command, rest = argv[0], argv[1:]
    if command == "fixture":
        profile = load_spatial_profile(Path(rest[0]) if rest else DEFAULT_PROFILE)
        for name, geometry in fixture().items():
            print(json.dumps({"polygon": name, **compare(geometry, profile)}), flush=True)
    elif command == "census":
        profile = load_spatial_profile(Path(rest[1]) if len(rest) > 1 else DEFAULT_PROFILE)
        sample, workers = (int(rest[2]), int(rest[3])) if len(rest) > 3 else (0, 1)
        counts, samples = census(Path(rest[0]), profile, sample)
        print(json.dumps({"edge_census": counts}), flush=True)  # kept even if a sample bin fails
        for label, reservoir in samples.items():
            print(json.dumps({f"edge_sample {label}": sample_changes(reservoir, profile, workers)}), flush=True)
    else:
        raise SystemExit("usage: edge_semantics fixture [profile] | census <data root> [profile [sample workers]]")


if __name__ == "__main__":
    main(sys.argv[1:])
