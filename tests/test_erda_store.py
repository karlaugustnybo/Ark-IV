"""The ERDA SFTP record store against a local-directory fake SFTP client; no network."""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sandbox/erda/scripts"))
import erda_store

from ark_pipeline.graph.executor import Build, ExternalInput
from ark_pipeline.graph.stage import Stage


class FakeSftp:
    """The paramiko SFTPClient calls the store uses, over a local directory.

    `drop` makes the next N operations fail as a dead connection would;
    `posix` False refuses posix-rename as some servers do.
    """

    def __init__(self, base: Path, *, drop: int = 0, posix: bool = True):
        self.base, self.drop, self.posix, self.closed = base, drop, posix, False

    def _local(self, remote: str) -> Path:
        if self.drop:
            self.drop -= 1
            raise EOFError("connection dropped")
        return self.base / remote.lstrip("/")

    def stat(self, remote):
        return os.stat(self._local(remote))

    def mkdir(self, remote):
        self._local(remote).mkdir()

    def put(self, local, remote, confirm=True):
        shutil.copyfile(local, self._local(remote))

    def putfo(self, handle, remote, file_size=0, confirm=True):
        self._local(remote).write_bytes(handle.read())

    def get(self, remote, local):
        shutil.copyfile(self._local(remote), local)

    def getfo(self, remote, handle):
        handle.write(self._local(remote).read_bytes())

    def posix_rename(self, old, new):
        if not self.posix:
            raise OSError("unsupported")
        os.replace(self._local(old), self._local(new))

    def rename(self, old, new):
        target = self._local(new)
        if target.exists():
            raise OSError("exists")
        os.rename(self._local(old), target)

    def remove(self, remote):
        path = self._local(remote)
        if not path.exists():
            raise PermissionError("Permission denied")  # what ERDA answers for a missing file
        path.unlink()

    def listdir(self, remote):
        return os.listdir(self._local(remote))

    def close(self):
        self.closed = True


class ErdaStoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        (self.base / "remote").mkdir()
        self.connections = []

    def store(self, kept=None, **fake):
        def connect():
            client = FakeSftp(self.base / "remote", **fake)
            fake.clear()  # only the first session misbehaves
            self.connections.append(client)
            return client
        return erda_store.ErdaStore("host", "ark-store", kept, connect=connect, attempts=3)

    def test_blob_round_trip_survives_a_dropped_connection(self):
        data = self.base / "data.bin"
        data.write_bytes(b"synthetic")
        sha = hashlib.sha256(b"synthetic").hexdigest()
        store = self.store(drop=1)
        with mock.patch.object(erda_store.time, "sleep"):
            self.assertFalse(store.has_blob(sha))
        self.assertEqual(len(self.connections), 2)
        with self.assertRaises(ValueError):
            store.put_blob(data, "0" * 64)
        store.put_blob(data, sha)
        self.assertEqual((self.base / f"remote/ark-store/blobs/file-{sha}").read_bytes(), b"synthetic")
        self.assertEqual([p.name for p in (self.base / "remote/ark-store/blobs").iterdir()], [f"file-{sha}"])
        store.fetch_blob(sha, self.base / "restored/data.bin")
        self.assertEqual((self.base / "restored/data.bin").read_bytes(), b"synthetic")
        (self.base / f"remote/ark-store/blobs/file-{sha}").write_bytes(b"corrupt")
        with self.assertRaises(ValueError):
            store.fetch_blob(sha, self.base / "restored/again.bin")
        self.assertFalse((self.base / "restored/again.bin").exists())

    def test_journals_overwrite_without_posix_rename(self):
        store = self.store(posix=False)
        self.assertIsNone(store.catalog("source-index"))
        store.write_catalog("source-index", {"versions": ["a"]})
        store.write_catalog("source-index", {"versions": ["a", "b"]})
        self.assertEqual(self.store().catalog("source-index"), {"versions": ["a", "b"]})

    def test_a_new_job_resumes_from_the_erda_journal(self):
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

        def build(node):
            return Build(stages(), root=self.base / node, store=self.store(kept=["build"]), name="build",
                         settings={}, external={"source": ExternalInput("0" * 64)})

        manifest = build("node-a").run()
        again = build("node-b").run()
        self.assertEqual(ran, ["first", "second"])
        self.assertEqual((self.base / "node-b/second.txt").read_text(), "one two")
        self.assertEqual([r["content_hash"] for r in again["records"]], [r["content_hash"] for r in manifest["records"]])
        self.assertEqual(len(self.store().manifests()), 1)
        self.assertEqual(self.store(kept=["other"]).manifests(), [])

    def test_threads_share_a_bounded_pool_and_close_disconnects_it(self):
        store = erda_store.ErdaStore("host", "ark-store", connect=lambda: self.connections.append(
            FakeSftp(self.base / "remote")) or self.connections[-1], sessions=2)
        store.write_json("manifests/a.json", {"n": 1})
        with ThreadPoolExecutor(8) as pool:  # many short-lived threads, as each restore step makes
            for _ in range(3):
                list(pool.map(lambda i: store.read_json("manifests/a.json"), range(32)))
        self.assertLessEqual(len(self.connections), 2)
        store.close()
        self.assertTrue(all(connection.closed for connection in self.connections))
        self.assertEqual(store.read_json("manifests/a.json"), {"n": 1})  # reconnects after close

    def test_url_names_host_and_root(self):
        store = erda_store.ErdaStore.from_url("sftp://io.erda.dk/ark-store")
        self.assertEqual((store.host, store.path("blobs")), ("io.erda.dk", "ark-store/blobs"))


if __name__ == "__main__":
    unittest.main()
