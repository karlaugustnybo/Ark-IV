import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ark_pipeline.cli import spatial_sources
from ark_pipeline.graph import fixture, production
from ark_pipeline.graph.fingerprint import (
    REPOSITORY_ROOT,
    dynamic_module_references,
    import_closure,
    module_path,
)
from ark_pipeline.graph.stage import topological


class FixtureGraphTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        sample = self.base / "sample.parquet"
        sample.write_bytes(b"sample")
        sample.with_suffix(".json").write_text("{}")
        self.boundary = self.base / "boundary.geojson"
        self.boundary.write_text("{}")
        files = [{"logical_name": "a.zip", "sha256": "1" * 64, "bytes": 3}]
        manifest = {"sources": {"iucn-spatial": {"validation_status": "passed", "files": files},
                                "geoboundaries-adm2": {"validation_status": "passed", "files": files},
                                "unvalidated": {"validation_status": "failed", "files": files}}}
        evidence = {"path": "", "sha256": None}
        for target, name, value in ((spatial_sources, "load_acquisition_manifest", lambda root: manifest),
                                    (production, "reviewed_evidence_identity", lambda path=None: evidence),
                                    (fixture, "current_sample", lambda arguments, root, profile: (sample, False))):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def graph(self, *extra):
        boundaries = [value for key in ("admin0", "admin1", "eez", "conservation-framework")
                      for value in (f"--{key}", str(self.boundary))]
        arguments = fixture.parser().parse_args(
            ["--root", str(self.base / "root"), "--output-root", str(self.base / "run"), *boundaries, *extra])
        return fixture.fixture_graph(arguments)

    def test_production_stages_run_on_the_sample_in_a_valid_order(self):
        stages, settings, external, output = self.graph()
        topological(stages, set(external))
        self.assertEqual(output, self.base / "run")
        self.assertNotIn("source:unvalidated", external)
        names = [stage.name for stage in stages]
        self.assertEqual(set(names), {"source_scan", "crosswalk", "cover_rows", "covers", "matrix", "lists",
                                      "boundaries", "metadata", "coarse_db", "coarse_cache", "fine_metrics", "zones",
                                      "spatial_analytics", "prepared_inputs", "tiles", "matrix_res3",
                                      "robustness_grid"})
        by_name = {stage.name: stage for stage in stages}
        self.assertEqual(by_name["cover_rows"].inputs, ("source_scan", "sample"))
        self.assertIn("boundaries", by_name["tiles"].inputs)

    def test_supplied_municipality_replaces_the_boundaries_stage(self):
        stages, _, external, _ = self.graph("--municipality", str(self.boundary))
        topological(stages, set(external))
        for stage in stages:
            self.assertNotEqual(stage.name, "boundaries")
            self.assertNotIn("boundaries", stage.inputs)

    def test_keys_hold_no_paths_or_runtime_flags(self):
        _, settings, _, _ = self.graph()
        text = repr(settings["args"])
        for forbidden in (str(self.base), str(REPOSITORY_ROOT), "--memory-limit", "--threads", "--scratch-dir"):
            self.assertNotIn(forbidden, text)
        self.assertIn("<run>/spatial/serving/current", text)
        self.assertIn("<run>/crosswalk", text)

    def test_subprocess_entry_points_are_declared(self):
        """Code reached without an import must be a declared entry module."""
        stages, _, _, _ = self.graph()
        for stage in stages:
            code, _ = import_closure(stage.entry_modules)
            referenced = set().union(*(dynamic_module_references(REPOSITORY_ROOT / path) for path in code))
            undeclared = sorted(name for name in referenced
                                if module_path(name).relative_to(REPOSITORY_ROOT).as_posix() not in code)
            self.assertEqual(undeclared, [], stage.name)

    def test_gated_outputs_belong_to_their_stage(self):
        stages, _, _, _ = self.graph()
        by_name = {stage.name: stage for stage in stages}
        for name, (outputs, _) in fixture.GATED.items():
            for item in outputs:
                self.assertTrue(any(item == declared or item.startswith(declared + "/")
                                    for declared in by_name[name].outputs), (name, item))

    def test_gate_ignores_rarity_sums_the_baseline_never_built(self):
        import pyarrow as pa
        import pyarrow.parquet as pq

        from ark_pipeline.graph.gate import compare_outputs

        table = pa.table({"iucn_sis_id": [1, 2]})
        work = "analysis/spatial/current/work"
        for root in (self.base / "old", self.base / "new"):
            (root / work).mkdir(parents=True)
            pq.write_table(table, root / work / "species_ranges.parquet")
            (root / "analysis/spatial/current/receipt.json").write_text(root.name)
        pq.write_table(table, self.base / "new" / work / "rarity_sums_res3.parquet")
        (self.base / "new" / work / "rarity_sums_res7").mkdir()
        pq.write_table(table, self.base / "new" / work / "rarity_sums_res7/base_0.parquet")
        declared = {"spatial_analytics": fixture.GATED["spatial_analytics"]}
        result = compare_outputs(self.base / "old", self.base / "new", declared)
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["stages"]["spatial_analytics"]["files"], 1)
        pq.write_table(table, self.base / "new" / work / "stewardship.parquet")
        self.assertFalse(compare_outputs(self.base / "old", self.base / "new", declared)["passed"])

    def test_normalized_arguments(self):
        command = ["python", "-m", "module", "--threads", "8", "--no-progress", "--out", "/run/x", "--workers", "2"]
        self.assertEqual(fixture.normalized_arguments(command, {"/run": "<run>"}),
                         ["-m", "module", "--out", "<run>/x"])


if __name__ == "__main__":
    unittest.main()
