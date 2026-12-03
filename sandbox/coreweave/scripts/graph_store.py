"""The private artifact store as a stage-graph `Store` (redesign §15, §16).

Blobs are the existing `file-<sha256>` artifacts with one `payload` entry, so
anything `cloud_storage.py` uploaded is already a blob here. A build manifest
is a versioned `manifest-<build>` artifact; writing it again adds a version,
which is the atomic journal replace. A catalog (`catalog-<name>`, such as the
source index) is versioned the same way. A blob is committed and its identity
checked before any manifest names it.

Lookup is by retained manifest: pass the build names to keep. Nothing is
listed, deleted or made public here. The data policy applies to every upload.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from cloud_storage import TransferError, credentials, digest, wait_for_commit

MANIFEST_TYPE = "pipeline-manifest"
CATALOG_TYPE = "pipeline-catalog"


class WandbStore:
    """`ark_pipeline.graph.records.Store` over one private W&B project.

    `kept` are the manifest names whose records are reused. `api`, `run` and
    `artifact` are injectable so tests use recording fakes; by default the SDK
    is imported and one upload run is opened on first write.
    """

    def __init__(self, entity: str, project: str, state_dir: Path, kept: list[str], *,
                 api: Any = None, run: Any = None, artifact: Any = None):
        self.prefix, self.state, self.kept = f"{entity}/{project}", Path(state_dir), list(kept)
        self.entity, self.project = entity, project
        self._api, self._run, self._artifact = api, run, artifact
        self.state.mkdir(parents=True, exist_ok=True)

    def _sdk(self):
        if self._api is None or self._artifact is None:
            import wandb

            credentials()
            os.environ.setdefault("WANDB_DIR", str(self.state))
            self._api = self._api or wandb.Api(timeout=120)
            self._artifact = self._artifact or wandb.Artifact
        return self._api

    def _writer(self):
        self._sdk()
        if self._run is None:
            import wandb
            from cloud_storage import private_project

            private_project(self.entity, self.project)
            self._run = wandb.init(entity=self.entity, project=self.project, job_type="graph-build",
                                   settings=wandb.Settings(init_timeout=120))
        return self._run

    def close(self) -> None:
        if self._run is not None and hasattr(self._run, "finish"):
            self._run.finish()
        self._run = None

    def _committed(self, name: str):
        api = self._sdk()
        path = f"{self.prefix}/{name}:latest"
        if not api.artifact_exists(path):
            return None
        stored = api.artifact(path)
        return stored if stored.state == "COMMITTED" else None

    def has_blob(self, sha256: str) -> bool:
        stored = self._committed(f"file-{sha256}")
        if stored is None:
            return False
        if stored.metadata.get("sha256") != sha256:
            raise ValueError("Existing file artifact failed identity check.")
        return True

    def put_blob(self, path: Path, sha256: str) -> None:
        if self.has_blob(sha256):
            return
        if digest(path) != sha256:
            raise ValueError(f"Output changed before upload: {path.name}")
        blob = self._artifact(f"file-{sha256}", type="pipeline-file",
                              metadata={"sha256": sha256, "bytes": path.stat().st_size})
        blob.add_file(str(path), name="payload", policy="immutable", skip_cache=True)
        wait_for_commit(self._writer().log_artifact(blob))

    def _download(self, stored, entry: str, stage: Path) -> Path:
        stage.mkdir(parents=True, exist_ok=True)
        downloaded = Path(stored.get_entry(entry).download(root=str(stage), skip_cache=True))
        if downloaded.is_symlink() or not downloaded.resolve().is_relative_to(stage.resolve()):
            raise ValueError("SDK download escaped staging")
        return downloaded

    def fetch_blob(self, sha256: str, destination: Path) -> None:
        stored = self._committed(f"file-{sha256}")
        if stored is None:
            raise TransferError("Backing artifact is not committed")
        downloaded = self._download(stored, "payload", self.state / "downloads" / sha256)
        if digest(downloaded) != sha256:
            raise ValueError("Downloaded checksum mismatch")
        destination.parent.mkdir(parents=True, exist_ok=True)
        downloaded.replace(destination)

    def manifests(self) -> list[dict[str, Any]]:
        found = []
        for name in self.kept:
            stored = self._committed(f"manifest-{name}")
            if stored is not None:
                path = self._download(stored, "manifest.json", self.state / "manifests" / name)
                found.append(json.loads(path.read_text(encoding="utf-8")))
        return found

    def write_manifest(self, name: str, manifest: dict[str, Any]) -> None:
        local = self.state / "journal" / f"{name}.json"
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_text(json.dumps(manifest, sort_keys=True, allow_nan=False), encoding="utf-8")
        catalog = self._artifact(f"manifest-{name}", type=MANIFEST_TYPE,
                                 metadata={"manifest_schema": manifest["manifest_schema"], "status": manifest["status"]})
        catalog.add_file(str(local), name="manifest.json")
        wait_for_commit(self._writer().log_artifact(catalog))

    def catalog(self, name: str) -> dict[str, Any] | None:
        stored = self._committed(f"catalog-{name}")
        if stored is None:
            return None
        path = self._download(stored, "catalog.json", self.state / "catalogs" / name)
        return json.loads(path.read_text(encoding="utf-8"))

    def write_catalog(self, name: str, payload: dict[str, Any]) -> None:
        """Each write adds an artifact version, so earlier catalogs stay readable."""
        local = self.state / "catalog-journal" / f"{name}.json"
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_text(json.dumps(payload, sort_keys=True, allow_nan=False), encoding="utf-8")
        stored = self._artifact(f"catalog-{name}", type=CATALOG_TYPE)
        stored.add_file(str(local), name="catalog.json")
        wait_for_commit(self._writer().log_artifact(stored))
