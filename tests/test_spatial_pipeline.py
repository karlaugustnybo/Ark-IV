from __future__ import annotations

import math
import tempfile
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import duckdb
import h3
import h3.api.numpy_int as h3_int
import numpy as np
import pyarrow.parquet as pq
from h3ronpy import ContainmentMode, compact
from h3ronpy.vector import geometry_to_cells
from shapely.geometry import MultiPolygon, Polygon, box

from ark_pipeline.cli.spatial_sources import (
    GeometryWorkerFailure,
    GeometryWorkerSuccess,
    _iter_zipped_csv_batches,
    _process_tagged_bounded,
    exclusion_reason_values,
)
from ark_pipeline.covers.build import build_covers
from ark_pipeline.covers.rows import ingest, production_inputs
from ark_pipeline.covers.units import read_index
from ark_pipeline.spatial.coverage import (
    GeometryCoverageError,
    _candidate_tile_jobs,
    _candidate_tile_size,
    _canonical_piece,
    _fill_candidate_tile,
    _fill_complex_overlap,
    _simplified_decision_geometry,
    cell_polygon,
    direct_any_touch_intersecting_cells_native,
    exact_intersecting_cells_native,
    load_spatial_profile,
    polygonal_parts,
)
from tests.spatial_fixtures import (
    REPOSITORY_ROOT,
    cover_audit,
    mixed_source_pack,
    native_generation,
    polygon_pack,
)

ANY_TOUCH_PROFILE_PATH = REPOSITORY_ROOT / "config" / "profiles/any-touch-v2.toml"
RICHNESS_PROFILE_PATH = REPOSITORY_ROOT / "config" / "profiles/richness-v3.toml"
PARTIAL_PROFILE_PATH = REPOSITORY_ROOT / "config" / "profiles/richness-v3-partial-basins.toml"
PASSAGE_PROFILE_PATH = REPOSITORY_ROOT / "config" / "profiles/richness-v3-passage-partial-basins.toml"


class AnyTouchSpatialSemanticsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.profile = load_spatial_profile(ANY_TOUCH_PROFILE_PATH)

    def test_relationship_csv_streams_quoted_newlines_across_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "relations.zip"
            rows = 60000
            with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(
                    "relations.csv",
                    'hybas_id,id_no,presence,origin,seasonal,notes\n'
                    + '1120000010,42,1,1,1,"first line\nsecond line"\n' * rows,
                )
            columns = ["hybas_id", "id_no", "presence", "origin", "seasonal"]
            batches = list(_iter_zipped_csv_batches(
                {"resolved_path": path, "logical_name": "relations.zip", "format": "hydrobasin"},
                columns, 1,
            ))
            self.assertGreater(len(batches), 1)
            self.assertEqual(sum(batch.num_rows for _, batch in batches), rows)
            for member, batch in batches:
                self.assertEqual(member, "relations.csv")
                self.assertEqual(batch.schema.names, columns)
                self.assertEqual(set(batch["hybas_id"].to_pylist()), {1120000010})
                self.assertEqual(set(batch["id_no"].to_pylist()), {42})

    def test_subdivision_preserves_native_overlap_with_many_holes(self) -> None:
        holes = [box(12 + x * .03, 55 + y * .03, 12.01 + x * .03, 55.01 + y * .03)
                 for x in range(1, 10) for y in range(1, 10)]
        geometry = Polygon(box(12, 55, 12.4, 55.4).exterior.coords,
                           [hole.exterior.coords for hole in holes])
        expected = np.unique(np.asarray(geometry_to_cells(
            geometry, 7, ContainmentMode.IntersectsBoundary), dtype=np.uint64))
        np.testing.assert_array_equal(np.unique(_fill_complex_overlap(geometry, 7)), expected)
        actual = direct_any_touch_intersecting_cells_native(geometry, self.profile)
        np.testing.assert_array_equal(actual.cells, expected)

    def test_compact_worker_transport_preserves_fine_cells(self) -> None:
        polygon = box(12.4, 55.5, 12.7, 55.8)
        coverage = exact_intersecting_cells_native(polygon, self.profile)
        packed = np.asarray(compact(coverage.cells), dtype=np.uint64)
        self.assertLess(len(packed), len(coverage.cells))
        result = GeometryWorkerSuccess(replace(coverage, cells=packed), 1.0, True)
        with patch("ark_pipeline.cli.spatial_sources._polyfill_wkb", return_value=result), ThreadPoolExecutor(max_workers=2) as executor:
            restored = list(_process_tagged_bounded(executor, (({"row": i}, b"fixture") for i in range(6))))
        self.assertEqual(sorted(tag["row"] for tag, _ in restored), list(range(6)))
        for _, item in restored:
            self.assertFalse(item.cells_compacted)
            np.testing.assert_array_equal(item.coverage.cells, coverage.cells)

    def test_preclassified_tiles_preserve_overlap_and_guaranteed_cell_sets(self) -> None:
        fixtures = [
            box(12, 55, 12.3, 55.3),
            box(12, 55, 12.3, 55.3).difference(box(12.1, 55.1, 12.2, 55.2)),
            MultiPolygon([box(12, 55, 12.12, 55.12), box(12.2, 55.2, 12.3, 55.3)]),
            box(179.8, 10, 180.2, 10.2),
            box(-180.2, -10.2, -179.8, -10),
            box(20, 85, 20.2, 85.2),
            Polygon(box(12, 55, 12.4, 55.4).exterior.coords,
                    [box(12 + x * .03, 55 + y * .03, 12.01 + x * .03, 55.01 + y * .03).exterior.coords
                     for x in range(1, 10) for y in range(1, 10)]),
        ]
        tile_size = .1
        empty_tiles = full_tiles = 0
        for geometry in fixtures:
            original = []
            polygons = list(geometry.geoms) if isinstance(geometry, MultiPolygon) else [geometry]
            for polygon in polygons:
                x0, y0, x1, y1 = polygon.bounds
                x = math.floor(x0 / tile_size) * tile_size
                while x < x1 or math.isclose(x, x1):
                    y = math.floor(y0 / tile_size) * tile_size
                    while y < y1 or math.isclose(y, y1):
                        original.append((polygon, x, y, tile_size))
                        y += tile_size
                    x += tile_size
            optimized = list(_candidate_tile_jobs(geometry, tile_size))
            self.assertEqual(len(original), len(optimized))
            for before, after in zip(original, optimized, strict=True):
                empty_tiles += after[0] is None
                full_tiles += after[0] is not None and after[0].equals(box(after[1], after[2], after[1] + tile_size, after[2] + tile_size))
                for guaranteed in (False, True):
                    polygon, x, y, size = before
                    clipped = polygonal_parts(polygon.intersection(box(x, y, x + size, y + size)))
                    if clipped is None or clipped.is_empty:
                        expected = (np.empty(0, dtype=np.uint64), np.empty(0, dtype=np.uint64))
                    else:
                        canonical = _canonical_piece(clipped)
                        expected = (np.asarray(geometry_to_cells(canonical, 7, ContainmentMode.IntersectsBoundary), dtype=np.uint64),
                                    np.asarray(geometry_to_cells(canonical, 7, ContainmentMode.ContainsBoundary), dtype=np.uint64)
                                    if guaranteed else np.empty(0, dtype=np.uint64))
                    actual = _fill_candidate_tile(after, 7, guaranteed)
                    for left, right in zip(expected, actual, strict=True):
                        np.testing.assert_array_equal(np.sort(left), np.sort(right))
        self.assertGreater(empty_tiles, 0)
        self.assertGreater(full_tiles, 0)

    def test_production_rejects_superseded_kernel_profiles(self) -> None:
        profile = replace(self.profile, production_kernel="direct-tiled-exact-v1")
        with self.assertRaisesRegex(ValueError, "historical kernels"):
            exact_intersecting_cells_native(box(12.4, 55.5, 12.41, 55.51), profile)

    def test_shared_edges_and_vertices_add_all_neighbours(self) -> None:
        centre = h3.latlng_to_cell(55.6761, 12.5683, 7)
        result = direct_any_touch_intersecting_cells_native(cell_polygon(centre), self.profile)
        expected = np.sort(
            np.asarray(
                [h3_int.str_to_int(cell) for cell in h3.grid_disk(centre, 1)],
                dtype=np.uint64,
            )
        )
        np.testing.assert_array_equal(result.cells, expected)

    def test_hole_boundary_counts_as_contact(self) -> None:
        centre = h3.latlng_to_cell(55.6761, 12.5683, 7)
        centre_polygon = cell_polygon(centre)
        shell = centre_polygon.buffer(0.04)
        with_hole = Polygon(shell.exterior.coords, [centre_polygon.exterior.coords])
        result = direct_any_touch_intersecting_cells_native(with_hole, self.profile)
        self.assertIn(h3_int.str_to_int(centre), result.cells)

    def test_large_ranges_select_the_measured_smaller_partition(self) -> None:
        self.assertEqual(_candidate_tile_size(box(0, 0, 1, 1), self.profile), 10.0)
        self.assertEqual(_candidate_tile_size(box(0, 0, 20, 10), self.profile), 2.5)

    def test_iucn_richness_profile_filters_all_three_attributes(self) -> None:
        profile = load_spatial_profile(RICHNESS_PROFILE_PATH)
        self.assertEqual(profile.presence, (1, 4))
        self.assertEqual(profile.origin, (1, 2, 6))
        self.assertEqual(profile.seasonality, (1, 2, 3, 5))
        self.assertEqual(profile.decision_simplification_degrees, 0.01)
        self.assertEqual(profile.decision_simplification_min_bbox_degrees2, 100.0)
        self.assertLessEqual(
            profile.decision_simplification_degrees * 111_693.98,
            profile.max_decision_displacement_metres,
        )
        self.assertIsNone(exclusion_reason_values(1, b"wkb", 4, 6, profile, seasonal=5))
        self.assertEqual(
            exclusion_reason_values(1, b"wkb", 1, 1, profile, seasonal=4),
            "seasonality_policy",
        )

    def test_bounded_simplification_keeps_remote_components(self) -> None:
        source = MultiPolygon(
            [
                box(0, 0, 10, 10).buffer(0.001, quad_segs=16),
                box(100, 20, 100.001, 20.001),
            ]
        )
        simplified = _simplified_decision_geometry(source, 0.01)
        self.assertEqual(len(source.geoms), len(simplified.geoms))

    def test_production_result_audits_simplification_bound(self) -> None:
        profile = replace(
            load_spatial_profile(RICHNESS_PROFILE_PATH),
            decision_simplification_min_bbox_degrees2=0.0,
        )
        result = direct_any_touch_intersecting_cells_native(box(12.4, 55.5, 12.41, 55.51), profile)
        self.assertTrue(result.decision_simplification_applied)
        self.assertLess(result.decision_simplification_bound_metres, 2_000)

class NativeBuildTests(unittest.TestCase):
    """Registered sources through cover rows, covers, matrix and lists."""

    def test_rows_record_every_exclusion_and_unchanged_units_are_reused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            polygon_pack(root)
            profile = load_spatial_profile(RICHNESS_PROFILE_PATH)
            first = native_generation(root, root / "out", profile)
            self.assertEqual(first["rows"]["decisions"]["fixture.zip"],
                             {"included": 2, "null_geometry": 1, "origin_policy": 1, "presence_policy": 1})
            self.assertEqual(first["rows"]["excluded"], 3)
            self.assertEqual(pq.read_metadata(root / "out/cover-rows/excluded.parquet").num_rows, 3)
            audit = cover_audit(root / "out/covers")
            self.assertEqual(len(audit), 2)
            for row in audit:
                self.assertFalse(row["decision_simplification_applied"])
                self.assertEqual(row["decision_simplification_bound_metres"], 0.0)
            # The duplicated row is one species: its two rows share one cover.
            self.assertEqual(first["covers"]["units"], 1)
            again = native_generation(root, root / "out", profile)
            self.assertEqual(again["covers"]["units_computed"], 0)
            self.assertEqual(again["lists"]["res7_relationships"], first["lists"]["res7_relationships"])

    def test_applied_simplification_is_recorded_in_the_cover_audit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            polygon_pack(root)
            profile = replace(load_spatial_profile(RICHNESS_PROFILE_PATH), decision_simplification_min_bbox_degrees2=0.0)
            native_generation(root, root / "out", profile)
            audit = cover_audit(root / "out/covers")
            self.assertEqual(len(audit), 2)
            for row in audit:
                self.assertTrue(row["decision_simplification_applied"])
                self.assertAlmostEqual(row["decision_simplification_bound_metres"], 1116.9398)

    def test_points_and_hydrobasins_join_polygons_in_one_generation(self) -> None:
        for path in (RICHNESS_PROFILE_PATH, REPOSITORY_ROOT / "config/profiles/richness-v3-fast.toml"):
            with self.subTest(profile=path.stem), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                mixed_source_pack(root)
                profile = load_spatial_profile(path)
                result = native_generation(root, root / "out", profile)
                decisions = result["rows"]["decisions"]
                self.assertEqual({key: decisions["points_fixture.zip"][key] for key in
                                  ("included", "presence_policy", "coordinate_out_of_range")},
                                 {"included": 1, "presence_policy": 1, "coordinate_out_of_range": 1})
                self.assertEqual(decisions["hydro_fixture.zip"]["origin_policy"], 1)
                # Two identical relationship rows are one relationship.
                self.assertEqual(result["rows"]["basin_species"], 1)
                lists = result["lists_root"] / "res7_merged_parts/*.parquet"
                with duckdb.connect() as connection:
                    memberships = connection.execute(
                        "SELECT species, list(h3_cell ORDER BY h3_cell) FROM (SELECT h3_cell, unnest(species_ids) "
                        "AS species FROM read_parquet(?)) GROUP BY 1", [str(lists)]).fetchall()
                found = dict(memberships)
                point = h3_int.str_to_int(h3.latlng_to_cell(55.6761, 12.5683, 7))
                basin = sorted(int(cell) for cell in exact_intersecting_cells_native(
                    box(12.56, 55.67, 12.57, 55.68), profile).cells)
                self.assertEqual(found[201], [point])
                self.assertEqual(found[204], basin)
                self.assertEqual(set(found), {101, 201, 204})

    def test_worker_failure_reports_the_row_and_records_no_unit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            polygon_pack(root)
            profile = load_spatial_profile(RICHNESS_PROFILE_PATH)
            ingest(production_inputs(root, profile), root / "rows")
            with patch("ark_pipeline.cli.spatial_sources._polyfill_wkb",
                       return_value=GeometryWorkerFailure("invalid fixture geometry", 0.1)):
                with self.assertRaisesRegex(GeometryCoverageError, "fixture.zip row .* failed: invalid fixture geometry"):
                    build_covers(production_inputs(root, profile).sources, root / "rows/rows.parquet",
                                 root / "covers", profile, "fixture")
            self.assertEqual(read_index(root / "covers"), [])


if __name__ == "__main__":
    unittest.main()
