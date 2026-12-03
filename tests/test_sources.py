"""Retained source versions with a synthetic manual source; no network, no real data."""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from unittest.mock import patch

from ark_pipeline.cli.sources import main
from ark_pipeline.cli.sources_acquire import doctor, load_catalogue, load_manifest, sha256
from ark_pipeline.graph.records import LocalStore
from ark_pipeline.sources import adapter_for
from ark_pipeline.sources.versions import (
    VersionError,
    acquire,
    adopt,
    choose,
    index,
    listing_hash,
    pull,
    register,
    staleness,
)


class ManualSourceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.downloads = self.base / "downloads"
        self.downloads.mkdir()
        for name in ("BIRDS.zip", "FISH.zip"):
            with zipfile.ZipFile(self.downloads / name, "w") as archive:
                for suffix in (".shp", ".dbf", ".shx"):
                    archive.writestr(f"data{suffix}", f"{name}{suffix}")
        self.inventory("2026-1")
        self.catalogue = self.base / "sources.toml"
        self.catalogue.write_text(f"""
schema_version = 1
[[sources]]
id = "ranges"
access = "browser-assisted"
licence_class = "restricted"
licence = "Synthetic terms."
citation = "Synthetic ranges."
inventory_file = "{self.base / 'inventory.toml'}"
allowed_suffixes = [".zip"]
archive_required_suffixes = [".shp", ".dbf", ".shx"]
""")
        self.source = load_catalogue(self.catalogue).sources["ranges"]

    def inventory(self, release: str, birds_bytes: int | None = None):
        size = f"\nexpected_bytes = {birds_bytes}" if birds_bytes is not None else ""
        (self.base / "inventory.toml").write_text(f"""
schema_version = 1
red_list_version = "{release}"
data_last_updated = "2026-07-09"
official_url = "https://example.org/download"
[[files]]
logical_name = "birds.zip"
provider_filename = "BIRDS.zip"{size}
[[files]]
logical_name = "fish.zip"
provider_filename = "FISH.zip"
""")

    def register(self, root: Path, store=None):
        adapter = adapter_for(self.source)
        release = adapter.detect()
        return register(root, self.source, adapter, release, adapter.files_in(self.downloads, release),
                        registered_by="test", store=store)

    def test_register_keeps_an_immutable_version_and_selects_it(self):
        root = self.base / "data"
        version = self.register(root)
        digests = {name: sha256(self.downloads / provider) for name, provider in
                   (("birds.zip", "BIRDS.zip"), ("fish.zip", "FISH.zip"))}
        # The snapshot name uses the hash form existing snapshots already use.
        content = listing_hash(digests)
        self.assertEqual(version["id"], f"ranges/2026-1--{content[:12]}")
        snapshot = root / "acquisition/snapshots/ranges" / f"2026-1--{content[:12]}"
        self.assertEqual(json.loads((snapshot / "version.json").read_text()), version)
        self.assertEqual(version["describes"], "2026-07-09")
        self.assertEqual((version["licence_class"], version["citation"]), ("restricted", "Synthetic ranges."))
        self.assertTrue((self.downloads / "BIRDS.zip").is_file(), "a manual download is copied, not moved")
        selected = load_manifest(root)["sources"]["ranges"]
        self.assertEqual(selected["version"], version["id"])
        self.assertEqual({item["logical_name"] for item in selected["files"]}, {"birds.zip", "fish.zip"})
        self.assertEqual(self.register(root), version)

    def test_failed_validation_keeps_nothing(self):
        self.inventory("2026-1", birds_bytes=1)
        root = self.base / "data"
        with self.assertRaises(VersionError) as raised:
            self.register(root)
        self.assertIn("birds.zip: expected 1 bytes", str(raised.exception))
        self.assertFalse((root / "acquisition").exists())

    def test_index_round_trip_pulls_a_verified_version_elsewhere(self):
        store = LocalStore(self.base / "store")
        version = self.register(self.base / "laptop", store)
        self.register(self.base / "laptop", store)
        self.assertEqual([entry["id"] for entry in index(store)], [version["id"]])
        chosen = choose(index(store), "ranges", on=date(2026, 8, 1))
        snapshot = pull(store, self.base / "sandbox", chosen)
        self.assertEqual((snapshot / "birds.zip").read_bytes(), (self.downloads / "BIRDS.zip").read_bytes())
        with self.assertRaises(VersionError):
            choose(index(store), "ranges", on=date(2026, 7, 1))
        with self.assertRaises(VersionError):
            choose(index(store), "ranges", release="2025-2")

    def test_a_new_inventory_release_is_stale_until_registered(self):
        version = self.register(self.base / "data")
        adapter = adapter_for(self.source)
        self.assertIsNone(staleness(self.source, adapter, [version]))
        self.inventory("2026-2")
        self.assertEqual(staleness(self.source, adapter_for(self.source), [version]), "release 2026-2 is not retained")

    def test_cli_requires_authorization_and_reports_status(self):
        common = ["--catalogue", str(self.catalogue)]
        root = ["--root", str(self.base / "data")]
        with self.assertRaises(SystemExit):
            main([*common, "register", "ranges", "--from", str(self.downloads), *root])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main([*common, "register", "ranges", "--from", str(self.downloads), "--authorized", *root]), 0)
        output = io.StringIO()
        with redirect_stdout(output):
            main([*common, "status", *root])
        self.assertEqual(json.loads(output.getvalue())["ranges"]["state"], "current")

    def test_adopting_indexes_stored_blobs_under_a_normalized_release(self):
        store = LocalStore(self.base / "store")
        digest = sha256(self.downloads / "BIRDS.zip")
        files = {"birds.zip": (digest, (self.downloads / "BIRDS.zip").stat().st_size)}
        with self.assertRaises(VersionError):
            adopt(store, self.source, "2026-1", files, retrieved_at="2026-08-29T22:48:22Z", registered_by="test")
        store.put_blob(self.downloads / "BIRDS.zip", digest)
        version = adopt(store, self.source, "Mon,_28_Aug_2023_15-18-30_GMT", files,
                        retrieved_at="2026-08-29T22:48:22Z", registered_by="test")
        self.assertEqual((version["release"], version["describes"]), ("2023-08-28", "2023-08-28"))
        self.assertEqual(version["upstream"]["legacy_release"], "Mon,_28_Aug_2023_15-18-30_GMT")
        self.assertEqual(index(store), [version])
        pulled = pull(store, self.base / "sandbox", version)
        self.assertEqual((pulled / "birds.zip").read_bytes(), (self.downloads / "BIRDS.zip").read_bytes())

    def test_a_source_without_inventory_takes_the_registering_release(self):
        (self.downloads / "crosswalk.parquet").write_bytes(b"synthetic")
        self.catalogue.write_text(self.catalogue.read_text() + """
[[sources]]
id = "screened"
access = "manual"
licence_class = "restricted"
licence = "Derived."
required_files = ["crosswalk.parquet"]
""")
        common = ["--catalogue", str(self.catalogue), "register", "screened", "--from", str(self.downloads),
                  "--authorized", "--root", str(self.base / "data")]
        with self.assertRaises(SystemExit):
            main(common)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main([*common, "--release", "2026-11-11"]), 0)
        self.assertEqual(load_manifest(self.base / "data")["sources"]["screened"]["release"], "2026-11-11")


    def test_pull_restores_a_profile_from_the_store_with_pinned_releases(self):
        self.catalogue.write_text(self.catalogue.read_text() + '[profiles.authorized]\nrequired_sources = ["ranges"]\n')
        store = self.base / "store"
        self.register(self.base / "laptop", LocalStore(store))
        sandbox = self.base / "sandbox"
        pins = self.base / "build.toml"
        command = ["--catalogue", str(self.catalogue), "pull", "--profile", "authorized", "--root", str(sandbox),
                   "--store", str(store), "--activate", "--pins", str(pins)]
        pins.write_text('[sources]\nranges = "2026-1"\n')
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(command), 0)
        self.assertTrue(load_manifest(sandbox)["sources"]["ranges"]["version"].startswith("ranges/2026-1--"))
        pins.write_text('[sources]\nranges = "2025-2"\n')
        with redirect_stdout(io.StringIO()), patch("sys.stderr", io.StringIO()):
            self.assertEqual(main(command), 1)

    def test_update_registers_an_incoming_download_only_when_authorized(self):
        self.catalogue.write_text(self.catalogue.read_text() + '[profiles.authorized]\nrequired_sources = ["ranges"]\n')
        root = self.base / "data"
        command = ["--catalogue", str(self.catalogue), "update", "--root", str(root)]

        def update(*extra):
            output = io.StringIO()
            with redirect_stdout(output), patch.dict(os.environ, {"IUCN_DATA_AUTHORIZED": ""}):
                code = main([*command, *extra])
            plan = json.loads((root / "acquisition/action-required.json").read_text())
            return code, json.loads(output.getvalue())["sources"]["ranges"], plan

        code, report, plan = update()
        incoming = root.resolve() / "acquisition/incoming/ranges/2026-1"
        self.assertEqual((code, report["state"]), (2, "action-required"))
        self.assertEqual(plan["actions"][0]["destination"], str(incoming))
        self.assertEqual([item["provider_filename"] for item in plan["actions"][0]["files"]], ["BIRDS.zip", "FISH.zip"])
        shutil.copytree(self.downloads, incoming, dirs_exist_ok=True)
        code, report, _ = update()
        self.assertEqual((code, report["state"]), (2, "authorization-required"))
        code, report, plan = update("--authorized")
        self.assertEqual((code, report["state"], plan), (0, "registered", {"complete": True, "actions": []}))
        self.assertEqual(update()[:2], (0, {"state": "current"}))

        # The doctor rechecks the selected files themselves.
        catalogue = load_catalogue(self.catalogue)
        arguments = argparse.Namespace(root=root, profile="authorized", deep=True, output=None)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(doctor(arguments, catalogue), 0)
            selected = load_manifest(root)["sources"]["ranges"]["files"][0]["path"]
            path = Path(selected) if Path(selected).is_absolute() else root / selected
            path.chmod(0o644)
            path.write_bytes(b"x" * path.stat().st_size)
            self.assertEqual(doctor(arguments, catalogue), 1)


class AutomaticSourceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.provider = self.base / "provider"
        self.provider.mkdir()
        (self.provider / "taxdump.txt").write_text("synthetic dump")
        os.utime(self.provider / "taxdump.txt", (1_780_000_000, 1_780_000_000))  # 2026-05-28 UTC
        self.catalogue = self.base / "sources.toml"
        crawler = self.base / "crawler.py"
        crawler.write_text("import json, sys\nopen(sys.argv[1], 'w').write('rows')\n"
                           "json.dump({'red_list_version': '2026-2'}, open(sys.argv[1] + '.json', 'w'))\n")
        self.catalogue.write_text(f"""
schema_version = 1
[[sources]]
id = "dump"
access = "public-download"
licence_class = "open"
licence = "Public domain."
download_url = "{(self.provider / 'taxdump.txt').as_uri()}"
output_file = "taxdump.txt"
[[sources]]
id = "crawl"
access = "public-command"
licence_class = "open"
licence = "Synthetic."
interval_days = 30
output_file = "rows.txt"
metadata_file = "rows.txt.json"
command = ["{sys.executable}", "{crawler}", "{{output}}"]
""")
        self.sources = load_catalogue(self.catalogue).sources

    def test_url_release_is_the_providers_last_modified_date(self):
        adapter = adapter_for(self.sources["dump"])
        self.assertEqual(adapter.detect().label, "2026-05-28")
        root = self.base / "data"
        version = acquire(root, self.sources["dump"], adapter, registered_by="test")
        self.assertTrue(version["id"].startswith("dump/2026-05-28--"))
        self.assertFalse((root / "acquisition/.staging/dump").exists())
        self.assertEqual(load_manifest(root)["sources"]["dump"]["version"], version["id"])
        self.assertIsNone(staleness(self.sources["dump"], adapter, [version]))

    def test_a_crawl_without_release_check_is_stale_by_interval(self):
        adapter = adapter_for(self.sources["crawl"])
        version = acquire(self.base / "data", self.sources["crawl"], adapter, registered_by="test")
        # The crawl's metadata names the release.
        self.assertEqual(version["release"], "2026-2")
        retrieved = date.fromisoformat(version["retrieved_at"][:10])
        self.assertIsNone(staleness(self.sources["crawl"], adapter, [version], today=retrieved))
        later = date.fromordinal(retrieved.toordinal() + 30)
        self.assertEqual(staleness(self.sources["crawl"], adapter, [version], today=later),
                         "newest version is 30 days old (policy 30)")

    def test_a_pinned_source_is_stale_when_the_provider_releases(self):
        listing = self.provider / "col.json"
        listing.write_text(json.dumps({"result": [{"origin": "xrelease", "sourceKey": 3,
                                                    "issued": "2026-11-13", "version": "2026-11-13 XR"}]}))
        self.catalogue.write_text(self.catalogue.read_text() + f"""
[[sources]]
id = "col-xr"
access = "public-download"
licence_class = "open"
licence = "CC BY 4.0."
release = "2026-10-16-XR"
release_check_url = "{listing.as_uri()}"
download_url = "{(self.provider / 'taxdump.txt').as_uri()}"
output_file = "col.zip"
""")
        entry = load_catalogue(self.catalogue).sources["col-xr"]
        adapter = adapter_for(entry)
        retained = [{"source": "col-xr", "release": "2026-10-16-XR", "retrieved_at": "2026-10-20T00:00:00Z"}]
        self.assertEqual(staleness(entry, adapter, retained), "release 2026-11-13-XR is not retained")
        with self.assertRaisesRegex(ValueError, "pins 2026-10-16-XR"):
            acquire(self.base / "data", entry, adapter, registered_by="test")

    def test_cli_acquires_only_when_stale(self):
        common = ["--catalogue", str(self.catalogue), "acquire", "dump", "--root", str(self.base / "data")]
        outputs = []
        for _ in range(2):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(common), 0)
            outputs.append(json.loads(output.getvalue()))
        self.assertEqual(outputs[0]["reason"], "no version retained")
        self.assertEqual(outputs[1]["state"], "current")


    def test_update_acquires_only_stale_automatic_sources(self):
        self.catalogue.write_text(self.catalogue.read_text() + '[profiles.open]\nrequired_sources = ["dump"]\n')
        command = ["--catalogue", str(self.catalogue), "update", "--profile", "open", "--root", str(self.base / "data")]
        states = []
        for _ in range(2):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(command), 0)
            states.append(json.loads(output.getvalue())["sources"]["dump"]["state"])
        self.assertEqual(states, ["acquired", "current"])

    def test_a_tar_download_keeps_its_selected_members(self):
        for name in ("names.dmp", "nodes.dmp", "unused.dmp"):
            (self.provider / name).write_text(name)
        with tarfile.open(self.provider / "taxdump.tar.gz", "w:gz") as archive:
            for name in ("names.dmp", "nodes.dmp", "unused.dmp"):
                archive.add(self.provider / name, arcname=name)
        self.catalogue.write_text(self.catalogue.read_text() + f"""
[[sources]]
id = "taxdump"
access = "public-download"
licence_class = "open"
licence = "Public domain."
download_url = "{(self.provider / 'taxdump.tar.gz').as_uri()}"
output_file = "taxdump.tar.gz"
extract_members = ["names.dmp", "nodes.dmp"]
""")
        entry = load_catalogue(self.catalogue).sources["taxdump"]
        acquire(self.base / "data", entry, adapter_for(entry), registered_by="test")
        files = load_manifest(self.base / "data")["sources"]["taxdump"]["files"]
        self.assertEqual({item["logical_name"] for item in files}, {"taxdump.tar.gz", "names.dmp", "nodes.dmp"})

if __name__ == "__main__":
    unittest.main()
