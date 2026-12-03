import datetime as dt
import tempfile
import unittest
from pathlib import Path

import pyarrow as pa

from ark_pipeline.concepts import (
    check_edges,
    crosswalk_edges,
    read_registry,
    update_registry,
    write_registry,
)
from ark_pipeline.decisions import Decision


def change(identifier, relation, before, after, date="2027-01-01"):
    return Decision(identifier, "taxonomy_change", {"relation": relation, "from": before, "to": after},
                    "d", "r", dt.date.fromisoformat(date), "why")


class RegistryTests(unittest.TestCase):
    def test_first_release_mints_in_sis_order_and_marks_decisions_baseline(self):
        earlier = change("old", "lump", ["1", "2"], ["3"])
        registry, report = update_registry(None, "2025-1", [30, 10, 20, 10], [earlier])
        self.assertEqual(registry.current(), {10: 1, 20: 2, 30: 3})
        self.assertEqual(registry.decisions["old"]["disposition"], "baseline")
        self.assertEqual(report["minted"], 3)

    def test_split_keeping_the_parent_sis_retires_and_links_every_concept(self):
        registry, _ = update_registry(None, "2025-1", [10, 20], [])
        split = change("s", "split", ["10"], ["10", "11"])
        registry, report = update_registry(registry, "2025-2", [10, 11, 20], [split])
        self.assertEqual(registry.current(), {20: 2, 10: 3, 11: 4})
        retired = [concept for concept in registry.concepts if concept.retired_release]
        self.assertEqual([(concept.ark_id, concept.retired_release) for concept in retired], [(1, "2025-2")])
        self.assertEqual({(link.ark_id, link.parent_ark_id, link.kind) for link in registry.lineage},
                         {(3, 1, "split"), (4, 1, "split")})
        self.assertEqual(report["applied_decisions"], ["s"])

    def test_lump_links_to_every_parent_and_ids_are_never_reused(self):
        registry, _ = update_registry(None, "2025-1", [10, 20], [])
        lump = change("l", "lump", ["10", "20"], ["30"])
        registry, _ = update_registry(registry, "2025-2", [30], [lump])
        self.assertEqual(registry.current(), {30: 3})
        self.assertEqual(sorted(link.parent_ark_id for link in registry.lineage), [1, 2])
        # A retired SIS ID that reappears gets a new concept, not its old ID.
        registry, _ = update_registry(registry, "2026-1", [10, 30], [lump])
        self.assertEqual(registry.current(), {30: 3, 10: 4})

    def test_decision_waits_until_the_release_carries_its_daughters(self):
        registry, _ = update_registry(None, "2025-1", [10], [])
        split = change("s", "split", ["10"], ["11", "12"])
        registry, report = update_registry(registry, "2025-2", [10, 11], [split])
        self.assertEqual(report["pending_decisions"]["s"]["to_not_in_release"], [12])
        self.assertEqual(registry.current(), {10: 1, 11: 2})  # 11 enters as a plain new SIS ID
        with self.assertRaisesRegex(ValueError, "outside it"):
            update_registry(registry, "2025-3", [10, 11, 12], [split])

    def test_absent_concepts_stay_active_and_releases_are_unique(self):
        registry, _ = update_registry(None, "2025-1", [10, 20], [])
        registry, report = update_registry(registry, "2025-2", [10], [])
        self.assertEqual(registry.current(), {10: 1, 20: 2})
        self.assertEqual(report["absent_examples"], [20])
        with self.assertRaises(ValueError):
            update_registry(registry, "2025-2", [10], [])

    def test_registry_round_trips(self):
        registry, _ = update_registry(None, "2025-1", [10, 20], [])
        registry, _ = update_registry(registry, "2025-2", [10, 20, 21],
                                      [change("s", "split", ["20"], ["20", "21"])])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "concepts"
            self.assertIsNone(read_registry(path))
            write_registry(registry, path)
            write_registry(registry, path)  # replacing an existing registry
            self.assertEqual(read_registry(path), registry)


class EdgeTests(unittest.TestCase):
    def crosswalk(self):
        return pa.table({
            "iucn_sis_id": pa.array([10, 20, 21, 30, 40, 50], pa.int64()),
            "match_status": ["MATCHED", "MATCHED", "MATCHED", "MATCHED", "REVIEW_UNRESOLVED",
                             "NO_GOAT_NCBI_CANDIDATE"],
            "matched_ncbi_species_taxid": ["100", "200", "200", "300", None, None],
            "review_candidate_ncbi_taxid": [None, None, None, None, "400", None],
            "ncbi_taxid_iucn_taxon_count": [1, 2, 2, 1, 0, 0],
            "match_method": ["NCBI_CURRENT_NAME_EXACT"] * 4 + [None, None],
            "safe_for_automatic_species_trait_transfer": [True, False, False, False, False, False],
        })

    def test_edges_restructure_the_crosswalk_without_changing_transfers(self):
        registry, _ = update_registry(None, "2025-1", [10, 20, 21, 30, 40, 50], [])
        edges = crosswalk_edges(registry, self.crosswalk(), "2025-1", "crosswalk-1")
        rows = {row["ark_id"]: (row["relation"], row["source_id"], row["transfer"]) for row in edges.to_pylist()}
        self.assertEqual(rows, {1: ("equal", "100", True), 2: ("lumped", "200", False),
                                3: ("lumped", "200", False), 4: ("equal", "300", False),
                                5: ("unresolved", "400", False)})
        self.assertEqual(set(edges.column("decision_id").to_pylist()), {"crosswalk-1"})

    def test_rejects_transfer_outside_the_safe_equal_set(self):
        registry, _ = update_registry(None, "2025-1", [10, 20, 21, 30, 40, 50], [])
        edges = crosswalk_edges(registry, self.crosswalk(), "2025-1")
        with self.assertRaisesRegex(ValueError, "differ from the safe set"):
            check_edges(edges, {1, 4})
        lumped_transfer = edges.set_column(4, "transfer", pa.array([True, True, False, False, False]))
        with self.assertRaisesRegex(ValueError, "non-equal"):
            check_edges(lumped_transfer, {1, 2})

    def test_unregistered_sis_id_is_an_error(self):
        registry, _ = update_registry(None, "2025-1", [10], [])
        with self.assertRaisesRegex(ValueError, "no active ARK ID"):
            crosswalk_edges(registry, self.crosswalk(), "2025-1")


class UpdateCommandTests(unittest.TestCase):
    def test_species_export_adds_spatial_only_species_and_edges_need_a_crosswalk(self):
        import contextlib
        import io

        import pyarrow.parquet as pq

        from ark_pipeline.cli.ark import main

        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            root = Path(directory)
            pq.write_table(EdgeTests().crosswalk(), root / "crosswalk.parquet")
            # SIS 60 has a range but no crosswalk row; species exports carry SIS as text.
            pq.write_table(pa.table({"iucn_sis_id": ["10", "60"]}), root / "species.parquet")
            command = ["concepts", "update", "--registry", str(root / "registry"), "--release", "2025-1"]
            self.assertEqual(main([*command, "--crosswalk", str(root / "crosswalk.parquet"),
                                   "--species", str(root / "species.parquet")]), 0)
            self.assertEqual(read_registry(root / "registry").current(),
                             {10: 1, 20: 2, 21: 3, 30: 4, 40: 5, 50: 6, 60: 7})
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main([*command, "--species", str(root / "species.parquet"), "--edges", str(root / "edges.parquet")])


if __name__ == "__main__":
    unittest.main()
