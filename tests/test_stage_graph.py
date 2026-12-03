import random
import tempfile
import threading
import unittest
from pathlib import Path

from ark_pipeline.graph import identity
from ark_pipeline.graph.diff import diff_manifests, explain
from ark_pipeline.graph.executor import Build, DeterminismError, ExternalInput, InvariantError
from ark_pipeline.graph.fingerprint import (
    dynamic_module_references,
    environment,
    import_closure,
)
from ark_pipeline.graph.records import LocalStore, store_use
from ark_pipeline.graph.stage import Stage, most_restrictive


class Crash(RuntimeError):
    pass


class Repository:
    """A throwaway repository so stage code can be edited inside a test."""

    def __init__(self, root: Path):
        self.root = root
        (root / "ark_pipeline").mkdir()
        self.write("__init__", "")
        self.write("helper", "VALUE = 1\n")
        self.write("first", "from ark_pipeline import helper\n")
        self.write("second", "def run():\n    from . import helper\n")

    def write(self, module: str, source: str) -> None:
        (self.root / "ark_pipeline" / f"{module}.py").write_text(source)


class GatedStore(LocalStore):
    """Holds uploads until the journal has been written `opens_after` times; fails files named `broken`."""

    def __init__(self, root: Path, opens_after: int = 0, broken: str | None = None):
        super().__init__(root)
        self.gate, self.opens_after, self.broken = threading.Event(), opens_after, broken
        self.journals: list[list[str]] = []
        if not opens_after:
            self.gate.set()

    def put_blob(self, path, sha256):
        self.gate.wait(10)
        if path.name == self.broken:
            raise OSError("upload failed")
        super().put_blob(path, sha256)

    def write_manifest(self, name, manifest):
        self.journals.append([record["stage"] for record in manifest["records"]])
        if len(self.journals) >= self.opens_after:
            self.gate.set()
        super().write_manifest(name, manifest)


class GraphCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        (self.base / "repository").mkdir()
        self.repository = Repository(self.base / "repository")
        self.store = LocalStore(self.base / "store")
        self.settings = {"scale": 2, "label": "a", "scores": {"weight": 1}}
        self.external = {"source": ExternalInput("0" * 64, "restricted")}
        self.runs: list[str] = []
        self.crash_at: str | None = None
        self.first_text = None

    def stages(self, *, second_persistence="scratch", invariant=True):
        def first(context):
            self.runs.append("first")
            if self.crash_at == "first":
                raise Crash
            text = self.first_text or f"first {context.settings['scale']}"
            (context.root / "first.txt").write_text(text)
            return {"rows": 1}

        def second(context):
            self.runs.append("second")
            if self.crash_at == "second":
                raise Crash
            (context.root / "out").mkdir(exist_ok=True)
            (context.root / "out/second.txt").write_text((context.root / "first.txt").read_text() + " second")
            (context.root / "out/receipt.json").write_text(str(random.random()))

        def third(context):
            self.runs.append("third")
            if self.crash_at == "third":
                raise Crash
            (context.root / "third.txt").write_text((context.root / "out/second.txt").read_text() + " third")

        return [
            Stage("first", ("ark_pipeline.first",), first, inputs=("source",), settings=("scale",),
                  outputs=("first.txt",)),
            Stage("second", ("ark_pipeline.second",), second, inputs=("first",), outputs=("out",),
                  exclude=("out/receipt.json",), persistence=second_persistence,
                  invariants=lambda root: {"second exists": invariant}),
            Stage("third", ("ark_pipeline.second",), third, inputs=("second",), outputs=("third.txt",),
                  persistence="persist"),
        ]

    def build(self, name="build", root="work", **options):
        stage_options = {key: options.pop(key) for key in ("second_persistence", "invariant") if key in options}
        return Build(self.stages(**stage_options), root=self.base / root, store=self.store, name=name,
                     settings=self.settings, external=self.external, repository=self.repository.root, **options)

    def run_build(self, **options):
        self.runs.clear()
        return self.build(**options).run()


class IdentityTests(unittest.TestCase):
    def test_canonical_json_is_order_free_and_rejects_non_finite(self):
        self.assertEqual(identity.digest({"a": 1, "b": [1, 2]}), identity.digest({"b": [1, 2], "a": 1}))
        with self.assertRaises(ValueError):
            identity.digest({"a": float("nan")})

    def test_partitioned_hash_ignores_order_and_rejects_duplicates(self):
        units = [("iucn_sis:2", "b"), ("iucn_sis:1", "a")]
        self.assertEqual(identity.units_content_hash(units), identity.units_content_hash(units[::-1]))
        with self.assertRaises(ValueError):
            identity.units_content_hash([("x", "a"), ("x", "b")])

    def test_listing_follows_a_current_link_and_refuses_escapes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "run"
            generation = root / "generations/abc"
            generation.mkdir(parents=True)
            (generation / "data.parquet").write_bytes(b"data")
            (generation / "receipt.json").write_text("now")
            (root / "current").symlink_to("generations/abc")
            listing = identity.file_listing(root, ["current"], ["current/receipt.json"])
            self.assertEqual([item[0] for item in listing], ["current/data.parquet"])
            outside = Path(directory) / "outside.txt"
            outside.write_text("x")
            (root / "leak.txt").symlink_to(outside)
            with self.assertRaises(ValueError):
                identity.file_listing(root, ["leak.txt"])

    def test_licence_is_most_restrictive_and_unknown_stays_unknown(self):
        self.assertEqual(most_restrictive(["open", "noncommercial", "open"]), "noncommercial")
        self.assertEqual(most_restrictive(["restricted", "open"]), "restricted")
        self.assertIsNone(most_restrictive(["open", None]))


class FingerprintTests(GraphCase):
    def closure(self, module):
        return import_closure((module,), self.repository.root)[0]

    def test_closure_follows_imports_and_ignores_comments(self):
        before = self.closure("ark_pipeline.first")
        self.assertEqual(set(before), {"ark_pipeline/__init__.py", "ark_pipeline/first.py", "ark_pipeline/helper.py"})
        self.repository.write("helper", "# a comment\nVALUE = 1  # trailing\n")
        self.assertEqual(self.closure("ark_pipeline.first"), before)
        self.repository.write("helper", "VALUE = 2\n")
        after = self.closure("ark_pipeline.first")
        self.assertNotEqual(after["ark_pipeline/helper.py"], before["ark_pipeline/helper.py"])
        self.assertEqual(after["ark_pipeline/first.py"], before["ark_pipeline/first.py"])

    def test_lazy_relative_imports_count(self):
        self.assertIn("ark_pipeline/helper.py", self.closure("ark_pipeline.second"))

    def test_missing_entry_module_is_an_error(self):
        with self.assertRaises(ValueError):
            import_closure(("ark_pipeline.absent",), self.repository.root)

    def test_environment_walks_requirements(self):
        dists = environment({"pyarrow", "json"})["dists"]
        self.assertIn("pyarrow", dists)
        self.assertNotIn("litestar", dists)

    def test_dynamic_references_find_subprocess_entry_points(self):
        self.repository.write("launcher", "COMMAND = ['python', '-m', 'ark_pipeline.helper']\n"
                                          "SCRIPT = 'ark_pipeline/first.py'\nOTHER = 'ark_pipeline.absent'\n")
        found = dynamic_module_references(self.repository.root / "ark_pipeline/launcher.py", self.repository.root)
        self.assertEqual(found, {"ark_pipeline.helper", "ark_pipeline.first"})


class BuildTests(GraphCase):
    def test_second_run_reuses_everything(self):
        first = self.run_build()
        self.assertEqual(self.runs, ["first", "second", "third"])
        self.assertEqual(first["status"], "complete")
        again = self.run_build()
        self.assertEqual(self.runs, [])
        self.assertEqual([r["key"] for r in again["records"]], [r["key"] for r in first["records"]])
        paths = [item[0] for item in first["records"][1]["files"]]
        self.assertEqual(paths, ["out/second.txt"])

    def test_only_declared_settings_invalidate(self):
        self.run_build()
        self.settings["scores"]["weight"] = 9
        self.settings["label"] = "b"
        self.run_build(name="scenario")
        self.assertEqual(self.runs, [])
        self.settings["scale"] = 3
        self.run_build(name="scaled")
        self.assertEqual(self.runs, ["first", "second", "third"])

    def test_early_cutoff_stops_a_code_change_that_reproduces_the_bytes(self):
        self.run_build()
        self.repository.write("first", "from ark_pipeline import helper\nUNUSED = 1\n")
        status = {item["stage"]: item for item in self.build().status()}
        self.assertEqual(status["first"]["state"], "stale")
        self.assertEqual(status["first"]["reasons"], ["module changed: ark_pipeline/first.py"])
        self.assertEqual(status["second"]["reasons"], ["stale because first must run first"])
        self.run_build()
        self.assertEqual(self.runs, ["first"])

    def test_same_key_with_different_bytes_is_a_determinism_failure(self):
        self.run_build()
        (self.base / "work/first.txt").unlink()
        self.first_text = "different"
        build = self.build()
        # `first` is recorded with absent scratch bytes; changing a consumer
        # forces a rebuild, which must reproduce the recorded hash.
        self.repository.write("second", "CHANGED = 1\n")
        with self.assertRaises(DeterminismError):
            build.run()

    def test_failed_invariant_stops_without_a_record(self):
        with self.assertRaises(InvariantError):
            self.run_build(invariant=False)
        manifest = self.store.manifests()[0]
        self.assertEqual([record["stage"] for record in manifest["records"]], ["first"])

    def test_scratch_bytes_may_vanish_and_persisted_bytes_are_restored(self):
        self.run_build()
        for name in ("first.txt", "out/second.txt", "third.txt"):
            (self.base / "work" / name).unlink()
        self.run_build()
        self.assertEqual(self.runs, [])
        self.assertTrue((self.base / "work/third.txt").is_file())
        self.assertFalse((self.base / "work/first.txt").exists())

    def test_absent_scratch_is_rebuilt_only_when_a_consumer_runs(self):
        self.run_build()
        for name in ("first.txt", "out/second.txt"):
            (self.base / "work" / name).unlink()
        self.repository.write("second", "def run():\n    return 2\n")
        self.run_build()
        self.assertEqual(self.runs, ["first", "second", "third"])

    def test_another_workspace_reuses_persisted_records(self):
        self.run_build(second_persistence="persist")
        self.run_build(root="elsewhere", name="other", second_persistence="persist")
        self.assertEqual(self.runs, [])
        self.assertEqual((self.base / "elsewhere/third.txt").read_text(), "first 2 second third")

    def test_persist_all_lets_another_workspace_restore_scratch_stages(self):
        self.run_build(persist_all=True)
        self.repository.write("second", "def run():\n    return 2\n")  # second runs again and needs first's bytes
        self.run_build(root="elsewhere", name="other")
        self.assertEqual(self.runs, ["second", "third"])  # first is restored, not rebuilt
        self.assertEqual((self.base / "elsewhere/first.txt").read_text(), "first 2")

    def test_background_uploads_journal_a_stage_only_once_its_blobs_are_stored(self):
        self.store = GatedStore(self.base / "store", opens_after=3)
        manifest = self.run_build(persist_all=True, upload_workers=2)
        self.assertEqual(self.store.journals[:3], [[], [], []])  # all three ran while nothing was stored
        self.assertEqual([record["stage"] for record in manifest["records"]], ["first", "second", "third"])
        self.run_build(root="elsewhere", name="other")
        self.assertEqual(self.runs, [])

    def test_failed_background_upload_leaves_only_that_stage_to_recompute(self):
        self.store = GatedStore(self.base / "store", broken="second.txt")
        with self.assertRaises(OSError):
            self.run_build(persist_all=True, upload_workers=2)
        # The build stops at the failure, possibly before third runs; second is never journaled.
        self.assertEqual(self.store.journals[-1][0], "first")
        self.assertNotIn("second", self.store.journals[-1])
        self.store.broken = None
        self.run_build(persist_all=True, upload_workers=2)
        self.assertEqual(self.runs[0], "second")
        self.assertNotIn("first", self.runs)

    def test_killed_builds_resume_to_the_same_hashes(self):
        clean = self.run_build(root="clean", name="clean")
        expected = {record["stage"]: record["content_hash"] for record in clean["records"]}
        generator = random.Random(7)
        for attempt in range(12):
            store = LocalStore(self.base / f"store-{attempt}")
            self.store = store
            crashes = [generator.choice(["first", "second", "third"]) for _ in range(generator.randint(1, 3))]
            for crash in crashes:
                self.crash_at = crash
                try:
                    self.build(root=f"work-{attempt}").run()
                except Crash:
                    pass
            self.crash_at = None
            self.runs.clear()
            manifest = self.build(root=f"work-{attempt}").run()
            self.assertEqual({r["stage"]: r["content_hash"] for r in manifest["records"]}, expected)
            # Nothing completed before a crash is computed twice.
            self.assertEqual(len(self.runs), len(set(self.runs)))

    def test_deadline_stops_cleanly_with_a_valid_journal(self):
        manifest = self.run_build(deadline=0.0)
        self.assertEqual(manifest["status"], "stopped-at-deadline")
        self.assertEqual(self.run_build()["status"], "complete")

    def test_licence_class_propagates_and_store_use_counts_persisted_blobs(self):
        manifest = self.run_build()
        self.assertEqual({record["licence_class"] for record in manifest["records"]}, {"restricted"})
        self.assertEqual(store_use([manifest]), len("first 2 second third"))

    def test_records_never_hold_paths_or_runtime_values(self):
        manifest = self.run_build()
        for record in manifest["records"]:
            text = identity.canonical_json(record["preimage"]).decode()
            self.assertNotIn(str(self.base), text)
            self.assertEqual(set(record["preimage"]),
                             {"identity_schema", "stage", "code", "env", "params", "inputs", "unit"})


class DiffTests(GraphCase):
    def test_diff_names_the_stage_the_reason_and_the_files(self):
        before = self.run_build(name="before")
        self.assertTrue(diff_manifests(before, self.run_build(name="same"))["equal"])
        self.settings["scale"] = 5
        after = self.run_build(name="after")
        diff = diff_manifests(before, after)
        self.assertFalse(diff["equal"])
        by_stage = {stage["stage"]: stage for stage in diff["stages"]}
        self.assertEqual(by_stage["first"]["reasons"], ["setting scale: 2 → 5"])
        self.assertEqual(by_stage["second"]["reasons"], ["input changed: first"])
        self.assertEqual(by_stage["second"]["files_changed"], ["out/second.txt"])

    def test_explain_reports_dependency_versions(self):
        record = self.run_build()["records"][0]["preimage"]
        wanted = {**record, "env": {**record["env"], "dists": {"h3": "9"}}}
        self.assertEqual(explain(wanted, record), ["dependency h3: None → 9"])


class GateTests(unittest.TestCase):
    def write(self, root, name, table):
        import pyarrow.parquet as pq

        (root / name).parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(table, root / name)

    def test_gate_accepts_reordered_rows_and_reports_real_differences(self):
        import pyarrow as pa

        from ark_pipeline.graph.gate import compare_outputs

        with tempfile.TemporaryDirectory() as directory:
            before, after = Path(directory) / "a", Path(directory) / "b"
            table = pa.table({"cell": pa.array([1, 2, 3], pa.uint64()), "species": [[1, 2], [3], []],
                              "area": [1.0, 2.0, 3.0]})
            self.write(before, "out/t.parquet", table)
            self.write(after, "out/t.parquet", table.take([2, 0, 1]))
            declared = {"stage": (("out",), ())}
            result = compare_outputs(before, after, declared)
            self.assertTrue(result["passed"])
            self.assertEqual(result["stages"]["stage"]["not_byte_identical"], {"out/t.parquet": "identical-rows"})
            nudged = table.set_column(2, "area", pa.array([1.0, 2.0, 3.0 * (1 + 1e-12)]))
            self.write(after, "out/t.parquet", nudged)
            self.assertFalse(compare_outputs(before, after, declared)["passed"])
            tolerant = compare_outputs(before, after, declared, rtol=1e-9)
            self.assertEqual(tolerant["stages"]["stage"]["not_byte_identical"], {"out/t.parquet": "within-tolerance"})
            relabelled = table.append_column("label", pa.array(["b"] * 3))
            self.write(before, "out/t.parquet", table.append_column("label", pa.array(["a"] * 3)))
            self.write(after, "out/t.parquet", relabelled)
            self.assertFalse(compare_outputs(before, after, declared)["passed"])
            self.assertTrue(compare_outputs(before, after, declared, ignore=("label",))["passed"])
            self.write(before, "out/t.parquet", table)
            self.write(after, "out/t.parquet", table.slice(0, 2))
            self.assertFalse(compare_outputs(before, after, declared, rtol=1e-9)["passed"])
            self.assertFalse(compare_outputs(before, after, {"empty": (("absent",), ())})["passed"])

    def test_gate_allows_added_columns_only_when_asked(self):
        import pyarrow as pa

        from ark_pipeline.graph.gate import compare_outputs

        with tempfile.TemporaryDirectory() as directory:
            before, after = Path(directory) / "a", Path(directory) / "b"
            table = pa.table({"id": [1, 2], "value": [True, False]})
            self.write(before, "out/t.parquet", table)
            # A new field alongside, placed before an existing one.
            self.write(after, "out/t.parquet", table.add_column(1, "value_state", pa.array(["true", "false"])))
            declared = {"stage": (("out",), ())}
            self.assertFalse(compare_outputs(before, after, declared)["passed"])
            result = compare_outputs(before, after, declared, allow_added=True)
            self.assertTrue(result["passed"])
            self.assertEqual(result["stages"]["stage"]["added_columns"], {"out/t.parquet": ["value_state"]})
            # A changed served value still fails.
            self.write(after, "out/t.parquet", pa.table({"id": [1, 2], "value": [True, True], "x": ["a", "b"]}))
            self.assertFalse(compare_outputs(before, after, declared, allow_added=True)["passed"])
            # A removed column is a schema change, not an addition.
            self.write(after, "out/t.parquet", pa.table({"id": [1, 2]}))
            self.assertFalse(compare_outputs(before, after, declared, allow_added=True)["passed"])


if __name__ == "__main__":
    unittest.main()
