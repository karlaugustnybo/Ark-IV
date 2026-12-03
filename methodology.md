# Ark-IV data-pipeline methodology

**Review date: 28 October 2026. Status: implementation description and scientific assumption review.**

This document describes the supported pipeline in `ark_pipeline/`, its scientific
interpretation, and the implementation choices that can affect results. It
covers acquisition through the map and selected-cell API. It is not a claim
that the current dataset or prioritisation model has received independent
biological validation. The [roadmap assumption audit](docs/reference/roadmap_assumption_audit.md)
records findings, evidence, and outstanding acceptance criteria.

Code and versioned configuration describe executable behavior. Tests establish
behavior for their fixtures. Earlier performance reports describe particular
runs. None of those alone establishes biological accuracy. Where implementation
and intended policy differ, this document states the difference explicitly.

After the source disk became available, this review verified registered IUCN
and GoaT checksums and audited the complete metadata tables against the saved
September benchmark crosswalk. Dated results appear in the assumption audit.
This review did not rebuild global spatial outputs or estimate taxonomic match
accuracy. Earlier performance/geometry results remain separate recorded evidence.

The October crosswalk investigation used refreshed GoaT/NCBI inputs, the current
IUCN catalogue, COL XR, legacy GBIF, OTT and the dated tree. It added explicit
contradiction and transfer gates, traced per-rank lineage sources and checked
species-level evidence consequences. Greater coverage and stronger structural
screening support the selected crosswalk; independently
measured biological precision remains an outstanding acceptance criterion.

## Contents

1. [Scientific question and units](#1-scientific-question-and-units)
2. [Pipeline and artifact flow](#2-pipeline-and-artifact-flow)
3. [Sources and acquisition](#3-sources-and-acquisition)
4. [Identities and taxonomy matching](#4-identities-and-taxonomy-matching)
5. [Spatial row selection](#5-spatial-row-selection)
6. [Geometry validation and transformation](#6-geometry-validation-and-transformation)
7. [H3 coverage and simplification](#7-h3-coverage-and-simplification)
8. [Pair reduction and coarse aggregation](#8-pair-reduction-and-coarse-aggregation)
9. [Species metadata and ecological systems](#9-species-metadata-and-ecological-systems)
10. [DNA representation and assembly quality](#10-dna-representation-and-assembly-quality)
11. [Priority scores and their interpretation](#11-priority-scores-and-their-interpretation)
12. [Boundaries and spatial filters](#12-boundaries-and-spatial-filters)
13. [Serving, tiles, and colour normalization](#13-serving-tiles-and-colour-normalization)
14. [Field lineage and intentional information reduction](#14-field-lineage-and-intentional-information-reduction)
15. [Resources and parallel execution](#15-resources-and-parallel-execution)
16. [Provenance, interruption, and publication](#16-provenance-interruption-and-publication)
17. [Benchmarks and estimated completion times](#17-benchmarks-and-estimated-completion-times)
18. [Validation and scientific acceptance](#18-validation-and-scientific-acceptance)
19. [Reproduction and maintenance](#19-reproduction-and-maintenance)

## 1. Scientific question and units

Ark combines mapped species ranges, Red List assessment metadata, and genome
project evidence to support exploration of **potential species richness and
configurable genome-sampling priorities**. It does not estimate abundance,
local extinction probability, habitat suitability, genetic diversity within a
population, or the expected conservation benefit of an intervention.

The basic spatial observation is a distinct pair `(resolution-7 H3 cell, IUCN
SIS species ID)`. A pair means at least one eligible source supplied membership:
an IUCN range or HydroBASINS polygon touches the cell under the selected profile,
or an IUCN point falls inside it. A species is counted once per cell regardless
of the number of source rows, seasons, evidence types, or overlap fragments that
produced the pair. The aggregate therefore represents potential mapped
occurrence. It is neither proof of occupancy throughout the hexagon nor a count
of observations.

An absence from the output means no eligible mapped coverage was produced from
the supplied sources. It is not an observed biological absence. Taxonomic,
geographic, assessment, and genomic database coverage are uneven. Comparisons
between cells therefore inherit source coverage and reporting biases.

Resolution 7 is the analytical membership grid; resolution 3 is an overview
obtained through the H3 parent relation. In the installed H3 library, average
hexagon areas are approximately 5.16 km² and 12,393.43 km² respectively. Actual
cell areas vary; these are not equal-area sampling units. See the official
[H3 cell statistics](https://h3geo.org/docs/core-library/restable/).
Neither resolution is a new claim about the precision of the underlying range
map. Counting these cells is not an IUCN Area of Occupancy calculation.

## 2. Pipeline and artifact flow

```mermaid
flowchart TD
    A[Versioned source inventories and authorized files] --> B[Acquisition manifest and checksums]
    B --> C[Polygon, point, relation and basin schema checks]
    B --> D[IUCN to GoaT crosswalk]
    C --> E[Row selection and per-row H3 covers]
    E --> F[Incidence matrix and fine species lists]
    F --> G[Distinct coarse parent membership]
    D --> H[Species traits and ecological systems]
    G --> H
    H --> I[Coarse database, metrics, and Arrow snapshot]
    F --> J[Fine metrics by base cell]
    H --> J
    B --> K[Boundary preparation and catalogues]
    K --> I
    I --> L[Input reconciliation and PMTiles]
    J --> L
    K --> L
    F --> M[Fine selected-cell species lists]
    L --> N[Map application]
    M --> N
    I --> N
```

The arrows show dependencies, not a promise that all branches run concurrently.
`just data-build` runs one production graph: crosswalk refresh, covers, the
incidence matrix, lists, metadata, metrics and tiles, from the selected source versions. `just data-update` first
acquires stale sources.
When a `screened-crosswalk` source is registered, crosswalk refresh selects that
immutable screened generation instead of rerunning the older matching-only
workflow. Every contributing source must retain the recorded release and content
hashes. A changed input stops the build for re-screening; it never silently
falls back to a less thoroughly screened join. The generation is adopted by
metadata, DNA analysis and subsequent serving builders during the rebuild.
Registration alone does not change existing map tiles or serving exports.
`just data-prepare` reruns the graph and reuses every stage whose key is
unchanged; `just data-tiles` continues from recorded prepared inputs. Starting the app remains separate. See [the operational workflow](docs/pipeline/01_data_pipeline.md)
and [the code map](ark_pipeline/README.md).

| Stage | Main implementation | Principal evidence/output |
| --- | --- | --- |
| Acquire and register sources | `sources/`, `cli/sources.py` | Retained source versions, source index, selected-version manifest, checksums |
| Census and source diagnosis | `spatial/census.py`, `cli/spatial_sources.py`, `cli/benchmark_sample.py` | Polygon schema/CRS/census plus point, relationship and HydroBASINS checks |
| Taxonomy matching | `cli/crosswalk_match.py`, `cli/crosswalk_refresh.py` | Crosswalk, unresolved candidates, source summary, receipt |
| Spatial coverage | `spatial/coverage.py`, `covers/rows.py`, `covers/build.py` | Per-concept polygon/basin any-touch covers, point-containing cells, row audits and exclusions |
| Incidence matrix and lists | `covers/assemble.py`, `matrix/`, `matrix/lists.py` | Species × cell matrix `A` with route bits, resolution 3, exported fine/coarse lists |
| Species traits | `builders/species_metadata.py` | `species.parquet`, `species_systems.parquet`, build report |
| Coarse serving | `builders/source_database.py`, `builders/coarse_cache.py` | Validated source database, coarse metrics, inverse species coverage, Arrow |
| Fine serving metrics | `aggregation/metrics.py`, `builders/fine_metrics.py` | Metric partitions and dependency receipts |
| Boundaries | `builders/boundary_frameworks.py`, `builders/administrative_boundaries.py` | Geometry, memberships, catalogues, coverage reports |
| Reconcile and compile | `cli/serving_prepare.py`, `cli/serving_tiles.py` | Prepared-input record, PMTiles generation and metadata |
| Application reads | `backend/`, `frontend/src/lib/` | Species API, cell details, static/dynamic maps |

Implementation paths in this table are relative to `ark_pipeline/` unless a
full repository directory is named.

## 3. Sources and acquisition

The authoritative inventory is [config/data_sources.toml](config/data_sources.toml),
with release-specific inventories alongside it. “Required for acquisition” and
“used by the present analytical build” are different states.

| Source | Current role | Important limit |
| --- | --- | --- |
| IUCN taxonomy, assessments and catalogue | Species identities, names, current global assessment identity/category, systems | Exact SIS/assessment reconciliation is required; new or renamed taxa may lack current lineage, and systems are not copied across changed assessments |
| IUCN polygon archives | Production spatial membership | Configured 2026-1 inventory has 30 archives; mapped coverage is not all described life |
| IUCN point archives | Production spatial membership at the containing resolution-7 cell | Configured 2026-1 inventory has 17 archives; points are unbuffered and uneven sampling effort is not corrected |
| IUCN HydroBASINS relation tables | Production species-to-basin membership | Configured 2026-1 inventory has 14 archives; relations depend on an exact v1c `HYBAS_ID` join |
| HydroBASINS v1c | Production geometry for referenced basin relationships | Basin polygons are distribution units, not direct observations or hydrological habitat-suitability models |
| GoaT | Taxonomy-linked sequencing/project/assembly attributes | Missing evidence, inferred values, and project progress require distinct interpretation |
| NCBI Taxonomy | Scientific names, synonyms, lineage, merged/deleted IDs | Taxonomic concepts can differ from IUCN concepts |
| GBIF Backbone | Serving hotlinks and a separate legacy name-concept comparison | Legacy GBIF IDs remain distinct from COL XR IDs |
| GBIF occurrences (1 November 2026 snapshot, birds excluded) | The GBIF-only and combined map views (§8) | Records count at their stated cell, unbuffered; sampling effort is uneven and not corrected |
| COL XR | Name-concept screening for the selected crosswalk, and synonym links for GBIF occurrence mapping | Conflict withholds transfer; agreement does not prove identifier identity |
| OTT and dated tree | Separate taxonomy/tree identity evidence | Unique tip lookup does not grant genomic-transfer permission |
| Optional EDGE table | Group label joined through IUCN ID | Neither an EDGE score nor a required pipeline input |
| Natural Earth, Marine Regions EEZ, geoBoundaries, RESOLVE | Boundary context and filtering | Provider versions, territorial conventions, simplification, and missing countries affect scope |
| Bird-provider and protected-area data | Not complete production integrations | Availability, authorization, schema and analytical semantics remain open |

Public downloads use staging, validation and recorded identities; managed
registration changes only after source validation succeeds. IUCN access uses
the account holder's authorized provider workflow. The code does not turn a
successful download into permission for public redistribution. The
[publication checklist](docs/publication_checklist.md) and [NOTICE](NOTICE.md)
remain the project records for release review; this document is not a legal
clearance.

Updates use configured releases, intervals, HTTP validators where useful, and
checksums. A configured release is not an automatic guarantee that the latest
provider release has been discovered. Authenticated IUCN release checks use the
version endpoint independently of the optional full catalogue; without a token,
the upstream release remains explicitly unchecked. Pinning an input hash proves
which bytes were used, not that different providers describe the same date.

### GoaT extraction choices

The downloader queries the Eukaryota tree rooted at TaxID 2759, includes lineage
and estimates, uses ordered pages of up to 9,990 records, and checks record
counts and duplicate IDs. It checkpoints bytes and pagination state. The
coverage-providing `genome_size` field is also exported as a trait.

Returned attribute arrays become semicolon-separated strings. Each field's
value is written to its TSV column, while every non-value key in the returned
field object is serialized under that field in `field_provenance_json`. The
request sets `include_estimates: true`; consumers must use the provenance data
rather than assume every value was directly measured. GoaT explicitly
supports both observed metadata and taxonomically inferred values; see
[Challis et al., 2023](https://pmc.ncbi.nlm.nih.gov/articles/PMC9971660/).

An unchanged row count during a live API download is not a transactional
snapshot guarantee. A provider index/release identifier or retained evidence
response is needed to establish stronger snapshot consistency.

The registered 30 August GoaT TSV contains 35 columns. The downloader now emits
its nine previously omitted fields: `assembly_span`, `chromosome_number`,
`haploid_number`, `genome_size`, `contig_n50`, `scaffold_n50`, `chromosome_count`,
`gene_count`, and `sample_location`, plus the provenance JSON column. These
fields are retained for audit even when the current score does not consume them.

## 4. Identities and taxonomy matching

**IUCN SIS ID is the application species identity.** Assessment IDs identify
assessments; GoaT/NCBI and GBIF IDs identify their own taxonomic records. Many
IUCN species mapping to one NCBI concept must not merge their ranges or Red List
categories. Spatial pairs and list packs explicitly use IUCN IDs.

Serving exports still use the legacy name `gbif_accepted_id` for an IUCN
SIS-valued key. This is a compatibility alias, not evidence of a GBIF match.
The API no longer exposes it: species are named by ARK ID (below). Actual
external links must use `gbif_taxon_id`, `goat_taxon_id`, `iucn_sis_id`, and
`iucn_assessment_id` as appropriate. The export column is remaining technical
debt against the [pipeline requirements](docs/reference/data_pipeline_change_requirements.md).

### ARK species IDs (pipeline redesign step 4)

`ark_pipeline/concepts.py` keeps a registry of ARK species IDs, one per species
concept. The first registered IUCN release mints them one-to-one with SIS IDs,
in numeric SIS order. A name or authority change keeps the ID. A split or lump
is a reviewed `taxonomy_change` decision: it retires every concept on its
`from` side and gives every SIS ID on its `to` side a new ARK ID with a lineage
link to each parent. This holds even when IUCN keeps the parent's SIS ID for one
daughter, because the daughter is a narrower concept. IDs are never reused. A
decision waits until the release carries all its daughters, and a SIS ID absent
from a release keeps its active concept until a decision retires it. Both are
reported per release.

The crosswalk is also written as edges from ARK IDs to NCBI taxon IDs:
`equal` (one IUCN taxon per NCBI taxon), `lumped` (several IUCN taxa share one
NCBI taxon) and `unresolved` (a review candidate). Transfer is allowed exactly
where the crosswalk marks a link safe, and only across `equal` edges; the build
raises otherwise.

The API identifies species by ARK ID. Matrix files and serving exports keep SIS
IDs; the serving store relabels species from a registry snapshot
(`CONCEPT_REGISTRY_PATH`) when it loads a generation and refuses to start if a
served species has no active concept. Keep the registry snapshot that each
served release was loaded with: after a split or lump retires a concept, an
older generation no longer resolves against the updated registry. Analysis
endpoints still take SIS IDs.
Match probabilities are not stored.

### Matching procedure

COL XR is registered separately from the legacy GBIF backbone. The optional
`taxonomy_review` comparison uses exact canonical names, documented synonyms,
accepted species targets and supplied kingdom/family lineage. It retains separate
COL/GBIF concept IDs, ambiguity and source hashes. Even a shared accepted name
concept remains name evidence: it does not confirm IUCN/NCBI identifier identity,
set `gbif_confirmed`, authorize trait transfer, or change the matcher below.
The reviewed OTT pin remains tied to the dated-tree inputs; newer published OTT
archives require retired-ID and tree-tip compatibility review before adoption.

The matcher normalizes case and whitespace, restricts GoaT candidates to species
rank, generates current-name and authoritative synonym matches, reconstructs
lineage, combines evidence per distinct candidate TaxID, ranks candidates, and writes accepted and unresolved decisions
separately. Names alone are not sufficient biological evidence of equivalence.
NCBI `includes` and `in-part` relationships are partial concepts, retained as
review evidence rather than equivalent synonyms. Alone they leave the accepted
ID null and cannot transfer species-level DNA, EBP, or resampling traits.
Corroborating evidence for the same TaxID does not create another candidate;
competing TaxIDs retain the ambiguity guards. Class/phylum rank shifts reduce
conflicts only when the supplied label is an actual scientific-name ancestor in
the registered NCBI lineage. Exported GoaT lineage can fill gaps for taxa absent
from the pinned NCBI dump, with its source recorded separately.

Before acceptance, explicit NCBI deletion/merge records, a current non-species
rank, a normalized kingdom contradiction, or direct SIS evidence excluding the
IUCN identity block the candidate. Animalia/Metazoa and Plantae/Viridiplantae are
normalized aliases. Blocked candidates remain in the audit but do not hide a
viable current candidate or count as viable ambiguity. Missing NCBI nodes are
distinct from explicit retirement: exported lineage may support a reference
link, but automatic species-trait transfer requires a current species node.
Merged IDs retain their target and a reconciliation reason; they are not silently
rewritten because downstream GoaT traits still reference the source identifier.

The executable acceptance branches in `crosswalk_match.py` are:

| Candidate branch | Acceptance condition, in addition to being the top-ranked candidate |
| --- | --- |
| Exact GoaT/NCBI current name or authoritative synonym, unique candidate | At least two lineage agreements and at most one conflict |
| Exact-name/synonym branch with optional external validation | `gbif_confirmed` true, at least two lineage agreements and at most one conflict |
| GBIF accepted-name bridge | At least two lineage agreements, at most one conflict, and either a unique candidate or an agreement advantage of at least two over the runner-up |
| Near-name candidate | External confirmation, edit distance at most two, similarity at least 0.94, at least two lineage agreements, at most one conflict |
| SIS-provenance bridge or corroboration | Direct GoaT Red List provenance records the row's IUCN SIS ID, the candidate set has one distinct TaxID, and the lineage guard holds |
| Insufficient evidence | Accepted ID remains null; candidate evidence is retained for review |

All automatic branches now enforce the same minimum lineage evidence and
maximum-conflict guard. This correction was made after the September audit;
it deliberately sends previously accepted conflicting exact-name rows back to
the unresolved queue. It improves consistency but does not establish match
precision, which still requires independent review.

`safe_for_automatic_species_trait_transfer` means an accepted match maps to only
one IUCN species within the supplied crosswalk and has accepted equivalence
evidence rather than a partial-name relationship alone. It also requires a current
NCBI species node and no conflicting or multiple native SIS identities. It protects against detected
split/lump relationships; it does not prove that the match is correct or that
an assembly belongs to the same biological concept. New outputs use the policy
label `deterministic-taxonomy-v2`; historical outputs used `AI-review (GPT-5.6 Sol)`.
Neither label represents independent expert sign-off on individual rows.

The matching-only fallback uses registered IUCN, GoaT and NCBI snapshots when no
screened product is registered. It does not
silently reuse old optional GBIF/lineage review files. Historical enriched
coverage of 126,285/171,604 species (73.59%) is therefore not the expected
coverage of a fresh deterministic run, and neither percentage estimates match
precision. A stratified independently reviewed reference set is still needed.
See the [crosswalk history and workflow](docs/pipeline/06_iucn_goat_global_crosswalk.md).

The selected screened product retains source/code lineage, the original matching
and catalogue-preparation summaries, external audit and final transfer counts.
Rebuilds validate its own checksum, receipt and all IUCN, GoaT, NCBI, COL XR,
legacy GBIF, OTT and tree bindings before reusing it. The source pack remains
private and is staged through the existing acquisition manifest, including for
cloud rebuilds. Screening establishes policy consistency, not expert adjudication.

GoaT native `redlist_category`, `redlist_population_trend`, and `redlist_scopes`
are retained alongside their per-field origin and recorded SIS/assessment IDs.
Only direct identifier provenance may bridge or corroborate a unique candidate;
ancestry-derived values are not species identity evidence. Category agreement
is an audit signal, not independent identity evidence or a replacement for the
IUCN assessment. Legacy exports remain supported with empty native fields.

GoaT v3 search currently omits raw source records. The optional versioned
`sources_fetch_goat_provenance` supplement retrieves them through the batch-record
API, checks document identities, and retains hashed batch receipts. The matcher
uses raw IDs only when snapshot identity, scientific name, species rank and Red
List summary agree. Live enrichment cannot silently replace snapshot taxonomy.

The isolated `crosswalk_catalogue` investigation preserves the union of tabular
and current-catalogue SIS identities, marks old-only identities explicitly, and
updates assessment fields by SIS. It withholds old lineage for new or renamed
catalogue taxa and carries systems only for unchanged assessment IDs. These
prepared inputs are investigational, not a replacement registered IUCN export.
Its optional `--taxon-evidence` accepts retrieved IUCN details only when the
release, exact SIS ID, current scientific name, species rank, population flags
and latest global assessment identity agree with the catalogue. Recovered
classification and authority retain per-record checksums and an explicit API basis.
`crosswalk_evidence` checks pinned COL XR and legacy GBIF name concepts plus
explicit OTT identifiers and dated-tree tips. Its separate screened candidate
withholds trait transfer on explicit COL concept conflict. Agreement creates no
new matches; OTT/tree coverage never grants genomic-transfer permission.
Supplying its matching catalogue `--scope` receipt also withholds transfer for
tabular-only SIS identities pending reconciliation, while retaining their
historical assessment and reference link. Absence from the catalogue is not
treated as proof of taxonomic deletion. Scope/output hashes and complete SIS
membership must reconcile before that screen is applied.

The historical September benchmark crosswalk, whose IUCN/GoaT hashes matched the
sources registered at that audit, contains 122,392 accepted links among 171,604 IUCN IDs
(71.3223%), with 122,004 safe-transfer flags. It has 16,233 accepted rows with
two or three recorded lineage conflicts. These conflicts can include different
rank names/conventions between taxonomies and are not themselves a measured
misidentification rate. They demonstrate that acceptance does not mean zero
lineage conflicts and identify a population for expert review.

Assessments are joined by IUCN identity; the matcher does not select the newest
assessment or resolve conflicting regional/global assessments by an explicit
ranking rule. Managed refresh checks identity reconciliation and rejects
duplicate identities rather than silently choosing among them. Input scope
must be established before treating the output as a consistent assessment set.
The supplied tables have 171,604 unique taxon IDs and one assessment per ID;
all recorded scope strings include `Global`. Publication years range from
1996 to 2025 despite the acquisition manifest's 2026-1 release label. This does
not alone prove a wrong release, but the manifest label must not be mistaken
for a recent assessment of every species.

## 5. Spatial row selection

The default is [iucn-richness-any-touch-v3](config/profiles/richness-v3.toml).

Coverage has two explicit modes, selected by `algorithm.coverage_mode` in the
spatial profile. **Correct** is the default, including for existing profiles
without this field. It checks exact edge and corner contacts against the accepted
geometry. **Fast** uses native H3 overlap without that additional check and may
omit cells that touch only an edge or vertex. It is an approximation to the same
any-touch rule, not a different biological occupancy definition. The opt-in
[fast v3 profile](config/profiles/richness-v3-fast.toml) keeps the
same row policy, geometry preparation and simplification budget. Both modes
retain the polar and antimeridian geometry fixes. Point-containing-cell coverage
is unchanged; polygon and HydroBASINS coverage use the selected mode.

The profile ID and content hash distinguish saved results and receipts. Changing
only the mode also changes the hash, so results must be rebuilt in a separate
output directory rather than mixed across modes. Correct mode does not remove
source-range uncertainty or v3 simplification error. On IUCN 2026-1 polygons the
two modes produced identical cell sets for all 683 stratified sample polygons and
all 21,692 polygons in six regional windows; see
[membership-rule sensitivity](#membership-rule-and-simplification-sensitivity).
That is a measured sample, not proof that FAST never omits a contact. No speedup
has been established for the two modes.

| Attribute | Admitted values |
| --- | --- |
| Presence | 1: extant; 4: possibly extinct |
| Origin | 1: native; 2: reintroduced; 6: assisted colonisation |
| Seasonality | 1: resident; 2: breeding; 3: non-breeding; 5: uncertain seasonal occurrence |

These values match IUCN's published 2021-onwards richness selection. IUCN's
published products nevertheless use different grids, taxonomic selections and
marine/coastline handling. Matching attribute codes does not make Ark's maps
numerically equivalent to those products. IUCN also distinguishes raw range
maps from habitat-refined maps. [IUCN richness methodology](https://nrl.iucnredlist.org/resources/sr-rwr-archive).

The alternative [v2 profile](config/profiles/any-touch-v2.toml) accepts
Presence 1 and Origin 1 or 2 without a seasonality restriction and without
decision simplification. It narrows the mapped-range selection but still does
not establish confirmed occupancy. Choosing v2 also changes row eligibility;
it is not a clean simplification-only comparator for v3.

The same Presence, Origin, and Seasonality policy is applied to polygon, point,
and HydroBASINS relationship rows. Polygon exclusion precedence is missing
species ID, missing geometry, disallowed presence, disallowed origin, then
disallowed seasonality. Point rows additionally reject null or out-of-range
WGS84 coordinates before the attribute policy. Relationship rows reject a null
or non-positive `hybas_id` before the attribute policy. A row failing several
conditions receives the first applicable reason. Null and unrecognized codes do
not acquire a permitted meaning automatically. Invalid but non-null polygon
geometry is processed by the geometry policy, rather than treated as missing.

Breeding and non-breeding records are unioned at the species/cell level. The
result does not represent simultaneous occupancy in one season. The pair/list
schema has neither season nor evidence-type dimensions; seasonal analyses or a
point-versus-range display require a separate provenance-preserving product.
Overlap and observation multiplicity are removed and do not become abundance.

## 6. Geometry validation and transformation

### Coordinate assumptions and census

The source diagnostic requires EPSG:4326 and the fields `id_no`, `presence`,
`origin`, and `seasonal`. Coordinates used by Shapely are longitude/latitude;
H3 boundary APIs that return latitude/longitude are explicitly reordered.
The present preparation does not infer an unknown CRS or silently reproject it.
Shapely validity, clipping and area computations here operate in a planar
longitude/latitude representation; they are not ellipsoidal area measurements.
Coverage reads a polygon edge as a straight line in longitude and latitude,
while H3 cell edges are great-circle arcs. A census of the 112,218 eligible
IUCN polygons found that the two readings differ by at most 100 m for 87% of
species. In seeded samples, the geodesic reading changed 0.018% of cells for
polygons deviating 100 m–1 km and 0.065% for 1–10 km. The 415 species with a
deviation of 10 km or more are not yet measured. The planar reading remains
the definition (roadmap: planar versus geodesic edge semantics).

The census reads native GDAL envelopes and streams attributes joined by source
FID. It disables ring organization only while reading envelopes and restores
the process-global GDAL setting afterward. Bounds need all ring coordinates,
not shell/hole reconstruction. Duplicate or unmatched FIDs fail; exceptional
null, empty or degenerate envelopes use the geometry-reading path. This saves
WKB materialization and topology work for the census. It does not validate the
biological range or replace normal geometry decoding during coverage.

### Point coordinates

Point archives are streamed directly from their ZIP members with Arrow. An
eligible finite `dec_lat`/`dec_long` coordinate in the closed ranges `[-90, 90]`
and `[-180, 180]` is converted vectorially to its single containing resolution-7
cell. No uncertainty radius, precision-dependent buffer, kernel density, or
survey-effort weight is applied. Multiple points for the same species and cell
collapse during the common pair reduction. This preserves a membership signal,
not point count, sampling intensity, or local abundance.

### HydroBASINS relationships

Eligible IUCN table rows are first reduced to distinct `(hybas_id, IUCN SIS ID)`
relationships with DuckDB's spillable sort. The numeric HydroBASINS identifier
normally encodes region and Pfafstetter level. IUCN-added island IDs in the
100000000–199999999 namespace are resolved by exact ID from its separately
inventoried base layer, without inferring a region or basin level. The
customized-with-lakes layer takes precedence for shared IDs, with standard
v1c polygons as fallback. This retains provider distribution units; it does
not infer habitat suitability or clip marine/terrestrial ranges.
Each layer must have exactly one case-insensitive `HYBAS_ID` field. Inspection,
the checker and the builder preserve its actual spelling for Arrow reads;
missing or ambiguous key fields fail before coverage outputs are published.
For every referenced region/level, the
pipeline scans only the small DBF identifier/FID columns, then asks GDAL for the
WKB of referenced FIDs. Each referenced HydroBASINS v1c polygon is covered once
with the same any-touch polygon kernel and cached as `(hybas_id, H3 cell)`.
A basin relationship's cover is the cached cell set of its basin.
Requested IDs are reconciled before H3 filling; duplicate requested IDs in a
selected source layer fail. Missing referenced IDs fail by default. A profile
may explicitly set `hydrobasin_coverage.missing_geometry_policy` to
`exclude-with-audit`. That mode records every omitted source relationship in
`missing_relationships.parquet`, plus source/distinct relationship and affected
species counts, referenced/covered/missing basin counts, and an explicit partial
coverage status. Missing geometry is unresolved coverage, never absence evidence.
The receipt binds the profile, source inventories, requested IDs, output schemas
and hashes; partial receipts additionally bind relationship-table hashes.
Basin selection is lake-first by exact ID; a present but unusable lake row is
unresolved even when the standard layer has a polygon. Selection happens
before any H3 filling, so a strict build stops on a missing or unusable basin
before covering anything. `just spatial-doctor` inspects the sources without
filling; neither establishes biological accuracy, and reports remain local.

### Repair policy

`prepare_geometry` retains polygonal members, rejects missing/empty polygonal
coverage, and measures planar area. Valid geometry is retained. Invalid geometry
is passed to `shapely.make_valid`, after which only polygonal members are kept.
The current call uses Shapely's default repair method rather than explicitly
selecting a method keyword. With installed Shapely 2.1.2 this is `linework`;
repairs can produce mixed-dimensional output. [Shapely repair documentation](https://shapely.readthedocs.io/en/stable/reference/shapely.make_valid.html).

Both active profiles reject repair when the result is empty/invalid, when a
zero-area original becomes positive-area, or when

```text
abs(repaired_planar_area - original_planar_area) / abs(original_planar_area) > 0.05
```

The original validity issue, repair method and relative area change are audited.
Lines or points remaining after repair do not become separate occurrence data.
The 5% guard is an implemented engineering threshold, not an approved biological
error allowance. It uses net planar area change: additions and removals can
cancel, and a small percentage of a huge range can conceal loss of a critical
small population. It does not measure symmetric difference, local displacement,
or omitted/added H3 cells for each repaired geometry.

### Antimeridian handling

A component is a separate polygonal piece of a multipolygon. A hole is an
excluded interior region of one such piece. Neither is a computational tile.
The transform first checks whether adjacent ring longitudes jump by more than
180 degrees. Already-continuous polygons are retained unchanged. For genuine
crossings, it unwraps the shell and each hole, considers whole-world longitude
translations, and accepts a hole placement only when exactly one copy lies
inside its shell. Invalid or ambiguous transformed results fail explicitly.

The corrected September 2026 implementation no longer shifts holes toward the
shell's vertex-average longitude. That former rule moved 306 holes outside a
valid global shell. The preceding fixture check retained all 997 eligible
prepared geometries byte-for-byte; the extreme source retained its 36 components
and 23,096 holes. This establishes correction of that transform defect, not
that all future source geometries or subsequent simplifications are accurate.

A source that becomes invalid through our transformation is a software defect
to investigate. Repairing it again merely to silence the error would obscure
which biological geometry was intended.

## 7. H3 coverage and simplification

### Explicit membership definition

For each selected range or HydroBASINS polygon, let `G` be the prepared decision geometry and `H(c)`
the closed cell polygon. The intended membership rule is:

```text
include cell c exactly when G intersects H(c), including edge or vertex contact
```

The pipeline uses h3ronpy's native `geometry_to_cells` with
`ContainmentMode.IntersectsBoundary` to seed candidates on clipped pieces.
Native overlap can omit exact shared-edge contacts, so it is not the final
membership decision. Cells wholly contained in each clipped piece are accepted;
the remaining native frontier is expanded by one H3 neighbour ring and checked
with the closed GEOS `intersects` predicate against the decision geometry and
adjacent longitude copies. The halo is only a candidate set: non-intersecting
neighbours are rejected, without a buffer or positive-area threshold.

Partition pieces are split at every longitude world boundary before native
filling, including grids that do not divide 180°. Partition size is intended to
change execution only. Pole-containing H3 rings close through the corresponding
pole before canonical splitting; scalar boundary membership, tile batches and
GeoJSON export share that closure. The native coverage path uses the same
closure on h3ronpy's vectorized coordinates. Native and scalar bindings can
differ by floating-point roundoff; this is not a displacement allowance or a
biological boundary uncertainty estimate.

The profile's `candidate_mode = "bbox_overlap"` is a retained configuration
label; the current production seed call uses `IntersectsBoundary`.
Historical hierarchy/candidate-buffer settings are not proof that those
experimental routes execute in the active direct kernel.

Official H3 distinguishes centre, whole-cell and overlap modes. The binding
also documents `Covers` separately for very small polygons. Therefore behavior
must be checked with the installed binding and fixtures, not inferred solely
from enum names. In this review, three tiny valid polygons inside single cells
returned the expected cell under installed h3ronpy 0.22.0; edge/vertex and hole
boundary regression fixtures also exercise the intended contract.
[H3 region functions](https://h3geo.org/docs/api/regions/) and
[h3ronpy modes](https://h3ronpy.readthedocs.io/en/latest/api/core.html).

### Computational partitioning

The geometry is intersected with a regular degree grid. Pieces are shifted to
a canonical longitude copy before native filling. Repeated seam cells are
removed by numeric sorting and uniqueness. Grid sizes are 10° below 100 deg²
of bounding-box area and **2.5°**, not 2°, at or above that threshold.

Bounding-box area is a workload-routing variable. It is neither species range
area nor km²; a dispersed multipolygon can have a large envelope and very
little occupied area. Degree tiles have different physical sizes at different
latitudes. Partitioning is intended to preserve coverage and is distinct from
boundary simplification. Historical comparisons found equal cell sets on 50
tested tail polygons, but that is a measured sample rather than a global proof.

### Decision simplification

| Parameter | Default v3 value | Interpretation |
| --- | --- | --- |
| Activation | Bbox area at least 100 deg² | Large-range routing threshold |
| Tolerance | 0.01° | Shapely coordinate-space simplification tolerance |
| Reported scale conversion | 111,693.98 metres/degree | Conservative local WGS84 scale used by the implementation |
| Computed tolerance budget | 1,116.9398 m | Tolerance multiplied by the scale constant |
| Configured maximum budget | 2,000 m | Profile-load check, not a measured per-cell error |
| First attempt | `preserve_topology=False` | Faster candidate |
| Acceptance | Nonempty polygonal, valid, unchanged component count | Structural guards |
| Fallback | Try `preserve_topology=True`, then retain original if rejected | Whole-geometry fallback |

Shapely uses Douglas–Peucker simplification, and topology preservation adds
checks against collapses and ring intersections. The fallback groups potentially
interacting rings using expanded short-section envelopes for geometries with
at least 256 rings and a bounding-box area of at least 3000 square degrees.
It reconstructs the original polygon/component structure and applies the same
validity and component-count acceptance guards. Smaller cases retain the
whole-geometry topology-preserving operation. Synthetic comparisons check
equivalent outputs for interacting holes, nested islands, remote components
and irregular clusters; they do not establish global equivalence or speedup.
[Shapely simplification](https://shapely.readthedocs.io/en/stable/reference/shapely.simplify.html).
The fast candidate may remove holes while preserving the number of outer
components. Equal component count does not establish that each original
component survived unchanged or that no merge/split compensated another.
There is no explicit hole-count acceptance gate.

The reported metre budget is derived from the configured tolerance. Routine
builds do not measure a geodesic boundary displacement or an unsimplified H3
comparison for every row. It must not be described as a proven ecological
accuracy of 1.12 km. Simplification can add and omit cells, particularly around
holes, narrow ranges and boundaries; valid geometry alone does not certify an
acceptable effect. In v3 the any-touch rule applies to the accepted simplified
geometry for affected rows, so it is approximate relative to the original map.

Earlier calibration reported 113,377 omissions and 38,446 additions across
57,410,051 reference cells for 50 tail geometries. Those aggregate percentages
can hide large relative errors for individual species. They are historical
measurements, not universal error guarantees. See
[the detailed experiments](docs/performance/spatial_hierarchy_and_simplification_benchmark.md).
The same-policy calibration after the transform correction is reported below.
The current profiles still have a displacement budget but no explicit
per-species false-negative/false-positive acceptance limits.

Simplifying components independently and retaining rejected components is a
possible future optimization. It is not implemented or scientifically approved
by this review. Any new policy must also check interactions after reassembly.
A valid nonempty geometry producing zero cells causes a build failure.

### Membership-rule and simplification sensitivity

A study run on 28 October 2026 compared any-touch with three more restrictive
rules on IUCN 2026-1 polygons: cell centroid inside the range, and at least 10%
or 25% of the cell's planar area overlapping the range. It used the same v3 row
policy. The reference is exact any-touch on the unsimplified geometry. The study
also measured the production v3 kernel (0.01° simplification) in correct and
FAST modes against that reference. Overlap shares are planar in degrees within
each cell. The restrictive rules have no fallback cell, so a range can vanish.

Inputs and denominators:

- The census found 130,108 polygon rows, of which 112,218 are eligible under v3.
  They cover 76,284 species, and 35,583 polygons route to simplification
  (bounding box ≥ 100 deg²).
- The sample has 683 polygons, stratified by bounding-box size bin (the lowest
  hash in each bin) and reweighted to the census.
- Windows include every eligible polygon touching six 4° × 4° areas (21,692
  polygons): eastern Madagascar, the Ecuadorian Andes, Sabah, the Sulawesi Sea,
  Lake Malawi and Denmark. Between 768 and 4,393 species per window have cells
  inside the window.
- Cell scores use the default bucket score (threat weight × DNA-gap weight) and
  species richness, not the branch-length table mode.
- All 22,375 tasks completed. On the 623 sampled polygons that are not
  simplified, the study's reference kernel matched the production kernel exactly.

Mean share of an average species' any-touch cells omitted, reweighted to the
census. No rule added cells, by construction.

| Rule | Mean omitted | One-cell ranges lost | 2–10-cell ranges lost | > 100k-cell ranges, mean omitted |
| --- | ---: | ---: | ---: | ---: |
| Centroid inside | 16.7% | 113 of 121 | 78 of 153 | 2.1% |
| ≥ 10% overlap | 7.3% | 109 of 121 | 36 of 153 | 0.7% |
| ≥ 25% overlap | 11.8% | 116 of 121 | 68 of 153 | 1.3% |
| v3 simplified, correct or FAST | 0.19% (+0.07% added) | 0 | 0 | 0.26% |

Across the six windows, rank correlation between rule and reference cell
priority was 0.73–0.99 for centroid, 0.92–0.997 for ≥ 10% and 0.85–0.99 for
≥ 25%. Top-1% hotspot Jaccard against any-touch was 0.05–0.50, 0.47–0.75 and
0.28–0.60 respectively. The restrictive rules removed up to 111 species from a
window, almost all small ranges. Coastal Denmark changed most.

Simplification affected 60 of the sampled polygons. On those, the mean cell-set
Jaccard was 0.993 (minimum 0.951). Mean omission was 0.54% (maximum 3.0%) and
mean addition 0.20% (maximum 2.2%). No sampled species lost all its cells; one
low-weight species lost its two cells inside one window. Window rank correlation
stayed at 0.977–0.9997. Top-1% Jaccard was nevertheless only 0.79–0.93: the top
1% depends on edge cells even when per-species membership barely changes.

Interpretation:

- Any-touch remains the rule. Area and centroid rules would remove narrow-range
  species and need a best-cell fallback before they could be compared fairly.
- At a 0.2% average cell error, the 0.01° simplification is small next to
  membership-rule choice. Acceptance limits still need reviewer agreement.
- On this sample FAST and correct mode are interchangeable.
- Report hotspots as top 5–10% sets or robustness shares, not as a single
  top-1% boundary.

Limitations:

- Coastal ranges were not classified separately, because there is no coastline
  layer. Window choice is purposive.
- Points and HydroBASINS rows were not tested.
- In the Madagascar window, 107 species each have seven any-touch cells but
  exactly one cell with 10–25% overlap. This apparent common geometry pattern
  has not yet been inspected.
- Run with `python -m ark_pipeline.cli.spatial_rule_sensitivity`. Per-polygon
  outputs are IUCN-derived and remain private.

## 8. Matrix assembly and coarse aggregation

Every source type reaches the same two-column contract: `uint64` H3 index and
IUCN SIS ID. A point supplies one cell; a selected range supplies its covered cells; a
basin relationship supplies the cached cells of that basin. Each selected row's
cover is stored once, keyed by its geometry and coverage rule. Covers can repeat
a (cell, species) pair across rows and evidence types. Assembly spills entries
by work unit (one resolution-2 parent), sorts each unit separately and removes
exact duplicates, giving the sparse cell × species incidence matrix `A`. A cell
lies inside one work unit, so no list is split across units and no global sort
is needed.

The fine relation is a set. Reconciliation requires:

```text
raw pair rows = unique fine relationships + exact duplicate pairs removed
unique fine relationships = sum(length(species_ids) for every fine cell)
```

IDs are not deduplicated by a GoaT or GBIF match. Lists contain IUCN identities.
Null keys, wrong encoded resolution/base-cell placement, unsorted streams and
unexpected duplicates fail relevant checks. These structural checks are not a
complete proof of arbitrary external H3 bit-pattern validity; source validation
and native generation are also part of the contract.

Coarse membership is derived as a distinct set:

```text
coarse_pairs = DISTINCT (parent_at_resolution_3(fine_cell), species_id)
```

Consequently, a species found in 50 children contributes one species to the
parent's richness, not 50. Coarse scores are recomputed from the coarse species
set; they are not the sum of child-cell scores. Vectorized parent-bit operations
are used for efficiency and must remain equivalent to the H3 API.

H3 parenthood is exact logically but approximate geometrically: a child hexagon
need not lie wholly inside its parent's drawn hexagon. A coarse cell therefore
means “at least one included fine cell has this parent,” not “the species
occupies the whole coarse polygon.” [H3 hierarchy](https://h3geo.org/docs/highlights/indexing/).

Outputs are `(h3_cell UBIGINT, species_ids BIGINT[])`, partitioned by base cell
at resolution 7 with one coarse list product. No globally deduplicated flat pair
file is materialized.

### Occurrence membership views

GBIF records form a separate presence matrix `G` over `A`'s species dimension;
`A` is never edited. The map's source toggle serves three datasets built by the
same stages: IUCN ranges (`A`), GBIF records, and their union.

```text
gbif(c, s)     = G has a filtered record of s in c, and none of them is introduced
combined(c, s) = A(c, s) OR gbif(c, s)
```

"Introduced" covers records GBIF marks introduced, invasive, naturalised or
managed, since IUCN ranges default to native origin. A record counts at its
stated resolution-7 cell with no buffer. A GBIF species key links to one IUCN
species by either rule, recorded per row:

- `exact-binomial`: GBIF's accepted species name equals an IUCN species' genus
  and epithet in the same kingdom.
- `col-synonym`: for a key the exact rule left unmapped, an IUCN species name
  is a species-rank synonym in COL XR 2026-10-16 (plain, homotypic or
  heterotypic; never ambiguous, pro parte or misapplied) whose accepted usage
  is that key. GBIF has interpreted records against COL XR since 2025, so the
  snapshot's keys are COL XR taxon IDs (`6WR99` is *Rana temporaria* in both).
  The legacy 2023 GBIF Backbone's integer IDs are a different namespace and
  are never joined to them. A key absent from the pinned COL release gets no
  synonym link.

A synonym link is kept only when the key reaches one IUCN species and that
species is reached by one key, so lumps and splits stay unmapped. Unmatched and
ambiguous names, and records of IUCN species without a range (`no-range`), are
reported with record counts in `g/unresolved.parquet`; their evidence is not
transferred. Species without an IUCN range therefore never appear in either
GBIF view.

## 9. Species metadata and ecological systems

Metadata joins the crosswalk to GoaT traits and to IUCN assessment systems.
Species present in H3 lists but absent from metadata are retained as explicit
`IUCN taxon <ID>` placeholders with unknown external IDs, `Not Assessed`, and
GoaT-data-deficient status. This preserves relationships, but does not recover
missing biology. All-system richness can contain placeholders with no
terrestrial, freshwater or marine classification.

Registered spatial rows can recover labels, family and affirmative system flags
for those exact source IDs. Conflicting names/families/categories remain empty
and are reported. Spatial threat labels are retained separately; they do not
replace an assessment or `Not Assessed`. No realm is inferred from archive names.
Missing affirmative ecosystem evidence is distinct from missing taxonomy.

Optional completed IUCN API intake can enrich the same SIS ID with one exact
global assessment. Existing assessment identities/categories remain pinned,
including historical assessments; latest-global lookup applies only to IDs
without an assessment. Returned taxon, assessment and scope identities must
agree. Names and synonyms select investigations, never merge identities or
transfer DNA, EBP or resampling evidence. Original system memberships remain.
Reviewed habitat/ecology evidence is a private input, pinned to exact IDs and
text or taxon name/authority plus assessment-source provenance. Its selected
path/checksum is recorded and checked for changes; a missing file supplies no
affirmative evidence. The optional file is not part of this code release.

Systems are species-level labels. Assessment text beginning with `Freshwater`
is normalized to `Freshwater`; `Terrestrial` and `Marine` are retained.
Unrecognized/absent labels do not get an invented system. A species may belong
to more than one system. System-specific counts may therefore overlap and
must not be added to reconstruct the all-system total.

The builder applies a species' system label to its mapped membership. It does
not geographically divide an amphibious species' range into water and land,
mask it by habitat, filter by altitude, or distinguish occupied habitat within
a broad range. “Marine layer” means mapped species classified as marine, not
a precise raster of marine habitat occupancy.

Optional GBIF enrichment accepts a unique accepted-species canonical-name
match in the supplied backbone when a crosswalk bridge ID is unavailable.
That fallback does not apply the full crosswalk lineage review and merits its
own identifier-quality check. EDGE enrichment chooses a group row ordered by
numeric EDGE rank and group name for an IUCN ID. It exposes a label; it does
not compute evolutionary distinctiveness or use an EDGE score in priority.

## 10. DNA representation and assembly quality

### Exact implemented evidence rule

The current `has_qualifying_dna_evidence` predicate is true if any of these holds:

- `sample_acquired` is a nonempty string;
- `in_progress` is a nonempty string;
- `ebp_standard_criteria` is a nonempty string; or
- `assembly_level` is chromosome/complete genome and numeric BUSCO completeness
  is at least 90.

The strings are tested for presence, not parsed into a validated status
vocabulary. This review has not established that malformed or false-like
strings occur in the current source. The implementation would nevertheless
need explicit normalization to distinguish them. `resampling_required` and
`sequencing_status` are read but do not override this predicate. Several other
acquired project-status fields are also not used in it.

The registered GoaT snapshot has 2,138,975 unique taxon records, including
1,795,920 species-rank records. Of these species, 19,565 meet the current
qualifying predicate. No `false`, `no`, `0`, or `unknown` string was found in
the two checked project fields. The original benchmark crosswalk gave 5,855
linked species safe qualifying evidence and 39 nonempty resampling entries. The
corrected fresh crosswalk gives 5,217 represented species and 35 resampling
entries. All 35 contain `DTOL`; 11 also have qualifying chromosome/BUSCO
evidence, while 24 have project/sample-stage evidence only. The raw marker is
retained as `goat_resampling_required`, but does not silently erase an existing
assembly.

For ordinary species, automatic trait transfer additionally requires a safe
crosswalk link. Missing accepted TaxID or missing GoaT trait row sets
`goat_data_deficient`. This flag means insufficient linked GoaT information;
it is different from IUCN's **Data Deficient** threat category.

### Evidence states

A `false` in `has_dna_species_level`, `genus_has_dna`, `family_has_dna` or
`has_ebp_criteria_evidence` mixes "checked and absent" with "could not be
checked". Each field therefore has a companion `<field>_state` (`true`,
`false`, `unknown` or `withheld`) and `<field>_reason`. The booleans and every
transfer are unchanged; the boolean is true exactly when the state is `true`.

| State | Reasons | Meaning |
| --- | --- | --- |
| `false` | `no_qualifying_record`, `no_qualifying_relative` | The linked GoaT record or verified relatives were read and do not qualify |
| `unknown` | `no_source_record`, `ambiguous_match`, `unresolved_identity`, `unresolved_lineage` | No readable record: no NCBI link or GoaT row, an unresolved review candidate, no IUCN identity (placeholder IDs), or a genus/family that is not a verified GoaT rank |
| `withheld` | `unsafe_identity` | A link exists but is not safe for automatic transfer (for example one NCBI taxon for several IUCN taxa) |

**A species' own evidence represents its genus and family.** Lineage flags
are seeded from `covered_lineages`, which holds only genus and family names
that resolve to one verified NCBI rank. A sequenced species whose lineage names
do not resolve (a homonym, or a genus missing from NCBI) used to keep
`genus_has_dna` or `family_has_dna` false while `has_dna_species_level` was
true, so the DNA buckets, which test family before species, called it
unsampled. A qualifying assembly is direct evidence that its own genus and
family are represented, whatever the name lookup can verify, so the species
build now sets both flags (and their states) true for such a species. Relatives
still receive transferred representation only through verified ranks. In the
2026-11-12 build this moves 118 sequenced species out of the missing buckets
(11 from missing family, 107 from missing genus). The serving store applies
the same precedence to older species exports, so the table, filters and cell
panel agree now. The aggregate DNA predicates share it too, so the next
aggregate rebuild counts them as sampled even from an older species export;
until then the served coarse tooltips and colours still use the old counts
(e.g. 745 versus 741 missing-genus species in one Gulf of Guinea cell).

`not_assessed`, `no_tree_tip`, `missing_geometry`, `source_conflict` and
`licence_restricted` are reserved in `ark_pipeline/evidence_states.py` for
later fields. The species build checks every row's state, reason and boolean for
consistency and writes per-state, per-reason counts to its report. The state
columns are in the build's `species.parquet` and source database; the served
species export and the API do not carry them yet, and coarse cells do not count
states yet. Both wait for a view that uses them.

### Findings requiring a revised biological specification

**Extinction is separate from DNA evidence.** Extinct and
Extinct-in-the-Wild categories no longer set DNA or lineage representation.
Any future extinction-specific priority policy must use its own explicit field
and rationale. The supplied assessment/crosswalk set contains no EX/EW rows,
so this correction changes future or differently selected inputs rather than
the audited snapshot.

**Coverage universe.** A genus/family is now marked represented from every
qualifying species-rank row in the acquired GoaT tree, regardless of whether
that representative is itself in the IUCN crosswalk. This allows a
less-threatened or unassessed relative to represent a lineage. The fresh rebuild
found 587 candidate family names covering 11,434 species. Current NCBI
names/nodes resolve 585 of them, covering 11,427 species, to one family TaxID.
Gonostomatidae and Cepheidae resolve to multiple family TaxIDs and are rejected
from automatic lineage coverage. GoaT-data-deficient precedence and the
evidence-stage definition still affect the resulting priority bucket.

**Lineage identity.** Family names must resolve uniquely at family rank in the
registered NCBI names/nodes snapshot. Genus names must resolve uniquely at genus
rank and are qualified by family. Representative and target lineages are then
matched using normalized kingdom aliases (`Animalia`/`Metazoa` and
`Plantae`/`Viridiplantae`), family and genus. This prevents ambiguous rank names
from seeding representation while preserving explicit source-version evidence.

**Evidence stages.** A project acquiring a sample, work in progress, a public
assembly, and a reference-quality genome are different achievements. The
current union of these stages may be useful for avoiding duplicate sequencing
effort, but is too broad to mean “a completed usable genome exists.”

**EBP criteria evidence.** `has_ebp_criteria_evidence` requires safe transfer and a criteria string containing
`6.7` or `6.C`. It does not independently check all assembly requirements. The
January 2026 EBP standard includes accuracy and completeness requirements and
organism/material-dependent targets beyond this substring test. It cannot be
certified from the current predicate alone.
[EBP assembly standards, version 7](https://www.earthbiogenome.org/report-on-assembly-standards).
The audited crosswalk/GoaT join gives 2,398 species the current EBP flag; this
counts that predicate, not independently certified assemblies.

A revised specification should retain separate fields for sample availability,
project progress, public assembly, quality assessment, resampling need, direct
versus inferred evidence, source date, and uncertain taxonomic transfer. Which
of those reduces sampling priority is a biological/project-management choice.

## 11. Priority scores and their interpretation

The phylogenetic gap is the default score everywhere: the map, its
selected-cell species list, the species table and the API
(`score=expected-loss-share` when no score mode is requested) all rank expected
unsequenced history lost with fair-share upper bounds, so a species' table value
is its term in the cell colour. The table's "Sequencing gain" option ranks the
marginal upper bound instead (below). A map served without a gap layer falls
back to the bucket score. The original DNA buckets remain available as "Custom weights", the
product of a Red List category weight and a DNA-representation weight.
The bucket cell score is the sum over distinct species in the selected system:

```text
species_priority(s) = threat_weight(s) * dna_weight(s)
cell_priority(c) = sum(species_priority(s) for s in species_set(c))
normalized_priority(c) = cell_priority(c) / richness(c), when richness(c) > 0
```

| Red List category | Default weight |
| --- | ---: |
| Critically Endangered | 4 |
| Endangered | 3 |
| Vulnerable | 2 |
| Near Threatened | 1 |
| Data Deficient | 2 |
| Least Concern | 0.1 |

| DNA bucket, tested in this precedence order | Default weight |
| --- | ---: |
| GoaT data deficient | 4 |
| No represented family | 4 |
| Family represented, genus unrepresented | 3 |
| Higher lineage represented, species unrepresented | 2 |
| Remaining sampled/represented case | 0 |

GoaT-data-deficient status takes precedence over family/genus flags, and a
species with its own qualifying evidence is sampled (§10). In the
aggregate SQL, `IS DISTINCT FROM false` gives some nullable inputs a different
meaning from explicit false; canonical metadata normally supplies booleans.
Tests compare the native reducer with the SQL predicates, including null cases.

The six threat categories and five DNA buckets yield 30 joint counts per
system. Eleven summary counts plus these 30 joints give 41 metrics per system,
or 164 across `all`, `Terrestrial`, `Freshwater`, and `Marine`. Joint counts
preserve the exact sum-of-products for changed user weights; separate marginal
threat and DNA counts would not. For example, two cells with the same numbers
of threatened and unsampled species can have different scores if the unsampled
species are the threatened ones in only one cell.

These weights are configurable project heuristics, not estimated extinction
probabilities, monetary benefits, or an empirically validated optimal allocation.
Giving DD the same weight as VU is a priority policy, not evidence they have
equal risk. IUCN describes DD as insufficient evidence for assessing threat,
not a threat category. [IUCN category definitions](https://www.iucn-seahorse.org/the-iucn-red-list/red-list-categories).

Species in categories outside the six scoring predicates can still contribute
to richness while contributing zero to this score. A sampled species receiving
zero does not imply that it has no conservation value. A high score may partly
reflect poor GoaT linkage rather than genuine lack of genetic material.
The builder maps the explicit legacy labels `Lower Risk/near threatened` and
`Lower Risk/least concern` to their same-named modern buckets. It does not infer
a modern category for `Lower Risk/conservation dependent`; the build report
counts those unscored rows explicitly. The inspected snapshot contains 455,
169 and 121 species in those three legacy categories respectively.

The sum rewards richness as well as average species priority. Dividing by
richness produces the mean included-species priority, not area-normalized
priority, rarity-weighted richness, or a correction for incomplete sampling.
Cell scores do not incorporate population trends, abundance, survey effort,
accessibility, costs, legal feasibility, evolutionary branch lengths, or
complementarity between candidate sampling locations.

The main species table defaults to unsequenced history in place of the DNA
bucket: the marginal-gap branch length in Myr from the phylogenetic generation (see
"Optional headless analytical generations").
It then scores species by expected history lost:

```text
expected_loss(s) = extinction_probability(s) * gap_myr(s)
```

`extinction_probability` is the median GE of the pinned dated-complete-tree
`p_extinction.csv`, the point values used for EDGE2: CR 0.969488, EN 0.487548,
VU 0.237338, NT 0.126919, LC 0.05631. DD has no category row and takes the pooled
median, 0.232426, as the EDGE2 engine does for missing categories. The score
reads as Myr of unsequenced history expected to be lost; it does not multiply by
EDGE2, which would count threat twice. Species without a safe tree or genomic
identity, and gaps flagged as baseline-incomplete upper bounds, remain unscored
in stored-gap-only mode (`score=expected-loss`) and sort after scored species
rather than being treated as zero. These fixed extinction probabilities are
independent of the adjustable bucket weights.

Withholding is conservative: in the 25 October generation 41% of the 115,408
mapped species had no usable scored gap (30,395 unsafe genomic identity, 12,416
without a tree identity, 2,464 baseline-incomplete, 1,894 outside the generation).
The phylogenetic builder therefore records two upper bounds for every species with a
verified tree placement, withheld or not:

```text
gap_upper_myr(s)       = PD(R ∪ {s}) − PD(R)
gap_share_upper_myr(s) = Σ over uncovered branches b above s of length(b) / n_b
```

`R` is the represented set under the website DNA rule, which includes sample
and project evidence and does not require a completed reference genome. Thus
"unsequenced history" is conditional on that evidence rule, not a verified
inventory of completed genomes. `n_b` counts the placed, non-extinct assessed
species below branch `b` (extinct species claim no share). Both assume a withheld
species is unsequenced unless it is itself represented, so they can only
overstate its gap. The table
mode `expected-loss-upper` ranks by `extinction_probability × gap_upper_myr`
and answers "what does sequencing only this species gain?". It is the table's
"Sequencing gain" option, with "Include withheld species" on; bounded values
are shown with ≤, and switching that off restores stored gaps only
(`expected-loss`). Species without a tree placement still have no bound and
stay unscored.

The table default is `expected-loss-share`, `extinction_probability ×
gap_share_upper_myr`, not the marginal bound. Ranked by marginal bounds, an
uncovered clade floods the first page: in the 12 November production generation
361 species tie at exactly 455.7 Myr (one stem claimed in full by each sister,
fair share 22.8 Myr on average), and 71 of the top 100 marginal bounds belong
to withheld species, mostly gastropods and brown algae. Fair shares keep
withheld species at an upper bound but stop a shared stem from being counted
once per sister, and they make the table rank the same quantity the map sums.

Most withheld identities are not ambiguous links. Of the 50,434 species
withheld for an unsafe genomic identity in that generation, 49,937 have no NCBI
taxon at all and 497 have a link that is unsafe to transfer. NCBI Taxonomy
lists mostly names with sequence records, so a missing taxon is weak evidence
of no sequence data, but a synonym the crosswalk did not resolve can hide
existing data. The API therefore reports the first group as `no_ncbi_taxon`
and keeps `unsafe_genomic_identity` for ambiguous links, read from the
generation's own species input; both keep their upper bounds and neither is
scored as sequenced.

Marginal gaps are not additive. Sister species share their uncovered stem, so
summing them counts that stem once per sister: on the local generation the
marginal upper bounds summed to 7.55 million Myr against an uncovered branch
union of 1.69 million Myr (×4.5). Fair shares split each uncovered branch equally
among its claimants and sum exactly to the union, so they suit aggregation, such
as a cell or country total ("how much of the remaining gap is this species
responsible for?"). They are an attribution, not a sequencing gain: sequencing
one sister of three recovers the whole shared stem, not a third of it. Joint gain
for a set of species requires the branch union itself (see the roadmap's
portfolio mode). The optional opportunity aggregation sums fair shares per cell
and Red List category at resolutions 3 and 7, with a count of member species
that have no share.

The map's default score is this expected loss, summed with fair shares:

```text
gap(c, y)    = Σ_s A[c,s] · in_y(s) · p(category_s) · gap_share_upper_myr(s)
gap_rr(c, y) = Σ_s A[c,s] · in_y(s) · p(category_s) · gap_share_upper_myr(s) / N_s
```

`y` is the selected ecological system, `p` the EDGE2 probability and `N_s` the
range-rarity count below. The `gap_metrics` stage writes both per system at
resolution 7 and, over the species union of child cells, at resolution 3. The
backend serves them beside the count metrics, and "Custom weights" switches the
map back to bucket weights. Species without a fair share add nothing: a low
cell can reflect missing tree evidence as well as a small gap. Range rarity
leaves out point-only species. Under a boundary filter the colour domain falls
back to the global gap domain until rendered cells give an exact one.

A cell's species list ranks by the same terms: each row's priority is
`p(category_s) · gap_share_upper_myr(s)` (÷ `N_s` under range rarity), served
as `gap_contribution_myr`, so the rows of a cell sum to its colour and the top
rows are the species that drive it. Under "Custom weights" the list returns to
threat × DNA bucket weights. The species table keeps its per-species gap
scores (above), which rank species, not their share of a place.

The serving description assumes the `rooted-gap-bounds-v2` phylogenetic rebuild
is complete, including the new `gap_upper_myr` values.
The serving store and optional analytical backend reject stale generation receipts.
Existing scored rows can fall back to their stored gap in upper-bound mode;
unavailable bounds remain null.

The map and the species table can optionally weight the score by range rarity:

```text
range_weighted(s) = score(s) / N_s
```

`N_s` is the species' global count of distinct mapped resolution-7 cells under
the selected spatial profile, from the spatial analysis generation (cell count,
not area; H3 cells are not equal-area). A species' value then equals its
per-cell contribution to the `range_rarity` cell aggregate, so the table ranks
which species dominate that budget locally. Viewport and jurisdiction filters
select rows but never change `N_s`. Species without a mapped range have no
value and sort last. When coverage is partial or HydroBASINS geometry is
missing for the species, `N_s` is undercounted and the weighted value is an
upper bound (`range_incomplete`). Point records add only their containing
cell, so species mapped only from points can have very small `N_s` that reflect
mapping method as well as range size. A species is point-only when its retained
source support contains only the point route; any unknown route leaves the flag
unknown, and generations without retained support have no flag. Point-only
species stay unscored by default (`include_point_only=false`); species with an
unknown flag are scored.

On the map, range rarity applies to the gap score only (`gap_rr` above). For
bucket weights, the spatial analysis stage also writes per-cell sums of `1/N_s`
by system and threat/DNA bucket (`rarity_sums_res7`/`res3`), split into `rarity`
and `point_only_rarity`; these are analytical outputs and are not served.

Before recommending real sampling locations, compare rankings across defensible
weight sets and DNA definitions, assess taxonomic coverage effects, and evaluate
against independently chosen conservation/genomics objectives. Agree those
objectives before choosing an “optimal” weight set.

## 12. Boundaries and spatial filters

Boundary geometry is separate from species range geometry. A spatial index
finds all boundary polygons intersected by each H3 cell; edge/corner touches
count. A border cell can belong to several administrative areas. Empty
membership is not an inferred country assignment.

Country scope combines Natural Earth land with matching Marine Regions EEZ
memberships. This is a chosen analysis scope, not a biological range extension
or a resolution of disputed sovereignty. The EEZ selector is hidden to avoid
duplicating country scope, while EEZ remains available for location context.

Municipal/local boundaries use pinned geoBoundaries ADM2 inputs where installed.
The recorded installation has 49,308 areas in 180 available countries, with
coverage gaps and source-specific corrections recorded. ADM2 may mean a county,
district or another second-level unit; it does not consistently mean municipality.
The code-only fallback has 426 areas in Denmark, Germany and Sweden. The roadmap's
former statement that only that preview exists was outdated. Provider-simplified
boundaries are used for filtering, so membership is relative to that source
version and geometry. See [boundary decisions](docs/reference/boundary_filtering.md).

Selections within a framework form a union; different frameworks intersect.
The species table uses coarse memberships and species lists for this spatial
scope. This is **cell-based filtering**, not a new exact range-versus-selected-
boundary intersection. If a cell touches a species range on one side and a
municipality on the other, both memberships can be true without the range
intersecting the municipality. Coarse cells amplify this distinction.

Similarly, a cell can touch two selected frameworks in disjoint parts. Filtering
by both tests cell membership in both, not the existence of a single point in
the intersection of the species range and both boundary geometries. Results
should be described as species associated with selected cells, not confirmed
municipality occurrences. Exact jurisdiction inventories need a separate
geometry-level validation/product.

## 13. Serving, tiles, and colour normalization

The API loads species metadata, coarse lists, inverse species-to-coarse-cell
coverage and boundary memberships from the Parquet serving exports into an
in-process DuckDB store at startup, and computes app statistics from them. No
separate database load exists, so the served relations are exactly the
validated exports. Fine metrics and selected-cell species lists remain separate
partitioned Parquet products. Search reproduces the previous accent-insensitive,
trigram-similarity (threshold 0.3) fallback; the PostgreSQL-to-DuckDB move was
checked for identical responses on 25 benchmark requests (see
[redesign §10](docs/pipeline/redesign.md#10-serving)).

`GLOBAL_SERVING_CONFIG` selects a validated bundle for `just start` / `just dev`.
Its serving exports, map artifacts and optional DNA, phylogenetic,
spatial and membership generations must describe the same snapshot. Startup
clears inherited analysis selections before applying the bundle's explicit
environment; changing configuration requires restarting an existing server.
Relocation uses a separate runtime descriptor and preserves scientific receipts.
The 25 October FAST measurements quoted here describe that historical
frozen-input build; they are not measurements of the rebuilt serving generation.

Fine metrics evaluate predicates once per species, gather those flags by numeric
ID, and reduce within Arrow lists with NumPy. This avoids a full expanded SQL
relationship join while retaining the canonical metric definitions. Input is
batched at 16,384 cells with a 250,000-relationship target; an individual cell is
not split. Output buffers are bounded. Missing metadata maps to zero flags in
the reducer, but publication reconciliation must reject the resulting missing
relationships rather than silently publish reduced totals.

The default `just data-tiles` export prepares coarse PMTiles and pinned fine
aggregate/raw-list partitions for dynamic fine delivery, with metadata and
`serving.json` under `GLOBAL_PREVIEW_ROOT/tiles/current/`. The optional
`just data-tiles --static-fine` export builds a full coarse/fine archive separately
under `GLOBAL_PREVIEW_ROOT/tiles/static/current/`, preserving the dynamic bundle.
The static archive does not supply managed dynamic startup/SQL-loading configuration.

The coarse map uses a compact Arrow snapshot. PMTiles features carry cell ID,
resolution, compact metric names, system prefixes, and delimiter-encoded
boundary memberships. Managed static tiles encode zero metric counts by absent
properties, with `sparse-zero-v1` and default zero declared in map metadata. Null
metric inputs are rejected; missing scientific evidence retains its upstream
meaning. Dense diagnostic features remain available. The managed compiler uses
bounded GeoJSON sequences or ordered partitioned FlatGeobuf inputs, without
materializing a global GeoJSON file. Coarse and fine zoom groups compile separately
and are joined after validation. It disables feature and
tile-size limits and preserves input order; it does not promise pixel-perfect
source geometry at every zoom. Tile geometry is a display representation, not
the authoritative pair relation. Build zoom ranges are 0–6 for coarse
features and 8–12 for optional static fine features; frontend transition behavior
is a separate rendering concern.

Within optional static export, the default caches separately compiled resolution
groups and joins them into the final archive. Optional base-cell shards provide finer checkpoint reuse
at the cost of extra storage; both static modes require the final join.
`just data-tiles --static-fine --checkpoint-shards` selects those shards;
`--checkpoint-shards` alone does not select static export. Feature streaming
can be limited by Python boundary/feature work, database reads, or compiler
backpressure. Aggregate counts alone cannot identify the bottleneck.

A rendered aggregate is not a complete species list. Exact selected-cell
results require the matching raw fine list partition; missing partitions must
not be interpreted as an empty biological community. Generated products must
refer to the same prepared source generation.

### Display domains

Colour normalization does not change the stored biological membership or
priority formula. Metadata records global and boundary-specific score domains,
including per-species normalized domains at default weights. Within a framework,
selected domains are unioned; across frameworks the implementation uses the
smallest union maximum. Missing or invalid required metadata raises an error.

The frontend can instead derive domains from rendered coarse cells, committed
dynamic fine cells, or collected static tile values. Therefore displayed
colours may depend on resolution, selected scope, current weights, and loaded
cells. A local colour is not an absolute cross-region priority rank, and the
intersection of precomputed domain ceilings is not necessarily the exact
extrema of the geometrical intersection. The numeric score and domain should
accompany comparative figures.

## 14. Field lineage and intentional information reduction

The pipeline preserves the selected species/cell relation through its aggregation
and joins. It does **not** preserve all source fields in every serving artifact.
The following inventory identifies current important dispositions. It is a
reviewed field-group map, not the missing automated column-by-column audit of
every upstream release.

| Source field/group | Transformation and retained location | Serving loss or interpretation |
| --- | --- | --- |
| Polygon `id_no` | IUCN SIS key in pairs, lists, row audit | Source-specific identity preserved; legacy serving alias remains |
| Polygon `presence`, `origin`, `seasonal` | Selection plus raw values in row audit | Not retained as independent dimensions in cell lists/metrics |
| Archive, layer, source FID | Row audit tied to source receipt | Pair union does not retain which individual row supplied every membership |
| Original geometry and remaining polygon attributes | Original registered archives; selected geometry diagnostics in row audit | Full geometry/attributes are not copied into every pair or served cell |
| Repair validity and relative area delta | Row audit | Does not contain a complete per-repair biological impact measurement |
| Simplification method, rejection reasons, coordinate counts, budget | Row/benchmark audit | API metrics do not carry per-species boundary uncertainty |
| Point `id_no`, `dec_lat`, `dec_long` | Vectorized containing-cell pair; source bytes and per-member decision summaries retained | Coordinates and observation multiplicity are not served after pair union; no buffer or effort correction |
| Point `presence`, `origin`, `seasonal` | Row selection and per-member decision summaries | Raw values are not independent list/metric dimensions |
| Relationship `hybas_id`, `id_no` | Distinct basin/species table, then join to cached basin cells | Final lists do not identify which basin or evidence type supplied membership |
| HydroBASINS `HYBAS_ID` and polygon | Referenced-FID geometry read, basin-cell index and per-basin geometry audit | Non-key basin attributes and hydrological topology are not served |
| IUCN taxonomy IDs, names, ranks, authority | Matching tables/crosswalk; subset in species dimension | Full taxonomic lineage is not exposed in each serving record |
| Taxonomy `infraType`, `infraName`, `infraAuthority`, `subpopulationName`, `taxonomicNotes` | Present in registered taxonomy source | Not retained as separate matching/serving dimensions by the current matcher |
| Assessment ID, category, year, date, scope | Crosswalk; ID/category reach species dimension | Dates/scopes are not separate metric dimensions |
| Assessment systems | Split and normalize into species-system relation | Unrecognized values not classified; no geographic habitat masking |
| Population trends, threats, habitats, elevation and other unused assessment columns | Remain in original source if supplied | No current score or serving dimension inferred from them |
| Assessment `redlistCriteria`, `criteriaVersion`, `language`, `rationale`, `population`, `range`, `useTrade`, `conservationActions`, `realm`, `yearLastSeen`, `possiblyExtinct`, `possiblyExtinctInTheWild` | Present in registered assessments | Not independent current metric/score inputs; `possiblyExtinct` is distinct from a polygon's Presence code |
| GoaT species TaxID, names and lineages | Matching, trait join, and lineage-qualified representation lookup; candidate family/genus names must resolve to one TaxID at that rank in the registered NCBI taxdump | Coverage joins use normalized lineage names after rank/identity validation; they do not transfer traits from higher-rank records |
| `sample_acquired`, `in_progress`, `assembly_level`, `busco_completeness`, `ebp_standard_criteria` | Reduced to representation/quality flags | Different evidence stages collapse; detailed values not served |
| `resampling_required`, `sequencing_status` | Read by trait builder; resampling marker retained as `goat_resampling_required` | Do not yet alter the qualifying-evidence predicate or score |
| `bioproject`, `insdc_submitted`, `published`, `sample_available`, `sample_collected`, `sequencing_status_ebp`, `other_priority`, `family_representative` | Acquired; some read by matcher | Not incorporated into the present priority formula |
| Extra nine registered GoaT columns listed in section 3 | Retained in existing registered TSV and emitted by the downloader | Not used in the current score |
| GoaT per-field origin/inference/evidence objects | Values remain ordinary TSV columns; all non-value keys are serialized in `field_provenance_json` | Preserved generically for audit; not yet interpreted by scoring |
| Crosswalk confidence, candidates, concept relation and safety flag | Crosswalk and unresolved queue | Most evidence is not carried to ordinary map features |
| GBIF identifier | Exact bridge or unique canonical-name enrichment | Not used to merge IUCN range identities |
| EDGE group/rank | Group selected by rank ordering | Group label only; numeric EDGE evidence not a score input |
| Boundary IDs, names, parent codes, licences, represented dates | Geometry/catalogues/coverage reports | Maps carry compact IDs, not every source attribute |
| Species-level flags and category | 164 system-specific metric counts | Exact reweighting supported; species identity requires list product |

Thus “lossless” is meaningful only with an object and transformation specified:
lossless deduplication of a set, lossless relationship preservation through a
join, or preservation of original source bytes. It is false as a blanket claim
that the serving application uses every source field or retains seasonal and
row-level provenance in aggregated lists.

## 15. Resources and parallel execution

Python orchestrates native GDAL/Arrow reads, GEOS geometry operations, h3ronpy's
Rust-backed conversion, DuckDB queries and Tippecanoe compilation. Much heavy
work is already native; replacing orchestration with Rust alone does not remove
geometry complexity, data volume or disk contention.

The shared worker default is approximately:

```text
max(1, min(8, logical_CPU_count,
           floor(total_RAM / 4 GiB), floor(available_RAM / 2 GiB)))
```

Stage CLI overrides take precedence, followed by an explicit shared CLI worker
count, stage environment settings, the shared environment setting, and automatic
selection. Metric/helper threads default to one to avoid multiplying nested
thread pools. Memory limits are per process and do not cap all Arrow, NumPy,
GEOS or compiler allocations.

Range and referenced-basin geometry processes and per-geometry tile helpers share a semaphore budget. A caller
holds one slot and may use spare slots for independent tile work. Larger tile
jobs use a bounded thread executor; small jobs stay serial. Source validation,
simplification, coordination, and final per-polygon deduplication can remain
serial. Eight configured workers do not guarantee eight busy cores at every
moment. The one-core snapshot of a final large polygon could reflect serial
work or the former per-polygon scheduling behavior, rather than a process-count
measurement error.

A full large polygon's output cell array is still materialized. Point CSVs are
streamed and converted in native vector batches. Large HydroBASINS relationship
tables are streamed to Parquet, deduplicated out of core, and joined without a
Python species/basin expansion; the basin-cell index is shared across all 14
tables. Bounded batches and queues do not make memory constant with respect to
one enormous geometry. DuckDB spill, scratch storage, retained generations, and
writer buffers must also be included in resource planning.

The matrix stages also take a memory budget (`--stage-memory`, for example
`3GB`). Each work unit has an estimated peak (a worker baseline plus measured
bytes per entry of its largest work unit), and the scheduler starts a unit only
while the estimates of the units in flight fit the budget, so `--workers` is a
ceiling that large base cells lower. Results still return in task order, so
outputs do not depend on the budget. The estimates are physical footprints
(macOS `phys_footprint`), not RSS, which understates memory once pages are
compressed: base cell 69, whose largest unit holds 22 million entries, peaks
at 1.3 GB to assemble and 1.4 GB to score.

## 16. Provenance, interruption, and publication

Managed stages record source checksums, profile identity, relevant code and
library fingerprints, schemas and output checksums. Fingerprints are based on
the files each stage explicitly lists; developers must update those dependency
lists when adding result-affecting code. A dirty working tree or a passing
receipt alone is not a scientific approval.

Completed covers, matrix units and list/metric partitions can be reused after
their keys match. Unfinished archives may restart. A readable Parquet file is not
sufficient evidence of compatibility. Changes to trait metadata invalidate
metric receipts even if spatial memberships are unchanged. Changing row policy,
geometry code or source inputs invalidates affected spatial products.

The list export reconciles matrix entries, duplicates and lists, then writes
`serving/current` with a receipt; a stage is current only when its receipt
matches its key. Tile outputs and metadata are recorded the same way. The last valid result
is preserved on managed failures. Publication of a local generation is separate
from updating a running database or publicly deploying restricted data.

Every registered source states a licence class in `config/data_sources.toml`
(`open`, `noncommercial` or `restricted`) beside its licence text. Graph records
carry the most restrictive class of their inputs; an input with no class stays
unknown and is never treated as open. `ark publish-check` refuses any output
whose class does not allow the target unless a `permission` decision names that
exact output (stage and content hash) and target. The classes are a
conservative engineering control for DATA_POLICY.md, not a legal reading of it.
GBIF's per-record licences are not yet tracked.

Reviewed choices are recorded as decisions in `config/decisions/` (format in
`ark_pipeline/decisions.py`): scope, outcome, reviewer, date, rationale,
evidence and what they supersede. A large machine-made set, such as the
reviewed ecosystem evidence, stays a separate file named by its sha256.

`data-status` is intentionally cheaper than a complete checksum scan and can
report `present-unverified`. A source can be present without being current,
validated, authorized for redistribution, or scientifically suitable.

Fine aggregate receipt checks, explicit prepared-input records, and source-root
pinning reduce mixed-generation mistakes. Legacy serving roots and manually
supplied packs remain compatibility paths; their existence must not be mistaken
for proof that the current corrected pipeline produced them.

## 17. Benchmarks and estimated completion times

The benchmark uses a deterministic 1,000-polygon fixture stratified by
logarithmic bounding-box area, then applies the selected row policy. The saved
v3 run admitted 997 of those rows. A forced extreme is a stress case and must
not be used as an unbiased representative of its entire size band.

The fixture was originally sampled under v2. Reweighting against a v3 census
does not supply missing geometries from the v3-only population. The historical
row-policy audit found 1,856 v3-only rows; a v3-native sample is still needed.
Within-band means and population weights estimate work; bootstrap intervals
address sampled-polygon uncertainty, not all storage, concurrency or hardware
uncertainty. An assumed 80% worker efficiency is a planning assumption.

The benchmark harness measures polygon source I/O/census, full reference
matching, sample polygon pairs, lists, boundaries, metadata, coarse/fine metrics,
spatial range/stewardship analytics, reconciliation and actual tile compilation.
It does not yet sample point CSV
conversion, HydroBASINS relationship normalization, basin coverage, or the
basin/species join. Production dashboards therefore show measured work for
those phases but do not claim that the polygon-only ETA prior predicts them. A
small polygon sample can cover nearly all global fine cells, so later stages are
not necessarily small. The interrupted September run's tile stage cannot
establish a completed total or a full tile speedup.

When saved full-run timings are available, a separate full-build estimate
combines them with fresh benchmark measurements and projections, including
analytical stages. It identifies reused outputs, reconstructed timings and
coverage/resource differences; restore and retention are separate cloud
overheads. This mixed estimate is not a measured fresh end-to-end runtime.
Preparation records command outcomes, progress, logs and five-second resource
samples in every terminal mode; `--ui plain` changes presentation only. Historical
25 October progress events do not supply a continuous resource series.

The dashboard distinguishes whole-stage work from a query, polygon, partition
or compiler phase. Run remaining/finish time requires estimates for every
unfinished stage; a known subtotal is not a complete run estimate. Active-job
elapsed time and local progress constrain straggler estimates. Unknown phases
remain unknown; uneven tile costs make live ETA uncertain.

Prior selection currently checks a passed benchmark plus matching source and
spatial-profile hashes. Full code/hardware compatibility of a prior timing
model is a separate concern from output receipt correctness and must be reviewed
when algorithms change. Source/profile agreement alone does not guarantee
transferable performance after the antimeridian or concurrency changes.

Recorded performance examples are in the [performance index](docs/README.md#performance-evidence).
The extreme polygon took 740.76 s in the original run, 369.32 s with shared tile
parallelism before the transform fix, and 187.56 s with the corrected transform
and successful topology-preserving simplification. Only the parallelism-only
comparison preserved the original 69,370,937-cell array exactly; the corrected
run produced 69,313,101 cells. The 187.56 s result is a single-case timing, not
a global throughput forecast or a fresh unsimplified error calibration.

## 18. Validation and scientific acceptance

### Engineering checks

The supported tests exercise row-policy precedence, touch semantics, holes,
antimeridian handling, component retention, source receipt reuse, archive
reconciliation, list deduplication across batches, parent membership, identity
preservation, placeholder metadata, native-versus-SQL metric equality, metadata
invalidation, boundary membership, and interrupted output publication.
Frontend tests exercise boundary catalogue behavior and colour-domain rules.
The dated test outcomes and limitations are in the
[assumption audit](docs/reference/roadmap_assumption_audit.md#verification-performed).

Passing these tests means the selected fixtures behave as asserted. Some tests
assert current policy choices; a pass cannot turn those choices into scientific
evidence. Count reconciliation also
cannot detect every wrong-but-present taxonomic match or misplaced range.

### Required scientific review and acceptance evidence

1. **Define the use case.** Decide whether the product answers potential range
   richness, sampling coordination, completed-genome gaps, or conservation
   intervention priority. Do not use one label for all four.
2. **Audit source coverage and field lineage.** Enumerate actual source columns,
   row counts, exclusions, missing values, assessment scopes and source dates.
   Account explicitly for polygons, points, basins, birds, and sources acquired
   but unused. Compare point and basin source coverage by taxonomic/geographic group.
3. **Validate taxonomic transfer.** Independently review a stratified sample of
   accepted, ambiguous and unmatched records, including homonyms and split/lump
   concepts. Report precision separately from coverage by taxonomic group.
4. **Specify DNA evidence.** Review project-stage meanings, quality
   requirements, inference provenance, resampling, and the
   universe used for genus/family representation. Quantify affected species and
   changes to cell rankings before revising the defaults.
5. **Calibrate geometry processing.** Use the corrected unsimplified kernel with
   the same row policy as reference. Cover small islands, narrow corridors,
   holes, disconnected pieces, poles/date lines and large global geometries.
   Report per-geometry omitted/added cells, relative rates, local displacement,
   zero-coverage failures and repair effects, as well as global totals.
   A first stratified per-geometry calibration and a membership-rule comparison
   are reported in [§7](#membership-rule-and-simplification-sensitivity).
   Local displacement, repair effects and named edge cases remain open.
6. **Set acceptance limits in advance.** No new numerical omission/addition
   thresholds are invented here. A conservation/GIS reviewer must agree limits
   appropriate to the intended scale, including treatment of small populations.
7. **Evaluate score sensitivity.** Measure rank stability under weights, evidence
   definitions, missingness treatment, spatial resolution and raw-versus-per-
   species normalization. Prefer independent conservation objectives to merely
   demonstrating that a preferred map is reproduced.
8. **Validate the deployment generation.** Run an authorized full build through
   tiles and serving, prove matching generations, measure resource use, and
   separately confirm the public synthetic-profile workflow.

Biological review should preserve source originals and distinguish deterministic
representation fixes from changes to the biological claim. A technically valid
repair can still be inappropriate; total area alone is not enough. Decisions
about removing an isolated component or filling a hole need local evidence or
an explicitly accepted approximation policy.

## 19. Reproduction and maintenance

Use UV for Python environments and Bun for JavaScript tooling. The installed
versions inspected for this review were Python 3.13, H3 4.4.2, h3ronpy 0.22.0,
Shapely 2.1.2, pyogrio 0.12.1, DuckDB 1.5.3, Arrow 24.0.0, and NumPy 2.4.6.
`uv.lock` and the frontend Bun lock capture package resolution; receipts also
need the actual native/dependency versions used by each run. GDAL/GEOS and the
external tile compiler matter to reproducibility beyond a Python package name.

From the repository root:

```bash
# Read-only planning and source readiness; requires the configured data disk.
just data-build --dry-run
just data-status --json
just spatial-doctor

# Explicit row-policy audit on authorized sources.
uv run python -m ark_pipeline.cli.spatial_audit --data-root /path/to/authorized-data

# Current end-to-end benchmark; expensive and writes an isolated run.
just data-benchmark --workers 4

# Focused implementation checks used in this review.
uv run python -m unittest tests.test_antimeridian_unwrap tests.test_spatial_pipeline tests.test_covers tests.test_matrix tests.test_pair_aggregation tests.test_global_build tests.test_serving_metrics tests.test_refresh_crosswalk tests.test_global_metadata tests.test_global_adm2 tests.test_tile_export -q
bun test frontend/tests/mapDomains.test.ts frontend/tests/boundaryCatalogues.test.ts
```

For a same-policy unsimplified calibration, copy the v3 profile into an explicitly
identified reference configuration, set decision simplification to zero, and
retain the v3 row codes. Record both profile digests. Merely switching to v2
would confound geometry approximation with different eligibility rules.

The read-only metadata audit can be reproduced with
`uv run python -m scripts.audit_methodology --root /path/to/authorized-data --crosswalk /path/to/crosswalk/iucn_goat_crosswalk.parquet --output /path/to/local-audit`.
It checks source hashes, the crosswalk's source agreement and, when present,
the crosswalk/summary receipt. The inspected run's full report is saved locally
at `data/validation/methodology/2026-09-03/methodology-audit.json` and its main
results and hashes are recorded in the assumption audit. This command does not
perform a new taxonomic match, genome-quality certification, or spatial rebuild.

When changing a scientific or result-affecting implementation decision, update
this document and its assumption audit, the relevant configuration/fingerprints,
validation evidence, and affected roadmap entry. Preserve old results as dated
history. Do not edit old receipts to make new code appear compatible, and do not
mark a scientific review complete merely because an implementation test passes.


### Serving profiles and unavailable fine evidence

Whole-map resident/passage selection scopes SQL and map artifacts together;
[coverage profiles](docs/pipeline/coverage_profiles.md) documents preparation,
registration and validation limits. The default accepted seasons and scoring
weights remain unchanged. A separately built passage dataset accepts season 4
throughout spatial membership and aggregation. The optional species-range
supplement instead uses direct unsimplified resolution-3 any-touch passage
coverage, joined through explicit SIS metadata, and never changes map scores.

Unavailable raw fine lists return an explicit availability flag with null
statistics. Available partitions without the requested cell return an empty
result. Aggregate fine map scores remain available independently. Optional
metadata fields identify unresolved spatial-only records and historical
assessments without transferring source categories into scoring. Mutable static
archives carry a representation version independent of tile schema, reject
stale version URLs, and require ETag revalidation for full and range responses.

## Optional dated-tree research

A separate optional [dated-tree mammal prototype](docs/pipeline/09_edge_prototype.md)
now computes ED and original EDGE (`ln(1 + ED) + GE ln(2)`), plus ED2/GE2/EDGE2
components using the pinned Duke reference engine. It operates on the complete
released mammal crown before joining reviewed IUCN assessments, reports every
join failure, and compares scores with the published mammal supplement. Both
scoring entry points require the canonical NCBI concept to be present at species
rank in the registered current nodes snapshot before assigning assessment risk
or attempting current-name rescue. Rejected tips retain unjoined pooled risk.
Its 256 seeded risk draws use one median tree, so the reported intervals omit
phylogenetic uncertainty. Output status is `prototype_unvalidated`; these
descriptive artifacts are separate from the species dimension and supply no
map score weights. The guide describes provenance and limitations.

The follow-up `just edge-validate` adds conservative exact NCBI-name bridges
with agreeing genus/family, no conflicting identifier and unique assignments.
It compares configured median/sample trees using identical per-species uniform risk
draws, audits extra nonmammalian environmental samples and keeps the full
retained mammal universe for branch sharing. It reports pilot rank ranges,
top-100 frequencies and published terminal-branch discrepancies. These small
convenience samples do not establish official EDGE2 lists or full-ensemble
confidence. The two median trees differ in topology, and the current date
cache postdates the release; interpolation-method effects and release-specific
date provenance remain unresolved.

### Extinction-status precedence for dated-tree calculations

**Verified IUCN species assessments overrule OTT/tree extinction flags.**
For an identified species with a verified global assessment, use its registered
IUCN category for conservation status and extinction classification. An OTT
`extinct` or `extinct_inherited` flag cannot turn an IUCN EN, LC or other non-EX
assessment into EX, exclude an otherwise valid scored leaf, or erase its DNA
evidence. EX is classified extinct; EW remains a separate category. Possibly
extinct assessment flags are retained without silently converting CR to EX.
For DD, the effective flag means "not classified EX", not proof of living
individuals. Missing/NE assessments remain unresolved and do not assert an
IUCN status override.

The calculation records the original OTT flags, IUCN SIS/assessment IDs and
category, `effective_extinct`, `extinction_status_source`, conflict and override
flags. Raw source files are preserved. Overrides resolve status only: unique
species identity, genomic-transfer permissions, DNA-quality rules and dated
branch availability retain their existing checks. A species whose dated leaf
is missing remains unscored for branch-based metrics; the explicit reason is
`iucn_status_override_tree_leaf_missing`, rather than an exclusion as extinct.
No branch length is inferred merely from its IUCN category.

Historical research artifacts remain local; rebuilt outputs carry their own source and code receipts.

## Exploratory serving notebooks

The three original [serving notebooks](notebooks/README.md) are descriptive investigations,
not production replacements. They preserve the default threat/DNA ladder and
check executable SQL against production predicates, including NULL and
contradictory evidence states. A configured input identity hashes consumed
files, including the crosswalk; it is not proof of compatible source releases.

Range analysis uses coarse mapped extent, excludes unknown DNA observations
from representation-rate denominators, and reports family-clustered logistic
associations. Logit coefficients are converted with `exp(beta)`; conditional
mapping and representation odds ratios are separate, never an asserted joint
population bias. Assessment-cohort coverage is a cross-section, not a time series
of sequencing progress. Species-level flags use the website evidence rule and
must not be relabelled completed reference genomes.

Score exploration checks range-rarity conservation against one weight per
listed species and independently checks declared range lengths. Country shares
use overlapping country-scope contact cells (nonempty `admin0`), including
possible EEZ-only contacts; this is not a terrestrial mask. Ecoregion fractions
keep country-contacted species with zero coverage and intersect the numerator
with that same country-contact denominator. Ecoregions are not protected areas.
Moran permutations use the same
zero-based adjacency and normalization as observed values. Rank comparisons
keep zero-score cells in a consistent selected universe; constant correlations
are undefined. Parent aggregation repeats child budgets rather than rebuilding
deduplicated parent-species membership. Fixtures validate these code contracts,
not global coverage, biological accuracy, causal inference or data-release rights.

### Hotspot robustness, first pass

`hotspot_robustness.py` scores every resolution-3 cell under a factorial grid of
288 specifications: Data-Deficient weight (0, 1, 2, 4), six DNA measures (default
ladder, exact-species, flat, and the three gap levels: stored only, marginal upper
bound, fair-share upper bound), range rarity on/off, taxonomy transfer (all, safe
transfer only, matched only) and assessment window (all or since 2015). Gap measures replace
`dna_weight` with Myr and keep the threat weight, so they are comparisons of
ranking shape, not a new default. `robustness(c)` is the share of the 144
rarity-off specifications under which a cell stays in the top 5%.

Measured on the 25 October snapshot:

- Of 2,020 baseline top-5% cells, 1,477 (73%) are core (≥ 95% of specifications)
  and 153 (8%) are fragile (< 50%). 139 cells outside the baseline top 5% enter
  it under at least half the specifications; 2,769 cells are top-5% at least once.
- Without rarity, rank order is stable (mean Spearman 0.93–0.95 against baseline
  for every DNA measure). The extreme tail is less stable: mean top-1% Jaccard
  is 0.84 for the default ladder, 0.78 for the gap upper bound, 0.67 for fair
  share and 0.58 for stored gaps only.
- Range rarity is the largest lever: switched on, mean top-5% overlap with the
  baseline falls to 0.22. It answers a different question and should be shown
  as a separate surface rather than a sensitivity of the default.
- Stored-only gaps make the top 1% depend on which species happen to have a
  safe identity; the upper bound recovers most of the baseline tail (top-1%
  overlap 0.82 versus 0.61). Missing evidence behaves like zero evidence when
  withheld species are dropped, which is why the bounds exist.
- Fair share moves hotspots away from species-rich clades with shared stems
  and toward isolated lineages: top-5% cell contacts fall for Colombia (29 → 8),
  Mexico (22 → 4), Ecuador, Peru and Brazil and rise for Australia (209 → 266),
  India, China, Indonesia and Senegal (0 → 12).
- Summed EDGE2 per cell agrees with the baseline about as well as plain
  threatened-species counts do (top-5% Jaccard 0.80 versus 0.78). Both cell
  surfaces are dominated by richness.

These describe the consumed snapshot and listed specifications. Geometry rules,
crosswalk match quality and per-class scoring are not yet in the grid. A cell
that is core here is robust to these choices, not validated against an
independent conservation objective.


### Optional headless analytical generations

The optional implementation in `builders/phylogenetic.py` and
`phylogenetic_scenarios.py` retains a complete mammalian gap crown or the entire
released global tree in compact parent/length/tip arrays. A postorder coverage pass and a parent-first uncovered
length pass calculate rooted marginal PD without a distance matrix. Nearest-tip
distances are optional independent diagnostics. Original EDGE/EDGE2 components
remain distinct from threat-weighted DNA gaps; EDGE risk summaries do not
represent full tree/date uncertainty or replace the bucket-based map priority.

`dna_evidence.py` versions the exact website predicate separately from any
recorded assembly and a taxon-level assembly/BUSCO proxy. Unknown observations,
unsafe identities, nonqualifying records and valid zero gaps have distinct
states. Resampling does not erase existing assembly evidence. Scenario-specific
withholding is recomputed from unresolved positive relative records. Filtering
candidates never filters the represented relative baseline.

Direct archive reduction now retains polygon, point and HydroBASINS support in
separate OR-mask sidecars. A duplicate route adds support, not another species.
Coarse sidecars union each coarse/species pair first. Source fractions can
overlap and are not confidence estimates. Global range counts and mapped H3-cell
areas are separate analytical outputs with explicit completeness; stewardship
uses touched-cell jurisdiction memberships and may overlap. These are mapped
distributions, not measured occupancy or exact administrative intersections.
The optional rarity budget sums fine contributions to coarse cells, whereas
optional marginal-opportunity aggregates count distinct coarse species once.

Assessment trend/date/scope/threat fields are descriptive exact-ID attributes
when present in the registered assessment input. Their source hash is retained;
unavailable fields stay null. Optional species/detail endpoints and SQL exports
carry these fields without expanding base PMTiles, Arrow or fine metric arrays.
See the [implementation guide](docs/pipeline/11_scoring_implementation.md).

Cloud fast-path verification and same-input mammal arithmetic agreement do not
settle spatial simplification error, tree acceptance or global scientific
completeness. The final correct-path run requires explicit authorization.

The optional stewardship producer streams distinct mapped res7 cells and reuses
`BoundaryBatchIndex` and the canonical antimeridian/polar H3 geometry used by
tiles. Country-scope includes its configured offshore contacts; EEZ is a separate
framework. A cell can belong to several jurisdictions. It does not divide a
cell's area among overlapping boundaries or rasterize a new scientific range.
Canonical serving-list parts are validated for disjoint base cells, strictly
ordered cells and unique ordered species before analytics skip redundant SQL
`DISTINCT`. Arbitrary or overlapping list inputs retain deduplication. Reordered
floating-point area sums can differ at machine precision.
Ordinary cell polygons use the same H3 boundary coordinates in bounded native
geometry batches; dateline/polar cells retain the shared clipping path. Parallel
jurisdiction batches are written in input order under the spatial worker budget.
For canonical memberships, cell areas and jurisdiction tags are joined before
species-list expansion, and global range metadata is joined after local
species/jurisdiction reduction. This changes the execution plan, not the range
denominator, overlap policy or area-fraction formula.

Historical mammal baseline review retains its original flag calculation and
review guard. Additional nonqualifying identity bridges are applied only after
that historical review passes; they cannot overwrite a reviewed/direct tip.
They permit later DNA rules to evaluate the relative's retained evidence without
changing the original website-positive baseline or granting genomic permission
from a tree-only match.

The expanded candidate explicitly selects the complete released global root
`cellular_organisms_ott93302`, stem excluded, Myr. Connecting branches remain;
these values differ from independently rooted mammal/class crowns. All
2,294,776 released leaf occurrences are retained, including six occurrences
of three ambiguous labels. Stable internal occurrence suffixes preserve them
without granting automatic identity to repeated source labels. Unresolved
assessments remain null and counted.

The compact global ED/EDGE path uses the pinned risk distributions, stable
tip-name draw order and verified-IUCN extinction policy of the reference engine.
Depth-group array passes avoid millions of Python node objects and keep risk
draws only for assessed output tips. ED reconciles with retained-tree PD.
Small-tree component checks establish arithmetic, not global tree-date
reliability, biological completeness or scientific acceptance.

Repair sensitivity is independent of simplification. A valid `buffer(0)`
alternative is a sensitivity comparison, not an authoritative unrepaired
reference or a new repair policy. Production zero-area and excessive area-change
rejections stay in force. FAST simplified/unsimplified comparisons alone do not
establish exact-contact error. The §7 sensitivity study measured FAST against
exact unsimplified any-touch directly. FAST matched correct mode on that sample.
