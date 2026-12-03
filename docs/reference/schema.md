# Serving schema

The API loads these relations from the serving generation's Parquet exports into
an in-process DuckDB store (`backend/store.py`) at startup; there is no separate
database load. The large resolution-7 aggregate and species-list partitions stay
outside the store and are read on demand. This diagram replaces the
prototype-era database screenshots.

```mermaid
erDiagram
    SPECIES {
        text gbif_accepted_id PK
        text iucn_sis_id
        text iucn_assessment_id
        text gbif_taxon_id
        text goat_taxon_id
        text species_name
        text family
        text redlist_category
        boolean has_dna_species_level
        boolean genus_has_dna
        boolean family_has_dna
        boolean goat_data_deficient
        text edge_group_name
        boolean has_ebp_criteria_evidence
    }
    SPECIES_SYSTEMS {
        text gbif_accepted_id PK,FK
        text system PK
    }
    CELL_SPECIES {
        bigint h3_index PK
        smallint resolution PK
        text gbif_accepted_id PK,FK
    }
    CELL_SPECIES_LISTS {
        bigint h3_index PK
        smallint resolution PK
        text_array species_ids
    }
    SPECIES_CELLS {
        text gbif_accepted_id PK,FK
        smallint resolution PK
        bigint_array h3_indexes
    }
    CELL_BOUNDARIES {
        bigint h3_index PK
        smallint resolution PK
        text_array admin0_codes
        text_array admin1_codes
        text_array municipality_codes
        text_array eez_codes
        text_array conservation_framework_codes
    }
    APP_STATS {
        boolean singleton PK
        integer total
        integer critically_endangered
        integer edge_species
        integer needs_dna_sampling
        integer res3_cells
        integer res7_cells
    }

    SPECIES ||--o{ SPECIES_SYSTEMS : classified_as
    SPECIES ||--o{ CELL_SPECIES : occurs_in_compatibility
    SPECIES ||--o| SPECIES_CELLS : highlighted_by
```

`cell_species` is retained only for compatibility and small builds. Global
serving uses one `cell_species_lists` row per coarse H3 cell and one
`species_cells` inverse row per species. Fine resolution-7 map metrics and exact
selected-cell species lists are read from independently versioned, spatially
partitioned Parquet files.

`cell_boundaries` records every boundary intersected by a cell. Multiple values
are arrays, so a border cell can belong to more than one jurisdiction. Country
memberships already include their matching EEZ scope; `eez_codes` remains for
location context and internal queries, not as a separate user-facing filter.

The build's `species.parquet` also has `<field>_state` and `<field>_reason`
columns for the four evidence booleans ([methodology §10](../../methodology.md#evidence-states)).
They are not served: the species export and serving store use explicit
projections that leave them out.

Exports key species by the SIS-valued `gbif_accepted_id`. The store adds
`ark_id` at load time from the concept registry (`CONCEPT_REGISTRY_PATH`,
[methodology §4](../../methodology.md#ark-species-ids-pipeline-redesign-step-4)),
and the API exposes only `ark_id`.

The authoritative contract is the export projection in
`ark_pipeline/builders/coarse_cache.py` and the store's loader in
`backend/store.py`. Build-time DuckDB relations are transient transformation
details and are intentionally absent from this serving diagram.

## Optional analytical details

Assessment trend/date/scope/threat text and its input checksum are nullable
species columns. Their serving export and serving store use explicit
projections; they are not map metric properties. The assessment endpoint matches
the selected species record's SIS and assessment identifiers.

`species_phylogenetic_scores` is an optional relation keyed by SIS ID, retaining
generation, ED/EDGE components, marginal gap, evidence flags, availability and
nearest-relative diagnostics. It does not replace categorical species scores.
Dynamic rule/weight scenarios are served from checked private Parquet generations.

`species_ranges` is an optional relation keyed by SIS ID, loaded from the
checksum-verified `species_ranges` output of the configured spatial analysis
generation. It holds the global distinct resolution-7 mapped cell count, mapped
area, coverage status, missing-basin flag and nullable `point_only` flag. The
species table's `range_rarity=true` divides the selected score by that count; it
returns 503 when no ranges are loaded, and species without a range row keep a
null score. Point-only species also stay null unless `include_point_only=true`.

Range/stewardship, retained polygon/point/basin support and tree-independent DNA
generations are separate optional Parquet products. Their paginated/selected
detail endpoints return 503 when the configured product is unavailable. See
[the implementation guide](../pipeline/11_scoring_implementation.md) for schemas,
environment paths and scientific interpretation. The 164-column base metric
schema, coarse Arrow and fine metric arrays are unchanged.
