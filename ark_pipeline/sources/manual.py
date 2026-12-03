"""Manual sources driven by their inventory TOML or catalogue entry (redesign_sources.md §1).

IUCN spatial, the IUCN spatial tables and the HydroBASINS islands archive are
downloaded by a person through the provider's website; their inventory names
the release and every provider file. Sources without an inventory (IUCN
tabular, the screened crosswalk) take the release from the catalogue or from
the person registering, and their files are the catalogue's `required_files`.

The three Red List sources ask the IUCN API for its current
`red_list_version` when a token is configured, so a new Red List release
makes them stale until a person downloads it and updates the inventories.
"""

from __future__ import annotations

import json
import os
import urllib.request
from collections.abc import Mapping
from datetime import date
from pathlib import Path

from ark_pipeline.cli.sources_acquire import (
    Source,
    inventory_release,
    source_inventory,
    validate_input_files,
)
from ark_pipeline.sources.contract import Checklist, ExpectedFile, Fetched, Release, Validation

RED_LIST = {"iucn-red-list-tabular", "iucn-spatial", "iucn-spatial-tables"}


def red_list_version() -> str | None:
    """The IUCN API's current Red List version, or None without a token."""
    from ark_pipeline.cli.sources_download_iucn import DEFAULT_BASE_URL, USER_AGENT, read_iucn_token

    token = read_iucn_token()
    if not token:
        return None
    url = os.environ.get("IUCN_API_BASE_URL", DEFAULT_BASE_URL).rstrip("/") + "/information/red_list_version"
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            release = json.loads(response.read()).get("red_list_version")
    except OSError as error:
        raise ValueError(f"Red List release check failed: {error}") from error
    if not isinstance(release, str) or not release:
        raise ValueError("Red List release check returned no red_list_version")
    return release


class ManualAdapter:
    manual = True

    def __init__(self, source: Source):
        self.source, self.inventory, self.source_id = source, source_inventory(source), source.id

    def detect(self) -> Release:
        """The Red List API's release when it answers, else the one a person last described."""
        label = inventory_release(self.inventory) or self.source.get("release")
        published = red_list_version() if self.source_id in RED_LIST else None
        if published is not None and published != label:
            return Release(published, None, {"red_list_version_api": published})
        if label is None:
            raise ValueError(f"{self.source_id} names no release; the person registering names it")
        described = (self.inventory or {}).get("data_last_updated")
        upstream = {"inventory": str(self.source.get("inventory_file"))} if self.inventory else {}
        return Release(str(label), date.fromisoformat(str(described)) if described else None, upstream)

    def checklist(self, release: Release) -> Checklist:
        if self.inventory is not None and release.label != inventory_release(self.inventory):
            raise ValueError(f"{self.source_id} inventory describes {inventory_release(self.inventory)}, "
                             f"not {release.label}")
        if self.inventory is not None:
            files = tuple(ExpectedFile(item["logical_name"], item.get("provider_filename") or item["logical_name"],
                                       item.get("size"), item.get("file_id"))
                          for item in self.inventory["files"])
            url = self.inventory.get("official_url")
        else:
            files = tuple(ExpectedFile(name, name) for name in self.source.get("required_files", []))
            url = None
        return Checklist(release, str(url or self.source.get("official_url") or ""), files)

    def files_in(self, directory: Path, release: Release) -> dict[str, Path]:
        """Where each checklist file is in a download directory, by provider filename."""
        return {item.logical_name: directory / item.provider_filename for item in self.checklist(release).files}

    def validate(self, files: Mapping[str, Path]) -> Validation:
        errors = validate_input_files(self.source, dict(files))
        present = [path for path in files.values() if path.is_file()]
        return Validation(tuple(errors), {"files": len(present), "bytes": sum(path.stat().st_size for path in present)})

    def fetch(self, release: Release, staging: Path) -> Fetched:
        raise NotImplementedError(f"{self.source_id} is downloaded by a person; see `ark sources checklist`")

    def tables(self, snapshot: Path, out: Path) -> dict[str, Path]:
        # Full tables arrive with their first consumer (redesign_sources.md §3).
        return {}
