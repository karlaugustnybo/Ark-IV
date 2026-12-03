# Spatial rebuild

Historical harnesses and raw reports below are retained in the Git-ignored
`archive/` only. They are not required for the supported build or test suite.
Use `just data-benchmark OUTPUT` for current end-to-end measurements.

The spatial stage reads authorized IUCN polygon archives through GDAL Arrow,
point and basin-relation ZIP members through Arrow CSV, and referenced
HydroBASINS v1c geometries through GDAL. It does not materialize a full
GeoPandas or Pandas frame. The cover-rows stage records every eligible row
with the SHA-256 of its geometry; the covers stage runs the kernel once per
source concept (one IUCN species, one basin) and stores its resolution-7 cells
in packs; matrix assembly joins basin covers to species through the
relationship tables and writes the species × cell incidence matrix `A` by H3
base cell, with a route bit per evidence source.

The production semantics are defined in
`config/profiles/richness-v3.toml`: a resolution-7 cell is
included whenever its closed polygon touches the closed decision geometry at
any point, including a shared edge or vertex. For large v3 ranges that geometry
may be simplified, so membership is approximate relative to the original map.
Holes, multipolygons, tiny ranges,
antimeridian ranges, invalid-geometry repair, and boundary contact have
regression fixtures. Resolution 3 is derived from included resolution-7 cells,
never independently from fine membership.

Eligible IUCN points map to exactly one containing resolution-7 cell. They are
not buffered or counted as repeated observations. Eligible HydroBASINS table
rows are deduplicated to `(hybas_id, species)` out of core. The numeric basin ID
selects its region and level; only referenced geometry FIDs are decoded, each
basin is covered once with the polygon any-touch kernel as its own unit, and all
14 relationship tables reuse that cover. Customized-with-lakes polygons take precedence
for shared IDs, with standard v1c fallback. Separately inventoried IUCN island
IDs use exact-ID lookup in their base layer. Requested IDs are reconciled before
H3 coverage starts. Missing geometry is fatal by default; an explicitly selected
`exclude-with-audit` missingness policy emits partial coverage counts and a local
`cover-rows/missing_relationships.parquet` with every omitted source relationship.
A partial receipt cannot satisfy the strict profile. See the
[methodology](../../methodology.md#hydrobasins-relationships) for denominators and limits.

Two opt-in schema-4 profiles make this policy explicit:
`config/profiles/richness-v3-partial-basins.toml` retains seasons
1, 2, 3 and 5; `config/profiles/richness-v3-passage-partial-basins.toml`
also admits passage (4). Both retain the v3 geometry kernel, repair and bounded
simplification settings. Select the profile explicitly with `just data-build --profile`;
the strict default is unchanged. Use separate output roots and build/serve matching
profile generations. Profile identities prevent reuse across these choices.
Missing basin relationships remain audited coverage gaps; these configurations do
not establish complete biological coverage or change an existing serving generation.
Public distribution of generated data still requires the publication-policy review.

For an authorized local check of the sources without H3 filling, run
`just spatial-doctor`. Requested basin IDs are resolved before any coverage
starts: under the strict policy a missing ID stops the build, and under
`exclude-with-audit` it is listed in `missing_relationships.parquet`.
Inputs and reports stay local under the publication policy; inventory URLs do
not grant redistribution rights.

`just sources-update` fetches HydroBASINS when the provider's archive links stop
matching the inventory. A retained `v1c` version stays current while they match;
after widening the inventory within the same release, refetch with
`ark sources acquire hydrobasins --force`; `sources_acquire doctor` reports a
selected version that lacks an inventory archive.

The row policy follows IUCN's published 2021+ richness selection: Presence
codes 1 and 4, Origin codes 1, 2 and 6, and Seasonality codes 1, 2, 3 and 5.
This is a *potential richness* definition, not a claim that every included
range is confirmed currently occupied: Presence 4 means possibly extinct and
Seasonality 5 is uncertain. The conservative
`config/profiles/any-touch-v2.toml` remains available for analyses
limited to extant native/reintroduced ranges (Presence 1; Origin 1 or 2); it
does not impose a seasonality filter. Every included and excluded source row
keeps its original Presence, Origin and Seasonality values in the polygon row
audit. Point and relationship tables use compact per-member decision summaries
to avoid writing an audit copy of multi-gigabyte CSVs; normalized eligible
basin/species relationships and the registered originals remain available.

The direct any-touch kernel treats native overlap as candidates. Fully contained
cells are accepted directly; other candidates and their immediate H3 neighbours
are checked with closed `intersects`, including adjacent longitude copies. This
recovers edge/vertex contacts omitted by the native overlap mode without accepting
non-intersecting halo cells. Each grid piece is split into canonical longitude
windows before native filling, so an accepted non-divisor grid (for example 7°)
retains both sides of the date line. H3 cell geometry closes polar winding through
the pole rather than through a planar diagonal.

Synthetic fixtures cover north/south poles at resolutions 3 and 7, scalar and
batched boundary membership and GeoJSON, shared edges at ordinary/high latitudes
and the date line, isolated vertex contact, holes, tiny ranges and partition
invariance. These checks establish those fixtures, not global coverage accuracy
or current throughput. Geometry fingerprints invalidate prior spatial receipts;
previous timing estimates below require fresh calibration for the corrected
frontier predicate before they can predict a new build.

The exact direct kernel uses 10° partitions below 100 square degrees of bbox
area and 2.5° partitions at or above that threshold. The smaller large-range
partition was exact on all 50 tested tail polygons and reduced sequential fill
time because the native fill cost grows superlinearly with complex tile
geometry. It is not a simplification and does not alter polygon boundaries.

The v3 population-weighted benchmark estimates 25.90 CPU-hours for the bounded
production router. Ten cores at an assumed 80% effective utilization correspond
to 3.24 compute-hours, with a 2.33--4.18 hour bootstrap interval, before fixed
archive reads and matrix assembly. The production TOML enables `0.01°` decision
simplification only for these five largest bands. Its conservative WGS84
displacement bound is 1,116.94 m, below the required 2 km maximum. Fast
simplification is accepted only when it is valid and preserves the number of
disconnected polygon components; otherwise the kernel tries topology-preserving
simplification. Invalid results fall back to the original geometry. The row
audit records whether simplification was applied and its metre bound.

The metre value is a tolerance-derived budget, not a per-row measured ecological
accuracy. Equal component count does not prove component correspondence or
preservation of every hole. See the [methodology](../../methodology.md#7-h3-coverage-and-simplification)
and [assumption audit](../reference/roadmap_assumption_audit.md) for the required
post-fix calibration and remaining scientific acceptance criteria.

## Commands

The spatial stages run inside the production graph: `just data-build` runs
them with acquisition checks and everything downstream, `just data-prepare`
without crosswalk refresh or tiles, and `just data-status` reports which are
current. The [pipeline guide](01_data_pipeline.md) explains serving configuration.

Run the cheap source and schema diagnostic before expensive work:

```bash
just spatial-doctor
```

The spatial stages inherit `PIPELINE_WORKERS`, with `SPATIAL_WORKERS` as their
override. The default `auto` chooses a conservative count from CPU and current
memory headroom (one worker on an 8 GiB machine under ordinary desktop load).
Complete builds also accept `just data-build --workers N`; see the shared
[resource settings](01_data_pipeline.md#workers-and-threads). Choose larger counts
after observing per-worker peak RSS on the target hardware. Arrow input is
capped at 128 source rows per batch and completed worker results are consumed
immediately. Point conversion uses h3ronpy's native vector path.

A unit's key covers its sorted rows' attributes and geometry hashes, the
semantic profile and the kernel code, so an unchanged species keeps its cover
across archive releases and a rerun computes only new or changed units. Polygon
rows retain row-sized audits in the packs; tabular sources reconcile all rows
into decision counts recorded on the cover-rows stage; `excluded.parquet` holds
every excluded row with its reason.

Matrix assembly spills each unit's entries by work unit (resolution-2 parent),
expanding basin cells through the relationship tables, then sorts and
deduplicates each work unit on its own, so no global pair sort is needed.
Resolution 3 is derived from resolution-7 membership; counts are never summed
across children. The
list export writes the serving list format,
`(h3_cell UBIGINT, species_ids BIGINT[])` with IUCN SIS IDs, plus a receipt
naming every file by checksum; its stage record is committed only once the
export is complete. None of these stages
performs metadata matching. The equality gate that retired the pair pipeline is
recorded in [redesign progress](redesign_progress.md).

## Research and historical implementations

The supported end-to-end benchmark is `just data-benchmark OUTPUT`; its sample builder
is `ark_pipeline.cli.benchmark_sample`. Earlier hierarchy experiments are kept
in local-only `archive/research/spatial/`. Their results are described in
[the benchmark report](../performance/spatial_hierarchy_and_simplification_benchmark.md).

Superseded positive-area/centroid profiles, kernels, and calibration results
are preserved in local-only `archive/spatial/`. These directories are ignored
by Git and are not needed for builds or tests. The production runner accepts
the current any-touch kernels only.

Moving kernels and fixing the row audit changes the code fingerprint. Existing
outputs stay on disk, but the next build will regenerate stages whose receipts
no longer match; do not edit receipts to force reuse.
