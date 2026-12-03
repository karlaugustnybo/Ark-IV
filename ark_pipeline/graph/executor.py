"""Walk a stage graph, reuse what is recorded and journal what is built.

Resume, staleness, provenance and incremental builds all follow from one rule
(identity note §1.8): a stage is current when a record exists for its key and
the bytes with that content hash are available. There is no separate restore
mode; a new run reads the journal like any other manifest.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ark_pipeline.graph import identity
from ark_pipeline.graph.fingerprint import REPOSITORY_ROOT, environment, file_code, import_closure
from ark_pipeline.graph.profiling import Profile, host
from ark_pipeline.graph.records import (
    MANIFEST_SCHEMA,
    Store,
    bytes_present,
    records_by_key,
)
from ark_pipeline.graph.stage import Context, Stage, most_restrictive, select_settings, topological


class DeterminismError(RuntimeError):
    """One key produced two content hashes. Reported, never overwritten."""


class InvariantError(RuntimeError):
    """A write-time invariant failed. The build stops; nothing falls back."""


@dataclass(frozen=True)
class ExternalInput:
    """A source or fixture the build consumes, by the hash acquisition recorded."""

    content_hash: str
    licence_class: str | None = None


def _git_state(repository: Path) -> dict[str, Any]:
    def run(*arguments: str) -> str:
        return subprocess.run(["git", *arguments], cwd=repository, check=True,
                              capture_output=True, text=True).stdout.strip()
    try:
        return {"commit": run("rev-parse", "HEAD"), "dirty": bool(run("status", "--porcelain"))}
    except (OSError, subprocess.CalledProcessError):
        return {"commit": None, "dirty": None}


class Build:
    """One build of a graph into `root`, journaled to `store` under `name`.

    `deadline` is a `time.time()` value after which no new stage starts, so a
    sandbox time limit ends the run with a complete journal. Stage granularity
    bounds the work lost; partitioned stages checkpoint their own units.
    `persist_all` uploads every stage's outputs, not only `persist` stages, for
    stores without a size cap (ERDA), so a later build restores instead of
    recomputing. `upload_workers` > 0 uploads persisted outputs on that many
    threads while later stages run (the store must be thread-safe); a record
    enters the journal only once all its blobs are stored, so a crash still
    leaves a valid journal and loses only the queued uploads.
    """

    def __init__(self, stages: list[Stage], *, root: Path, store: Store, name: str,
                 settings: dict[str, Any], external: dict[str, ExternalInput],
                 verify: bool = False, deadline: float | None = None, persist_all: bool = False,
                 upload_workers: int = 0, repository: Path = REPOSITORY_ROOT):
        self.stages = topological(stages, set(external))
        self.root, self.store, self.name = root, store, name
        self.settings, self.external = settings, external
        self.verify, self.deadline, self.repository = verify, deadline, repository
        self.persist_all = persist_all
        self._uploads = ThreadPoolExecutor(upload_workers, thread_name_prefix="upload") if upload_workers else None
        # Stage -> its queued uploads, and the record the journal shows until they finish.
        self._pending: dict[str, list[Future]] = {}
        self._held: dict[str, dict[str, Any] | None] = {}
        manifests = store.manifests()
        self.known = records_by_key(manifests)
        # Latest record per stage across retained manifests, for explanations.
        self.latest: dict[str, dict[str, Any]] = {}
        for record in sorted(self.known.values(), key=lambda item: item["completed_at"]):
            self.latest[record["stage"]] = record
        # A previous journal of the same name is carried forward until each
        # stage is reconfirmed, so an interrupted resume loses nothing.
        previous = next((m for m in manifests if m["build"] == name), None)
        graph = {stage.name for stage in self.stages}
        self.records: dict[str, dict[str, Any]] = {
            record["stage"]: record for record in (previous or {}).get("records", [])
            if record["stage"] in graph}
        self.confirmed: set[str] = set()
        self.bytes_absent: set[str] = set()
        self._code: dict[str, tuple[dict[str, str], dict[str, Any]]] = {}

    # -- identity -----------------------------------------------------------

    def _fingerprint(self, stage: Stage) -> tuple[dict[str, str], dict[str, Any]]:
        if stage.name not in self._code:
            code, external_modules = import_closure(stage.entry_modules, self.repository)
            code.update(file_code(stage.code_files, self.repository))
            self._code[stage.name] = (code, environment(external_modules))
        return self._code[stage.name]

    def preimage(self, stage: Stage) -> dict[str, Any] | str:
        """The stage's key preimage, or the name of the input that must run first."""
        hashes = {}
        for name in stage.inputs:
            if name in self.external:
                hashes[name] = self.external[name].content_hash
            elif name in self.confirmed:
                hashes[name] = self.records[name]["content_hash"]
            else:
                return name
        code, env = self._fingerprint(stage)
        return identity.preimage(stage=stage.name, code=code, env=env, inputs=hashes,
                                 params=select_settings(self.settings, stage.settings))

    # -- journal ------------------------------------------------------------

    def manifest(self, status: str) -> dict[str, Any]:
        order = [stage.name for stage in self.stages]
        return {"manifest_schema": MANIFEST_SCHEMA, "build": self.name, "status": status,
                "settings": self.settings, "host": host(),
                "external_inputs": {name: {"content_hash": item.content_hash, "licence_class": item.licence_class}
                                    for name, item in sorted(self.external.items())},
                "records": [record for name in order
                            if (record := self._held.get(name) if name in self._pending else self.records.get(name))],
                "updated_at": datetime.now(UTC).isoformat(timespec="seconds")}

    def _commit(self, stage: Stage, record: dict[str, Any], uploads: list[Future] | None = None) -> None:
        if uploads:
            self._held[stage.name] = self.records.get(stage.name)
            self._pending[stage.name] = uploads
        self.records[stage.name] = record
        self.confirmed.add(stage.name)
        self.known[record["key"]] = record
        self._settle(block=False)
        self.store.write_manifest(self.name, self.manifest("running"))

    def _settle(self, *, block: bool) -> None:
        """Journal stages whose uploads finished; `block` waits for all. Raises the first upload failure,
        leaving that stage out of the journal."""
        failure: BaseException | None = None
        for name, uploads in list(self._pending.items()):
            if block:
                wait(uploads)
            if not all(upload.done() for upload in uploads):
                continue
            error = next((upload.exception() for upload in uploads if upload.exception()), None)
            if error is not None:
                failure = failure or error
                continue
            del self._pending[name]
            self._held.pop(name, None)
        if failure is not None:
            raise failure

    def _finish(self, status: str) -> dict[str, Any]:
        """Wait for queued uploads, then write the journal; an upload failure is raised after it is written."""
        failure: BaseException | None = None
        if self._uploads is not None:
            try:
                self._settle(block=True)
            except BaseException as error:  # the journal is written first, without the failed stage
                failure = error
            self._uploads.shutdown()
        manifest = self.manifest("running" if failure else status)
        self.store.write_manifest(self.name, manifest)
        if failure is not None:
            raise failure
        return manifest

    # -- bytes --------------------------------------------------------------

    def _restore(self, record: dict[str, Any]) -> bool:
        if not all(self.store.has_blob(sha256) for _, sha256, _ in record["files"]):
            return False
        for relative, sha256, _ in record["files"]:
            self.store.fetch_blob(sha256, self.root / relative)
        return True

    def _ensure_bytes(self, stage: Stage) -> None:
        """Bytes of a recorded upstream stage are needed: restore or rebuild them.

        A rebuild must reproduce the recorded content hash.
        """
        if stage.name not in self.bytes_absent:
            return
        record = self.records[stage.name]
        if not self._restore(record):
            self._execute(stage, record["preimage"], record["key"])
        self.bytes_absent.discard(stage.name)

    def _priors(self, stage: Stage, key: str, profile: Profile) -> Path | None:
        """Materialize the latest retained record of `stage` under another key.

        Files already present in the build root are linked; the rest are
        fetched from the store. Missing blobs are skipped: a partitioned stage
        recomputes any unit whose pack is absent.
        """
        record = self.latest.get(stage.name)
        if record is None or record["key"] == key:
            return None
        target = self.root / "priors" / stage.name
        shutil.rmtree(target, ignore_errors=True)
        with profile.span("materialize priors") as span:
            linked = fetched = missing = 0
            for relative, sha256, size in record["files"]:
                destination = target / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                if bytes_present(self.root, [(relative, sha256, size)], verify=self.verify):
                    try:
                        os.link(self.root / relative, destination)
                    except OSError:
                        shutil.copyfile(self.root / relative, destination)
                    linked += 1
                elif self.store.has_blob(sha256):
                    self.store.fetch_blob(sha256, destination)
                    fetched += 1
                else:
                    missing += 1
            span.update(build=record["key"][:12], linked=linked, fetched=fetched, missing=missing)
        return target

    # -- execution ----------------------------------------------------------

    def _execute(self, stage: Stage, preimage: dict[str, Any], key: str) -> dict[str, Any]:
        by_name = {item.name: item for item in self.stages}
        for name in stage.inputs:
            if name in by_name:
                self._ensure_bytes(by_name[name])
        profile = Profile(stage.name)
        if stage.clean:
            for relative, _, _ in identity.file_listing(self.root, stage.outputs, stage.exclude):
                (self.root / relative).unlink()
        with profile.span("run"):
            priors = self._priors(stage, key, profile) if stage.unit_priors else None
            try:
                counts = stage.run(Context(root=self.root, input_hashes=preimage["inputs"], profile=profile,
                                           stage_prefix=identity.stage_prefix(preimage), priors=priors,
                                           settings=select_settings(self.settings, stage.settings))) or {}
            finally:
                # Reused units are linked or copied into the stage's own output.
                if priors is not None:
                    shutil.rmtree(priors, ignore_errors=True)
                    with contextlib.suppress(OSError):
                        priors.parent.rmdir()
        with profile.span("hash outputs") as span:
            listing = identity.file_listing(self.root, stage.outputs, stage.exclude)
            span["files"], span["bytes"] = len(listing), sum(item[2] for item in listing)
        if not listing:
            raise InvariantError(f"{stage.name} produced no declared outputs")
        # A partitioned stage reports the hash of its sorted (unit, unit hash)
        # pairs; pack and file layout are physical and excluded (identity note §2.1).
        content = counts.pop("units_hash", None) or identity.content_hash(listing)
        prior = self.known.get(key)
        if prior is not None and prior["content_hash"] != content:
            raise DeterminismError(
                f"{stage.name}: key {key[:12]} was recorded with content {prior['content_hash'][:12]} "
                f"and now produced {content[:12]}; the record is kept and the build stops")
        invariants = stage.invariants(self.root) if stage.invariants else {}
        failed = sorted(name for name, passed in invariants.items() if not passed)
        if failed:
            raise InvariantError(f"{stage.name} failed invariants: {', '.join(failed)}")
        persistence = "persist" if self.persist_all else stage.persistence
        uploads: list[Future] = []
        if persistence == "persist":
            # Blobs are uploaded and verified before the journal names them.
            unique = {sha256: relative for relative, sha256, _ in listing}
            if self._uploads is None:
                with profile.span("store outputs"):
                    for sha256, relative in unique.items():
                        self.store.put_blob(self.root / relative, sha256)
            else:
                uploads = [self._uploads.submit(self.store.put_blob, self.root / relative, sha256)
                           for sha256, relative in unique.items()]
        classes = [self.external[name].licence_class if name in self.external
                   else self.records[name]["licence_class"] for name in stage.inputs]
        record = {"key": key, "stage": stage.name, "preimage": preimage, "content_hash": content,
                  "files": listing, "counts": counts, "invariants": invariants,
                  "licence_class": most_restrictive(classes), "persistence": persistence,
                  "profile": profile.root, "host": host(), "git": _git_state(self.repository),
                  "completed_at": datetime.now(UTC).isoformat(timespec="seconds")}
        self._commit(stage, record, uploads)
        return record

    def run(self) -> dict[str, Any]:
        """Build everything not current. Returns the final manifest."""
        self.root.mkdir(parents=True, exist_ok=True)
        status = "complete"
        try:
            self._walk()
        except BaseException:
            with contextlib.suppress(BaseException):  # keep what finished; the original error wins
                self._finish("running")
            raise
        if self.deadline is not None and len(self.confirmed) < len(self.stages):
            status = "stopped-at-deadline"
        return self._finish(status)

    def _walk(self) -> None:
        for stage in self.stages:
            if self.deadline is not None and time.time() >= self.deadline:
                break
            preimage = self.preimage(stage)
            assert isinstance(preimage, dict), "every upstream stage is confirmed during a run"
            key = identity.key(preimage)
            record = self.known.get(key)
            if record is None:
                self._execute(stage, preimage, key)
            elif bytes_present(self.root, record["files"], verify=self.verify) or record.get("persistence") == "persist" and self._restore(record):
                self._commit(stage, record)
            else:
                # Recorded, bytes gone: downstream keys still compute. The bytes
                # are rebuilt only if a consumer has to run.
                self.bytes_absent.add(stage.name)
                self._commit(stage, record)

    def status(self) -> list[dict[str, Any]]:
        """Read-only plan: per stage, whether it would be reused and why not."""
        from ark_pipeline.graph.diff import explain

        report = []
        for stage in self.stages:
            preimage = self.preimage(stage)
            if isinstance(preimage, str):
                report.append({"stage": stage.name, "state": "blocked",
                               "reasons": [f"stale because {preimage} must run first"]})
                continue
            key = identity.key(preimage)
            record = self.known.get(key)
            if record is None:
                latest = self.latest.get(stage.name)
                report.append({"stage": stage.name, "state": "stale", "key": key,
                               "reasons": explain(preimage, latest["preimage"]) if latest else ["never built"]})
                continue
            present = bytes_present(self.root, record["files"], verify=self.verify)
            self.records[stage.name] = record
            self.confirmed.add(stage.name)
            report.append({"stage": stage.name, "state": "current" if present else "recorded", "key": key,
                           "content_hash": record["content_hash"],
                           "seconds": record["profile"]["children"][0].get("wall_seconds"),
                           "reasons": [] if present else ["bytes absent; restored or rebuilt on demand"]})
        return report
