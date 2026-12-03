# Ark-IV

[![License: CC0 1.0](https://img.shields.io/badge/License-CC0_1.0-lightgrey.svg)](LICENSE)

Ark-IV is an interactive conservation-priority map that combines extinction
risk, DNA-sequencing evidence, evolutionary distinctiveness, and global species
distributions. The application uses a SvelteKit/deck.gl map, a typed Litestar
API reading an in-process DuckDB serving store, PMTiles for coarse global context,
and partitioned Parquet for fine H3 cells.

This repository is a **code release, not a data release**. IUCN and EDGE-backed
records, global species distributions, databases, tiles, and generated serving
artifacts are intentionally excluded. Read [the data publication
policy](DATA_POLICY.md), [source credits](NOTICE.md), and [the publication
checklist](docs/publication_checklist.md) before publishing or deploying data.

Start with the [documentation index](docs/README.md) or the
[pipeline guide](docs/pipeline/01_data_pipeline.md). Pipeline guides are numbered
in reading order. Historical experiments live in a local-only, Git-ignored
`archive/`; a normal clone does not need it.

## Repository layout

| Directory | Contents |
| --- | --- |
| `ark_pipeline/cli/` | Acquisition, spatial processing, orchestration and benchmark entry points |
| `ark_pipeline/graph/` | Stage graph: content-identified outputs, manifests, resume and build diffs |
| `ark_pipeline/sources/` | Source adapters and retained source versions |
| `ark_pipeline/covers/` | Per-unit H3 coverage, stored and reused per source concept |
| `ark_pipeline/matrix/` | Sparse species × cell incidence matrix and its metrics, lists and gap |
| `ark_pipeline/occurrences/` | GBIF occurrence evidence beside mapped ranges |
| `ark_pipeline/builders/` | Serving export, species, metrics and boundary builders |
| `ark_pipeline/spatial/` | Coverage kernels, jurisdiction membership and boundary paths |
| `ark_pipeline/aggregation/` | Pair reduction, species lists and native metrics |
| `ark_pipeline/runtime/` | Resources, progress, estimates, checkpoints and provenance |
| `backend/` | Litestar API and in-process DuckDB serving store |
| `frontend/` | Svelte application and frontend tests |
| `app/static/` | Shared browser assets and checked-in boundary catalogues |
| `config/` | Source inventories and supported spatial profiles |
| `scripts/` | Development ports, release checks and species-search diagnostics |
| `tests/` | Supported Python regression tests |
| `docs/` | Ordered pipeline guides, reference material and performance reports |

`data/`, `acquisition/`, `.tmp/` and `archive/` hold ignored local artifacts.
Do not move data roots or edit provenance receipts to accommodate code changes.
The [pipeline code map](ark_pipeline/README.md) describes each module in stage order.

## Pipeline quick start

The [methodology](methodology.md) documents scientific assumptions, source-field
lineage, geometry processing, taxonomy/DNA rules, scoring, implementation choices
and validation limits. See the [roadmap assumption audit](docs/reference/roadmap_assumption_audit.md)
for the decisions that still require evidence or biological review.

The source workflow is documented in [data acquisition](docs/pipeline/02_data_acquisition.md),
and the spatial-to-H3 stage in [spatial rebuild](docs/pipeline/04_spatial_rebuild.md).
Run `just data-build` for the complete workflow from the selected source
versions through range-polygon, point, and HydroBASINS covers, the species ×
cell incidence matrix, species lists, metadata, coarse/fine metrics and map tiles.
It runs one stage graph (`ark build production`), so a repeated or interrupted
build reuses every stage whose inputs are unchanged.
Use `just data-build --dry-run` to preview it and `just data-update` to refresh
stale sources first and run the same workflow. Both automatically build or reuse the
IUCN–GoaT crosswalk from verified IUCN, GoaT and NCBI snapshots before expensive
processing. Uncertain matches remain unresolved and are recorded for review.
`just data-status` shows which graph stages are current, stale or blocked
without building anything.
After acquisition, `just data-benchmark OUTPUT` runs the same stages on the
stratified polygon sample and records per-stage timings in the build manifest.
Use `--workers 4` to set parallelism or `--max-per-bin 10` for a smaller
stratified subset. See the [benchmark guide](docs/pipeline/08_pipeline_benchmark.md).
`data-build` and `data-update` show a Rich dashboard with incremental progress, benchmark-informed
ETAs, CPU/RAM and worker counts. Progress is checkpointed on Ctrl+C; repeat the
same command to restore compatible unfinished state. Use `--ui plain` for logs
or `--fresh` for a new dashboard history/benchmark run.
Set `PIPELINE_WORKERS=4` in `.env`, or run `just data-build --workers 4`, to share
one parallelism setting across the compute stages. The default `auto` reserves
memory for the desktop. `--metric-workers`, `--duckdb-threads` and
`--tile-threads` provide stage overrides; dry runs show all effective counts.
`just data-prepare` runs the same graph without refreshing the crosswalk or
building tiles.
It requires a current crosswalk; add `--crosswalk-mode refresh` to select the
automatic crosswalk workflow. `just data-prepare --dry-run` shows its plan.
Use `just data-prepare --tiles` to finish with coarse PMTiles and dynamic fine
serving, or `just data-tiles` to resume only serving preparation. The archive,
metadata, fine partitions, boundaries and available SQL exports are published
as a bundle under `GLOBAL_PREVIEW_ROOT/tiles/current/`.
Global ADM2 boundaries (49,308 areas across 180 available countries) are installed
with `just data-boundaries`, also run during global map preparation. Country-sized
catalogues keep the worldwide geometry out of browser downloads.
The [pipeline guide](docs/pipeline/01_data_pipeline.md) explains the crosswalk and database
handoff. `just sources-update` acquires stale sources without building, and
`just sources-status` reports staleness read-only.

## Current state

- Global resolution-3 context is parsed once from a compact Arrow snapshot and
  preloaded only during browser idle time or explicit map-link intent. The same
  warm-up loads the map code, starts MapLibre's workers and builds the res3
  polygons in a worker, so the Map link navigates at once and the cells draw
  before the basemap tiles arrive.
- Fine resolution-7 cells are requested in compact typed arrays, committed as
  complete viewport generations, and cached by canonical web tile.
- Country filtering includes the country's Marine Regions EEZ membership.
  EEZ is therefore not duplicated as a separate filter.
- Species search is ordinary case/accent-insensitive text search with ranked
  exact, prefix, substring, and typo-tolerant matches.
- Map colour domains support species-count normalization and selected
  jurisdiction scopes.
- `?cell=<h3>` on the map opens and keeps the selected cell, so a selection can
  be shared as a link.
- Red List filters in the table and cell panel group not-assessed, extinct and
  legacy Lower Risk categories as "Other".
- CI runs Python lint/tests, type-aware Oxlint, Oxfmt formatting, Svelte checks,
  frontend tests, the production build, and a release-content guard.

Remaining product and research work is tracked in [the roadmap](docs/roadmap.md).

## Architecture

| Layer | Implementation |
| --- | --- |
| Browser | SvelteKit 5, TypeScript, Tailwind CSS, MapLibre, deck.gl |
| Coarse map | One global resolution-3 Arrow snapshot; PMTiles remains the build/archive format |
| Fine map | On-demand resolution-7 arrays from spatially sorted Parquet partitions |
| API | Litestar served by Granian, with a checked-in OpenAPI contract |
| Relational serving | In-process DuckDB store loaded from the Parquet serving exports, with compact cell/species and species/cell lists |
| Build pipeline | GDAL Arrow streams, native H3/GEOS, DuckDB, and Tippecanoe with validation reports |

See [the serving schema](docs/reference/schema.md), [global serving
pipeline](docs/pipeline/07_global_serving_pipeline.md), and [map performance
retrospective](docs/performance/map-performance-retrospective.md) for the detailed design.

## Prerequisites

- Python 3.13 and [uv](https://docs.astral.sh/uv/)
- [Bun](https://bun.sh/) 1.3.9 or newer
- [Tippecanoe](https://github.com/felt/tippecanoe) when rebuilding PMTiles
- [Just](https://just.systems/) for the documented commands

On macOS these can be installed with Homebrew; Python and frontend dependencies
are resolved exclusively through uv and Bun.

## Install and verify the code release

A normal clone can install, lint, test, and build without the restricted data:

```bash
cp .env.example .env
cp frontend/.env.example frontend/.env
just install
just check
```

`just check` runs Ruff, type-aware Oxlint,
Oxfmt formatting checks, Python unit tests, Svelte/type checking, frontend
unit tests, a production build, and the prospective-commit release guard. The
Python unit tests do not require the global external-data disk; inspect the
recipe first, since its notebook checks read local global snapshots.
Use `just frontend-format` to format frontend sources.
Generated API types, build output, dependencies, and the Bun lockfile are excluded
from formatting. The frontend build uses Vite 8 with Oxc minification.

## Configure authorized local data

Environment files hold source/generated paths and server settings and are
ignored by Git. The examples contain local-only defaults:

```bash
cp .env.example .env
cp frontend/.env.example frontend/.env
```

Keep authorized databases under `data/private/` or outside the repository.
Keep the global raw and generated datasets under `GLOBAL_DATA_ROOT` and
`GLOBAL_PREVIEW_ROOT`. Never weaken `.gitignore` to make a build work.

`just start` / `just dev` use `GLOBAL_SERVING_CONFIG` to select an existing
validated bundle, whose recorded paths identify one snapshot. Optional DNA, phylogenetic and spatial generation paths should be
recorded in that bundle's environment; startup clears unrelated inherited
analysis selections. Changing `.env` affects future launches, so restart an
already-running server to change its dataset. Source receipts stay immutable;
relocate a separate serving descriptor when restoring cloud outputs locally.

The complete global source inventory and identifier contract are in
[global source data](docs/reference/global_source_data.md). Boundary sources, licences,
filter semantics, and rebuild commands are in [boundary
filtering](docs/reference/boundary_filtering.md).

## Build serving data

With authorized local inputs configured, the ordinary one-time build is:

```bash
just build-data
```

Or run `just setup` to install dependencies and build. `ark_pipeline/builders/coarse_cache.py`
reads `SOURCE_DUCKDB_PATH`, writes normalized Parquet exports and score domains,
and invokes Tippecanoe for `PMTILES_PATH`. There is no separate database load:
the API opens those Parquet exports in an in-process DuckDB store at startup.
The store loads in the background (a few seconds): map metadata, Arrow
snapshots and fine tiles are served at once, and species/cell requests wait
for it. Each Granian worker holds its own copy, so `API_WORKERS` multiplies memory.

The API names species by ARK ID, so it also needs a concept registry that
covers every served species. Create it once, then extend it for each new IUCN
release, and point `CONCEPT_REGISTRY_PATH` at it:

```bash
just ark concepts update --registry data/concepts --release 2026-1 \
  --crosswalk <crosswalk>.parquet --species "$EXPORT_DIR/species.parquet"
```

Keep a copy of the registry used for each served release; after a split or lump
an older generation no longer resolves against the updated one.

To construct the global serving profile from the registered sources and a
reviewed crosswalk, as described in the [pipeline guide](docs/pipeline/01_data_pipeline.md), run:

```bash
just data-build
```

The resolution-7 aggregation is resumable and publishes only complete,
schema-validated partitions. Synthetic regression tests compare all 164 native
metrics with their canonical SQL expressions; see the
[reduction and validation details](docs/performance/serving_metrics_performance.md).
End-to-end performance remains unbenchmarked. `RES7_WORKERS=1` and a smaller
`DUCKDB_MEMORY_LIMIT` provide a bounded mode for memory-constrained machines.
Use `just data-tiles --static-fine` for an optional full fine PMTiles snapshot
under `GLOBAL_PREVIEW_ROOT/tiles/static/current/`; the dynamic `tiles/current/`
bundle remains selected for startup.
Normal serving uses on-demand fine tiles.

## Run locally

Once the serving exports, resolution-3 snapshot, and external resolution-7
partitions are present:

```bash
just start
```

`just start` selects the published serving bundle, or a compatible legacy preview.
`GLOBAL_SERVING_CONFIG` selects an explicit validated bundle; the API loads
its recorded serving exports at startup. [Coverage profiles](docs/pipeline/coverage_profiles.md)
describes separate resident/passage registration, the optional species-range
supplement, unavailable fine evidence and archive revalidation.

The launcher checks the required paths, starts Granian and Vite, and chooses
free API/frontend ports when the configured ones are occupied. It prints the
two final URLs and keeps the proxy and CORS origins aligned for that session.
Stop both processes with `Ctrl-C`.

To run services separately, load `.env` and start the API:

```bash
set -a
source .env
set +a
uv run granian --interface asgi --host "$API_HOST" --port "$API_PORT" --workers "$API_WORKERS" backend.app:app
```

Then start the frontend in another terminal:

```bash
cd frontend
bun run dev
```

API documentation is available at `/schema` on the backend URL.

## OpenAPI contract

After changing routes or response models, regenerate both checked-in outputs:

```bash
uv run python -m backend.export_openapi
cd frontend
bun run generate:api
```

The API rejects unknown query values with a 400: species `sort`/`order` are
enums and scoring weights must be finite and non-negative.

Frontend code imports generated types from
`frontend/src/lib/api/schema.d.ts`; it does not maintain a second handwritten
API model.

## Production and performance

Build the static frontend with `bun run build`. Serve immutable static assets
through a CDN/object store and route `/api` to a multi-worker Granian deployment.
The Litestar static routes are suitable for local or simple single-host use.

The map includes an opt-in deterministic trace:

```text
/map?mapPerf=1&mapPerfTrace=1&mapPerfRuns=3
```

It measures first-path loading and identical cached repeats, including frame
cadence, p95/worst frames, long tasks, fine-tile requests, loading frames,
uncovered viewports, and resolution flashes. A release should retain zero
uncovered frames and zero flashes and should be compared with a same-session
idle cadence; the complete method is documented in the performance
retrospective.

## Licensing

Ark-IV's application code is dedicated to the public domain under the CC0 1.0
Universal Public Domain Dedication (`CC0-1.0`); see [LICENSE](LICENSE). You may
copy, modify, distribute, and use the code for any purpose, without asking
permission.

The code licence does **not** apply to source datasets or generated data
artifacts. Those retain their own terms and required credits; see `NOTICE.md`
and `DATA_POLICY.md`. In particular, CC0 does not grant permission to publish
IUCN, EDGE, or other restricted data alongside the application.

## Optional phylogenetic research

The [dated-tree research guide](docs/pipeline/09_edge_prototype.md) documents optional
EDGE-style scoring, audited tree identities, reference benchmarks and sequencing gaps.
Install with `uv sync --group edge`; outputs stay local and do not alter map priorities.

## Local exploratory notebooks

The three [serving investigations](notebooks/README.md) describe export coverage,
range–representation associations and alternative score surfaces. They are
independent of production scoring and use their own PEP 723 environments.
`just nb-graph-check` is data-free. Execution and HTML export are explicit opt-in
recipes; ordinary `just check` does not read global notebook snapshots.
