"""The cloud-backed record store against a recording fake SDK; no network."""

from __future__ import annotations

import hashlib
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sandbox/coreweave/scripts"))
import graph_store

from ark_pipeline.graph.executor import Build, ExternalInput
from ark_pipeline.graph.stage import Stage


class FakeEntry:
    def __init__(self, source: Path):
        self.source = source

    def download(self, root, skip_cache=True):
        target = Path(root) / self.source.name
        shutil.copyfile(self.source, target)
        return str(target)


class FakeArtifact:
    def __init__(self, name, type, metadata=None):
        self.name, self.type, self.metadata, self.files, self.state = name, type, metadata or {}, {}, "PENDING"

    def add_file(self, path, name, **options):
        self.files[name] = Path(path)

    def get_entry(self, name):
        return FakeEntry(self.files[name])

    def wait(self, timeout=None):
        return self


class FakeCloud:
    """Both the API and the upload run: artifacts by `entity/project/name:latest`."""

    def __init__(self, vault: Path):
        self.vault, self.stored, self.log = vault, {}, []

    def artifact_exists(self, path):
        return path in self.stored

    def artifact(self, path):
        return self.stored[path]

    def log_artifact(self, artifact):
        # Keep an immutable copy, as a real commit would.
        version = len([entry for entry in self.log if entry == artifact.name])
        for name, source in list(artifact.files.items()):
            target = self.vault / f"{artifact.name}-{version}-{name}"
            shutil.copyfile(source, target)
            artifact.files[name] = target
        artifact.state = "COMMITTED"
        self.stored[f"entity/project/{artifact.name}:latest"] = artifact
        self.log.append(artifact.name)
        return artifact


class WandbStoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        (self.base / "vault").mkdir()
        self.cloud = FakeCloud(self.base / "vault")

    def store(self, state: str, kept=("build",)):
        return graph_store.WandbStore("entity", "project", self.base / state, list(kept), api=self.cloud,
                                      run=self.cloud, artifact=FakeArtifact)

    def test_blob_round_trip_checks_identity(self):
        data = self.base / "data.bin"
        data.write_bytes(b"synthetic")
        sha = hashlib.sha256(b"synthetic").hexdigest()
        store = self.store("a")
        self.assertFalse(store.has_blob(sha))
        with self.assertRaises(ValueError):
            store.put_blob(data, "0" * 64)
        store.put_blob(data, sha)
        store.put_blob(data, sha)
        self.assertEqual(self.cloud.log, [f"file-{sha}"])
        self.store("b").fetch_blob(sha, self.base / "restored/data.bin")
        self.assertEqual((self.base / "restored/data.bin").read_bytes(), b"synthetic")
        self.cloud.stored[f"entity/project/file-{sha}:latest"].metadata["sha256"] = "other"
        with self.assertRaises(ValueError):
            store.has_blob(sha)

    def test_a_new_sandbox_resumes_from_the_cloud_journal(self):
        ran = []

        def stages():
            def first(context):
                ran.append("first")
                (context.root / "first.txt").write_text("one")

            def second(context):
                ran.append("second")
                (context.root / "second.txt").write_text((context.root / "first.txt").read_text() + " two")

            return [Stage("first", ("ark_pipeline.graph.identity",), first, inputs=("source",),
                          outputs=("first.txt",), persistence="persist"),
                    Stage("second", ("ark_pipeline.graph.identity",), second, inputs=("first",),
                          outputs=("second.txt",), persistence="persist")]

        def build(sandbox):
            return Build(stages(), root=self.base / sandbox / "work", store=self.store(sandbox + "-state"),
                         name="build", settings={}, external={"source": ExternalInput("0" * 64)})

        manifest = build("one").run()
        self.assertEqual(ran, ["first", "second"])
        # Blobs are committed before the journal that names them.
        self.assertLess(self.cloud.log.index(f"file-{manifest['records'][0]['files'][0][1]}"),
                        self.cloud.log.index("manifest-build"))
        again = build("two").run()
        self.assertEqual(ran, ["first", "second"])
        self.assertEqual((self.base / "two/work/second.txt").read_text(), "one two")
        self.assertEqual([r["content_hash"] for r in again["records"]], [r["content_hash"] for r in manifest["records"]])
        self.assertEqual(self.store("c", kept=("other",)).manifests(), [])

    def test_catalog_writes_add_versions_and_read_the_latest(self):
        store = self.store("a")
        self.assertIsNone(store.catalog("source-index"))
        store.write_catalog("source-index", {"schema": 1, "versions": [{"id": "a"}]})
        store.write_catalog("source-index", {"schema": 1, "versions": [{"id": "a"}, {"id": "b"}]})
        self.assertEqual(self.store("b").catalog("source-index")["versions"], [{"id": "a"}, {"id": "b"}])
        self.assertEqual(self.cloud.log, ["catalog-source-index", "catalog-source-index"])


if __name__ == "__main__":
    unittest.main()
