from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
import unittest.mock
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from ark_pipeline.cli.sources_acquire import (
    load_catalogue,
    required_file_names,
    source_inventory,
)
from ark_pipeline.cli.sources_download_iucn import (
    atomic_json,
    atomic_text,
    download_catalogue,
    kingdom_name,
    only_list,
)


class DataAcquisitionTests(unittest.TestCase):
    def test_catalogue_keeps_edge_out_of_required_profiles(self) -> None:
        catalogue = load_catalogue(Path("config/data_sources.toml"))
        self.assertNotIn("edge-species", catalogue.sources)
        for profile in catalogue.profiles.values():
            self.assertNotIn("edge-species", profile["required_sources"])

    def test_iucn_spatial_inventory_is_complete_and_versioned(self) -> None:
        catalogue = load_catalogue(Path("config/data_sources.toml"))
        source = catalogue.sources["iucn-spatial"]
        inventory = source_inventory(source)
        self.assertIsNotNone(inventory)
        assert inventory is not None
        files = inventory["files"]
        self.assertEqual(inventory["red_list_version"], "2026-1")
        self.assertEqual(len(files), 30)
        self.assertEqual(len({item["file_id"] for item in files}), len(files))
        self.assertEqual(len({item["provider_filename"] for item in files}), len(files))
        self.assertEqual(required_file_names(source), {item["logical_name"] for item in files})
        self.assertEqual(
            {item["bucket"] for item in files},
            {
                "amphibians",
                "fishes",
                "freshwater_groups",
                "mammals",
                "marine_groups",
                "plants",
                "reptiles",
            },
        )

    def test_iucn_spatial_table_inventory_covers_points_and_hydrobasins(self) -> None:
        catalogue = load_catalogue(Path("config/data_sources.toml"))
        source = catalogue.sources["iucn-spatial-tables"]
        inventory = source_inventory(source)
        self.assertIsNotNone(inventory)
        assert inventory is not None
        files = inventory["files"]
        self.assertEqual(inventory["red_list_version"], "2026-1")
        self.assertEqual(len(files), 31)
        self.assertEqual({item["format"] for item in files}, {"point", "hydrobasin"})
        self.assertEqual(sum(item["format"] == "point" for item in files), 17)
        self.assertEqual(sum(item["format"] == "hydrobasin" for item in files), 14)
        self.assertEqual(len({item["file_id"] for item in files}), len(files))
        self.assertEqual(len({item["provider_filename"] for item in files}), len(files))
        self.assertEqual(required_file_names(source), {item["logical_name"] for item in files})

    def test_hydrobasins_inventory_is_complete_and_release_aware(self) -> None:
        catalogue = load_catalogue(Path("config/data_sources.toml"))
        source = catalogue.sources["hydrobasins"]
        inventory = source_inventory(source)
        self.assertIsNotNone(inventory)
        assert inventory is not None
        files = inventory["files"]
        self.assertEqual(inventory["release"], "v1c")
        self.assertEqual(inventory["format"], "standard-and-customized-with-lakes")
        self.assertEqual(inventory["levels"], "01-12")
        regions = {
            "af": "Africa",
            "ar": "Arctic",
            "as": "Asia",
            "au": "Australia",
            "eu": "Europe",
            "gr": "Greenland",
            "na": "North America",
            "sa": "South America",
            "si": "Siberia",
        }
        expected_files = {
            f"hybas_{prefix}{code}_lev01-12_v1c.zip": (region, kind)
            for prefix, kind in (("", "standard"), ("lake_", "customized_with_lakes"))
            for code, region in regions.items()
        }
        self.assertEqual(len(files), 18)
        self.assertEqual({item["logical_name"] for item in files}, set(expected_files))
        self.assertEqual(len({item["provider_filename"] for item in files}), 18)
        for item in files:
            with self.subTest(archive=item["logical_name"]):
                region, kind = expected_files[item["logical_name"]]
                self.assertEqual(item["region"], region)
                self.assertEqual(item["provider_filename"], item["logical_name"])
                self.assertEqual(
                    item["download_url"],
                    f"https://data.hydrosheds.org/file/hydrobasins/{kind}/{item['logical_name']}",
                )
                self.assertGreater(item["expected_bytes"], 0)
        self.assertEqual(required_file_names(source), set(expected_files))
        self.assertTrue(source.get("required"))
        self.assertIn("hydrobasins", catalogue.profiles["authorized"]["required_sources"])
    @unittest.skipUnless(shutil.which("just") and shutil.which("uv"), "just and uv required")
    def test_only_the_update_workflow_acquires_sources_before_building(self) -> None:
        justfile = Path("justfile").read_text(encoding="utf-8")
        self.assertIn("\nsources-update *args:\n", justfile)
        with tempfile.TemporaryDirectory() as temporary:
            for recipe, acquires in (("data-build", False), ("data-update", True)):
                completed = subprocess.run(
                    ["just", recipe, "--root", temporary, "--workers", "3", "--dry-run"],
                    check=True,
                    capture_output=True,
                    text=True,
                    env={
                        **os.environ,
                        "UV_NO_SYNC": "1",
                        "UV_CACHE_DIR": str(Path(temporary) / "uv-cache"),
                    },
                )
                plan = json.loads(completed.stdout)
                # Only an update acquires; a build uses the selected versions.
                self.assertEqual(
                    plan["commands"][0][1:4] == ["-m", "ark_pipeline.cli.sources", "update"], acquires
                )
                # One graph builds through tiles; there is no separate tiles step.
                self.assertEqual(plan["commands"][-1][1:5], ["-m", "ark_pipeline.cli.ark", "build", "production"])
                self.assertIn("--tiles", plan["commands"][-1])
                self.assertEqual(plan["resources"]["workers"], 3)
                self.assertFalse((Path(temporary) / "derived").exists())
        for old_recipe in (
            "data-plan:",
            "data-iucn-targets:",
            "data-iucn-table-targets",
            "data-hydrobasins-targets:",
            "data-doctor",
        ):
            self.assertNotIn(old_recipe, justfile)


class FakeIucnApi:
    base_url = "https://example.test/api/v4"

    def get(self, endpoint: str, query=None):
        if endpoint == "information/red_list_version":
            return {"red_list_version": "2099-1"}, {}
        if endpoint == "taxa/kingdom":
            return {"kingdoms": [{"name": "ANIMALIA"}, {"name": "PLANTAE"}]}, {}
        if endpoint.endswith("ANIMALIA"):
            return {"assessments": [{"assessment_id": 1}]}, {"total-count": "1"}
        if endpoint.endswith("PLANTAE"):
            return {"assessments": [{"assessment_id": 2}]}, {"total-count": "1"}
        raise AssertionError(endpoint)


class IucnCatalogTests(unittest.TestCase):
    def test_concurrent_page_writes_use_independent_temporary_files(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "page.json"
            barrier = Barrier(2)
            replace = os.replace
            temporary_paths = []

            def publish(source, destination):
                temporary_paths.append(source)
                barrier.wait(timeout=5)
                replace(source, destination)

            with unittest.mock.patch("ark_pipeline.cli.sources_download_iucn.os.replace", side_effect=publish):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    list(pool.map(lambda value: atomic_json(path, value), [{"page": 1}, {"page": 2}]))
            self.assertEqual(len(set(temporary_paths)), 2)
            self.assertIn(json.loads(path.read_text()), [{"page": 1}, {"page": 2}])
            self.assertEqual(list(Path(folder).iterdir()), [path])

    def test_interrupted_write_keeps_previous_file_and_cleans_temporary(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "catalog.jsonl"
            path.write_text("previous")
            with self.assertRaisesRegex(OSError, "interrupted"):
                with atomic_text(path) as handle:
                    handle.write("incomplete")
                    raise OSError("interrupted")
            self.assertEqual(path.read_text(), "previous")
            self.assertEqual(list(Path(folder).iterdir()), [path])

    def test_interrupted_catalogue_reuses_completed_pages(self):
        with tempfile.TemporaryDirectory() as folder:
            output, metadata = Path(folder) / "catalog", Path(folder) / "meta"

            class Interrupted(FakeIucnApi):
                def get(self, endpoint, query=None):
                    if endpoint.endswith("PLANTAE"):
                        raise OSError("interrupted")
                    return super().get(endpoint, query)

            with self.assertRaisesRegex(OSError, "interrupted"):
                download_catalogue(Interrupted(), output, metadata, None, None)

            class Resumed(FakeIucnApi):
                def get(self, endpoint, query=None):
                    if endpoint.endswith("ANIMALIA"):
                        raise AssertionError("completed cached page must not be fetched again")
                    return super().get(endpoint, query)

            result = download_catalogue(Resumed(), output, metadata, None, None)
            self.assertEqual(result["rows"], 2)

    def test_pagination_requires_stable_exact_unique_totals_and_preserves_output(self):
        cases = [
            ([([1], 3), ([], 3)], "incomplete"),
            ([([1], 3), ([2], 4)], "changed"),
            ([([1, 2], 1)], "exceeds"),
            ([([1], 3), ([1], 3)], "repeated"),
        ]
        for pages, message in cases:
            with self.subTest(message=message), tempfile.TemporaryDirectory() as folder:
                class Api(FakeIucnApi):
                    def get(self, endpoint, query=None):
                        if endpoint == "taxa/kingdom":
                            return {"kingdoms": ["ANIMALIA"]}, {}
                        if endpoint.endswith("ANIMALIA"):
                            ids, total = pages[query["page"] - 1]
                            return {"assessments": [{"assessment_id": i} for i in ids]}, {
                                "total-count": str(total)
                            }
                        return super().get(endpoint, query)

                output, metadata = Path(folder) / "catalog.jsonl", Path(folder) / "metadata.json"
                output.write_text("previous catalogue")
                metadata.write_text("previous metadata")
                with self.assertRaisesRegex(ValueError, message):
                    download_catalogue(Api(), output, metadata, None, None)
                self.assertEqual(output.read_text(), "previous catalogue")
                self.assertEqual(metadata.read_text(), "previous metadata")

    def test_duplicate_rows_reconcile_uniquely_and_missing_total_uses_empty_page(self):
        for advertised in (True, False):
            with self.subTest(advertised=advertised), tempfile.TemporaryDirectory() as folder:
                class Api(FakeIucnApi):
                    def get(self, endpoint, query=None):
                        if endpoint == "taxa/kingdom":
                            return {"kingdoms": ["ANIMALIA"]}, {}
                        if endpoint.endswith("ANIMALIA"):
                            ids = {1: [1], 2: [1, 2], 3: []}[query["page"]]
                            return {"assessments": [{"assessment_id": i} for i in ids]}, (
                                {"total-count": "2"} if advertised else {}
                            )
                        return super().get(endpoint, query)

                result = download_catalogue(Api(), Path(folder) / "catalog", Path(folder) / "meta", None, None)
                self.assertEqual(result["rows"], 2)
                self.assertEqual(result["advertised_totals_by_kingdom"], {"ANIMALIA": 2 if advertised else None})

    def test_verified_current_catalogue_reuses_but_legacy_completion_is_refreshed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            previous, metadata = root / "old.jsonl", root / "old.metadata.json"
            download_catalogue(FakeIucnApi(), previous, metadata, None, None)
            class VersionOnly(FakeIucnApi):
                def get(self, endpoint, query=None):
                    if endpoint != "information/red_list_version":
                        raise AssertionError("verified catalogue must reuse")
                    return super().get(endpoint, query)

            reused = download_catalogue(VersionOnly(), root / "new.jsonl", root / "new.metadata.json", previous, metadata)
            self.assertTrue(reused["reused"])
            self.assertEqual(previous.read_bytes(), (root / "new.jsonl").read_bytes())
            legacy = json.loads(metadata.read_text())
            legacy["schema_version"] = 1
            # Write a separate path; current reuse may be a hard link.
            legacy_path = root / "legacy.metadata.json"
            legacy_path.write_text(json.dumps(legacy))
            refreshed = download_catalogue(FakeIucnApi(), root / "refresh.jsonl", root / "refresh.metadata.json", previous, legacy_path)
            self.assertFalse(refreshed["reused"])

    def test_catalogue_release_drift_preserves_selected_output(self):
        class Api(FakeIucnApi):
            versions = 0
            def get(self, endpoint, query=None):
                if endpoint == "information/red_list_version":
                    self.versions += 1
                    return {"red_list_version": "2099-1" if self.versions == 1 else "2099-2"}, {}
                return super().get(endpoint, query)

        with tempfile.TemporaryDirectory() as folder:
            output, metadata = Path(folder) / "catalog", Path(folder) / "metadata"
            output.write_text("previous catalogue")
            metadata.write_text("previous metadata")
            with self.assertRaisesRegex(ValueError, "release changed"):
                download_catalogue(Api(), output, metadata, None, None)
            self.assertEqual(output.read_text(), "previous catalogue")
            self.assertEqual(metadata.read_text(), "previous metadata")

    def test_response_helpers_fail_closed_on_ambiguous_shapes(self) -> None:
        self.assertEqual(only_list({"assessments": [1]}, ("assessments",)), [1])
        self.assertEqual(kingdom_name({"kingdom_name": "FUNGI"}), "FUNGI")
        with self.assertRaises(ValueError):
            only_list({"one": [], "two": []})

    def test_catalogue_download_records_release_and_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            output = root / "catalog.jsonl"
            metadata = root / "iucn_assessment_catalog.metadata.json"
            result = download_catalogue(
                FakeIucnApi(), output, metadata, previous=None, previous_metadata=None
            )
            rows = [json.loads(line) for line in output.read_text().splitlines()]
            self.assertEqual(rows, [{"assessment_id": 1}, {"assessment_id": 2}])
            self.assertEqual(result["red_list_version"], "2099-1")
            self.assertEqual(result["rows"], 2)
            self.assertEqual(sum(result["rows_by_kingdom"].values()), result["rows"])
            self.assertEqual(json.loads(metadata.read_text())["status"], "complete")


if __name__ == "__main__":
    unittest.main()
