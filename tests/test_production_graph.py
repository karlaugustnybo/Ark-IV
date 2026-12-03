import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ark_pipeline.cli import spatial_sources
from ark_pipeline.graph import production
from ark_pipeline.graph.fingerprint import (
    REPOSITORY_ROOT,
    dynamic_module_references,
    import_closure,
    module_path,
)
from ark_pipeline.graph.stage import topological


class ProductionGraphTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        self.crosswalk = self.base / "crosswalk.parquet"
        self.crosswalk.write_bytes(b"crosswalk")
        self.boundary = self.base / "boundary.geojson"
        self.boundary.write_text("{}")
        files = [{"logical_name": "a.zip", "sha256": "1" * 64, "bytes": 3}]
        manifest = {"sources": {"iucn-spatial": {"validation_status": "passed", "files": files},
                                "geoboundaries-adm2": {"validation_status": "passed", "files": files},
                                "unvalidated": {"validation_status": "failed", "files": files}}}
        evidence = {"path": "", "sha256": None}
        for target, name, value in ((spatial_sources, "load_acquisition_manifest", lambda root: manifest),
                                    (production, "reviewed_evidence_identity", lambda path: evidence)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def graph(self, *extra, output="run"):
        boundaries = [value for key in ("admin0", "admin1", "eez", "conservation-framework")
                      for value in (f"--{key}", str(self.boundary))]
        arguments = production.parser().parse_args(
            ["--root", str(self.base / "root"), "--output-root", str(self.base / output),
             "--crosswalk", str(self.crosswalk), "--workers", "2", *boundaries, *extra])
        return production.production_graph(arguments)

    def test_stages_run_in_a_valid_order_from_sources_to_serving(self):
        stages, settings, external, output = self.graph()
        topological(stages, set(external))
        names = [stage.name for stage in stages]
        self.assertEqual(output, self.base / "run")
        self.assertEqual(names, ["cover_rows", "covers", "matrix", "lists", "boundaries", "metadata", "coarse_db",
                                 "coarse_cache", "fine_metrics", "zones", "spatial_analytics", "prepared_inputs"])
        self.assertNotIn("source:unvalidated", external)
        self.assertNotIn("tiles", settings["args"])

    def test_tiles_only_when_asked_and_persisted(self):
        stages, settings, external, _ = self.graph("--tiles")
        topological(stages, set(external))
        tiles = stages[-1]
        self.assertEqual(tiles.name, "tiles")
        self.assertEqual(tiles.persistence, "persist")
        self.assertIn("tiles", settings["args"])

    def test_supplied_municipality_replaces_the_boundaries_stage(self):
        stages, _, external, _ = self.graph("--municipality", str(self.boundary))
        topological(stages, set(external))
        for stage in stages:
            self.assertNotEqual(stage.name, "boundaries")
            self.assertNotIn("boundaries", stage.inputs)

    def test_keys_hold_no_paths_or_runtime_flags(self):
        _, settings, _, _ = self.graph("--tiles")
        text = repr(settings["args"])
        for forbidden in (str(self.base), str(REPOSITORY_ROOT), "--memory-limit", "--threads", "--scratch-dir"):
            self.assertNotIn(forbidden, text)
        self.assertIn("<run>/spatial/serving/current", text)
        self.assertIn("<crosswalk>", text)

    def test_metadata_mode_enters_the_key_only_when_not_default(self):
        _, default, _, _ = self.graph()
        _, off, _, _ = self.graph("--iucn-metadata-mode", "off")
        self.assertNotIn("--iucn-metadata-mode", default["args"]["metadata"])
        self.assertEqual(off["args"]["metadata"][-2:], ["--iucn-metadata-mode", "off"])

    def test_benchmark_outputs_are_refused(self):
        with self.assertRaises(ValueError):
            self.graph(output="benchmarks/run")

    def test_subprocess_entry_points_are_declared(self):
        """Code reached without an import must be a declared entry module."""
        stages, _, _, _ = self.graph("--tiles")
        for stage in stages:
            code, _ = import_closure(stage.entry_modules)
            referenced = set().union(*(dynamic_module_references(REPOSITORY_ROOT / path) for path in code))
            undeclared = sorted(name for name in referenced
                                if module_path(name).relative_to(REPOSITORY_ROOT).as_posix() not in code)
            self.assertEqual(undeclared, [], stage.name)


if __name__ == "__main__":
    unittest.main()
