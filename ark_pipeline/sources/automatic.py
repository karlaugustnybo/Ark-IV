"""Automatic sources: single URLs, inventory downloads and provider crawlers.

`UrlAdapter` covers every `public-download` source: one `download_url`, or an
inventory listing several (HydroBASINS). Its release is, in order:

- the provider's release, for sources whose `release_check_url` has a parser
  below. COL XR and OTT report their newest release. HydroBASINS and
  geoBoundaries report the configured release while the provider's listing
  matches the inventory, else `changed-<sha12>` of the new listing. Either
  way the download is pinned in the catalogue or inventory, so a different
  release is stale and `fetch` refuses it until a person updates the pin;
- the configured release (inventory or catalogue);
- the date of the provider's `Last-Modified`, so NCBI's monthly dump gets a
  real release check without downloading it.

`CommandAdapter` runs the existing crawlers (geoBoundaries per country, the
IUCN assessment catalogue through API v4) into staging. geoBoundaries has the
listing check above; the catalogue has none and is stale by `interval_days`.
The release is taken from the crawl's metadata when it names one, else the
configured release or the retrieval date.

Both reuse the resumable downloader and checks in
`ark_pipeline.cli.sources_acquire`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import urllib.request
from collections.abc import Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urljoin

from ark_pipeline.cli.sources_acquire import (
    REPOSITORY_ROOT,
    USER_AGENT,
    Source,
    download,
    inventory_release,
    safe_extract_tar,
    source_inventory,
    validate_input_files,
)
from ark_pipeline.sources.contract import Checklist, Fetched, Release, Validation


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


def _get(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def _col_release(body: bytes, inventory: dict | None, configured: str | None) -> str:
    """ChecklistBank's newest XR: `issued` 2026-10-16 becomes the catalogue's `2026-10-16-XR`."""
    rows = json.loads(body).get("result")
    if not isinstance(rows, list) or len(rows) != 1:
        raise ValueError("expected one latest COL XR release")
    row, issued = rows[0], str(rows[0].get("issued", ""))
    if (row.get("origin") != "xrelease" or row.get("sourceKey") != 3
            or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", issued) or row.get("version") != f"{issued} XR"):
        raise ValueError("ChecklistBank returned something other than a COL XR release")
    return f"{issued}-XR"


def _ott_release(body: bytes, inventory: dict | None, configured: str | None) -> str:
    """The highest `ottX.Y.Z/` directory in the OTT file listing, as `OTT-X.Y.Z`."""
    versions = {tuple(int(part) for part in match.split(".")) for match in re.findall(r"ott(\d+(?:\.\d+)+)/", body.decode())}
    if not versions:
        raise ValueError("no versioned OTT directories in the listing")
    return "OTT-" + ".".join(map(str, max(versions)))


def _listed(configured: str | None, upstream: object, pinned: object) -> str:
    """The configured release while the provider lists exactly what the inventory pins."""
    if configured is not None and upstream == pinned:
        return configured
    return "changed-" + hashlib.sha256(json.dumps(upstream, sort_keys=True).encode()).hexdigest()[:12]


def _geoboundaries_release(body: bytes, inventory: dict | None, configured: str | None) -> str:
    """geoBoundaries' current boundary ID per country against the inventory's pins."""
    rows = json.loads(body)
    upstream = {row["boundaryISO"]: row["boundaryID"] for row in rows} if isinstance(rows, list) else {}
    if not upstream or len(upstream) != len(rows):
        raise ValueError("expected one ADM2 boundary per country")
    return _listed(configured, upstream, {row["iso"]: row["boundary_id"] for row in (inventory or {}).get("countries", [])})


def _hydrobasins_release(body: bytes, inventory: dict | None, configured: str | None) -> str:
    """The levels 1-12 archive links on the HydroBASINS page against the inventory's URLs."""
    page = "https://www.hydrosheds.org/products/hydrobasins"
    upstream = sorted({urljoin(page, link) for link in re.findall(r"""href=["']([^"']+)["']""", body.decode())
                       if any(f"/hydrobasins/{kind}/" in link for kind in ("standard", "customized_with_lakes"))
                       and "_lev01-12_" in link and link.endswith(".zip")})
    if not upstream:
        raise ValueError("no HydroBASINS archive links found")
    return _listed(configured, upstream, sorted(item["download_url"] for item in (inventory or {}).get("files", [])))


# Source ID to a parser of its `release_check_url` response.
RELEASE_CHECKS = {"col-xr": _col_release, "ott-taxonomy": _ott_release,
                  "geoboundaries-adm2": _geoboundaries_release, "hydrobasins": _hydrobasins_release}


class _Automatic:
    manual = False

    def __init__(self, source: Source, previous: dict[str, Path] | None = None):
        """`previous` maps the active version's logical names to local files, for incremental crawls."""
        self.source, self.source_id = source, source.id
        self.inventory = source_inventory(source)
        self.previous = previous or {}

    def configured(self) -> str | None:
        label = inventory_release(self.inventory) or self.source.get("release")
        return str(label) if label is not None else None

    def checked(self) -> Release | None:
        """The provider's release from `release_check_url`, for sources with a parser."""
        check, url = RELEASE_CHECKS.get(self.source_id), self.source.get("release_check_url")
        if check is None or not url:
            return None
        return Release(check(_get(str(url)), self.inventory, self.configured()), None, {"release_check_url": str(url)})

    def require_pinned(self, release: Release) -> None:
        configured = self.configured()
        if configured is not None and release.label != configured:
            raise ValueError(f"{self.source_id} released {release.label}; the catalogue pins {configured}. "
                             "Update its catalogue entry or inventory first.")

    def checklist(self, release: Release) -> Checklist:
        raise NotImplementedError(f"{self.source_id} is acquired automatically; use `ark sources acquire`")

    def validate(self, files: Mapping[str, Path]) -> Validation:
        errors = validate_input_files(self.source, dict(files))
        present = [path for path in files.values() if path.is_file()]
        return Validation(tuple(errors), {"files": len(present), "bytes": sum(path.stat().st_size for path in present)})

    def tables(self, snapshot: Path, out: Path) -> dict[str, Path]:
        return {}

    def _extract(self, archive: Path, staging: Path) -> dict[str, Path]:
        members = list(self.source.get("extract_members", []))
        return {path.name: path for path in safe_extract_tar(archive, members, staging)} if members else {}


class UrlAdapter(_Automatic):
    def downloads(self) -> dict[str, str]:
        """Logical name to URL."""
        listed = {item["logical_name"]: item["download_url"]
                  for item in (self.inventory or {}).get("files", []) if item.get("download_url")}
        return listed or {str(self.source.get("output_file")): str(self.source.get("download_url"))}

    def detect(self) -> Release:
        configured = self.configured()
        url = next(iter(self.downloads().values()))
        if checked := self.checked():
            return checked
        if configured is not None:
            return Release(configured, None, {"url": url})
        request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
        with urllib.request.urlopen(request, timeout=60) as response:
            modified = response.headers.get("Last-Modified")
            upstream = {"url": url, **({"etag": response.headers["ETag"]} if response.headers.get("ETag") else {}),
                        **({"last_modified": modified} if modified else {})}
        described = parsedate_to_datetime(modified).date() if modified else None
        return Release(described.isoformat() if described else _today(), described, upstream)

    def fetch(self, release: Release, staging: Path) -> Fetched:
        self.require_pinned(release)
        files: dict[str, Path] = {}
        for name, url in self.downloads().items():
            # Resumes a partial file left in staging by an interrupted run.
            download(self.source, None, staging / name, url=url)
            files[name] = staging / name
            files.update(self._extract(staging / name, staging))
        return Fetched(release, files)


class CommandAdapter(_Automatic):
    def detect(self) -> Release:
        if checked := self.checked():
            return checked
        configured = self.configured()
        if configured is None:
            raise ValueError(f"{self.source_id} has no release check; it is stale by interval_days")
        return Release(configured)

    def fetch(self, release: Release, staging: Path) -> Fetched:
        self.require_pinned(release)
        if self.source.get("access") == "authenticated-command":
            present = bool(os.environ.get(str(self.source.get("token_env")), ""))
            if self.source_id == "iucn-assessment-catalog":
                from ark_pipeline.cli.sources_download_iucn import read_iucn_token

                present = bool(read_iucn_token())
            if not present:
                raise ValueError(f"{self.source_id} requires {self.source.get('token_env')}; keep it in the ignored .env")
        output_name, metadata_name = str(self.source.get("output_file")), self.source.get("metadata_file")
        replacements = {"{output}": str(staging / output_name),
                        "{previous}": str(self.previous.get(output_name, "")),
                        "{previous_metadata}": str(self.previous.get(str(metadata_name), ""))}
        command = []
        for part in self.source.get("command", []):
            for placeholder, value in replacements.items():
                part = part.replace(placeholder, value)
            command.append(part)
        subprocess.run(command, cwd=REPOSITORY_ROOT, check=True)
        files = {output_name: staging / output_name}
        if metadata_name:
            files[str(metadata_name)] = staging / str(metadata_name)
        files.update(self._extract(staging / output_name, staging))
        return Fetched(self._release(release, files), files)

    def _release(self, release: Release, files: dict[str, Path]) -> Release:
        metadata_name = self.source.get("metadata_file")
        named = None
        if metadata_name and files[str(metadata_name)].is_file():
            named = json.loads(files[str(metadata_name)].read_text(encoding="utf-8")).get("red_list_version")
        return Release(str(named), release.describes, release.upstream) if named else release
