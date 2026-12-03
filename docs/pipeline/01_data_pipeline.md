# Data pipeline

## Recommended workflow

Set `GLOBAL_DATA_ROOT` in `.env` to the disk that should hold sources, generated
build outputs, and scratch files. Then use:

```bash
just sources-update         # acquire stale sources (exit 2 when a person must act)
just data-build             # build everything through map tiles from the selected sources
just data-build --dry-run   # preview paths and commands without running them
just data-status            # read-only stage summary: current, stale or blocked
```

After a source release changes:

```bash
just data-update  # acquire stale sources, then run the complete build through tiles
```

The complete command refreshes the species crosswalk, then runs one stage graph
(`ark build production`): cover rows from the range polygons, points and
HydroBASINS tables, one cover per source concept, the species × cell incidence
matrix `A`, its species-list export, metadata, coarse/fine metrics, range
analytics and, with `--tiles`, PMTiles. Every stage output has a key (code,
settings and input content hashes); a stage whose key is unchanged is reused,
and a stage whose inputs changed but whose output did not stops the rebuild
there. Wrapped serving builders whose outputs embed paths rerun when upstream
changes.

The **crosswalk** is the table connecting IUCN SIS species IDs to GoaT/NCBI IDs
so genome evidence is attached to the right species. It records which source
snapshots were used to establish those matches. The complete
command automatically rebuilds it when IUCN, GoaT, NCBI, matcher code or DuckDB
changes; otherwise it reuses a generation after checksum verification. It uses
the matcher's existing deterministic exact-name/synonym and lineage rules.
Ambiguous and near-name matches remain unresolved, with no accepted taxon ID.
They are saved in `unresolved_candidates.parquet` for optional review. Old API
review evidence is not silently reused; automatic coverage can therefore be
lower than a manually enriched crosswalk.

Crosswalk generations live under `GLOBAL_DATA_ROOT/derived/iucn-goat-crosswalk/`.
The build verifies species-ID and row reconciliation before selecting `current`,
and pins that generation throughout preparation. Failed refreshes preserve the
previous generation. Existing manually reviewed files are retained.
To use a particular reviewed crosswalk instead of automatic matching, run
`just data-build --crosswalk-mode require-current --crosswalk /path/to/crosswalk.parquet`.
That mode stops on stale provenance before expensive processing. See the
[crosswalk workflow](06_iucn_goat_global_crosswalk.md) for review and enrichment.

`GLOBAL_PREVIEW_ROOT/prepare-report.json` records completed commands, errors,
and the pinned source generation. Starting the app remains separate from
generating the data.

Global ADM2 map boundaries are included in source acquisition. They can also be
installed independently with `just data-boundaries`; no pairs or species crosswalk
are required. Global map preparation runs that step automatically. The current
snapshot covers 49,308 areas in 180 countries, with missing-country coverage
reported explicitly. See [boundary filtering](../reference/boundary_filtering.md).

Acquisition exits with code 2 when files or account-holder authorization are
still required, so `data-update` stops there and prints the action-plan path.
After placing the authorized files, rerun the same command. `data-build` never
checks for source updates; `just data-prepare` resumes only the processing stages.

`data-status` (`ark status production`) computes each stage's key from the
registered sources, code and settings and compares it with the build records.
A stage is `current`, `stale` (with the reason) or `blocked` behind a stale
upstream stage. It downloads, builds and writes nothing. Because a rerun stage
may reproduce its previous output, a `blocked` stage can still turn out current
once the build runs.

## Benchmark after acquisition

Run `just data-benchmark OUTPUT` (`ark build fixture`) to carry the stratified
polygon sample through the same stages as production, from cover rows to
PMTiles, into `OUTPUT`. Each stage record in the build manifest holds its
measured profile. The shared `--workers` setting and stage overrides apply here
too; use `--max-per-bin 10` for a shorter stratified subset. See the
[benchmark guide](08_pipeline_benchmark.md) for sample provenance and outputs.
The sample holds polygons only: points and HydroBASINS are measured by
production builds.

## Live progress and resume

`just data-build`, `just data-update` and `just data-prepare`
show a Rich dashboard automatically in a terminal. Use `--ui rich` to force it
or `--ui plain` for ordinary logs. The display includes stage progress, elapsed
and remaining time, benchmark priors, effective worker counts, system CPU/RAM
and pipeline process-tree usage. The dashboard fills the terminal, adapts when
resized, and uses extra height for live activity. It restores the normal terminal
on completion or Ctrl+C.

ETAs combine a compatible completed benchmark with observations from the current
run: polygon size bands and writing cost, source-archive/basin progress, actual cell/relationship counts, and
live throughput. Missing evidence displays an unknown estimate. Query and
compiler percentages describe the current operation, not the entire stage.
See the [benchmark guide](08_pipeline_benchmark.md#live-dashboard-and-interruption)
for the model and its limits.

Rich build progress is saved every second and immediately on Ctrl+C under
`GLOBAL_PREVIEW_ROOT/runs/<run>/dashboard-state.json`, beside `progress.jsonl`
and per-command logs. Repeat the same command to restore compatible unfinished
history, timings and learned estimates. Sources, code, profile and configuration
must still match. The build revalidates outputs through its existing receipts;
unfinished archives may restart, while completed archives and metric partitions
remain reusable. Paused time is excluded. `--fresh` starts fresh dashboard
history while retaining the production pipeline's normal output validation/reuse.
Benchmark resumes also retain completed stage measurements in their isolated run
directory; `--fresh` starts a new benchmark.

## Connect the new output to serving

To resume after the sources are current, without acquisition:

```bash
just data-prepare --crosswalk-mode refresh --dry-run  # inspect the paths and commands
just data-prepare --crosswalk-mode refresh          # automatic matches, covers, lists, metadata and metrics
just data-prepare --crosswalk-mode refresh --tiles  # coarse PMTiles and dynamic fine serving
```

The full `data-build` and `data-update` commands already include these steps.
Everything lands under `GLOBAL_PREVIEW_ROOT`: `cover-rows/`, `covers/`, the
matrix under `matrix/`, its species lists under `spatial/serving/current`, and
the serving outputs. The lists keep the format the serving builders read,
`(h3_cell UBIGINT, species_ids BIGINT[])`, with IUCN SIS IDs: one
resolution-3 file and resolution-7 `base_*.parquet` partitions.
The default crosswalk is `GLOBAL_DATA_ROOT/derived/iucn-goat-crosswalk/current/`
`iucn_goat_crosswalk.parquet`; `GLOBAL_CROSSWALK_PATH` can override it in
`require-current` mode. `refresh` automatically installs/reuses a registered
screened crosswalk when present. Its complete source bindings and receipt must
remain current; changed contributing snapshots stop preparation for re-screening.
An unscreened explicit path cannot bypass a registered screened selection.
`SPATIAL_PROFILE` remains configurable.

The report is saved as `GLOBAL_PREVIEW_ROOT/prepare-report.json`. It records
completed commands, effective resource settings and the exact source generation.
The shared worker setting and its overrides are described below. The DuckDB
memory limit is per process and does not cap Arrow/NumPy allocations; multiple
metric workers multiply that limit.

Successful preparation also writes `GLOBAL_PREVIEW_ROOT/prepared-inputs.json`,
binding coarse and fine products to the verified source generation. Use
`just data-tiles` to build or reuse the default coarse PMTiles and dynamic fine
serving bundle from that record. `just global-res7-tiles` is an alias. The coarse
archive, metadata, pinned fine partitions and `serving.json` are published together
under `GLOBAL_PREVIEW_ROOT/tiles/current/`.

For an optional full static coarse/fine archive, use `just data-tiles --static-fine`.
It publishes separately under `GLOBAL_PREVIEW_ROOT/tiles/static/current/`, preserving
the dynamic bundle. The static export caches separately compiled coarse and fine
resolution groups, then joins them. `just data-tiles --static-fine --checkpoint-shards`
adds finer per-base-cell checkpoint reuse at the cost of extra disk space; both
static modes require the final join. `--checkpoint-shards` alone does not select
static export. The static bundle does not supply the dynamic `serving.json`
required for managed startup and SQL loading. See the
[tile profiling and publication guide](../performance/tile_export_performance.md).

After the first successful run, set the crosswalk in `.env` if you use a
reviewed one, then start the app; the API loads the generated serving exports
at startup:

```dotenv
GLOBAL_CROSSWALK_PATH=/path/to/Ark-IV_data/derived/iucn-goat-crosswalk/current/iucn_goat_crosswalk.parquet
```

```bash
just start
```

The metadata builder automatically reads the registered IUCN assessment and
GoaT snapshots. It checks `match_summary.json` beside the crosswalk against the
registered taxonomy, assessments and GoaT hashes. A changed source requires a
rebuilt crosswalk; it cannot silently reuse an older join. The complete commands
handle rebuilding automatically. See [the crosswalk workflow](06_iucn_goat_global_crosswalk.md)
for optional review and enrichment.

GBIF name enrichment and EDGE group labels are optional. Existing conventional
files are detected; explicit `GLOBAL_GBIF_SPECIES_PATH` and
`GLOBAL_EDGE_SPECIES_PATH` overrides must exist. Missing optional inputs are
reported. Species identities and map coverage do not depend on those enrichments.

## Resume and publication

The covers stage stores each source concept's cells in packs with an index and
reuses a unit when its key is unchanged, so an interrupted build loses at most
the units in flight, and a new IUCN release recomputes only the species whose
geometry or attributes changed. The matrix is written per H3 base cell; a
killed build resumes per partition to the same content hash. Each stage's
record is journalled to the build manifest only after its outputs are complete,
so a rerun starts at the first stage without a current record.

The list export writes `spatial/serving/current` with a `receipt.json` that
names every file by checksum. Its stage record is committed only after the
export is complete, so an interrupted export is redone on the next run.

This is publication of local H3 source lists, not a live application deployment.
Fine-cell aggregate receipts include the source partition, species/system
metadata, code and dependency hashes, so a DNA or threat-status update cannot
reuse stale scores. See [redesign progress](redesign_progress.md) for measured
full-run times and the equality gate against the retired pair pipeline.

## Individual stages and configuration

| Command | Purpose |
| --- | --- |
| `just data-build` | Refresh matches, build covers, the matrix, lists, metadata, metrics and tiles from the selected sources. |
| `just data-update` | Acquire stale sources and run the same complete workflow. |
| `just data-build --dry-run` | Preview the complete workflow without downloads or builds. |
| `just sources-update`, `just sources-status` | Acquisition only; status is read-only. |
| `just spatial-doctor` | Inspect source archives and required attributes. |
| `just data-status` | Read-only stage summary of the production graph. |
| `just data-prepare` | Run the production graph without crosswalk refresh or tiles. |
| `just data-prepare --tiles` | The same graph through coarse PMTiles and dynamic fine serving. |
| `just data-benchmark OUTPUT` | Run the same stages on the stratified polygon sample. |
| `just ark build production` | The graph directly, with `--store`, `--cloud-store` or `--verify`. |
| `just data-tiles` | Build/reuse coarse PMTiles and dynamic fine serving; `--static-fine` selects the separate full static archive. |
| `just data-boundaries` | Acquire/install global ADM2 geometry and country catalogues. |
| `just global-res7-tiles` | Alias for `data-tiles`. |

## Workers and threads

Use one setting for the compute stages:

```bash
just data-build --workers 4
just data-update --workers 4
just data-build --workers 4 --dry-run
```

Or save `PIPELINE_WORKERS=4` in `.env`. `PIPELINE_WORKERS=auto` (the default)
chooses a conservative count from CPU and memory headroom, capped at eight.
On an 8 GiB Mac under ordinary desktop load this generally selects one.
The count is resolved once at the start of a complete run and passed to every
stage. Independent stage commands also read `PIPELINE_WORKERS`.

| Stage | With `--workers N` | Optional CLI override | Environment override |
| --- | --- | --- | --- |
| Cover rows, covers, matrix assembly and list export | N geometry/partition processes | `--spatial-workers` | `SPATIAL_WORKERS` |
| Fine metric partitions | N processes | `--metric-workers` | `RES7_WORKERS` |
| Crosswalk, metadata and coarse SQL | N DuckDB threads | `--duckdb-threads` | `DUCKDB_THREADS` |
| Coarse and fine tile compilation | N Tippecanoe threads | `--tile-threads` | `TIPPECANOE_MAX_THREADS` |
| DuckDB/Arrow inside each metric worker | 1 thread | `--metric-threads` | `RES7_THREADS` |
| Fine tile query helper | 1 DuckDB thread | `--tile-duckdb-threads` | `TILE_DUCKDB_THREADS` |

The one-thread per-worker default avoids N workers each creating another N
query threads. Compiler and feature-generation work can overlap, so this is
configuration of worker pools, not a strict operating-system CPU quota.
Acquisition, boundary installation and Python-only feature generation remain
sequential; the setting does not change application API workers.

Precedence is stage CLI flag, shared `--workers`, stage environment override,
`PIPELINE_WORKERS`, then automatic selection. Per-worker/helper threads default
to one instead of inheriting the shared count. This means `--workers 4` also
overrides an older `DUCKDB_THREADS=1` in `.env`. For a smaller metric pool:

```bash
just data-build --workers 4 --metric-workers 2
```

`--workers auto` recalculates the shared default for one run. The `resources`
section of `--dry-run` and `prepare-report.json` records the effective counts.
Memory limits remain separate: `DUCKDB_MEMORY_LIMIT` is per process, so four
metric workers with a 4 GB limit can reserve substantially more memory than
one. Arrow buffers, native geometry and the tile compiler are additional.

`SPATIAL_PROFILE` selects an active profile. `SPATIAL_WORKERS`,
`DUCKDB_MEMORY_LIMIT`, `DUCKDB_THREADS` and `DUCKDB_SCRATCH_DIR` are optional
resource overrides. If omitted, spatial processing chooses memory-aware limits
and uses scratch space beneath `GLOBAL_DATA_ROOT`. `GLOBAL_PREVIEW_ROOT` also
defaults beneath that root. CLI options override environment defaults and common
options work before or after the subcommand.

See [acquisition](02_data_acquisition.md), [spatial details](04_spatial_rebuild.md),
and [serving](07_global_serving_pipeline.md) for schemas and detailed procedures.

Each stage's counts, reuse and measured profile are in its record in the
build manifest under the output root (`ark diff BEFORE AFTER` compares two).

## Code locations

- `ark_pipeline/spatial/`: current coverage kernel, jurisdiction membership and boundary paths.
- `ark_pipeline/covers/`, `ark_pipeline/matrix/`: per-concept covers, the incidence matrix, its list export and analytics.
- `ark_pipeline/graph/`: stage keys, records, the executor and the production/fixture graphs.
- `ark_pipeline/aggregation/`: the species-list contract and native metrics.
- `ark_pipeline/runtime/`: provenance, resources, progress, estimates and checkpoints.
- `ark_pipeline/cli/`: acquisition, orchestration, metadata, crosswalk and end-to-end benchmark commands.
- `ark_pipeline/builders/`: serving export, species, metrics and boundary builders.
- `scripts/`: release checks and local development utilities.
- `config/`: source inventories and active semantic profiles.
- `archive/` (local only, ignored by Git): superseded builders, prototypes, research tools, profiles and their historical tests.

The [pipeline code map](../../ark_pipeline/README.md) lists the stage-based CLI
names and artifact-based builders in execution order.

Use `just data-benchmark OUTPUT` for the supported benchmark. Its stratified sample
builder is `ark_pipeline.cli.benchmark_sample`; no archived code is required.
Module paths changed during repository cleanup; the `just` command names remain
stable. Code fingerprints deliberately invalidate old checkpoints and receipts
when affected code changes. Preserve the old outputs, and let normal validation
decide what can be reused; do not modify receipts to bypass these checks.

### Exact-ID metadata reconciliation

`serving_metadata` recovers source-scoped spatial labels and affirmative realm
attributes, then runs the shared exact-ID reconciliation stage before downstream
serving builds. `serving_prepare` forwards `--iucn-metadata-mode` (`auto` by
default), `--iucn-details-dir`, and `--reviewed-evidence-path` through their
`GLOBAL_IUCN_METADATA_MODE`, `GLOBAL_IUCN_DETAILS_DIR`, and
`GLOBAL_IUCN_REVIEWED_EVIDENCE_PATH` environment equivalents.

`auto` reuses a complete matching-release cache or acquires missing queued IDs
with the configured IUCN token. `cache-only` requires coverage and makes no API
requests. `off` explicitly leaves metadata unresolved. Conflicting registered
spatial releases or stale cache endpoint/release identities fail. Raw retrieval
and reviewed ecosystem evidence remain private. Reviewed evidence defaults to
`config/iucn_reviewed_ecosystem_evidence.json` when available; an absent file
leaves ecosystem gaps unresolved. Selected evidence identity participates in
preparation checkpoint compatibility and is pinned during reconciliation.

For offline repair, run `uv run python -m
ark_pipeline.cli.reconcile_species_metadata --input-dir <dimension>
--details-dir <completed-intake> --output-dir <separate-dimension>`; optional
`--expected-release` and `--reviewed-evidence-path` constrain the evidence.
This does not rebuild spatial membership, scores, tiles or databases. Publication
replaces species, systems and report with backups and rollback on replacement
failure. Serving refreshes, direct species builds and standalone repairs finish
both Parquet files and the report in isolation before selecting the dimension.
Failed intake, reconciliation, report serialization or publication retains the
previous three files. Collected detail hashes and selected reviewed-evidence
identity (including absence) are rechecked throughout publication. Managed
reconciliation and serving also pin acquisition registration, including absence,
before reading source releases and recheck it before final report serialization
and before/after every selected replacement. Direct source-backed builds retain
the same registration guard through their final selection. Three file
renames do not provide an atomic snapshot for concurrent readers; coordinate
readers with the metadata writer. Legacy packs without acquisition registration
retain placeholders when optional spatial recovery is unavailable; present
registrations require an explicit `validation_status: passed`; matching file
checksums alone do not establish validation. Species IDs, pinned categories,
sequencing traits and existing realms are checked before publication.
