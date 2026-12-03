"""The map's gap layer against the opportunity aggregation and a plain reference."""

from __future__ import annotations

import json
import random
import unittest
from pathlib import Path

import duckdb
import numpy as np
import pyarrow as pa
import pyarrow.feather as feather
import pyarrow.parquet as pq

from ark_pipeline.aggregation.analytical_scores import SHARE_CATEGORIES, aggregate_scores
from ark_pipeline.matrix.build import derive_res3
from ark_pipeline.matrix.gap import COLUMNS, EXTINCTION_PROBABILITY, build_gap
from backend.store import EXTINCTION_PROBABILITY as TABLE_PROBABILITY
from tests.test_matrix import MatrixCase, Reference, random_world, species_tables

CODES = {"CR": "Critically Endangered", "EN": "Endangered", "VU": "Vulnerable", "NT": "Near Threatened",
         "DD": "Data Deficient", "LC": "Least Concern"}


def priorities(root: Path, ids: list[int], seed: int) -> tuple[Path, Path, dict, dict]:
    """Species scores (some without a share) and ranges (some point-only or unknown)."""
    generator = random.Random(seed)
    scores, ranges = [], []
    for species in ids:
        share = None if generator.random() < 0.2 else generator.uniform(0, 30)
        scores.append({"iucn_sis_id": str(species), "redlist_category": generator.choice(list(CODES)),
                       "gap_share_upper_myr": share, "priority": 1.0, "baseline_incomplete": False})
        if generator.random() < 0.9:
            ranges.append({"iucn_sis_id": species, "global_cell_count": generator.randint(1, 50),
                           "point_only": generator.choice([True, False, False, None])})
    pq.write_table(pa.Table.from_pylist(scores), root / "priorities.parquet")
    pq.write_table(pa.Table.from_pylist(ranges, schema=pa.schema([
        ("iucn_sis_id", pa.int64()), ("global_cell_count", pa.int64()), ("point_only", pa.bool_())])),
        root / "ranges.parquet")
    return (root / "priorities.parquet", root / "ranges.parquet",
            {row["iucn_sis_id"]: row for row in scores}, {row["iucn_sis_id"]: row for row in ranges})


class GapLayer(MatrixCase):
    def test_reconciles_with_opportunities_and_the_reference(self):
        for seed in range(3):
            world = random_world(300 + seed)
            root = self.root / f"s{seed}"
            root.mkdir()
            matrix, _ = self.matrix(world, name=f"m{seed}")
            species, systems = species_tables(root, world, seed)
            ids = sorted({member for members in world.values() for member in members})
            scores, ranges, by_id, range_by_id = priorities(root, ids, seed)
            # Seed 2 runs on a budget that admits one unit at a time.
            counts = build_gap(matrix, species, systems, scores, ranges, root / "gap", workers=1 + seed % 2 + seed // 2,
                               memory=1 if seed == 2 else None)
            fine = pq.read_table(root / "gap" / "res7").to_pylist()
            coarse = feather.read_table(root / "gap" / "res3.arrow").to_pylist()
            reference = Reference(world)
            self.assertEqual(len(fine), len(reference.world))
            self.assertEqual(counts["res3_cells"], len(reference.coarse()))

            # gap__all equals Σ p(cat) · share_upper_cat from the opportunity aggregation,
            # over the species with serving metadata (the fixture leaves two without).
            metadata = {row["gbif_accepted_id"]: row for row in pq.read_table(species).to_pylist()}
            served = root / "served-priorities.parquet"
            pq.write_table(pa.Table.from_pylist([row for key, row in by_id.items() if key in metadata]), served)
            lists = self.root / f"m{seed}-lists"
            derive_res3(matrix, root / "res3")
            for resolution, paths, rows in (
                    (7, sorted((lists / "res7_merged_parts").glob("*.parquet")), fine),
                    (3, [root / "res3" / "h3_res3_species_global_merged.parquet"], coarse)):
                with duckdb.connect() as connection:
                    aggregate_scores(connection, paths, served, root / f"opportunities{resolution}.parquet",
                                     resolution=resolution, scenario_id="s", membership_generation="m", profile="p")
                expected = {format(row["h3_index"], "x"): sum(
                    EXTINCTION_PROBABILITY[code] * row[f"share_upper_{code.lower()}_myr"] for code in SHARE_CATEGORIES)
                    for row in pq.read_table(root / f"opportunities{resolution}.parquet").to_pylist()}
                got = {row["h3_index"]: row["gap__all"] for row in rows}
                self.assertEqual(set(got), set(expected))
                for cell, value in expected.items():
                    self.assertAlmostEqual(got[cell], value, delta=1e-5 * max(1.0, value), msg=cell)

            # Every system and the range-rarity form against a plain definition.
            member_systems: dict[str, set[str]] = {}
            for row in pq.read_table(systems).to_pylist():
                member_systems.setdefault(row["gbif_accepted_id"], set()).add(row["system"].lower())

            def expected_values(members) -> dict[str, float]:
                values = dict.fromkeys(COLUMNS, 0.0)
                for member in members:
                    score = by_id[str(member)]
                    if str(member) not in metadata or score["gap_share_upper_myr"] is None:
                        continue
                    gap = EXTINCTION_PROBABILITY[score["redlist_category"]] * score["gap_share_upper_myr"]
                    extent = range_by_id.get(member)
                    rare = extent is not None and extent["point_only"] is not True
                    for system in ("all", *member_systems.get(str(member), ())):
                        values[f"gap__{system}"] += gap
                        if rare:
                            values[f"gap_rr__{system}"] += gap / extent["global_cell_count"]
                return values

            fine_by_cell = {row["h3_index"]: row for row in fine}
            for cell, members in reference.world.items():
                for name, value in expected_values(members).items():
                    self.assertAlmostEqual(fine_by_cell[format(cell, "x")][name], value,
                                           delta=1e-5 * max(1.0, value), msg=(cell, name))
            coarse_by_cell = {row["h3_index"]: row for row in coarse}
            for cell, members in reference.coarse().items():
                for name, value in expected_values(members).items():
                    self.assertAlmostEqual(coarse_by_cell[format(cell, "x")][name], value,
                                           delta=1e-5 * max(1.0, value), msg=(cell, name))

            summary = json.loads((root / "gap" / "gap.json").read_text())
            values = np.array([row["gap__all"] for row in coarse + fine])
            self.assertAlmostEqual(summary["score_domains"]["gap"]["all"]["max"], values.max(), places=4)
            self.assertEqual(summary["res3"]["cells"], len(coarse))

    def test_extinction_probabilities_match_the_species_table(self):
        self.assertEqual({CODES[code]: value for code, value in EXTINCTION_PROBABILITY.items()}, TABLE_PROBABILITY)


if __name__ == "__main__":
    unittest.main()
