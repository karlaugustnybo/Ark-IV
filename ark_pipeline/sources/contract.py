"""The source adapter contract (docs/pipeline/redesign_sources.md §1).

An adapter knows one provider: how to name its newest release, how to fetch
it (automatic) or what a person must download (manual), how to validate the
files and, later, how to turn a stored version into full tables. Licence,
citation, staleness, hashing and storage are common code in
`ark_pipeline.sources.versions`; an adapter never sets them.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class Release:
    label: str                                   # "2026-1", "2026.11.10", "2026-10-28-XR"
    describes: date | None = None                # the date the data describes, for `--on DATE`
    upstream: dict[str, str] = field(default_factory=dict)  # what was checked: API version, ETag, ...


@dataclass(frozen=True)
class ExpectedFile:
    logical_name: str
    provider_filename: str
    size: str | None = None
    file_id: str | None = None


@dataclass(frozen=True)
class Checklist:
    """Manual sources: exactly what a person downloads."""

    release: Release
    url: str
    files: tuple[ExpectedFile, ...]


@dataclass(frozen=True)
class Validation:
    errors: tuple[str, ...]
    counts: dict[str, int]

    @property
    def passed(self) -> bool:
        return not self.errors


@dataclass(frozen=True)
class Fetched:
    """What `fetch` staged. The release can be refined by the fetch itself, such
    as the Red List version named in the IUCN catalogue's metadata."""

    release: Release
    files: dict[str, Path]


class Adapter(Protocol):
    source_id: str
    manual: bool

    def detect(self) -> Release: ...
    def fetch(self, release: Release, staging: Path) -> Fetched: ...          # automatic; resumable in staging
    def checklist(self, release: Release) -> Checklist: ...                   # manual
    # Files by logical name. Manual downloads are validated where the person saved
    # them, so multi-gigabyte archives are not copied into a staging directory first.
    def validate(self, files: Mapping[str, Path]) -> Validation: ...          # no side effects
    def tables(self, snapshot: Path, out: Path) -> dict[str, Path]: ...       # full tables from a stored version
