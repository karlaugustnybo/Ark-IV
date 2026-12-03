"""The robustness grid against a plain-Python reference over raw memberships."""

from __future__ import annotations

import tempfile
import unittest
from collections import defaultdict
from pathlib import Path

import h3
import numpy as np
import pyarrow.parquet as pq

from ark_pipeline.builders.coarse_cache import DEFAULT_WEIGHTS
from ark_pipeline.matrix import robustness
from ark_pipeline.matrix.build import build_matrix, derive_res3
from ark_pipeline.matrix.incidence import read_dimension
from tests.test_matrix import random_world, species_tables, write_generation

THREAT = {"Critically Endangered": "cr", "Endangered": "en", "Vulnerable": "vu", "Near Threatened": "nt",
          "Data Deficient": "dd", "Least Concern": "lc"}


def bucket(row: dict) -> str | None:
    """The DNA bucket by the serving predicates, NULLs included."""
    if row["goat_data_deficient"] is None:
        return None
    if row["goat_data_deficient"]:
        return "gdd"
    if row["has_dna_species_level"] is True:  # own evidence wins (methodology §10)
        return "samp"
    if row["family_has_dna"] is False:
        return "fam"
    if row["genus_has_dna"] is False:
        return "gen"
    if row["has_dna_species_level"] is False:
        return "sp"
    return "samp"


def reference(world: dict, rows: list[dict], spec: dict) -> dict[int, float]:
    range_cells: dict[int, int] = defaultdict(int)
    coarse: dict[int, set[int]] = defaultdict(set)
    for cell, members in world.items():
        for species in members:
            range_cells[species] += 1
            coarse[int(h3.cell_to_parent(h3.int_to_str(cell), 3), 16)].add(species)
    weights = {}
    for row in rows:
        threat, dna = THREAT.get(row["redlist_category"]), bucket(row)
        if threat is None or dna is None or not row["gbif_accepted_id"].isdigit():
            continue
        value = (spec["dd_weight"] if threat == "dd" else DEFAULT_WEIGHTS[threat]) * robustness.LADDERS[spec["dna_ladder"]][dna]
        species = int(row["gbif_accepted_id"])
        weights[species] = value / range_cells[species] if spec["rarity"] == "on" else value
    return {cell: sum(weights.get(species, 0.0) for species in members) for cell, members in coarse.items() if members}


class RobustnessTests(unittest.TestCase):
    def test_scores_match_reference(self):
        for seed in range(3):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                world = {cell: members for cell, members in random_world(seed).items() if members}
                build_matrix(write_generation(root / "gen", world), root / "matrix")
                derive_res3(root / "matrix", root / "res3")
                species, systems = species_tables(root, world, seed)
                headline = robustness.build(root / "matrix", root / "res3" / "res3.parquet", species, systems, root / "out")
                cells = pq.read_table(root / "out" / "cells.parquet").to_pydict()
                rows = pq.read_table(species).to_pylist()
                expected = reference(world, rows, robustness.specifications()[0])
                self.assertEqual(sorted(expected), cells["h3_cell"])
                np.testing.assert_allclose([expected[c] for c in cells["h3_cell"]], cells["baseline_score"], rtol=1e-12)
                # Every specification, not only the baseline: recompute the full grid and compare columns.

                dimension = read_dimension(root / "matrix" / "species.parquet")
                range_cells = np.array([sum(s in m for m in world.values()) for s in dimension])
                specs = robustness.specifications()
                weights = robustness.species_weights(robustness.joint_flags(dimension, species, systems), range_cells, specs)
                grid_cells, scores = robustness.cell_scores(root / "res3" / "res3.parquet", weights)
                for j, spec in enumerate(specs):
                    expected = reference(world, rows, spec)
                    np.testing.assert_allclose([expected[c] for c in grid_cells], scores[:, j], rtol=1e-12, atol=1e-15)
                self.assertEqual(headline["specifications"], 24)
                self.assertEqual(headline["cells"], len(expected))

    def test_summary_counts(self):
        cells = np.arange(1, 41, dtype=np.uint64)
        base = np.arange(40, dtype=float)
        # Baseline top 5% of 40 cells is the top 2; one alternative swaps one of them out.
        alternative = base.copy()
        alternative[[38, 10]] = alternative[[10, 38]]
        specs = [{"dd_weight": 2.0, "dna_ladder": "default", "rarity": "off"},
                 {"dd_weight": 0.0, "dna_ladder": "default", "rarity": "off"},
                 {"dd_weight": 2.0, "dna_ladder": "default", "rarity": "on"}]
        per_cell, per_spec, headline = robustness.summarize(cells, np.column_stack([base, alternative, -base]), specs)
        self.assertEqual(headline["baseline_top5_cells"], 2)
        self.assertEqual(headline["core_cells"], 1)       # cell 40 is top in both rarity-off specifications
        self.assertEqual(headline["fragile_cells"], 0)    # cell 39 is top in half of them: not below 0.5
        self.assertEqual(headline["entrant_cells"], 1)    # cell 11 enters under the alternative
        self.assertAlmostEqual(per_spec.column("jaccard_top5")[1].as_py(), 1 / 3)
        self.assertEqual(per_cell.column("robustness").to_pylist()[10], 0.5)


if __name__ == "__main__":
    unittest.main()
