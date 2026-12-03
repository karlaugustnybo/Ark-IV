"""Review decisions (redesign §13, step 4).

Hand-written decisions are TOML files in `config/decisions/`, tracked in Git.
Each file holds `schema_version = 1` and any number of `[[decisions]]`:

    id = "taxonomy-2027-001"         # unique, never reused
    kind = "taxonomy_change"         # one of KINDS
    scope = { ... }                  # what it applies to; kind-specific (SCOPE_RULES)
    decision = "..."                 # the outcome, one sentence
    reviewer = "..."                 # who decided; "unrecorded" for migrated reviews
    date = 2027-01-15
    rationale = "..."
    evidence = ["..."]               # references, never restricted source text
    supersedes = ["..."]             # earlier decision ids this replaces
    artifact = { path = "...", sha256 = "...", root = "repository" | "data" }

A large machine-made set (such as the screened crosswalk) stays a versioned
artifact outside Git; its decision names it by `artifact.sha256`. An artifact
under `root = "data"` resolves against the data root, so it can only be verified
where that root is present.

Stages consume the active set, or one kind of it, through `decision_input`, so a
new decision changes the hash of exactly the stages that read that kind.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ark_pipeline.graph.executor import ExternalInput
from ark_pipeline.graph.identity import digest

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
DECISIONS_DIR = REPOSITORY_ROOT / "config/decisions"
KINDS = ("taxonomy_change", "crosswalk", "ecosystem_evidence", "geometry_exception", "score_adoption", "permission")
REQUIRED = ("id", "kind", "scope", "decision", "reviewer", "date", "rationale")


@dataclass(frozen=True)
class Decision:
    id: str
    kind: str
    scope: dict[str, Any]
    decision: str
    reviewer: str
    date: dt.date
    rationale: str
    evidence: tuple[str, ...] = ()
    supersedes: tuple[str, ...] = ()
    artifact: dict[str, str] | None = None
    source: str = field(default="", compare=False)

    def identity(self) -> dict[str, Any]:
        """The canonical content of the decision, without where it was read from."""
        return {"id": self.id, "kind": self.kind, "scope": self.scope, "decision": self.decision,
                "reviewer": self.reviewer, "date": self.date.isoformat(), "rationale": self.rationale,
                "evidence": list(self.evidence), "supersedes": list(self.supersedes), "artifact": self.artifact}


def _ids(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(item, str) and item for item in value)


def _taxonomy_scope(scope: dict[str, Any]) -> str | None:
    relation, before, after = scope.get("relation"), scope.get("from"), scope.get("to")
    if relation not in ("split", "lump") or not _ids(before) or not _ids(after):
        return "needs relation split|lump and non-empty from/to lists of source ids"
    # IUCN often keeps the parent's SIS id for one daughter, so from and to may
    # overlap; the concept registry still retires every involved concept.
    if len(set(before)) != len(before) or len(set(after)) != len(after):
        return "from and to must not repeat an id"
    if relation == "split" and (len(before) != 1 or len(after) < 2):
        return "a split has one `from` and at least two `to`"
    if relation == "lump" and (len(before) < 2 or len(after) != 1):
        return "a lump has at least two `from` and one `to`"
    return None


def _permission_scope(scope: dict[str, Any]) -> str | None:
    if not (isinstance(scope.get("stage"), str) and isinstance(scope.get("content_hash"), str)
            and _ids(scope.get("targets"))):
        return "needs stage, content_hash (the exact derivative) and a non-empty targets list"
    return None


SCOPE_RULES = {"taxonomy_change": _taxonomy_scope, "permission": _permission_scope}


def _parse(raw: dict[str, Any], source: str) -> Decision:
    where = f"{source}: decision {raw.get('id', '?')}"
    missing = [key for key in REQUIRED if key not in raw]
    if missing:
        raise ValueError(f"{where} lacks {', '.join(missing)}")
    unknown = set(raw) - {*REQUIRED, "evidence", "supersedes", "artifact"}
    if unknown:
        raise ValueError(f"{where} has unknown fields {', '.join(sorted(unknown))}")
    if raw["kind"] not in KINDS:
        raise ValueError(f"{where}: kind must be one of {', '.join(KINDS)}")
    if not isinstance(raw["date"], dt.date) or isinstance(raw["date"], dt.datetime):
        raise ValueError(f"{where}: date must be a TOML date")
    if not isinstance(raw["scope"], dict):
        raise ValueError(f"{where}: scope must be a table")
    problem = SCOPE_RULES.get(raw["kind"], lambda scope: None)(raw["scope"])
    if problem:
        raise ValueError(f"{where}: {problem}")
    artifact = raw.get("artifact")
    if artifact is not None and (set(artifact) - {"path", "sha256", "root"} or not artifact.get("path")
                                 or len(str(artifact.get("sha256", ""))) != 64
                                 or artifact.get("root", "repository") not in ("repository", "data")):
        raise ValueError(f"{where}: artifact needs path, a sha256 and root repository|data")
    return Decision(raw["id"], raw["kind"], raw["scope"], raw["decision"], raw["reviewer"], raw["date"],
                    raw["rationale"], tuple(raw.get("evidence", ())), tuple(raw.get("supersedes", ())),
                    artifact, source)


def load_decisions(directory: Path = DECISIONS_DIR) -> list[Decision]:
    """Read and validate every decision file, in id order."""
    decisions: list[Decision] = []
    for path in sorted(directory.glob("*.toml")):
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
        if raw.get("schema_version") != 1:
            raise ValueError(f"{path.name}: unsupported decision schema {raw.get('schema_version')}")
        decisions += [_parse(item, path.name) for item in raw.get("decisions", [])]
    by_id: dict[str, Decision] = {}
    for item in decisions:
        if item.id in by_id:
            raise ValueError(f"Decision id {item.id} is used twice ({by_id[item.id].source}, {item.source})")
        by_id[item.id] = item
    for item in decisions:
        for earlier in item.supersedes:
            if earlier not in by_id:
                raise ValueError(f"Decision {item.id} supersedes unknown {earlier}")
            if earlier == item.id or by_id[earlier].date > item.date:
                raise ValueError(f"Decision {item.id} cannot supersede {earlier}: it must be earlier")
    # Dates may tie, so check for cycles explicitly.
    for start in decisions:
        seen, stack = set(), list(start.supersedes)
        while stack:
            current = stack.pop()
            if current == start.id:
                raise ValueError(f"Decision {start.id} supersedes itself through {sorted(seen)}")
            if current not in seen:
                seen.add(current)
                stack += by_id[current].supersedes
    return sorted(decisions, key=lambda item: item.id)


def active(decisions: list[Decision], kind: str | None = None) -> list[Decision]:
    """Decisions nobody supersedes, optionally of one kind."""
    replaced = {earlier for item in decisions for earlier in item.supersedes}
    return [item for item in decisions if item.id not in replaced and kind in (None, item.kind)]


def decision_input(decisions: list[Decision], kind: str, licence_class: str = "open") -> ExternalInput:
    """The active decisions of one kind as a graph input, identified by content.

    Decision text is the project's own; a decision's artifact keeps its own class
    and enters a stage as a separate input.
    """
    return ExternalInput(digest([item.identity() for item in active(decisions, kind)]), licence_class)


def verify_artifacts(decisions: list[Decision], *, data_root: Path | None = None,
                     repository_root: Path = REPOSITORY_ROOT) -> dict[str, str]:
    """Check each active decision's artifact against its recorded sha256.

    Returns {decision id: "verified" | "missing" | "changed" | "data root absent"}.
    """
    found = {}
    for item in active(decisions):
        if item.artifact is None:
            continue
        base = data_root if item.artifact.get("root", "repository") == "data" else repository_root
        if base is None:
            found[item.id] = "data root absent"
            continue
        path = base / item.artifact["path"]
        if not path.is_file():
            found[item.id] = "missing"
            continue
        found[item.id] = "verified" if hashlib.sha256(path.read_bytes()).hexdigest() == item.artifact["sha256"] \
            else "changed"
    return found
