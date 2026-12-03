"""Stage declarations (identity note §1.5, §3 point 2)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from ark_pipeline.licences import LICENCE_CLASSES


def most_restrictive(classes: list[str | None]) -> str | None:
    """An output inherits the most restrictive class among its inputs (redesign §12).

    Unknown stays unknown: a missing class never counts as open.
    """
    if not classes:
        return None
    if any(value is None for value in classes):
        return None
    return max(classes, key=LICENCE_CLASSES.index)


@dataclass(frozen=True)
class Context:
    """What a stage's `run` receives: its declared settings and nothing else."""

    root: Path
    settings: dict[str, Any]
    input_hashes: dict[str, str]
    # The stage's `graph.profiling.Profile`; open nested spans for phases and units.
    profile: Any = None
    # Digest of the key preimage without inputs (code, environment, settings):
    # the first component of every unit key of a partitioned stage.
    stage_prefix: str = ""
    # For a stage with `unit_priors`: the latest retained output of this stage
    # under another key, laid out like the build root, or None. Partitioned
    # stages reference its unchanged units instead of recomputing them.
    priors: Path | None = None


@dataclass(frozen=True)
class Stage:
    """One node of the graph.

    `inputs` name upstream stages or external inputs (sources, fixtures) of the
    build. `settings` are dotted paths into the build's settings tree; only
    those values reach the key and the stage. `outputs`/`exclude` are globs
    relative to the build root and select data files only: receipts, logs and
    progress files hold timestamps and must be excluded. `entry_modules` and
    `code_files` must cover code reached without an import.
    """

    name: str
    entry_modules: tuple[str, ...]
    run: Callable[[Context], dict[str, Any] | None]
    inputs: tuple[str, ...] = ()
    settings: tuple[str, ...] = ()
    outputs: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    code_files: tuple[str, ...] = ()
    persistence: Literal["persist", "scratch"] = "scratch"
    # Delete previous outputs before running. Wrapped legacy stages resume from
    # their own receipts and set this to False.
    clean: bool = True
    # Cheap write-time checks over the finished outputs: {name: passed}.
    invariants: Callable[[Path], dict[str, bool]] | None = field(default=None, compare=False)
    # On a miss, materialize the stage's latest retained output (any key) as
    # `Context.priors`, from local bytes or the store (identity note §2.1).
    unit_priors: bool = False


def select_settings(tree: dict[str, Any], declared: tuple[str, ...]) -> dict[str, Any]:
    """Resolve declared dotted paths; an undeclared read is impossible by construction."""
    selected = {}
    for path in declared:
        value: Any = tree
        for part in path.split("."):
            if not isinstance(value, dict) or part not in value:
                raise KeyError(f"Setting not in the build's settings tree: {path}")
            value = value[part]
        selected[path] = value
    return selected


def topological(stages: list[Stage], external: set[str]) -> list[Stage]:
    """Declaration order must already be a valid order; this only verifies it.

    Keeping the declared order makes runs and manifests deterministic and makes
    a misdeclared dependency an immediate error instead of a reordering.
    """
    names = [stage.name for stage in stages]
    if len(set(names)) != len(names) or set(names) & external:
        raise ValueError("Stage and external input names must be unique")
    seen: set[str] = set(external)
    for stage in stages:
        missing = [name for name in stage.inputs if name not in seen]
        if missing:
            raise ValueError(f"{stage.name} depends on undeclared or later inputs: {missing}")
        seen.add(stage.name)
    return stages
