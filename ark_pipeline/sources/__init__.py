"""Source adapters and retained versions (docs/pipeline/redesign_sources.md).

`adapter_for` maps a catalogue entry (`config/data_sources.toml`) to its
adapter: an entry naming `adapter = "goat"` to `GoatAdapter`, manual and
browser-assisted sources to `ManualAdapter`, public downloads to `UrlAdapter`,
and crawler commands to `CommandAdapter`.
"""

from __future__ import annotations

from pathlib import Path

from ark_pipeline.cli.sources_acquire import Source
from ark_pipeline.sources.automatic import CommandAdapter, UrlAdapter
from ark_pipeline.sources.contract import Adapter
from ark_pipeline.sources.goat import GoatAdapter
from ark_pipeline.sources.manual import ManualAdapter


def adapter_for(source: Source, previous: dict[str, Path] | None = None) -> Adapter:
    """`previous` maps the active version's logical names to files, for incremental crawls."""
    access = source.get("access")
    if source.get("adapter") == "goat":
        return GoatAdapter(source, previous)
    if access in {"manual", "browser-assisted"}:
        return ManualAdapter(source)
    if access == "public-download":
        return UrlAdapter(source, previous)
    if access in {"public-command", "authenticated-command"}:
        return CommandAdapter(source, previous)
    raise ValueError(f"{source.id}: unsupported access mode {access}")
