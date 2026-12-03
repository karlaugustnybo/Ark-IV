# Pipeline code map

Use the stable `just` commands from the repository root. Direct Python commands
use `uv run python -m ark_pipeline.cli.<module>` or
`uv run python -m ark_pipeline.builders.<module>`.

Modules use descriptive names, not execution-order numbers: stages can be
resumed independently and some have multiple callers. The sequence below is
the normal full-build order; implementation files are grouped by responsibility.

## 01 — Acquire sources

`sources/` holds one adapter per kind of source (manual checklist, URL
download, crawler command, GoaT API) behind the contract in
`sources/contract.py`, and `sources/versions.py` keeps every acquired version
in `acquisition/snapshots/<source>/<release>--<sha12>/` plus an append-only
source index in the store. `ark sources checklist|register|acquire|update|status|pull|adopt`
(`cli/sources.py`) drives them; see
[the sources plan](../docs/pipeline/redesign_sources.md).

`ark sources update` acquires every stale automatic source in a profile and
registers a manual download a person placed in
`acquisition/incoming/<source>/<release>/` once it validates and the run is
authorized. Anything left for a person goes to `acquisition/action-required.json`
and the command exits 2. `cli/sources_acquire.py` keeps the shared manifest,
validation and download helpers plus `doctor`, which rechecks the selected files.
`sources_download_adm2` and `sources_download_iucn` are provider helpers.

`sources_fetch_iucn_details` retrieves queued exact-ID evidence into private
outputs; retrieval never merges taxonomic identities.

Commands: `just sources-update`, `just sources-status` (read-only staleness per
source, `--profile NAME` for a profile), `just data-status` (stage readiness).

COL XR is an ordinary pinned source (`ark sources acquire col-xr`).
`cli/taxonomy_review.py` consumes a bounded matcher review queue and compares
COL XR with legacy GBIF name concepts. Reports retain separate ID namespaces and
never authorize crosswalk acceptance or trait transfer. `sources-status --profile
taxonomy-review` and `--profile phylogenetic` cover the optional taxonomy packs.

## 02 — Resolve taxonomy

`cli/crosswalk_refresh.py` selects validated snapshots and publishes a reusable
crosswalk. `cli/crosswalk_match.py` implements the IUCN–GoaT matching rules.

When `screened-crosswalk` is registered, refresh installs/reuses that immutable
source pack at `derived/iucn-goat-crosswalk/current`. All contributing source
versions and checksums must match; stale screened products stop the build without
falling back to matching-only output. Serving preparation and the direct serving
recipes default to this managed path. Register a newly screened investigation with
`uv run python -m ark_pipeline.cli.screened_crosswalk --root /private/data-root
--investigation /private/investigation --release REVIEWED-RELEASE`. The command
checks the original receipts and source content before registering a private copy.
Its source files follow the normal acquisition manifest into private cloud staging.

These run automatically during `just data-build` and `just data-update`.

Private crosswalk investigations have separate opt-in entry points:

- `cli/crosswalk_catalogue.py` reconciles the registered IUCN catalogue and
  tabular export into an isolated union with per-SIS scope/lineage reasons.
  `--taxon-evidence` can supply completed exact-SIS retrievals from
  `sources_fetch_iucn_details`; release, rank, name and assessment must agree.
- `cli/sources_fetch_goat_provenance.py` retrieves resumable raw-record batches
  for a JSON array of GoaT IDs. Search summaries omit this identity evidence.
  `crosswalk_match` and `crosswalk_refresh` accept its versioned output through
  `--goat-provenance-json`; stale snapshot supplements are rejected.
- `cli/crosswalk_evidence.py` audits every supplied crosswalk row against pinned
  COL XR, legacy GBIF, explicit OTT identifiers and dated-tree tips. Its separate
  `screened_crosswalk.parquet` withholds transfers on COL concept conflicts;
  matching names or a tree link cannot grant transfer permission.
  Pass the prepared catalogue's `--scope /private/output/scope.json` to withhold
  transfers for old-only SIS IDs until their catalogue absence is reconciled.

All three require explicit private output paths. They do not update serving
artifacts or databases. The catalogue-prepared CSVs can be supplied directly to
`crosswalk_match`; old-only IDs and missing current lineage stay explicit.

## 03 — Cover spatial sources and aggregate species

| Module | Responsibility |
| --- | --- |
| `covers/rows.py` | Read registered ranges, points and basin tables into cover rows, with exclusions and missing relationships |
| `covers/build.py` | Cover each source concept once (one IUCN species, one basin) into keyed packs; reuse unchanged units |
| `covers/assemble.py` | Assemble the incidence matrix `A` from the packs and basin relationships |
| `matrix/lists.py` | Export `A` as the membership generation the serving builders read |
| `cli/spatial_sources.py` | Source inspection, `doctor`, geometry workers and HydroBASINS record selection |
| `cli/spatial_audit.py` | Audit the selected spatial row policy |
| `cli/spatial_validate.py` | Validate H3 input contracts |
| `spatial/coverage.py` | Production range/HydroBASINS polygon-to-H3 coverage kernel and profiles |
| `aggregation/pairs.py`, `aggregation/species_lists.py` | Sorted-list reduction and the species-list contract that `matrix/lists.py` publishes |

These stages run inside `ark build production`. Commands: `just spatial-doctor`,
`just validate-h3`.

## 04 — Build serving artifacts

`cli/serving_prepare.py` orchestrates preparation. From sources it runs one
graph, `ark build production` (`graph/production.py`): covers, the matrix, its
list export, then the builders below as keyed stages, so an interrupted build
resumes at the first unfinished stage. `cli/serving_metadata.py`
resolves registered metadata inputs. `cli/boundaries_prepare.py` installs ADM2
catalogues. The builders are named after their outputs:

| Builder | Output |
| --- | --- |
| `species_metadata.py` | Normalized species and ecosystem metadata |
| `spatial_metadata.py` | Exact-ID labels and affirmative systems from registered spatial rows |
| `iucn_metadata.py` | Release-pinned assessment enrichment and private reviewed ecosystem evidence |
| `source_database.py` | Normalized DuckDB source database |
| `coarse_cache.py` | Coarse-map snapshot, exports and score domains |
| `fine_metrics.py` | Resolution-7 aggregate partitions and compatibility exports |
| `administrative_boundaries.py` | Natural Earth administrative catalogues |
| `boundary_frameworks.py` | Additional boundary-framework assets |

`aggregation/metrics.py` provides native metric reduction. `spatial/boundaries.py`
provides jurisdiction membership; `spatial/paths.py` resolves boundary assets.

`cli/iucn_reconcile_stage.py` shares automatic/cache-only/off intake and
reconciliation; `cli/reconcile_species_metadata.py` repairs a separate species
dimension without rebuilding spatial membership or serving outputs.

Commands: `just data-prepare`, `just data-boundaries`, `just data-build`.

Range counts/areas, jurisdiction memberships and requested stewardship/rarity
outputs are graph stages: `matrix/zones.py` builds the zone matrices and
`matrix/analytics.py` computes them from `A`. `builders/spatial_analytics.py`
keeps the SQL implementation as the reference the tests compare against.
`cli/phylogenetic_prepare.py` publishes receipt-checked mammal evidence, ED/EDGE and
default DNA gaps. `cli/analytical_prepare.py` publishes separate coarse/fine
opportunity presets from retained memberships. `serving_prepare` exposes these
through checked `--phylogenetic` inputs and the optional
`--phylogenetic-aggregates` stage; legacy pinned input directories also work.
`cli/dna_prepare.py` and `--dna-evidence` add independently checked species and
lineage evidence without a tree dependency.
Their absence preserves the existing categorical build. No enrichment stage
fills polygons or adds base map fields. See [implementation and commands](../docs/pipeline/11_scoring_implementation.md).

`aggregation/analytical_scores.py` reduces separate continuous scenarios from
distinct fine/coarse species memberships. `dna_evidence.py` shares versioned
evidence rules and rank-verified lineage representation independently of trees;
`phylogenetic_scenarios.py` holds compact tree passes and a bounded scenario LRU.
`robustness.py` compares common-cohort ranks and top-1/5/10% overlaps with
deterministic ties; `cli/scoring_compare.py` writes checksum-pinned offline
reports for species ranks or cell hotspots. These analytical quantities remain
scientifically separate.

## 05 — Export tiles

`cli/serving_tiles.py` records prepared inputs and publishes validated tile
generations. `tiles.py` encodes bounded dense/sparse feature batches,
`tile_spatial.py` shares exact boundary proofs, and `tile_stream_worker.py` with
`tile_worker_state.py` isolates ordered binary producers before native compilation.
See [static tile export](../docs/performance/tile_export_performance.md) for encoding,
compiler grouping and recovery contracts.

Command: `just data-tiles` (also included in `just data-build`).

## 06 — Benchmark and monitor

`cli/benchmark_sample.py` builds the stratified fixture; `ark build fixture`
(`graph/fixture.py`) runs it through the production stages.

`runtime/` contains `resources.py`, `progress.py`, `dashboard.py`,
`benchmark_estimates.py`, `forecasts.py`, `provenance.py`, and `checkpoints.py`.
It owns execution support, not data transformations.

Command: `just data-benchmark OUTPUT`.

## Redesign: stage graph and incidence matrix

`graph/` identifies every output by a key (stage, code, environment, declared
settings, input content hashes) and a content hash, and journals records to a
build manifest. `graph/production.py` declares the production stages and
`graph/fixture.py` runs the same stages on the benchmark sample;
`cli/ark.py` builds, explains, diffs and gates them. `matrix/` stores the
species × cell incidence matrix by H3 base cell and computes resolution 3,
zone matrices and spatial analytics as matrix operations. `covers/` runs the
unchanged coverage kernel per source concept (one IUCN species, one basin),
stores each unit's cells in packs with an index, reuses units by key, and
assembles the matrix from them without a global pair sort. The pair-based
stages are retired; the SQL builder and `export_serving_lists` remain as test
references. See [redesign progress](../docs/pipeline/redesign_progress.md).

Step 4 adds four small modules. `concepts.py` mints stable ARK species IDs
across IUCN releases and writes the crosswalk as edges (`ark concepts update`).
`evidence_states.py` defines the true/false/unknown/withheld vocabulary that the
species build writes beside each evidence boolean. `licences.py` holds the
licence classes and the publication check (`ark publish-check`). `decisions.py`
loads reviewed decisions from `config/decisions/`.

Step 7 adds `occurrences/`. `gbif.py` reads the monthly GBIF Parquet snapshot
in place, keeps located presences, and writes one wide table row per
(GBIF taxon, resolution-7 cell) with the counts later filters need.
`mapping.py` maps GBIF taxa to IUCN species by exact binomial within a kingdom,
then by one-to-one COL XR synonyms (the snapshot's keys are COL XR taxon IDs),
leaving ambiguous names unmapped. `presence.py` builds the occurrence matrix
`G` in `A`'s layout and species dimension, and lists every unresolved taxon with
its record count. `concordance.py` compares `A` with `G` unit by unit, per
species and per resolution-3 cell. `footprint.py` tests single records from
the private record-level table against `A`: a record counts as beyond the range
only when its whole uncertainty disc misses every range cell (not served). The profile's `[occurrences]` table selects
the snapshot; see redesign §17.

Command: `just ark`.

For source requirements and configuration, see the
[ordered pipeline guides](../docs/README.md). Historical tools live in ignored
`archive/` and are not imported by this package. Renames change code fingerprints;
let the normal receipt checks decide which existing outputs need rebuilding.

`cli/map_serving.py` publishes and validates coherent coarse/dynamic-fine bundles,
selects startup inputs, and loads their recorded SQL exports.
`cli/species_passage.py` builds the optional coarse species-range supplement.
See [coverage profiles](../docs/pipeline/coverage_profiles.md) for request routing,
operator responsibilities and validation limits.

## Optional dated-tree investigation

`edge.py` wraps the pinned reference metric engine with reviewed identifier
joins, crown extraction, risk sampling and mammal-reference comparison.
`cli/edge_prototype.py` validates public inputs and authorized assessments,
then writes local descriptive scores and reports. It is independent of the
required update and serving pipeline.

`edge_matching.py` audits conservative exact-name/lineage bridges;
`edge_trees.py` streams reproducible crown pilots from official archives;
`edge_validation.py` and `cli/edge_validate.py` compare reference disagreements
and rank sensitivity using common risk draws. Outputs retain prototype status.
`edge_benchmark.py` independently enumerates shared branches and checks
matched-input calculator agreement. `cli/edge_benchmark.py` runs the unmodified
authors' R calculator and compares 100 Upham mammal trees with Duke medians
using an identical species cohort and threat vector. Original-author source
and results remain in ignored local data.
`edge_links.py` and `cli/edge_link.py` index the unchanged global release and
link every reviewed assessment through NCBI/OTT identity or exact-name/current
lineage checks. Ambiguities remain unresolved; linkage does not compute scores
or change the tree. The optional `phylogenetic_prepare --scope global` path uses
these checked identities for complete-tree descriptive scoring;
`--phylogenetic-scope global` forwards it from the main preparation entry point.
`compact_phylogeny.py` parses the released tree into arrays and computes
descriptive ED/EDGE components using the pinned risk model. The original
mammal path stays available for comparison. See the
[headless implementation guide](../docs/pipeline/11_scoring_implementation.md).
`edge_link_extension.py` and `cli/edge_link_expand.py` add independent exact
IUCN/OTT identities using current IUCN taxonomy and compatible lineage/clade
membership. Original links and genomic-transfer flags remain unchanged.
Additional tree identity does not imply a verified NCBI/GoaT genomic join.
`edge_synonyms.py` and `cli/edge_link_synonyms.py` check documented binomial
name changes using the released OTT alias table and registered NCBI names.
Unchanged epithets, compatible higher lineage, unique species identity and
preservation of previous links are required; species-concept disagreements
remain in a separate review queue. Names missing from the dated tree are
checked against the full OTT taxonomy to distinguish different source gaps.
`phylogenetic_gap.py` and `cli/phylogenetic_gap.py` compare rooted marginal
branch coverage with the existing genus/family score. The mammal prototype
uses the exact website DNA rule, a fresh reviewed GoaT crosswalk, and all
uniquely linked DNA-positive mammal records as its baseline, including those
without IUCN assessments. Missing baseline identities are audited; same-genus
gaps with missing positive records have their priorities withheld. Batch
selection recomputes uncovered branches after every choice. This custom Ark
priority is separate from EDGE/EDGE2 and remains outside production serving.
`edge_baseline_review.py` and `cli/edge_baseline_review.py` audit missing
DNA-positive mammal identities using current NCBI names/lineage and full OTT
names/aliases. Unique documented species leaves can be recovered; merged IDs
with multiple leaves, missing taxa, nonspecies ranks, hybrids and conflicting
identities remain audited. The gap pilot applies a cached review only when
source, code and output receipts match its freshly checked evidence.
`extinction_status.py` centralizes IUCN authority over conflicting OTT extinction
flags for verified assessed species. EDGE scoring, baseline review and the gap
pilot record effective classification, source and overrides while preserving
raw flags; missing dated branches remain unscored coverage gaps.

Commands: `just edge-download`, `just edge-prototype`,
`just edge-tree-download`, `just edge-validate`, `just edge-benchmark-setup`,
`just edge-benchmark`, `just edge-link`, `just edge-link-expand`,
`just edge-link-synonyms`, `just phylogenetic-gap <validation-receipt>`, `just edge-baseline-review`.
After reviewing, rerun `just phylogenetic-gap <validation-receipt>` to update gaps and priorities. See the
[prototype guide](../docs/pipeline/09_edge_prototype.md).
