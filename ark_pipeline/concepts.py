"""ARK species IDs and crosswalk edges (redesign §4, step 4).

An ARK ID names one species concept. The first release mints IDs one-to-one
with IUCN SIS IDs, in numeric SIS order. Later releases keep every ID whose
concept is unchanged; a name or authority change keeps the ID, because the
concept is keyed by SIS ID, not by name.

A split or lump is a `taxonomy_change` decision (`ark_pipeline.decisions`). It
retires every concept on its `from` side and mints new IDs for every SIS ID on
its `to` side, linked to their parents in `lineage`. That holds even when IUCN
keeps the parent's SIS ID for one daughter: the daughter is a narrower concept,
so it gets a new ARK ID. IDs are minted as max + 1 and never reused.

The registry is three files in one directory:

    concepts.parquet   ark_id, iucn_sis_id, first_release, retired_release
    lineage.parquet    ark_id, parent_ark_id, kind (split|lump), release, decision_id
    registry.json      releases in order, and what happened to each taxonomy decision

Matrix files keep `source_id` (SIS) as their species dimension, like all
per-source work, so a registry change never changes a gated matrix hash. The
serving store attaches ARK IDs at load time from a registry snapshot
(`CONCEPT_REGISTRY_PATH`), and the API names species only by ARK ID.
"""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from ark_pipeline.decisions import Decision, active

CONCEPT_SCHEMA = pa.schema([("ark_id", pa.int64()), ("iucn_sis_id", pa.int64()),
                            ("first_release", pa.string()), ("retired_release", pa.string())])
LINEAGE_SCHEMA = pa.schema([("ark_id", pa.int64()), ("parent_ark_id", pa.int64()), ("kind", pa.string()),
                            ("release", pa.string()), ("decision_id", pa.string())])
EDGE_SCHEMA = pa.schema([("ark_id", pa.int64()), ("namespace", pa.string()), ("source_id", pa.string()),
                         ("relation", pa.string()), ("transfer", pa.bool_()), ("evidence", pa.string()),
                         ("decision_id", pa.string()), ("release", pa.string())])
EDGE_RELATIONS = ("equal", "lumped", "unresolved")


@dataclass(frozen=True)
class Concept:
    ark_id: int
    iucn_sis_id: int
    first_release: str
    retired_release: str | None = None


@dataclass(frozen=True)
class Link:
    ark_id: int
    parent_ark_id: int
    kind: str
    release: str
    decision_id: str


@dataclass
class Registry:
    concepts: list[Concept] = field(default_factory=list)
    lineage: list[Link] = field(default_factory=list)
    releases: list[str] = field(default_factory=list)
    # decision id -> {"disposition": "applied" | "baseline", "release": ...}
    decisions: dict[str, dict[str, str]] = field(default_factory=dict)

    def current(self) -> dict[int, int]:
        """SIS ID -> ARK ID over active concepts."""
        return {concept.iucn_sis_id: concept.ark_id for concept in self.concepts if concept.retired_release is None}


def _sis(value: str) -> int:
    try:
        return int(value)
    except ValueError as error:
        raise ValueError(f"taxonomy decisions name SIS IDs as integers, not {value!r}") from error


def update_registry(previous: Registry | None, release: str, sis_ids: Iterable[int],
                    decisions: list[Decision]) -> tuple[Registry, dict[str, Any]]:
    """The registry after one IUCN release, and a report of what changed.

    `sis_ids` is every SIS ID the release carries. Taxonomy decisions apply once,
    in (date, id) order, when every `from` SIS ID has an active concept and every
    `to` SIS ID is in the release; otherwise they wait and are reported. On the
    first release every decision is recorded as `baseline`: the snapshot already
    reflects it. Concepts whose SIS ID is absent stay active and are reported;
    only a decision retires a concept.
    """
    registry = Registry() if previous is None else Registry(
        list(previous.concepts), list(previous.lineage), list(previous.releases), dict(previous.decisions))
    if release in registry.releases:
        raise ValueError(f"release {release} is already in the registry")
    present = sorted({int(item) for item in sis_ids})
    in_release = set(present)
    taxonomy = sorted(active(decisions, "taxonomy_change"), key=lambda item: (item.date, item.id))
    first = not registry.concepts
    next_id = max((concept.ark_id for concept in registry.concepts), default=0) + 1
    index = {concept.ark_id: position for position, concept in enumerate(registry.concepts)}
    current = registry.current()
    applied, pending, minted, retired = [], {}, 0, 0

    def mint(sis: int) -> int:
        nonlocal next_id, minted
        ark_id, next_id, minted = next_id, next_id + 1, minted + 1
        index[ark_id] = len(registry.concepts)
        registry.concepts.append(Concept(ark_id, sis, release))
        current[sis] = ark_id
        return ark_id

    if first:
        for sis in present:
            mint(sis)
        for item in taxonomy:
            registry.decisions[item.id] = {"disposition": "baseline", "release": release}
    else:
        for item in taxonomy:
            if item.id in registry.decisions:
                continue
            before = [_sis(value) for value in item.scope["from"]]
            after = [_sis(value) for value in item.scope["to"]]
            inactive = [sis for sis in before if sis not in current]
            missing = [sis for sis in after if sis not in in_release]
            if inactive or missing:
                pending[item.id] = {"from_without_active_concept": inactive, "to_not_in_release": missing}
                continue
            parents = [current.pop(sis) for sis in before]
            unrelated = [sis for sis in after if sis in current]
            if unrelated:
                raise ValueError(f"decision {item.id}: SIS IDs {unrelated} already belong to concepts outside it")
            for parent in parents:
                registry.concepts[index[parent]] = replace(registry.concepts[index[parent]], retired_release=release)
                retired += 1
            for sis in after:
                child = mint(sis)
                registry.lineage += [Link(child, parent, item.scope["relation"], release, item.id)
                                     for parent in parents]
            registry.decisions[item.id] = {"disposition": "applied", "release": release}
            applied.append(item.id)
        for sis in present:
            if sis not in current:
                mint(sis)
    absent = sorted(sis for sis in current if sis not in in_release)
    registry.releases.append(release)
    report = {"release": release, "first_release": first, "active": len(current), "minted": minted,
              "retired": retired, "applied_decisions": applied, "pending_decisions": pending,
              "absent_from_release": len(absent), "absent_examples": absent[:20]}
    return registry, report


def write_registry(registry: Registry, directory: Path) -> None:
    """Replace the registry in `directory` as a whole, never one file at a time."""
    staging = directory.with_name(directory.name + ".staging")
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    columns = {name: [getattr(item, name) for item in registry.concepts] for name in CONCEPT_SCHEMA.names}
    pq.write_table(pa.table(columns, schema=CONCEPT_SCHEMA), staging / "concepts.parquet")
    columns = {name: [getattr(item, name) for item in registry.lineage] for name in LINEAGE_SCHEMA.names}
    pq.write_table(pa.table(columns, schema=LINEAGE_SCHEMA), staging / "lineage.parquet")
    (staging / "registry.json").write_text(json.dumps(
        {"schema_version": 1, "releases": registry.releases, "decisions": registry.decisions},
        indent=2, sort_keys=True) + "\n", encoding="utf-8")
    retired = directory.with_name(directory.name + ".previous")
    if retired.exists():
        shutil.rmtree(retired)
    if directory.exists():
        os.replace(directory, retired)
    os.replace(staging, directory)
    if retired.exists():
        shutil.rmtree(retired)


def read_registry(directory: Path) -> Registry | None:
    """The registry stored in `directory`, or None when there is none yet."""
    if not (directory / "registry.json").is_file():
        return None
    state = json.loads((directory / "registry.json").read_text(encoding="utf-8"))
    if state.get("schema_version") != 1:
        raise ValueError(f"{directory}: unsupported registry schema {state.get('schema_version')}")
    concepts = [Concept(**row) for row in pq.read_table(directory / "concepts.parquet").to_pylist()]
    lineage = [Link(**row) for row in pq.read_table(directory / "lineage.parquet").to_pylist()]
    return Registry(concepts, lineage, state["releases"], state["decisions"])


def crosswalk_edges(registry: Registry, crosswalk: pa.Table, release: str,
                    decision_id: str | None = None) -> pa.Table:
    """The IUCN-to-NCBI crosswalk as edges from ARK IDs to NCBI taxon IDs.

    Restructures the crosswalk without changing which transfers occur:

    - `equal`: a MATCHED row whose NCBI taxon matches one IUCN taxon.
    - `lumped`: a MATCHED row whose NCBI taxon matches several IUCN taxa (IUCN
      split or NCBI lumped them), so the NCBI concept is wider.
    - `unresolved`: a REVIEW_UNRESOLVED row, pointing at the review candidate
      when there is one. Rows without any candidate have no edge.

    `transfer` is the crosswalk's `safe_for_automatic_species_trait_transfer`.
    Raises if a transfer edge is not `equal`, if the transfer set differs from
    the safe set, or if a SIS ID has no active ARK ID.
    """
    names = set(crosswalk.column_names)

    def column(name: str) -> list[Any]:
        return crosswalk.column(name).to_pylist() if name in names else [None] * len(crosswalk)

    ids = registry.current()
    rows = zip(column("iucn_sis_id"), column("match_status"), column("matched_ncbi_species_taxid"),
               column("review_candidate_ncbi_taxid"), column("ncbi_taxid_iucn_taxon_count"),
               column("match_method"), column("review_candidate_method"),
               column("safe_for_automatic_species_trait_transfer"), strict=True)
    edges: dict[str, list[Any]] = {name: [] for name in EDGE_SCHEMA.names}
    safe_sis: set[int] = set()
    for sis, status, taxid, candidate, count, method, candidate_method, safe in rows:
        sis = int(sis)
        if safe:
            safe_sis.add(sis)
        if status == "MATCHED":
            relation, target, evidence = ("lumped" if (count or 0) > 1 else "equal"), taxid, method
        elif status == "REVIEW_UNRESOLVED":
            relation, target, evidence = "unresolved", candidate, candidate_method
        else:
            continue
        if sis not in ids:
            raise ValueError(f"SIS ID {sis} has no active ARK ID; update the registry for this release first")
        for name, value in (("ark_id", ids[sis]), ("namespace", "ncbi_taxonomy"),
                            ("source_id", None if target in (None, "") else str(target)), ("relation", relation),
                            ("transfer", bool(safe)), ("evidence", evidence), ("decision_id", decision_id),
                            ("release", release)):
            edges[name].append(value)
    table = pa.table(edges, schema=EDGE_SCHEMA)
    check_edges(table, {ids[sis] for sis in safe_sis})
    return table


def check_edges(edges: pa.Table, safe_ark_ids: set[int]) -> None:
    """Transfer only across `equal` edges, and exactly for the safe set."""
    relations = set(edges.column("relation").to_pylist())
    if relations - set(EDGE_RELATIONS):
        raise ValueError(f"unknown edge relations {sorted(relations - set(EDGE_RELATIONS))}")
    transfer = [(ark_id, relation) for ark_id, relation, allowed in zip(
        edges.column("ark_id").to_pylist(), edges.column("relation").to_pylist(),
        edges.column("transfer").to_pylist(), strict=True) if allowed]
    wrong = sorted(ark_id for ark_id, relation in transfer if relation != "equal")
    if wrong:
        raise ValueError(f"transfer across a non-equal edge for ARK IDs {wrong[:10]}")
    found = {ark_id for ark_id, _ in transfer}
    if found != safe_ark_ids:
        raise ValueError(f"transfer edges differ from the safe set: {len(found - safe_ark_ids)} extra, "
                         f"{len(safe_ark_ids - found)} missing")
