"""SQL import of global range denominators verifies the analytical receipt."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from ark_pipeline.aggregation.species_lists import signature, write_receipt
from backend.load_postgres import range_rows
from backend.spatial_analysis import checked_artifact, checked_outputs


class RangeImportTests(unittest.TestCase):
    def setUp(self) -> None:
        checked_outputs.cache_clear()
        checked_artifact.cache_clear()

    def test_rows_use_text_species_ids_and_reject_corruption(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            ranges = root / 'species_ranges.parquet'
            table = pa.table({
                'iucn_sis_id': pa.array([7, 9], pa.int64()),
                'global_cell_count': pa.array([10, 50_000], pa.int64()),
                'global_mapped_area_km2': [51.6, 258_000.0],
                'spatial_profile': ['p', 'p'], 'membership_generation': ['g', 'g'],
                'coverage_status': ['complete', 'complete'], 'denominator': ['d', 'd'],
                'missing_basin_relationships': pa.array([None, 2], pa.int64()),
                'affected_by_missing_basins': [None, True]})
            pq.write_table(table, ranges)
            write_receipt(root / 'receipt.json', {}, {'species_ranges': ranges},
                          {'schemas': {'species_ranges': signature(table.schema)}})
            self.assertEqual(list(range_rows(root)), [
                ('7', 10, 51.6, 'complete', 'g', None, None),
                ('9', 50_000, 258_000.0, 'complete', 'g', True, None)])
            checked_outputs.cache_clear()
            checked_artifact.cache_clear()
            ranges.write_bytes(b'corrupt')
            with self.assertRaises(ValueError):
                list(range_rows(root))


if __name__ == '__main__':
    unittest.main()
