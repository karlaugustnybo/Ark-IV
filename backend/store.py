"""In-process serving store: one serving generation's Parquet exports in DuckDB and NumPy.

The API reads an immutable serving generation (``EXPORT_DIR`` plus the optional
phylogenetic and spatial-analysis generations) once, in the background after
startup, so map files and tiles are served while it loads. Ranking and
pagination run as DuckDB SQL over an in-memory table; boundary filters, cell
membership and fuzzy search use precomputed in-memory indexes (CSR cell lists
and a pg_trgm-compatible trigram index).

This replaced PostgreSQL in redesign step 5, after a sandbox benchmark returned
equal results on every request case (docs/pipeline/redesign.md §10). Semantics
kept from that backend:

- Names sort by code point (PostgreSQL C collation).
- Search keys are ``lower(unaccent(value))``; ``normalize`` reproduces it for
  every name in the global build.
- Fuzzy matching is pg_trgm ``similarity`` with its default 0.3 threshold.
- Species IDs in a cell list that are absent from the species table are dropped.

Species are identified to clients by ARK ID (redesign §4). Exports and cell
lists stay keyed by SIS-valued source IDs; the store relabels them at load time
through the active concepts of a registry snapshot (`ark concepts update`), and
refuses a generation with species the registry does not cover.

Methods are thread-safe: each thread uses its own DuckDB cursor.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import threading
import unicodedata
from collections.abc import AsyncGenerator, Iterable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING

import duckdb
import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from backend.models import (
    CellSpeciesRow,
    CellStats,
    SpeciesPage,
    SpeciesRow,
    SpeciesSuggestion,
    SpeciesSuggestions,
)

if TYPE_CHECKING:
    from litestar import Litestar, Request
    from litestar.datastructures import State

    from backend.config import Settings

VALID_SORTS = {
    "species_name": "species_name",
    "family": "family",
    "redlist_category": "cat_idx",
    "threat_score": "threat_score",
    "dna_level": "dna_level_score",
    "unsequenced_myr": "gap_myr",
    "unsequenced_myr_upper": "gap_upper_myr",
    "unsequenced_myr_share": "gap_share_upper_myr",
    "edge2": "edge2_myr_median",
    "range_cells": "range_cells",
    "priority": "priority",
}
# Median extinction probabilities of the pinned dated-complete-tree
# `p_extinction.csv`, the same point values used for EDGE2. DD has no
# category row, so the engine falls back to the pooled median.
EXTINCTION_PROBABILITY = {
    "Critically Endangered": 0.969488,
    "Endangered": 0.487548,
    "Vulnerable": 0.237338,
    "Near Threatened": 0.126919,
    "Data Deficient": 0.232426,
    "Least Concern": 0.05631,
}
ASSESSMENT_COLUMNS = (
    "iucn_population_trend",
    "iucn_assessment_date",
    "iucn_assessment_scope",
    "iucn_threat_classifications",
    "iucn_attributes_source_sha256",
)
# Columns older species exports may lack; they load as NULL.
OPTIONAL_SPECIES_COLUMNS = {
    "metadata_status": "VARCHAR",
    "spatial_redlist_category": "VARCHAR",
    "iucn_assessment_latest": "BOOLEAN",
    "edge_group_name": "VARCHAR",
    "goat_data_deficient": "BOOLEAN",
}
SIMILARITY_THRESHOLD = np.float32(0.3)  # pg_trgm.similarity_threshold default
SYSTEM_BITS = {"Terrestrial": 1, "Freshwater": 2, "Marine": 4}
REDLIST_ORDER = ("Critically Endangered", "Endangered", "Vulnerable", "Near Threatened",
                 "Data Deficient", "Least Concern", "Other")
DNA_CLASSES = ("goat_data_deficient", "missing_family", "missing_genus", "missing_species", "sampled")
# Cell-detail label and `CellStats` counter per `dna_idx` (1-based), the one bucket rule.
DNA_LEVELS = (("GoaT Data Deficient", "goat_data_deficient"), ("Missing Family", "missing_family_dna"),
              ("Missing Genus", "missing_genus_dna"), ("Missing Species", "missing_species_dna"), ("Sampled", None))
BOUNDARY_FRAMEWORKS = ("admin0", "admin1", "municipality", "eez", "conservation_framework")
SHORT_CATEGORY = {
    "Critically Endangered": "CR",
    "Endangered": "EN",
    "Vulnerable": "VU",
    "Near Threatened": "NT",
    "Data Deficient": "DD",
    "Least Concern": "LC",
}
# NFKD leaves these letters whole; unaccent maps them (the unaccent.rules subset found in names).
LETTERS = str.maketrans({"ß": "ss", "æ": "ae", "Æ": "AE", "ø": "o", "Ø": "O", "œ": "oe", "Œ": "OE",
                         "ł": "l", "Ł": "L", "đ": "d", "Đ": "D", "ð": "d", "þ": "th", "ı": "i"})
WORD = re.compile(r"[^\W_]+")


def normalize(value: str | None) -> str:
    """lower(unaccent(coalesce(value, ''))), the search key for names, families and queries."""
    if not value:
        return ""
    text = unicodedata.normalize("NFKD", value.translate(LETTERS))
    return "".join(c for c in text if not unicodedata.combining(c)).lower()


def trigrams(value: str) -> set[str]:
    """pg_trgm show_trgm: per alphanumeric word, padded '  word ', distinct trigrams."""
    found: set[str] = set()
    for word in WORD.findall(value.lower()):
        padded = f"  {word} "
        found.update(padded[i : i + 3] for i in range(len(padded) - 2))
    return found


def float_text(value: float) -> str:
    """float8 → text as PostgreSQL 12+ prints it; DNA labels show bucket weights this way."""
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    if value == 0:
        return "-0" if math.copysign(1, value) < 0 else "0"
    exponent = math.floor(math.log10(abs(value)))
    if exponent < -4 or exponent >= 15:
        return np.format_float_scientific(value, trim="-", exp_digits=2)
    return np.format_float_positional(value, trim="-")


class TrigramIndex:
    """Inverted trigram postings with pg_trgm similarity, vectorized in NumPy."""

    def __init__(self, values: list[str]):
        postings: dict[str, list[int]] = {}
        counts = np.zeros(len(values), dtype=np.int32)
        for row, value in enumerate(values):
            grams = trigrams(value)
            counts[row] = len(grams)
            for gram in grams:
                postings.setdefault(gram, []).append(row)
        self.counts = counts
        self.postings = {gram: np.asarray(rows, dtype=np.int32) for gram, rows in postings.items()}

    def similarity(self, query: str) -> np.ndarray:
        grams = trigrams(query)
        hits = [self.postings[g] for g in grams if g in self.postings]
        shared = np.bincount(np.concatenate(hits), minlength=len(self.counts)) if hits else np.zeros(len(self.counts))
        shared = shared.astype(np.float32)
        union = self.counts.astype(np.float32) + np.float32(len(grams)) - shared
        with np.errstate(divide="ignore", invalid="ignore"):
            return np.where(union > 0, shared / union, np.float32(0)).astype(np.float32)


def checked_phylogenetic_outputs(path: Path) -> dict[str, Path]:
    """Verify a phylogenetic generation and return its outputs by receipt name."""
    from ark_pipeline.builders.phylogenetic import calculation_code_identity
    from ark_pipeline.runtime.provenance import receipt_is_current

    generation = path.resolve(strict=True)
    receipt = generation / "receipt.json"
    saved = json.loads(receipt.read_text())
    if saved.get("identity", {}).get("code") != calculation_code_identity():
        raise ValueError("Stale phylogenetic calculation code; rebuild enrichment")
    outputs = {
        name: (generation / item["filename"]).resolve(strict=True)
        for name, item in saved["outputs"].items()
    }
    if any(not output.is_relative_to(generation) for output in outputs.values()):
        raise ValueError("Invalid phylogenetic generation output path")
    if not receipt_is_current(receipt, saved["identity"], outputs, saved["totals"]["schemas"]):
        raise ValueError("Stale/corrupt phylogenetic generation")
    return outputs


def checked_ranges(generation: Path) -> Path:
    """Verify and return a spatial-analysis generation's global range table."""
    from backend.spatial_analysis import checked_artifact

    return checked_artifact(generation.resolve(strict=True), "species_ranges")


def _column_or_null(path: Path, column: str, sql_type: str) -> str:
    return column if column in pq.ParquetFile(path).schema_arrow.names else f"NULL::{sql_type} AS {column}"


class ServingStore:
    """One loaded serving generation. Build once per process and coverage profile."""

    def __init__(
        self,
        exports: Path,
        *,
        concepts: Path,
        phylogenetic: Path | None = None,
        phylogenetic_species: Path | None = None,
        ranges: Path | None = None,
        threads: int = 4,
        memory_limit: str = "4GB",
    ):
        self.db = duckdb.connect(config={"threads": threads, "memory_limit": memory_limit})
        self._local = threading.local()
        self.ranges_loaded = ranges is not None and pq.ParquetFile(ranges).metadata.num_rows > 0
        self._load_species(exports, concepts, phylogenetic, phylogenetic_species, ranges)
        self._load_cells(exports)

    # -- loading -----------------------------------------------------------
    def _load_species(self, exports: Path, concepts: Path, phylogenetic: Path | None,
                      phylogenetic_species: Path | None, ranges: Path | None) -> None:
        from ark_pipeline.concepts import read_registry

        db = self.db
        registry = read_registry(concepts)
        if registry is None:
            raise ValueError(f"No concept registry at {concepts}; run `ark concepts update`")
        active = registry.current()
        db.register("concept_ids", pa.table({"concept_sis_id": [str(sis) for sis in active],
                                             "ark_id": pa.array(list(active.values()), pa.int64())}))
        species_path = exports / "species.parquet"
        present = set(pq.ParquetFile(species_path).schema_arrow.names)
        self.has_assessment = set(ASSESSMENT_COLUMNS) <= present
        missing = "".join(
            f", NULL::{sql_type} AS {column}"
            for column, sql_type in OPTIONAL_SPECIES_COLUMNS.items()
            if column not in present
        )
        assessment = "".join(f", r.{c}" for c in ASSESSMENT_COLUMNS) if self.has_assessment else ""
        # Almost every unsafe genomic identity is a species with no NCBI taxon at
        # all, which is weak evidence of no sequence data rather than an ambiguous
        # link; the generation's species input tells the two apart (methodology §11).
        reason = (
            "CASE WHEN p.availability_reason = 'unsafe_genomic_identity' AND s.taxon_id IS NULL "
            "THEN 'no_ncbi_taxon' ELSE p.availability_reason END AS availability_reason "
            "FROM read_parquet($phylo) p LEFT JOIN (SELECT CAST(iucn_sis_id AS VARCHAR) AS iucn_sis_id, taxon_id "
            "FROM read_parquet($phylo_species)) s ON s.iucn_sis_id = CAST(p.iucn_sis_id AS VARCHAR)"
            if phylogenetic_species
            else "p.availability_reason FROM read_parquet($phylo) p"
        )
        phylo_sql = (
            "SELECT p.iucn_sis_id AS phylo_sis_id, gap_myr, "
            f"{_column_or_null(phylogenetic, 'gap_upper_myr', 'DOUBLE')}, "
            f"{_column_or_null(phylogenetic, 'gap_share_upper_myr', 'DOUBLE')}, edge2_myr_median, "
            f"edge2_myr_p025, edge2_myr_p975, {reason}"
            if phylogenetic
            else "SELECT NULL::VARCHAR phylo_sis_id, NULL::DOUBLE gap_myr, NULL::DOUBLE gap_upper_myr, "
            "NULL::DOUBLE gap_share_upper_myr, "
            "NULL::DOUBLE edge2_myr_median, NULL::DOUBLE edge2_myr_p025, NULL::DOUBLE edge2_myr_p975, "
            "NULL::VARCHAR availability_reason WHERE false"
        )
        range_sql = (
            "SELECT CAST(iucn_sis_id AS VARCHAR) AS range_sis_id, global_cell_count, coverage_status, "
            f"affected_by_missing_basins, {_column_or_null(ranges, 'point_only', 'BOOLEAN')} "
            "FROM read_parquet($ranges)"
            if ranges
            else "SELECT NULL::VARCHAR range_sis_id, NULL::BIGINT global_cell_count, "
            "NULL::VARCHAR coverage_status, NULL::BOOLEAN affected_by_missing_basins, "
            "NULL::BOOLEAN point_only WHERE false"
        )
        params = {"species": str(species_path), "systems": str(exports / "species_systems.parquet")}
        if phylogenetic:
            params["phylo"] = str(phylogenetic)
            if phylogenetic_species:
                params["phylo_species"] = str(phylogenetic_species)
        if ranges:
            params["ranges"] = str(ranges)
        extinction = " ".join(f"WHEN '{k}' THEN {v}" for k, v in EXTINCTION_PROBABILITY.items())
        db.execute(
            f"""
            CREATE TABLE sp AS
            WITH r AS (SELECT *{missing} FROM read_parquet($species)),
            sysmask AS (
                SELECT gbif_accepted_id, bit_or(CASE system WHEN 'Terrestrial' THEN 1 WHEN 'Freshwater' THEN 2
                                                 WHEN 'Marine' THEN 4 ELSE 0 END)::UTINYINT AS sys_mask
                FROM read_parquet($systems) GROUP BY 1)
            SELECT (row_number() OVER (ORDER BY r.gbif_accepted_id) - 1)::INTEGER AS idx,
                k.ark_id, r.gbif_accepted_id, r.iucn_sis_id, r.iucn_assessment_id, r.gbif_taxon_id, r.goat_taxon_id,
                r.species_name AS species_name_raw, r.redlist_category AS redlist_raw,
                COALESCE(r.species_name, '') AS species_name,
                -- IUCN spells families in capitals, GBIF in title case; serve one spelling.
                COALESCE(upper(r.family[1]) || lower(r.family[2:]), '') AS family,
                COALESCE(r.redlist_category, 'Not Assessed') AS redlist_category,
                COALESCE(r.metadata_status, 'assessed') AS metadata_status, r.spatial_redlist_category,
                r.iucn_assessment_latest, r.edge_group_name{assessment},
                r.has_dna_species_level, r.genus_has_dna, r.family_has_dna,
                COALESCE(r.goat_data_deficient, false) AS goat_data_deficient,
                COALESCE(m.sys_mask, 0)::UTINYINT AS sys_mask,
                -- Own qualifying evidence means sampled, whatever the lineage flags of
                -- generations built before species evidence represented its genus and
                -- family (methodology §10). The table, filters and cell panel share this rule.
                CASE WHEN r.goat_data_deficient THEN 1 WHEN r.has_dna_species_level THEN 5
                     WHEN r.family_has_dna = false THEN 2 WHEN r.genus_has_dna = false THEN 3
                     WHEN r.has_dna_species_level = false THEN 4 ELSE 5 END::UTINYINT AS dna_idx,
                CASE WHEN r.goat_data_deficient THEN 2 WHEN r.has_dna_species_level THEN 5
                     WHEN r.family_has_dna = false THEN 1 WHEN r.genus_has_dna = false THEN 3
                     WHEN r.has_dna_species_level = false THEN 4 ELSE 5 END::UTINYINT AS dna_level_rank,
                CASE r.redlist_category WHEN 'Critically Endangered' THEN 1 WHEN 'Endangered' THEN 2
                     WHEN 'Vulnerable' THEN 3 WHEN 'Near Threatened' THEN 4 WHEN 'Data Deficient' THEN 5
                     WHEN 'Least Concern' THEN 6 ELSE 7 END::UTINYINT AS cat_idx,
                CASE r.redlist_category {extinction} END::DOUBLE AS extinction_probability,
                -- A scored species' upper bound equals its gap, so generations built before
                -- the bounds existed still rank scored species in the upper mode.
                p.gap_myr,
                COALESCE(p.gap_upper_myr, CASE WHEN p.availability_reason IS NULL THEN p.gap_myr END) AS gap_upper_myr,
                p.gap_share_upper_myr,
                -- The species' term in the map's gap layer (`ark_pipeline.matrix.gap`).
                (CASE r.redlist_category {extinction} END * p.gap_share_upper_myr)::DOUBLE AS gap_contribution_myr,
                p.edge2_myr_median, p.edge2_myr_p025, p.edge2_myr_p975, p.phylo_sis_id,
                p.availability_reason AS phylogenetic_status_raw,
                CASE WHEN p.phylo_sis_id IS NULL THEN 'not_loaded' ELSE p.availability_reason END AS phylogenetic_status,
                g.global_cell_count AS range_cells, g.point_only AS range_point_only,
                -- Undercounted denominators overstate rarity; unknown stays null.
                CASE WHEN g.coverage_status <> 'complete' OR g.affected_by_missing_basins THEN true
                     WHEN g.affected_by_missing_basins IS NULL THEN NULL ELSE false END AS range_incomplete
            FROM r
            LEFT JOIN sysmask m USING (gbif_accepted_id)
            LEFT JOIN concept_ids k ON k.concept_sis_id = r.iucn_sis_id
            LEFT JOIN ({phylo_sql}) p ON p.phylo_sis_id = r.iucn_sis_id
            LEFT JOIN ({range_sql}) g ON g.range_sis_id = r.iucn_sis_id
            ORDER BY idx
            """,
            params,
        )
        db.unregister("concept_ids")
        table = db.sql("SELECT * FROM sp ORDER BY idx").to_arrow_table()
        uncovered = table["ark_id"].null_count
        if uncovered:
            raise ValueError(f"{uncovered} served species have no active ARK concept in {concepts}; "
                             "update the registry for this release with `ark concepts update --species`")
        names = table["species_name_raw"].to_pylist()
        name_norm = [normalize(n) for n in names]
        family_norm = [normalize(f) for f in table["family"].to_pylist()]
        db.register("norms", pa.table({"idx": pa.array(range(len(names)), pa.int32()),
                                       "name_norm": name_norm, "family_norm": family_norm}))
        db.execute("CREATE TABLE searchable AS SELECT * FROM sp JOIN norms USING (idx) ORDER BY idx")
        db.unregister("norms")
        db.execute("DROP TABLE sp")
        db.execute("ALTER TABLE searchable RENAME TO sp")
        self.n = len(names)
        # Cell lists and coverage exports name source IDs; clients name ARK IDs.
        self.index_of = {gid: i for i, gid in enumerate(table["gbif_accepted_id"].to_pylist())}
        self._source_ids = table["gbif_accepted_id"].combine_chunks().cast(pa.string())
        self.row_of = {ark_id: i for i, ark_id in enumerate(table["ark_id"].to_pylist())}
        self.name_trgm = TrigramIndex(name_norm)
        self.family_trgm = TrigramIndex(family_norm)
        # Per-row Python columns for cell detail, suggestion and assessment rows.
        self.cols = {c: table[c].to_pylist() for c in (
            "ark_id", "gbif_accepted_id", "iucn_sis_id", "iucn_assessment_id", "gbif_taxon_id", "goat_taxon_id",
            "species_name_raw", "family", "redlist_category", "metadata_status",
            "spatial_redlist_category", "iucn_assessment_latest", "gap_contribution_myr", "range_cells",
            "range_point_only", "phylogenetic_status",
            *(ASSESSMENT_COLUMNS if self.has_assessment else ()),
        )}
        self.sys_mask = table["sys_mask"].to_numpy()
        self.cat_idx = table["cat_idx"].to_numpy()
        self.dna_idx = table["dna_idx"].to_numpy()
        # Cell detail and fuzzy suggestions order by raw species_name ASC NULLS LAST.
        order = sorted(range(self.n), key=lambda i: (names[i] is None, (names[i] or "").encode()))
        self.name_rank = np.empty(self.n, dtype=np.int32)
        self.name_rank[np.asarray(order, dtype=np.int64)] = np.arange(self.n, dtype=np.int32)
        self.species_counts = db.execute(
            """SELECT count(*)::INTEGER,
                      count(*) FILTER (WHERE redlist_raw = 'Critically Endangered')::INTEGER,
                      count(edge_group_name)::INTEGER,
                      count(*) FILTER (WHERE has_dna_species_level = false)::INTEGER
               FROM sp"""
        ).fetchall()[0]

    def _load_cells(self, exports: Path) -> None:
        lists = pq.read_table(exports / "cell_species_lists.parquet", columns=["h3_index", "resolution", "species_ids"])
        h3_values = lists["h3_index"].to_numpy()
        self.list_counts = {
            int(r): int(c) for r, c in zip(*np.unique(lists["resolution"].to_numpy(), return_counts=True))
        }
        ids = lists["species_ids"].combine_chunks()
        offsets = ids.offsets.to_numpy()
        # Vectorised `indexes(..., keep_missing=True)`: ~18M IDs make a Python loop the startup cost.
        flat = pc.fill_null(
            pc.index_in(ids.values.cast(pa.string()), value_set=self._source_ids), -1
        ).to_numpy().astype(np.int32)
        # Drop IDs absent from species while keeping the CSR offsets aligned.
        keep = flat >= 0
        kept_before = np.concatenate([[0], np.cumsum(keep)])
        self.cell_offsets = kept_before[offsets].astype(np.int64)
        self.cell_flat = flat[keep]
        # An H3 integer encodes its resolution, so one map serves every resolution.
        self.cell_row = {int(v): i for i, v in enumerate(h3_values)}
        # Boundary code → resolution-3 cell rows, per framework.
        self.boundaries: dict[str, dict[str, np.ndarray]] = {f: {} for f in BOUNDARY_FRAMEWORKS}
        path = exports / "cell_boundaries.parquet"
        if path.is_file():
            bounds = pq.read_table(path, columns=["h3_index", "resolution", *BOUNDARY_FRAMEWORKS])
            bounds = bounds.filter(pc.equal(bounds["resolution"], 3))
            rows = [self.cell_row.get(int(v), -1) for v in bounds["h3_index"].to_pylist()]
            for framework in BOUNDARY_FRAMEWORKS:
                by_code: dict[str, list[int]] = {}
                for row, codes in zip(rows, bounds[framework].to_pylist()):
                    if row >= 0:
                        for code in codes or ():
                            by_code.setdefault(code, []).append(row)
                self.boundaries[framework] = {c: np.unique(np.asarray(r, np.int64)) for c, r in by_code.items()}
        self.coverage = self._species_cell_lists(exports / "species_cells_res3.parquet")
        passage = exports / "species_passage_cells_res3.parquet"
        self.passage_available = passage.is_file()
        self.passage = self._species_cell_lists(passage)

    @staticmethod
    def _species_cell_lists(path: Path) -> dict[str, dict[int, list[int]]]:
        """gbif_accepted_id → resolution → H3 cells, from an inverse coverage export."""
        found: dict[str, dict[int, list[int]]] = {}
        if not path.is_file():
            return found
        table = pq.read_table(path, columns=["gbif_accepted_id", "resolution", "h3_indexes"])
        for gid, resolution, values in zip(
            table["gbif_accepted_id"].to_pylist(), table["resolution"].to_pylist(), table["h3_indexes"].to_pylist()
        ):
            found.setdefault(gid, {})[int(resolution)] = values or []
        return found

    # -- helpers -----------------------------------------------------------
    def _cursor(self) -> duckdb.DuckDBPyConnection:
        cursor = getattr(self._local, "cursor", None)
        if cursor is None:
            cursor = self._local.cursor = self.db.cursor()
        return cursor

    def indexes(self, ids: Iterable[object], *, keep_missing: bool = False) -> np.ndarray:
        """Row indexes of species IDs; unknown IDs are dropped (or -1 with keep_missing)."""
        lookup = self.index_of
        found = np.fromiter((lookup.get(str(g), -1) for g in ids), dtype=np.int32)
        return found if keep_missing else found[found >= 0]

    def _cell_members(self, rows: np.ndarray) -> np.ndarray:
        mask = np.zeros(self.n, dtype=bool)
        for row in rows:
            mask[self.cell_flat[self.cell_offsets[row] : self.cell_offsets[row + 1]]] = True
        return mask

    def _boundary_mask(self, selections: dict[str, list[str] | None]) -> np.ndarray | None:
        active = {k: v for k, v in selections.items() if v}
        if not active:
            return None
        cells: np.ndarray | None = None
        for framework, codes in active.items():
            index = self.boundaries[framework]
            found = [index[c] for c in codes if c in index]
            selected = np.unique(np.concatenate(found)) if found else np.empty(0, np.int64)
            # Every framework filter must hold for the same cell.
            cells = selected if cells is None else np.intersect1d(cells, selected, assume_unique=True)
        return self._cell_members(cells if cells is not None else np.empty(0, np.int64))

    def _similarity(self, query: str) -> np.ndarray:
        return np.maximum(self.name_trgm.similarity(query), self.family_trgm.similarity(query))

    # -- reads -------------------------------------------------------------
    def ping(self) -> None:
        self._cursor().execute("SELECT 1").fetchall()

    def stats(self) -> dict[str, int]:
        total, critically_endangered, edge_species, needs_dna = self.species_counts
        return dict(
            total=total,
            critically_endangered=critically_endangered,
            edge_species=edge_species,
            needs_dna_sampling=needs_dna,
            res3_cells=self.list_counts.get(3, 0),
            res7_cells=self.list_counts.get(7, 0),
        )

    def species_page(
        self, *, search: str = "", sort: str = "priority", order: str = "desc", page: int = 1,
        per_page: int = 10, cr: float = 4.0, en: float = 3.0, vu: float = 2.0, nt: float = 1.0,
        dd: float = 2.0, lc: float = 0.1, sp: float = 2.0, gen: float = 3.0, fam: float = 4.0,
        gdd: float = 4.0, samp: float = 0.0, redlist: list[str] | None = None,
        dna: list[str] | None = None, systems: list[str] | None = None,
        admin0: list[str] | None = None, admin1: list[str] | None = None,
        municipality: list[str] | None = None, eez: list[str] | None = None,
        conservation_framework: list[str] | None = None, score: str = "expected-loss-share",
        range_rarity: bool = False, include_point_only: bool = False,
    ) -> SpeciesPage:
        """One table page. Inputs arrive validated and split by the API handler."""
        if range_rarity and not self.ranges_loaded:
            raise LookupError("Range rarity is unavailable")
        cursor = self._cursor()
        query = normalize(search)
        mask = self._boundary_mask({"admin0": admin0, "admin1": admin1, "municipality": municipality,
                                    "eez": eez, "conservation_framework": conservation_framework})
        filters = ["($q = '' OR contains(name_norm, $q) OR contains(family_norm, $q){fuzzy})"]
        params: dict[str, object] = {"q": query}
        if redlist:
            # cat_idx 7 groups every category outside the six current IUCN ones as "Other".
            filters.append("list_contains($redlist, cat_idx)")
            params["redlist"] = [REDLIST_ORDER.index(name) + 1 for name in redlist]
        if dna:
            filters.append("list_contains($dna, $dna_names[dna_idx])")
            params.update(dna=dna, dna_names=list(DNA_CLASSES))
        if systems:
            filters.append("(sys_mask & $sys) <> 0")
            params["sys"] = sum(SYSTEM_BITS[s] for s in systems)
        registered = []
        if mask is not None:
            cursor.register("boundary_sel", pa.table({"idx": pa.array(np.flatnonzero(mask).astype(np.int32))}))
            registered.append("boundary_sel")
            filters.append("idx IN (SELECT idx FROM boundary_sel)")
        rank = """CASE WHEN $q = '' THEN 0
                       WHEN name_norm = $q OR family_norm = $q THEN 1
                       WHEN starts_with(name_norm, $q) OR starts_with(family_norm, $q) THEN 2
                       WHEN contains(name_norm, $q) OR contains(family_norm, $q) THEN 3 ELSE 4 END"""

        def where(fuzzy: bool) -> str:
            return " AND ".join(filters).replace("{fuzzy}", " OR idx IN (SELECT idx FROM fuzzy_sel)" if fuzzy else "")

        try:
            [(total,)] = cursor.execute(f"SELECT count(*)::INTEGER FROM sp WHERE {where(False)}", params).fetchall()
            # The gate measures the cleaned text, as the PostgreSQL handler did.
            use_fuzzy = len(search) >= 3 and len(query) >= 3 and total == 0
            if use_fuzzy:
                sim = self._similarity(query)
                chosen = np.flatnonzero(sim >= SIMILARITY_THRESHOLD)
                cursor.register("fuzzy_sel", pa.table({"idx": pa.array(chosen.astype(np.int32)),
                                                       "sim": pa.array(sim[chosen], pa.float32())}))
                registered.append("fuzzy_sel")
                [(total,)] = cursor.execute(f"SELECT count(*)::INTEGER FROM sp WHERE {where(True)}", params).fetchall()
            total_pages = max(1, math.ceil(total / per_page))
            page = min(page, total_pages)
            sort_key = sort if sort in VALID_SORTS else "priority"
            tie = ", dna_level_rank ASC" if sort_key in {"dna_level", "priority"} else ""
            direction = "ASC" if order.lower() == "asc" else "DESC"
            # Bucket weights only appear in DNA labels when they drive the score.
            labels = [f" ({float_text(w)})" if score == "buckets" else "" for w in (gdd, fam, gen, sp)]
            params.update(
                tw=[cr, en, vu, nt, dd, lc, 0.0], dw=[gdd, fam, gen, sp, samp],
                dl=[f"GoaT Data Deficient{labels[0]}", f"Missing Family{labels[1]}",
                    f"Missing Genus{labels[2]}", f"Missing Species{labels[3]}", "Already Sampled"],
                score=score, rr=range_rarity, ipo=include_point_only, lim=per_page, off=(page - 1) * per_page,
            )
            rows = cursor.sql(
                f"""
                WITH scored AS (
                    SELECT sp.*, {rank} AS match_rank, {"fuzzy_sel.sim" if use_fuzzy else "NULL::FLOAT"} AS sim,
                        CASE WHEN redlist_raw IS NULL THEN 0 ELSE $tw[cat_idx] END::DOUBLE AS threat_score,
                        $dw[dna_idx]::DOUBLE AS dna_level_score, $dl[dna_idx] AS dna_level
                    FROM sp {"LEFT JOIN fuzzy_sel USING (idx)" if use_fuzzy else ""} WHERE {where(use_fuzzy)}
                )
                SELECT ark_id, iucn_sis_id, iucn_assessment_id, gbif_taxon_id, goat_taxon_id,
                    species_name, family, redlist_category, threat_score, dna_level,
                    metadata_status, spatial_redlist_category, iucn_assessment_latest,
                    gap_myr, gap_upper_myr, gap_share_upper_myr, edge2_myr_median, edge2_myr_p025, edge2_myr_p975,
                    phylogenetic_status, range_cells, range_incomplete, range_point_only,
                    (CASE WHEN $score = 'buckets' THEN threat_score * dna_level_score
                          WHEN $score = 'expected-loss-share' THEN gap_contribution_myr
                          WHEN $score = 'expected-loss-upper' THEN extinction_probability * gap_upper_myr
                          WHEN gap_myr IS NULL OR phylogenetic_status_raw IS NOT NULL THEN NULL
                          ELSE extinction_probability * gap_myr END
                     / CASE WHEN NOT $rr THEN 1 WHEN range_point_only AND NOT $ipo THEN NULL
                            ELSE range_cells END)::DOUBLE AS priority
                FROM scored
                ORDER BY match_rank ASC, CASE WHEN match_rank = 4 THEN sim ELSE 1 END DESC,
                         {VALID_SORTS[sort_key]} {direction} NULLS LAST{tie}, species_name ASC
                LIMIT $lim OFFSET $off
                """,
                params=params,
            ).to_arrow_table()
        finally:
            for name in registered:
                cursor.unregister(name)
        return SpeciesPage(rows=[SpeciesRow(**row) for row in rows.to_pylist()], page=page,
                           total_pages=total_pages, total=total, suggested=use_fuzzy and total > 0)

    def species_suggestions(self, search: str, limit: int = 8) -> SpeciesSuggestions:
        """Ranked autocomplete: literal prefix/contains matches first, fuzzy only on a miss."""
        query = normalize(search)
        if len(search) < 2:
            return SpeciesSuggestions()
        rows = self._cursor().execute(
            """
            SELECT ark_id, species_name, family FROM sp
            WHERE starts_with(name_norm, $q) OR starts_with(family_norm, $q)
               OR ($long AND (contains(name_norm, $q) OR contains(family_norm, $q)))
            ORDER BY CASE WHEN name_norm = $q THEN 1 WHEN family_norm = $q THEN 2
                          WHEN starts_with(name_norm, $q) THEN 3 WHEN starts_with(family_norm, $q) THEN 4
                          WHEN contains(name_norm, $q) THEN 5 ELSE 6 END,
                     CASE WHEN iucn_assessment_latest IS TRUE THEN 0
                          WHEN iucn_assessment_latest IS NULL THEN 1 ELSE 2 END,
                     species_name_raw ASC NULLS LAST
            LIMIT $lim
            """,
            {"q": query, "long": len(query) >= 3, "lim": limit},
        ).fetchall()
        if rows:
            return SpeciesSuggestions(rows=[SpeciesSuggestion(*row) for row in rows])
        if len(search) < 3 or len(query) < 3:
            return SpeciesSuggestions()
        sim = self._similarity(query)
        chosen = np.flatnonzero(sim >= SIMILARITY_THRESHOLD)
        if not len(chosen):
            return SpeciesSuggestions()
        latest = self.cols["iucn_assessment_latest"]
        latest_rank = np.asarray([0 if latest[i] is True else 1 if latest[i] is None else 2 for i in chosen])
        ordered = chosen[np.lexsort((self.name_rank[chosen], latest_rank, -sim[chosen]))][:limit]
        names, families, ids = self.cols["species_name_raw"], self.cols["family"], self.cols["ark_id"]
        return SpeciesSuggestions(
            rows=[SpeciesSuggestion(ids[i], names[i] or "", families[i] or "") for i in ordered], suggested=True
        )

    def species_cells(self, ark_id: int, resolution: int, include_passage: bool) -> tuple[str, int, list[str]] | None:
        """(species name, served resolution, sorted hex cells), or None for an unknown species.

        Serves the finest stored resolution at or below the request; passage cells
        are resolution 3, so including them caps the resolution at 3.
        """
        row = self.row_of.get(ark_id)
        if row is None:
            return None
        source_id = self.cols["gbif_accepted_id"][row]
        limit = 3 if include_passage else resolution
        stored = self.coverage.get(source_id, {})
        served = max((r for r in stored if r <= limit), default=None)
        values = list(stored[served]) if served is not None else []
        if include_passage:
            values += self.passage.get(source_id, {}).get(3, [])
        cells = sorted({format(int(v), "x") for v in values})
        return self.cols["species_name_raw"][row] or "", served or 3, cells

    def cell_list(self, h3_value: int) -> np.ndarray | None:
        """Species rows of a cell in the loaded lists, or None if the cell has no list."""
        row = self.cell_row.get(h3_value)
        return None if row is None else self.cell_flat[self.cell_offsets[row] : self.cell_offsets[row + 1]]

    def cell_details(self, members: np.ndarray, system: str | None) -> tuple[list[CellSpeciesRow], CellStats]:
        """Rows and counts for a cell's species, by Red List category then name."""
        members = np.unique(members)
        if system:
            members = members[(self.sys_mask[members] & SYSTEM_BITS[system]) != 0]
        members = members[np.lexsort((self.name_rank[members], self.cat_idx[members]))]
        c = self.cols
        stats = CellStats()
        result: list[CellSpeciesRow] = []
        for i in members.tolist():
            stats.total += 1
            category = c["redlist_category"][i]
            if key := SHORT_CATEGORY.get(category):
                setattr(stats, key, getattr(stats, key) + 1)
            level, counter = DNA_LEVELS[self.dna_idx[i] - 1]
            if counter:
                setattr(stats, counter, getattr(stats, counter) + 1)
            result.append(CellSpeciesRow(
                ark_id=c["ark_id"][i], iucn_sis_id=c["iucn_sis_id"][i],
                iucn_assessment_id=c["iucn_assessment_id"][i], gbif_taxon_id=c["gbif_taxon_id"][i],
                goat_taxon_id=c["goat_taxon_id"][i], species_name=c["species_name_raw"][i] or "",
                family=c["family"][i], redlist_category=category, dna_level=level,
                metadata_status=c["metadata_status"][i],
                spatial_redlist_category=c["spatial_redlist_category"][i],
                iucn_assessment_latest=c["iucn_assessment_latest"][i],
                gap_contribution_myr=c["gap_contribution_myr"][i], range_cells=c["range_cells"][i],
                range_point_only=c["range_point_only"][i], phylogenetic_status=c["phylogenetic_status"][i],
            ))
        return result, stats

    def assessment(self, ark_id: int) -> dict[str, str | None] | None:
        """Descriptive assessment fields, None for an unknown species; LookupError if not exported."""
        if not self.has_assessment:
            raise LookupError("Assessment detail fields have not been loaded")
        row = self.row_of.get(ark_id)
        if row is None:
            return None
        return {c: self.cols[c][row] for c in ("iucn_sis_id", "iucn_assessment_id", *ASSESSMENT_COLUMNS)}

    def close(self) -> None:
        self.db.close()


def open_store(settings: Settings) -> ServingStore:
    """Load the serving generation one coverage profile's settings name."""
    if settings.concept_registry_path is None:
        raise ValueError("CONCEPT_REGISTRY_PATH must name an ARK concept registry (`ark concepts update`)")
    phylogenetic = (checked_phylogenetic_outputs(settings.phylogenetic_generation_path)
                    if settings.phylogenetic_generation_path else {})
    return ServingStore(
        settings.export_dir,
        concepts=settings.concept_registry_path,
        phylogenetic=phylogenetic.get("species_phylogenetic"),
        phylogenetic_species=phylogenetic.get("species"),
        ranges=(checked_ranges(settings.spatial_analysis_generation_path)
                if settings.spatial_analysis_generation_path else None),
        threads=settings.serving_threads,
        memory_limit=settings.duckdb_memory_limit,
    )


@asynccontextmanager
async def serving_lifespan(app: Litestar) -> AsyncGenerator[None]:
    """Open one store per configured coverage profile without delaying startup.

    Loading takes seconds, and the map's metadata, Arrow and tile routes need
    none of it. `wait_for_stores` holds every other request until it finishes.
    """
    from backend.config import get_settings
    from backend.coverage_profiles import load_profiles

    registry = load_profiles(get_settings())
    stores: dict[str, ServingStore] = {}

    async def load() -> None:
        for key, settings in registry.items():
            stores[key] = await asyncio.to_thread(open_store, settings)

    loading = asyncio.create_task(load())
    loading.add_done_callback(_log_store_failure)
    app.state.coverage_settings = registry
    app.state.coverage_stores = stores
    app.state.stores_loading = loading
    try:
        yield
    finally:
        loading.cancel()
        with suppress(BaseException):
            await loading
        for store in stores.values():
            store.close()


def _log_store_failure(task: asyncio.Task[None]) -> None:
    if not task.cancelled() and (error := task.exception()) is not None:
        logging.getLogger(__name__).error("Serving store failed to load", exc_info=error)


async def wait_for_stores(request: Request) -> None:
    """`before_request` hook: hold store-backed handlers until the stores load.

    Handlers that never touch a store opt out with ``opt={"store_free": True}``.
    A failed load re-raises here, so those requests fail with the cause logged.
    """
    if request.route_handler.opt.get("store_free"):
        return
    loading = getattr(request.app.state, "stores_loading", None)
    if loading is not None:
        # Shielded: a client disconnect must not cancel the shared load.
        await asyncio.shield(loading)


def get_store(state: State) -> ServingStore:
    from backend.coverage_profiles import current_profile

    return state.coverage_stores[current_profile.get()]
