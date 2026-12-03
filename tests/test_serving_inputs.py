"""The serving store verifies analytical generation receipts before loading them."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq

from ark_pipeline.aggregation.species_lists import signature, write_receipt
from ark_pipeline.builders.phylogenetic import calculation_code_identity
from backend.spatial_analysis import checked_artifact, checked_outputs
from backend.store import checked_phylogenetic_outputs, checked_ranges


class ServingInputTests(unittest.TestCase):
    def test_phylogenetic_scores_verify_without_engine_and_reject_corruption_or_code_drift(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            scores = root / 'species_phylogenetic.parquet'
            table = pa.table({'iucn_sis_id': ['1'], 'ed_myr': [2.0]})
            pq.write_table(table, scores)
            identity = {'code': calculation_code_identity()}
            write_receipt(root / 'receipt.json', identity, {'species_phylogenetic': scores},
                          {'schemas': {'species_phylogenetic': signature(table.schema)}})
            with patch('ark_pipeline.builders.phylogenetic.load_generation', side_effect=AssertionError('No scenario engine')):
                self.assertEqual(checked_phylogenetic_outputs(root)["species_phylogenetic"], scores.resolve())
            saved = json.loads((root / 'receipt.json').read_text())
            (root / 'receipt.json').write_text(json.dumps({**saved, 'identity': {'code': 'old'}}))
            with self.assertRaisesRegex(ValueError, 'Stale phylogenetic calculation'):
                checked_phylogenetic_outputs(root)
            (root / 'receipt.json').write_text(json.dumps(saved))
            scores.write_bytes(b'corrupt')
            with self.assertRaisesRegex(ValueError, 'Stale/corrupt'):
                checked_phylogenetic_outputs(root)

    def test_ranges_verify_their_receipt(self):
        checked_outputs.cache_clear()
        checked_artifact.cache_clear()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            ranges = root / 'species_ranges.parquet'
            table = pa.table({'iucn_sis_id': pa.array([7], pa.int64()), 'global_cell_count': pa.array([10], pa.int64())})
            pq.write_table(table, ranges)
            write_receipt(root / 'receipt.json', {}, {'species_ranges': ranges},
                          {'schemas': {'species_ranges': signature(table.schema)}})
            self.assertEqual(checked_ranges(root), ranges)
            checked_outputs.cache_clear()
            checked_artifact.cache_clear()
            ranges.write_bytes(b'corrupt')
            with self.assertRaises(ValueError):
                checked_ranges(root)


if __name__ == '__main__':
    unittest.main()
