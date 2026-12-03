"""A five-species serving generation for API tests, written as real Parquet exports."""

from __future__ import annotations

from pathlib import Path

import h3
import pyarrow as pa
import pyarrow.parquet as pq

from ark_pipeline.concepts import update_registry, write_registry
from backend.store import ServingStore

CELL_A = h3.latlng_to_cell(-1.3, 36.8, 3)  # admin0 KEN
CELL_B = h3.latlng_to_cell(70.0, 10.0, 3)  # eez NOR
CELL_C = h3.latlng_to_cell(-1.3, 36.8, 7)
A, B, C = (h3.str_to_int(cell) for cell in (CELL_A, CELL_B, CELL_C))

SPECIES = [
    # id, sis, name, family, category, species/genus/family DNA, GoaT DD, system
    ("1", "15955", "Panthera leo", "Felidae", "Vulnerable", False, True, True, False, "Terrestrial"),
    # Sampled with an unverified genus name: own evidence represents its lineage (methodology §10).
    ("2", "15956", "Panthera tigris", "Felidae", "Endangered", True, False, True, False, "Terrestrial"),
    ("3", "8784", "Gadus morhua", "GADIDAE", "Vulnerable", False, False, False, False, "Marine"),
    ("4", "4", "Æthiops ñandu", "Aethiopidae", "Least Concern", False, True, True, True, "Freshwater"),
    ("5", "5", None, None, None, True, True, True, False, "Terrestrial"),
]


def write_generation(root: Path, *, assessment: bool = True, passage: bool = True) -> Path:
    exports = root / "exports"
    exports.mkdir(parents=True)
    species = {
        "gbif_accepted_id": [s[0] for s in SPECIES],
        "iucn_sis_id": [s[1] for s in SPECIES],
        "iucn_assessment_id": ["140552175", None, None, None, None],
        "gbif_taxon_id": ["5219404", None, None, None, None],
        "goat_taxon_id": ["9689", None, None, None, None],
        "species_name": [s[2] for s in SPECIES],
        "family": [s[3] for s in SPECIES],
        "redlist_category": [s[4] for s in SPECIES],
        "has_dna_species_level": [s[5] for s in SPECIES],
        "genus_has_dna": [s[6] for s in SPECIES],
        "family_has_dna": [s[7] for s in SPECIES],
        "goat_data_deficient": [s[8] for s in SPECIES],
        "edge_group_name": ["Mammals", None, None, None, None],
        "iucn_assessment_latest": [True, True, None, False, None],
    }
    if assessment:
        species |= {
            "iucn_population_trend": ["Decreasing", None, None, None, None],
            "iucn_assessment_date": ["2023-01-01", None, None, None, None],
            "iucn_assessment_scope": ["Global", None, None, None, None],
            "iucn_threat_classifications": ['[{"code": "2.3"}]', None, None, None, None],
            "iucn_attributes_source_sha256": ["a" * 64, None, None, None, None],
        }
    pq.write_table(pa.table(species), exports / "species.parquet")
    pq.write_table(pa.table({"gbif_accepted_id": [s[0] for s in SPECIES], "system": [s[9] for s in SPECIES]}),
                   exports / "species_systems.parquet")
    # "99" is absent from species, as an ID dropped between builds would be.
    pq.write_table(pa.table({
        "h3_index": pa.array([A, B, C], pa.int64()),
        "resolution": pa.array([3, 3, 7], pa.int8()),
        "species_ids": [["1", "2", "99"], ["3"], ["1"]],
    }), exports / "cell_species_lists.parquet")
    pq.write_table(pa.table({
        "h3_index": pa.array([A, B], pa.int64()),
        "resolution": pa.array([3, 3], pa.int8()),
        "admin0": [["KEN"], []],
        "admin1": [[], []],
        "municipality": [[], []],
        "eez": [[], ["NOR"]],
        "conservation_framework": [[], []],
    }), exports / "cell_boundaries.parquet")
    cells = pa.schema([("gbif_accepted_id", pa.string()), ("resolution", pa.int8()), ("h3_indexes", pa.list_(pa.int64()))])
    pq.write_table(pa.Table.from_pylist([
        {"gbif_accepted_id": "1", "resolution": 3, "h3_indexes": [A]},
        {"gbif_accepted_id": "1", "resolution": 7, "h3_indexes": [C]},
    ], schema=cells), exports / "species_cells_res3.parquet")
    if passage:
        pq.write_table(pa.Table.from_pylist([{"gbif_accepted_id": "1", "resolution": 3, "h3_indexes": [B, A]}],
                                            schema=cells), exports / "species_passage_cells_res3.parquet")
    return exports


def write_phylogenetic(root: Path) -> Path:
    path = root / "species_phylogenetic.parquet"
    pq.write_table(pa.table({
        "iucn_sis_id": ["15955", "15956"],
        "gap_myr": [10.0, 5.0],
        "gap_upper_myr": [10.0, 5.0],
        "gap_share_upper_myr": [2.0, 1.0],
        "edge2_myr_median": [3.0, 2.0],
        "edge2_myr_p025": [1.0, 1.0],
        "edge2_myr_p975": [4.0, 3.0],
        "availability_reason": [None, "baseline_incomplete"],
    }), path)
    return path


def write_ranges(root: Path) -> Path:
    path = root / "species_ranges.parquet"
    pq.write_table(pa.table({
        "iucn_sis_id": pa.array([15955, 15956], pa.int64()),
        "global_cell_count": pa.array([4, 1], pa.int64()),
        "coverage_status": ["complete", "complete"],
        "affected_by_missing_basins": [False, None],
        "point_only": [False, True],
    }), path)
    return path


def write_concepts(root: Path, sis_ids: list[str] | None = None) -> Path:
    """A first-release registry: ARK IDs follow numeric SIS order (4, 5, 8784, 15955, 15956 -> 1..5)."""
    path = root / "concepts"
    ids = sis_ids if sis_ids is not None else [s[1] for s in SPECIES]
    write_registry(update_registry(None, "fixture", [int(sis) for sis in ids], [])[0], path)
    return path


# Fixture source ID -> ARK ID.
ARK = {"1": 4, "2": 5, "3": 3, "4": 1, "5": 2}


def open_fixture(root: Path, *, phylogenetic: bool = True, ranges: bool = True, **options) -> ServingStore:
    exports = write_generation(root, **options)
    return ServingStore(
        exports,
        concepts=write_concepts(root),
        phylogenetic=write_phylogenetic(root) if phylogenetic else None,
        ranges=write_ranges(root) if ranges else None,
        threads=1,
        memory_limit="256MB",
    )
