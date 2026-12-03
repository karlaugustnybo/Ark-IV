"""Planar versus geodesic edges: the emulation and the census measure."""

from __future__ import annotations

import unittest

import numpy as np
from shapely.geometry import MultiPolygon, Polygon

from ark_pipeline.spatial import edge_semantics as edges
from ark_pipeline.spatial.coverage import load_spatial_profile


class EdgeSemanticsTests(unittest.TestCase):
    def test_densified_edges_follow_the_great_circle(self):
        strip = Polygon([(0, 30), (20, 30), (20, 30.05), (0, 30.05)])
        dense = edges.geodesic_densify(strip, 1_000.0)
        coords = np.asarray(dense.exterior.coords)
        # Every source vertex is kept, and the arc bows poleward by the analytic amount.
        for vertex in strip.exterior.coords:
            self.assertTrue(np.any(np.all(np.isclose(coords, vertex), axis=1)))
        expected = np.degrees(np.arctan(np.tan(np.radians(30)) / np.cos(np.radians(10))))
        corner = int(np.flatnonzero(np.all(np.isclose(coords, (20, 30)), axis=1))[0])
        self.assertAlmostEqual(coords[:corner, 1].max(), expected, places=3)  # the bottom edge's arc
        self.assertLessEqual(edges.max_edge_deviation_m(dense), 1.0)

    def test_vectorized_deviation_matches_the_scalar_one(self):
        shapes = list(edges.fixture().values()) + [
            MultiPolygon([Polygon([(170, 50), (179.9, 50), (179.9, 51), (170, 51)]),
                          Polygon([(-179.9, 50), (-170, 50), (-170, 51), (-179.9, 51)])]),
            Polygon([(0, 0), (10, 0), (10, 10), (0, 10)], [[(2, 2), (8, 2), (8, 8), (2, 8)]])]
        vectorized = edges.edge_deviations(np.asarray(shapes, dtype=object))
        np.testing.assert_allclose(vectorized, [edges.max_edge_deviation_m(shape) for shape in shapes], rtol=1e-9, atol=1e-6)

    def test_short_edges_change_no_membership(self):
        profile = load_spatial_profile(edges.DEFAULT_PROFILE)
        control = edges.fixture()["control-60N-dense"]
        result = edges.compare(control, profile)
        self.assertGreater(result["planar_cells"], 0)
        self.assertEqual((result["only_planar"], result["only_geodesic"]), (0, 0))


if __name__ == "__main__":
    unittest.main()
