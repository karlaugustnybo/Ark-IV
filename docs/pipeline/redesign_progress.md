# Pipeline redesign: implementation progress

Status of the [pipeline redesign](redesign.md) as of 14 November 2026. All
eight migration steps have been implemented and run in CoreWeave sandboxes.
**Correctness held everywhere it was checked**, within the documented float
tolerance:

- **Speed (step 2):** spatial analytics with rarity sums is 19× faster (10.4×
  counting the one-off matrix build); without rarity sums 2.2×, against a bar
  of an order of magnitude. Karl August decided on 10 November to continue.
- **Coverage (step 3):** the global cover build reproduced today's matrix in
  all 123 partitions, in about 6 h fresh on 8 CPUs.
- **Identity and serving (steps 4–5):** the gate passed. The API serves from
  an in-process DuckDB store instead of PostgreSQL: equal results on all 25
  benchmark requests, faster on 20, 4× faster under load.
- **Sources (step 6):** complete; all 14 sources have adapters.
- **GBIF (step 7):** the bird-free wide table, `G` and the concordance are
  built from the 1 November snapshot. The wide table carries the record-quality
  columns, and the extracted records are kept as a private record-level table.
  GBIF-only and combined membership views are built by the production graph and
  served as coverage profiles; names link by exact binomial or one-to-one COL
  XR synonym (14 November).
- **Research (step 8):** the robustness grid and the edge-semantics census ran
  at scale; the other stages are blocked on inputs or review, listed below.

The replaced stages are retired (14 November; see Retirement): pairs, the
pair aggregator, the SQL analytics CLI, the old benchmark runner, the GoaT
downloader and the PostgreSQL loader. No scientific default changed.

## What exists

| Migration step | State | Code |
| --- | --- | --- |
| 1. Graph shell | Implemented and tested. Fixture gate run on 10 November: six of eleven wrapped stages equal, the rest differing only in paths, receipts and DuckDB/PMTiles bytes, which the step-5 content gate now compares. Cloud store round trip against the real private W&B store passed on 12 November. | `ark_pipeline/graph/`, `cli/ark.py` |
| 2. Matrix | Matrix, resolution-3 union, zones, spatial analytics and fine metrics implemented and equal to today's builders on synthetic fixtures. Coarse cache deliberately not ported (decided 13 November; see Production run). Gate and speed: see results below. | `ark_pipeline/matrix/` |
| 3. Coverage | Per-unit covers, reuse by key, resume, and matrix assembly from covers implemented. Fixture gate passed on 10 November; global gate passed on 12 November (853,484 units, matrix equal to today's in all 123 partitions, about 6 h fresh). The production plan (`serving_prepare`) now builds through it as `ark build production` (12 November); the first global production run passed on 13 November (see Production run). | `ark_pipeline/covers/` |
| 4. Identity, states, licences, decisions | Implemented, tested locally; served species columns are row-identical to the committed builder on a synthetic fixture. Sandbox gate passed on 12 November, together with step 5. | `ark_pipeline/concepts.py`, `evidence_states.py`, `licences.py`, `decisions.py`, `config/decisions/` |
| 5. Tiles and serving | Tile strategy decided; serving stages rebuilt from matrix outputs; content gate for DuckDB, PMTiles and Arrow; OpenAPI contract test. PostgreSQL replaced by an in-process DuckDB store after a sandbox benchmark. The API names species by ARK ID. Gate passed on 12 November. | `graph/content.py`, `graph/fixture.py`, `backend/store.py` |
| 6. Sources and profiles | Profiles done: the six `spatial_semantics_*.toml` files are profiles with inheritance, digests unchanged. Adapter contract, retained versions, source index and `ark sources` implemented; all 14 sources have adapters; 11 versions indexed in the private store; GoaT adapter byte-identical to the old downloader on two clades. Full GoaT re-acquisition with every field done, full tables persisted, old downloader deleted. Complete. | `ark_pipeline/profiles.py`, `config/profiles/`, `ark_pipeline/sources/`, `cli/sources.py` |
| 7. GBIF occurrences | Wide table, name mapping, `G` and concordance implemented and tested on fixtures. Pilot done; route, filters and columns decided (§17). Bird-free build done on the 1 November snapshot: 1.07 billion records, 276.9 million wide rows, `G` with 47.6 million entries, concordance in 3 minutes. Record-quality columns added. | `ark_pipeline/occurrences/` |
| 8. Research stages | Robustness grid and edge-semantics comparison implemented; the others are blocked on inputs or review (see below). | `matrix/robustness.py`, `spatial/edge_semantics.py` |

Karl August decided on 10 November 2026 to continue past step 2 after the
second speed measurement.

### Step 1: graph shell

- **Keys, content hashes, records, manifests** follow the
  [identity note](redesign_identity_partitions.md) (`graph/identity.py`,
  `records.py`). The preimage is stored in every record.
- **Code fingerprint** is the static import closure, hashed per module from the
  AST (`graph/fingerprint.py`). Subprocess entry points are declared; a test
  fails when a stage names a module in a string that its declaration misses.
- **Executor** (`graph/executor.py`): reuse by key, early cutoff, restore of
  persisted bytes, lazy rebuild of absent scratch, determinism failures reported
  rather than overwritten, write-time invariants, journal written after every
  stage, deadline stop. A test kills a build at random points and requires the
  resumed build to reach the same content hashes without recomputing finished
  stages.
- **Build diff and staleness explanation** compare stored preimages
  (`graph/diff.py`).
- **Equality gate** (`graph/gate.py`): bytes first, then Parquet row multisets,
  with an opt-in float tolerance that is reported per file.
- **Fixture graph** (`graph/fixture.py`): today's benchmark stages, unchanged,
  declared as stages. Settings are the normalized command line (no paths, no
  runtime flags) and the whole spatial profile.
- **Always-on profiling** (`graph/profiling.py`): nested spans with wall, CPU,
  utilization, peak RSS, block I/O, work counts and per-unit timings, stored in
  records. Deep sampling profiles, per-core utilization over time and wait
  time are not implemented.

- **Cloud store** (`sandbox/coreweave/scripts/graph_store.py`,
  `ark build fixture --cloud-store ENTITY/PROJECT`): blobs are the existing
  `file-<sha256>` artifacts and a manifest is a versioned artifact. A real
  round trip passed on 12 November. A synthetic two-stage graph was built
  against a separate private project. A second build root with empty local
  state then resumed it from the cloud journal: nothing was recomputed, and
  the content hashes matched (23 s to build and upload, 27 s to resume; the
  bytes were synthetic).

Not in step 1 yet: units and packs in records beyond a per-stage unit-hash
list. The production plan is a graph since 12 November (see
[Production graph](#production-graph)); a real global run of it has not
been made.

### Step 2: matrix

- `A` at resolution 7 is cell-major, one Parquet file per base cell, entries
  `(cell, species index, support bits)` sorted by cell then species, with one
  row group per resolution-2 parent as the unit of parallel work
  (`matrix/incidence.py`). The content hash is defined over unit hashes and is
  independent of Parquet encoding and batch size.
- Resolution 3 is derived per unit as a species union with OR-ed support
  (`matrix/ops.py`, `matrix/build.py`).
- `Z` is one artifact per framework with the same partitions; the boundary
  test is today's kernel, unchanged (`matrix/zones.py`).
- Spatial analytics (`matrix/analytics.py`) writes today's files with today's
  columns and row order: species ranges, stewardship, rarity sums, weighted
  range rarity and omitted species. Species classification stays SQL.
- Fine metrics (`matrix/metrics.py`) are `A·F` with `F` the species × metric
  flags from the serving SQL predicates. Counts are integers, so the 164-column
  output equals the list reduction exactly, including row order.
- Tests (`tests/test_matrix.py`): a hand-computed world, randomized comparison
  with a plain-Python reference, row-for-row comparison of all seven output
  files with `build_spatial_analytics` over six random worlds, H3 bit
  arithmetic against the library at pentagons, poles and the antimeridian, and
  byte equality across worker counts and batch sizes.

### Step 3: coverage

- **Units** are source concepts ([identity note §2.2](redesign_identity_partitions.md)):
  `iucn_sis:<id>` for range polygons and points, `hybas:<id>` for basins. A
  unit's output is its sorted unique `(cell, attribute code)` rows; the code
  packs route, presence, origin and seasonality into one integer, with 255 for
  an absent value (`covers/rows.py`).
- **Unit input hash** covers the unit's sorted eligible rows: attributes and
  the SHA-256 of the geometry as the reader returned it. For a point the
  hashed geometry is its latitude and longitude. The row policy acts only
  through which rows exist, so it is not a setting of the cover stage; the
  kernel settings are.
- **Ingest** (`covers/rows.py`) scans sources once and writes the row table,
  the excluded rows with their reason, the species-to-basin relationships and
  the omitted relationships. Eligibility, basin source resolution (lake first,
  standard fallback, IUCN islands) and the missing-geometry policy are
  today's, reused or reproduced and tested against today's functions.
- **Cover build** (`covers/build.py`) sends only rows of units with an unknown
  key to the kernel, through today's worker entry point. A source with no such
  row is not opened. Every row is checked against its ingested geometry hash.
- **Packs and index** (`covers/units.py`): many units per content-addressed
  Parquet pack, an index row per unit, repair and simplification audit rows
  beside each pack. The artifact hash is over `(unit ID, unit content hash)`,
  so incremental and clean builds agree. Packs are flushed by size, count or
  age; a stopped build keeps what was flushed and resumes by key lookup.
- **Assembly** (`covers/assemble.py`): covers are reduced to route bits,
  basins expanded through their species, entries spilled by work unit and each
  unit sorted and deduplicated alone. This replaces the global pair sort, the
  list export and the list-based matrix build. Finished partitions are
  recorded and reused.
- **Gates**: `ark gate matrices A B` compares two matrices by recomputed
  content hashes; `ark gate pairs PAIRS MATRIX` compares a pair file's distinct
  set with a matrix. Covers keep a cell once per attribute code, so the pair
  comparison is of sets, not of how many polygons cover a cell.
- Tests (`tests/test_covers.py`, 13): kernel output per attribute code, reuse
  after one changed species, order and batch independence of unit inputs,
  stop and resume, refusal of a source changed after ingest, mixed polygons,
  points and basins against today's archive pairs with route bits, basin
  resolution and omissions against `build_hydrobasin_index`, units larger
  than one row group, and the fixture stages through the executor.

**First global cover build (11 November): stopped out of memory.** On the
8 CPU, 32 GiB host, ingest of every registered archive took 29 minutes at
5.8 GB peak RSS and wrote 245 MB of cover rows (18.8 million basin-species
relationships, 15,044 omitted). The cover build was then killed (exit -9)
after 11 minutes and 40,960 stored units. The cause in the code: a unit is one
species across every source, and the builder held each open unit's cells in
memory until its last row arrived. Points come first, several archives can
carry the same species, and rows interleave within an archive, so open units
grew without bound; today's pair writer streams every row to disk instead.
Partial units are now held up to a 2 GiB budget and then moved to append-only
scratch files, read back when the unit closes (`spill_bytes`; a test forces
spilling and gets the same artifact hash). The rerun samples parent, worker
and cgroup memory every minute.

**Second global cover build (11–12 November, sandbox `34a2d57a`): complete and
equal to today's matrix.** Same host (8 CPU, 32 GiB), profile
`iucn-richness-fast-v3-partial-basins`, every registered archive:

| Phase | Wall | Peak RSS | Output |
| --- | ---: | ---: | --- |
| Ingest | 34.9 min | 5.8 GB | 7,596,798 rows; 18,846,651 basin-species relationships; 15,044 omitted; 17,890 excluded |
| Covers | 5 h 8 min (0.76 of 9 cores) | 15.5 GB | 853,484 of 853,484 units computed, 30,940,197,960 cover rows, 611 packs, 7.0 GB; 4.67 billion rows spilled |
| Assembly | 20.1 min | 15.5 GB | 115,408 species, 96,631,588 cells, 30,954,332,879 nonzeros, 5,793 units, 122 partitions |

The kernel took 116,545 CPU seconds; the slowest unit (`iucn_sis:15421`,
69.3 million cells) took 206 s. **Global step-3 gate: passed.** In the same
sandbox the matrix was also built from the stored 25 October lists, and
`ark gate matrices` found no difference in any of the 123 partitions (units
hash `89b49d8d…` on both, and in the GBIF sandbox `de6d244b`). The 15,044
omitted basin relationships equal the stored set, with none only on either
side. The cover route reproduces today's memberships globally, not only on the
fixture; the whole run, including both matrices and the gate, took 6.5 h. This is the first measured
fresh global coverage figure: **about 6 h end to end for coverage on 8 CPUs**,
which the redesign's speed plan asked for before setting an end-to-end target. The cgroup
stayed near 29 of 32 GB, mostly page cache; the spill budget held.

- **Unit reuse across retained builds** (12 November): a stage with
  `unit_priors` (covers, in the fixture and production graphs) gets the
  latest retained record of that stage under another key. Its files are
  linked if present locally and fetched from the store otherwise
  (`Context.priors`, removed after the stage runs). `UnitStore` then
  references every unchanged unit. With `--cloud-store` and
  `--keep-manifest`, a new sandbox recomputes only changed species instead of
  all 6 hours. The global covers are 7.0 GB in 611 packs, so the whole record
  is fetched. Profiling records the fetch as a `materialize priors` span.
  `tests/test_covers.py` checks the behaviour on a fresh build root with one
  changed species: one unit computed, two reused, and the same content hash
  as a clean build. The production run launched on 12 November uses a
  sandbox-local store, so a cloud-store build has to seed it first.

Not in step 3 yet: narrowing a matrix partition's inputs to the units that
touch it. The production plan reads covers since 12 November.

### Step 4: identity, missing-value states, licence classes, decisions

Karl August accepted the recommended choices on 10 November 2026. Nothing in
step 4 changes which evidence transfers or what is served.

- **Missing-value states** (`evidence_states.py`, `builders/species_metadata.py`):
  the four species evidence booleans each gain `<field>_state` and
  `<field>_reason`. The species build refuses an inconsistent row and reports
  per-state, per-reason counts (report version 5). Reasons and their meanings
  are in [methodology §10](../../methodology.md#evidence-states).
- **Licence classes** (`licences.py`): each of the 14 registered sources states
  `licence_class` and its `licence` text, and the catalogue loader refuses a
  source without them. The fixture graph's external inputs take their class
  from the catalogue, so records carry real classes. `ark publish-check
  MANIFEST --target T` exits 1 unless every checked record's class allows the
  target or a permission decision names that record. No route in the code
  publishes externally today (the `publish` functions are local generation
  swaps), so the check has no caller yet; any future export must call it.
- **Decisions** (`decisions.py`, `config/decisions/`): TOML, one schema, kinds
  taxonomy_change, crosswalk, ecosystem_evidence, geometry_exception,
  score_adoption and permission. Supersession must point at an earlier
  decision and cannot cycle. The reviewed ecosystem evidence is migrated as the
  first decision, naming its ignored file by sha256. The screened crosswalk is
  not yet recorded, because its artifact hash needs the data root.
- **ARK IDs** (`concepts.py`, `ark concepts update`): the registry and crosswalk
  edges described in [methodology §4](../../methodology.md#ark-species-ids-pipeline-redesign-step-4).
  Edge building raises unless transfer edges are exactly the crosswalk's safe
  set and all `equal`. Matrix files keep SIS IDs, so steps 2–3 hashes are
  unaffected; ARK IDs reach the matrix dimension and API in step 5. No registry
  has been minted from a real release.
- **Gate support**: `ark gate fixture --allow-added-columns` compares Parquet
  files over the baseline's columns and lists added ones, for "new fields
  alongside".

Checked locally: the committed and current species builders on an 8-species
synthetic fixture that reaches every state (safe match, missing GoaT row,
unsafe link, shared NCBI taxon, unresolved review, no candidate, placeholder
ID) give row-identical `species.parquet` over the served columns, with the 8
new columns added, and an identical `species_systems.parquet`. The served
species export selects explicit columns, so the new columns do not reach it.
The DuckDB `SpecInfo` tables copy every column, so `source.duckdb` and
`build.duckdb` gain them; readers select by name.

Deferred, deliberately: per-state counts in coarse cells and serving (until a
view uses them), GBIF per-record licences (step 7), match probabilities, and
the review workflow for decisions.

**Steps 4 and 5 gate (12 November, sandbox `5ab1bbf0`): passed, with the
documented float tolerance.** One fixture graph build ran every declared
stage, including serving rebuilt from the matrix, and was gated against the
`redesign-baseline` build with `--allow-added-columns --rtol 1e-12`, ignoring
`membership_generation` and `iucn_metadata_provenance` (both embed run- or
directory-specific values) and leaving out `boundaries`, which the fixture
does not build (the command is under [Running the gates](#running-the-gates-needs-authorization-for-a-sandbox-run)).
Over 17 stages and 1,284 files:

| Result | Files |
| --- | ---: |
| Byte-identical | 1,017 |
| Identical Parquet rows | 252 |
| Identical DuckDB tables (`source.duckdb`, `build.duckdb`, serving stores, with the step-4 columns added) | 4 |
| Identical decoded PMTiles | 4 |
| Within relative 1e-12 | 4 |
| Manifest JSON differing in bytes | 3 |

The four tolerance files are `species_ranges.parquet` and
`stewardship.parquet` from both `spatial_analytics` and
`spatial_analytics_matrix`. The exact run (`--rtol 0`) names the only
differing columns, `global_mapped_area_km2` and `mapped_area_fraction`: float
sums in a different order, as in the step-2 gate. The three manifests
(`receipt.json`, `prepared-inputs.json`, `serving.json`) differ only in
absolute paths, generation directory IDs, hashes and byte sizes of files that
themselves compare equal. `ark gate matrices` on the same build passed over
123 units. The species tables gained the eight step-4 columns, and no
baseline column changed.

### Step 5: tiles and serving

- **Tile strategy** ([redesign §10](redesign.md#10-serving)): keep today's
  on-demand resolution-7 tiles and the single tippecanoe pass for resolution 3,
  and feed both from the matrix.
- **Serving from the matrix** (`graph/fixture.py`): the fixture graph reruns
  today's `coarse_db`, `coarse_cache`, `prepared_inputs` and `tiles` commands
  as `*_matrix` stages. Their only change is whole-argument path swaps:
  resolution 3 from `matrix-res3/`, resolution-7 aggregates from
  `metrics-matrix/`, outputs in `matrix-serving/`. The gate maps those
  outputs onto today's layout.
- **A bridge, named as such:** `serving_tiles` trusts a fine-metric part only
  through a legacy receipt that names its resolution-7 source part. The
  `fine_metrics_matrix` stage writes those receipts beside its parts; they
  are a bridge until serving reads graph records, and the stage record stays
  the provenance. Resolution-7 cell species still come from the serving
  lists; the matrix holds the same memberships.
- **Content gate** (`graph/content.py`): PMTiles archives compare decoded
  vector tiles (layers, extents, and per feature its id, type, properties
  and geometry, as multisets) plus zoom range and layer metadata. DuckDB files
  compare schemas, then every table as a row multiset. Arrow files compare as
  row multisets. Generator strings and file history are ignored. Tests cover
  reordered input, a changed property, a dropped feature, a dropped duplicate
  row and an extra table.
- **API contract test** (`tests/test_serving_contracts.py`): the committed
  `openapi.json` must equal the schema the server declares. If the backend
  changes, the benchmark request set becomes a both-backends parity test.
- **PostgreSQL or DuckDB: DuckDB** ([redesign §10](redesign.md#10-serving)).
  A sandbox benchmark on the 25 October full candidate ran both backends on
  the same 25 requests: species pages, search and suggestions, cell detail and
  resolution-7 tiles. PostgreSQL 17 was tuned for 8 CPU and 32 GiB with C
  collation and trigram search; DuckDB ran in process with prebuilt sorted
  tables, normalized search keys and a trigram index. Results were equal in
  all 25 cases. DuckDB was faster at the median in 20 (default species page
  134 → 9 ms) and served 152 requests/s against 36 under 16 concurrent
  clients; PostgreSQL won only contains/fuzzy search and suggestions, by 2 to
  16 ms. Startup loads the generation in 17 s at 1.9 GB resident.
- **The backend move.** `backend/store.py` loads the serving exports into
  DuckDB plus NumPy indexes (CSR cell lists, a trigram index reproducing
  `pg_trgm` similarity at 0.3, accent folding reproducing `lower(unaccent())`,
  PostgreSQL float8 text for bucket weights) and answers every relational read.
  `backend/db.py`, `load_postgres.py`, `schema.sql`, `asyncpg`, the
  `db-configure`/`db-load` recipes and their two loader tests are removed;
  `openapi.json` is unchanged and its contract test passes. Coverage profiles
  now need separate export directories instead of separate databases. API
  tests run against a five-species Parquet generation through the real store
  (`tests/serving_fixture.py`), including a full-app startup test. One
  behaviour is now stricter by construction: the served relations are exactly
  the validated exports, since no load step can diverge from them.
- **ARK IDs in the API** ([redesign §4](redesign.md#4-identity-and-taxonomy)). The store
  attaches `ark_id` at load time from a concept-registry snapshot
  (`CONCEPT_REGISTRY_PATH`, joined on SIS over active concepts) and refuses a
  generation with any species the registry does not cover. Species rows,
  suggestions, cell species and the species-cells response carry `ark_id`;
  `/api/species/{ark_id}/cells` and `/assessment` take it. The matrix and
  exports stay keyed by SIS, so no gated hash changes and spatial-only
  species need no build-time join: `ark concepts update --species
  species.parquet` adds every served SIS ID to the registry. Analysis
  endpoints still take SIS IDs. `openapi.json`, the generated frontend types
  and the frontend's selection, highlight and cell-fetch code were updated
  together. Tests: the fixture store now loads a registry; a missing registry
  and uncovered species both fail loudly; `--species` adds a spatial-only
  species and `--edges` still needs a crosswalk.
- **Known leftover:** the expanded `cell_species.parquet` export is still
  written for small builds but no serving path reads it.

### Step 6: sources and profiles

Design and the deviations made while implementing:
[sources plan](redesign_sources.md).

- **Adapters** (`ark_pipeline/sources/`): `ManualAdapter` reads the inventory
  TOMLs (IUCN spatial, tabular and tables, HydroBASINS islands, the screened
  crosswalk). `UrlAdapter` covers single downloads and inventory downloads.
  `CommandAdapter` runs the existing geoBoundaries and IUCN catalogue crawlers.
  `GoatAdapter` crawls the API itself. `adapter_for` picks one from the
  catalogue entry.
- **Release checks, run against the real providers on 11 November** from an
  empty data root: all 14 sources answered. COL XR `2026-10-16-XR` and OTT
  `OTT-3.7.3` from their release listings, NCBI `2026-11-11` and the GBIF
  backbone `2023-08-28` from `Last-Modified`, GoaT `2026.11.11` from
  `resultFields`. The repository's own data root has only GoaT selected; it is
  stale (73 days against 28).
- **The source index is now the store of record.** `ark sources adopt` indexed
  11 versions whose blobs the private store already held, so nothing was
  uploaded: GBIF backbone, geoBoundaries ADM2, GoaT `2026-08-30`, HydroBASINS
  `v1c`, HydroBASINS islands, IUCN tabular, spatial and spatial tables
  `2026-1`, NCBI `2026-08-29`, OTT `3.7.3` and the dated tree. Three are not
  indexed yet: COL XR (acquired in the sandbox run below), the IUCN assessment
  catalogue (needs Karl August's IUCN token) and the screened crosswalk (its
  stored files do not match its `required_files`; an operator registers it).
- **Version IDs differ from two legacy directory names.** GoaT's version is
  `…--0bef48c1190f` but its legacy directory is `…--c7c27d07ba7d`; HydroBASINS
  is `…--788aa65b7fb1` against `…--c6cd94b2b0f3`. The old directories were
  named by a different file listing. The ID is the hash of the listing in
  `version.json`; the directories are left as they are.
- **GoaT compatibility**: the adapter's TSV projection is byte-identical to the
  old Node downloader on Hominidae (44 rows) and Primates (1,311 rows).
- **The old acquisition code is retired.** `ark sources update` acquires every
  stale automatic source in a profile and registers staged manual downloads when
  authorized; it writes the same `action-required.json` and exit code 2.
  `just sources-update` and `just sources-status` replace `download`, `update`,
  `check-sources` and `col-download`. `sources_sync.py` and the register, update,
  plan and targets commands of `sources_acquire.py` are deleted (`doctor`
  stays). `data-build` now builds from the selected versions and only
  `data-update` acquires. The release checks the old monitor ran were moved
  into the adapters: HydroBASINS archive links and geoBoundaries boundary IDs
  against their inventories, and the Red List API version for the three IUCN
  sources. Tests were ported or deleted with the code they covered.
- **The cloud store is the data root.** A local `acquisition/` is a cache of
  it: `ark sources pull --profile <catalogue profile> --pins <build profile>`
  restores every source a build needs, at the releases the build profile pins,
  verifies each file against the index and selects it. Sandboxes start this
  way; the GBIF pilot below pulls the IUCN tabular export through it.
- **GoaT re-acquired with every field** (sandbox, 11 November, GoaT
  `2026.11.11`, version `…--31c1f3ed578a`): 2,520,499 Eukaryota taxa, all 146
  fields, 253 pages of 9,990 in 2.06 h (about 24 s per page, bound by GoaT's
  attribute aggregation, not by the sandbox: load average 0.1). The version is
  5.35 GB: 0.41 GB of gzipped pages and 4.93 GB for the compatibility TSV. It is
  uploaded and current; COL XR `2026-10-16-XR` was acquired and uploaded in the
  same run (135 s). The `sources pull iucn-spatial` and `iucn-red-list-tabular`
  steps of the edge-census and GBIF runs restore from the cloud data root.
- **Full tables are persisted.** Built from the pages in 460 s: `taxa.parquet`
  has 2,520,499 rows and 158 columns (117 MB); `provenance.parquet` has
  23,460,892 rows (102 MB). Column types: 78 string, 59 list, 11 int64, 6
  float64, 4 date. 219 MB of storage per release is cheaper than 7.7 minutes in
  every build that reads them, so the decision is to keep them under `tables/`,
  keyed by the version hash. No stage reads them yet (consumers still read the
  TSV), so the graph stage that builds and stores them arrives with the first
  consumer. The TSV projection, 23 times the size of the tables, stays only
  until the consumers read `taxa.parquet`.
- **The Bun downloader is deleted** with its test, its catalogue `command`
  (GoaT's access is now `public-api`; the `goat` adapter key picks the
  adapter) and its lint and format entries in `frontend/package.json`.

### Step 7: GBIF occurrences

The decisions on route, filters, columns and mapping are in
[redesign §17](redesign.md#17-gbif-occurrence-evidence), together with the
filter funnel and extract numbers. What the runs showed:

- **The one-class pilot** (sandbox, 10 November) sampled 100 snapshot files
  in 14.2 s (640 MB received). Its single extract query over all 10,346 files
  then stalled for more than 25 minutes with no error, and the sandbox was
  stopped. Hence the chunked extract: one process per 400 files, each with a
  deadline, a kill and retry, and a marker per finished chunk.
- **The bird-free build** (sandbox `2818ccfb`, 11 November, snapshot
  `2026-11-01`):
  - The extract finished in 3,204 s: 1,065,662,162 records in 440 classes,
    15.2 GB.
  - The first attempt then failed at the wide step, because GBIF species keys
    are alphanumeric strings now. `taxon_key` is text throughout (§17).
  - DuckDB's progress bar wrote to stdout and hid the extract's JSON from the
    journal, so `gbif.connect` turns it off.
  - A restart inside the same sandbox did not survive: a process started from
    outside the sandbox's own process tree ends when the container's entry
    command does. The build was relaunched in a new sandbox (`de6d244b`) with
    four extract chunks at once and a driver that, on failure, holds for 45
    minutes and resumes in place when signalled, skipping finished steps.
- **The second bird-free build** (sandbox `de6d244b`, 11–12 November)
  completed: extract with four chunks at once (1,059 s), wide table (430 s),
  mapping, `A` from the stored 25 October lists (618 s), `G` and the
  concordance, then the robustness grid on the same `A`. Figures are in
  [§17](redesign.md#17-gbif-occurrence-evidence). Two fixes came out of it:
  the concordance went from a projected 6.5 h to 176 s, and the introduced and
  native counts, zero because of a case mismatch, were corrected by rebuilding
  the extract, wide table, `G` and concordance in the same sandbox. Only those
  counts changed (480,650 outside cells with an introduced record, from 0).
- **Record quality** (decided 12 November, §17): the extract keeps each
  record's GBIF ID, declared precision, issue flags and a media marker, and the
  wide table adds uncertainty bands, suspected-coarse and suspect-coordinate
  counts, `precise_records` and dataset IDs. The extracted records are kept as
  a private record-level table.
  - Rebuilt over the full snapshot with the same 1,065,662,162 records. The
    columns the corrected run had are row-identical in all 440 classes, so `G`
    and the concordance stand.
  - The wide step now groups large classes in species-key buckets: the
    dataset-key list cannot spill, and Insecta exceeded 20 GB in one pass.
  - 39.2% of records are precise (≤1 km, not coarse, not suspect), and 26.4%
    state no uncertainty.
  - `G`'s PRECISE bit now reads `precise_records > 0` (decided 12 November,
    §17), so the qualifying record itself must pass the screen. `G` and the
    concordance were rebuilt with it on 12 November (13 min in sandbox
    `541a0e92`): precise outside-range cells fell 2.6% (6,765,892 →
    6,589,725) and species with precise cells beyond the range's
    resolution-3 parents from 36,634 to 35,596. Nothing else moved.
  - The record table is 15.65 GB in 440 class files. Full figures are in §17.

### Step 8: research stages

Each stage changes no default. Two were feasible with compute alone and are
implemented; the rest wait on an input or a review that compute cannot replace.

- **Robustness grid** (`ark_pipeline/matrix/robustness.py`, fixture stage
  `robustness_grid`). Bucket scores are linear in the 30 threat × DNA joint
  flags serving already evaluates, so every specification is a 30-vector of
  joint weights and all of them are one product `A₃ · F · W`. Range rarity, the
  one non-linear factor, divides each species' column by its resolution-7 cell
  count. The grid has 24 specifications (Data-Deficient weight 2/0/1/4 × three
  DNA ladders × rarity off/on); specification 0 is today's default. Outputs:
  per-cell baseline score, top-5% membership and robustness, and per
  specification Spearman, top-1/5/10% Jaccard against the baseline and the count
  of zero-score cells in the top 5%. A plain-Python reference (bucket rules with
  NULL semantics, resolution-3 union, rarity) checks all 24 on three random
  worlds. The notebook's taxonomy-transfer, assessment-window and gap factors
  need columns outside the joint flags and are not in the stage yet.

  **At scale** (sandbox `de6d244b`, 12 November, the 25 October `A`: 115,408
  species, 40,383 resolution-3 cells): the derived resolution-3 matrix and all 24
  specifications took 461 s together. Against specification 0:

  | Specifications | Spearman | Top-5% Jaccard | Top-1% Jaccard |
  | --- | ---: | ---: | ---: |
  | Rarity off, other weights changed (11) | 0.972–0.998 | 0.735–0.954 | 0.841–0.938 |
  | Rarity on (12) | 0.591–0.625 | 0.195–0.201 | 0.146–0.156 |

  Of the 2,020 baseline top-5% cells, 1,620 (80%) stay in the top 5% under at
  least 95% of the 12 rarity-off specifications, and 98 (5%) under fewer than
  half. 128 cells outside the baseline top 5% enter it under half or more of
  them, and 2,443 cells reach it under at least one. No specification puts a
  zero-score cell in the top 5%. Reading: the Data-Deficient weight and the
  DNA ladder move the hotspot edge, not its core. The flat and exact-species
  ladders with Data-Deficient weight 0 move it most (top-5% Jaccard 0.79 and
  0.74). Range rarity answers a different question: it keeps a fifth of the
  top-5% cells whatever the other weights are. The map default (rarity off) is
  unchanged; this is a research output.
- **Edge semantics** (`ark_pipeline/spatial/edge_semantics.py`). The kernel
  reads an edge as a straight line in longitude and latitude. The geodesic
  reading is emulated without a new kernel: source edges are densified along
  great circles to 100 m segments and the unchanged kernel covers the result
  (any-touch v2). Fixture, measured locally (3.4 s, 89 MB):

  | Polygon | Planar cells | Only planar | Only geodesic | Largest edge deviation |
  | --- | ---: | ---: | ---: | ---: |
  | 20° strip at 0° N | 3,897 | 0 | 28 | 86 m |
  | 20° strip at 30° N | 2,878 | 2,717 | 2,700 | 42.4 km |
  | 10° strip at 60° N | 1,173 | 918 | 927 | 10.5 km |
  | 5° strip at 75° N | 271 | 33 | 32 | 1.5 km |
  | 2° strip at 85° N | 35 | 0 | 1 | 84 m |
  | 10° sliver at 60° N | 1,181 | 917 | 925 | 10.6 km |
  | 0.5° strip at 60° N, already dense | 57 | 0 | 0 | 0 m |

  The strips are 0.05° wide, so a 10 km bow moves the whole strip; a wide range
  changes only along its long edges. The bow is about R·Δλ²·sin 2φ / 16 and
  passes 100 m once an east–west edge spans more than about 1° of longitude at
  mid-latitudes. Whether this matters depends on how long real range edges are,
  so a sandbox census (`b5150307`, 11 November, fast profile) counted the
  eligible IUCN polygons by their largest edge deviation and covered a seeded
  sample of 60 polygons per bin both ways:

  | Largest edge deviation | Polygons | Species | Sampled cells (planar) | Cells changed |
  | --- | ---: | ---: | ---: | ---: |
  | under 10 m | 83,047 | 53,883 | not sampled | |
  | 10–100 m | 16,508 | 12,421 | not sampled | |
  | 100 m–1 km | 9,317 | 7,303 | 101,770,783 | 0.018% (largest polygon 0.78%) |
  | 1–10 km | 2,841 | 2,262 | 39,820,999 | 0.065% (largest polygon 2.9%) |
  | 10 km or more | 505 | 415 | did not finish | |
  | Total | 112,218 | 76,284 | | |

  Species are counted once, under their polygon with the largest deviation.
  87% of species never deviate by more than 100 m, a twelfth of a
  resolution-7 cell edge. Even in the 1–10 km bin the geodesic reading changes
  0.065% of cells. The 10 km bin did not finish inside the sandbox's 3 hours,
  because one polygon was still being covered after more than an hour, so the
  effect on its 415 species is not measured. Conclusion: the planar reading
  stays the default. Only the 415 species with edges bowing 10 km or more could
  change materially; densifying just those source edges would cost little if
  a review decides the geodesic reading matches the source maps.

**Not run, and why:**

| Stage | Blocked on |
| --- | --- |
| Unified expected-loss objective | A written specification and review of the objective |
| Backtesting | Historical source versions and period-correct taxonomy |
| Null models | Feasible; range rotations need re-coverage per permutation, so a design and a sandbox budget first |
| Gap distributions | A taxonomy-constrained placement model and its validation |
| Probabilistic taxonomy | An expert gold set for calibration |
| Area of habitat | An IUCN habitat → land-cover crosswalk |
| Uncertainty propagation | A model of correlated inputs and agreed wording |
| Browser aggregation | A publication-class decision for shipping the resolution-3 matrix |
| Incremental builds, change tracking | Covered by steps 3 and 1: per-unit reuse and build diffs exist; separating real change from reassessment needs a review rule |
| Roadmap §6 surfaces | Source acquisition (protected areas, KBAs, threats, climate) and review |


Host class for every number below: 8 CPU, 32 GiB, `python:3.13-bookworm`
(the sandbox reports 9 usable cores). Fast coverage mode. Private journals,
gate results and logs are in ignored `sandbox/coreweave/results/redesign-gate/`.

### Fixture gates (447,288,602 memberships, 90,029,921 cells, 866 species)

One sandbox ran the baseline fixture at `redesign-baseline`, the graph build,
both gates and a second independent graph build.

- **Step 2 gate: passed** at relative tolerance 1e-12. Resolution 3 and
  jurisdictions are row-identical to today's outputs. Species ranges and
  stewardship are within tolerance, and differ without it, as expected.
- **Step 1 gate: six of eleven wrapped stages equal; the rest differ only in
  ways that are not data.** `source_scan`, `crosswalk`, `pairs` (same rows,
  different order), `fine_metrics` (122 of 122 files byte-identical) and
  `spatial_analytics` passed. The others failed on: absolute paths written
  into `prepared-inputs.json` and `serving.json`; the timestamped membership
  receipt; a provenance column in `species.parquet` whose 8 differing rows
  embed the path of the reviewed-evidence file (baseline and candidate ran
  from different code directories); and DuckDB and PMTiles files, which the
  gate cannot yet compare by content. Tile content equality therefore remains
  open until step 5.
- **Byte stability of today's stages**, from the diff of two independent graph
  builds: `pairs.parquet` is not byte-stable (the diff reports it as a
  determinism failure of the wrapped stage), and files with paths, receipts,
  DuckDB and PMTiles differ. Early cutoff worked where bytes were stable:
  `metadata`, `fine_metrics` and `matrix` changed key only, and `matrix_res3`
  and `zones` were unchanged.
- **Time on the fixture:** today's spatial analytics 346 s; the matrix path
  243 s (matrix build 12 s, zones 172 s, analytics 59 s). The boundary
  intersection over 90 million cells, which is the unchanged kernel, dominates.

### Speed-plan experiment 2 on the stored 25 October generation

30,954,332,879 memberships, 96,631,588 cells, 115,408 species, restored from
the cloud store in 440 s.

| Phase | Wall seconds | Core utilization |
| --- | ---: | ---: |
| Matrix build from lists | 620 | 0.78 |
| Resolution-3 union | 268 | 0.86 |
| Zones (boundary intersection) | 265 | 0.88 |
| Analytics without rarity sums | 297 | 0.82 |
| Analytics with rarity sums | 1,238 | 0.34 |
| Fine metrics | 300 | 0.62 |

The matrix is 9.2 GB on disk in 122 partitions and 5,793 work units. The two
densest partitions are base cells 74 (1.10 billion memberships) and 52 (1.15
billion), about 132 s each to build, so they set the build's wall time. Peak
RSS of the coordinating process was 8.5 GB.

Equality with the stored outputs of the 25 October run:

| Output | Rows | Result |
| --- | ---: | --- |
| Fine metrics, 122 partitions | 96,631,588 | exactly equal, including row order |
| Resolution-3 lists | 40,383 | row-identical |
| Jurisdictions | 92,966,356 | row-identical |
| Omitted species | 26 | row-identical |
| Species ranges | 115,408 | within 1e-12 (the stored file predates `point_only`) |
| Stewardship | 1,047,624 | within 1e-12 |

**Today's SQL stage on the same sandbox**, same inputs, rarity sums included
(`cli.spatial_analytics`, 8 intersection workers, 4 SQL threads, 8 GB limit):
14,247 s (3 h 57 min).

| SQL phase | Wall seconds |
| --- | ---: |
| Jurisdiction intersections | 230 |
| Canonical uniqueness proof | 121 |
| Cell areas | 187 |
| Species range denominators | 119 |
| Stewardship aggregation | 525 |
| Range-rarity map sums | 13,058 |
| Verify and publish | 7 |

Every file of that run was then compared with the matrix outputs by streaming
both in row order: non-float columns are equal row for row, and the largest
relative float difference is below 1e-12 in every file.

| Output | Rows | Largest relative float difference |
| --- | ---: | ---: |
| Rarity sums, resolution 7 | 3,938,977,108 | 3.6e-15 |
| Rarity sums, resolution 3 | 1,875,807 | 1.8e-13 |
| Species ranges, with `point_only` | 115,408 | 1.7e-13 |
| Stewardship | 1,047,624 | 1.7e-13 |
| Omitted species | 26 | 0 |

**Speed gate.** Same host, same inputs, same outputs:

| Comparison | SQL | Matrix | Ratio |
| --- | ---: | ---: | ---: |
| Stage as it runs today, with rarity sums | 14,247 s | 1,503 s (zones 265 + analytics 1,238) | 9.5× |
| The same, counting the one-off matrix build | 14,247 s | 2,123 s | 6.7× |
| Without rarity sums | 1,189 s | 562 s (zones 265 + analytics 297) | 2.1× |

The stage is cut from about four hours to 25–35 minutes, just short of the
order of magnitude the redesign asked for. The gain is almost entirely rarity
sums (13,058 s to about 940 s); the rest of the stage is 2.1× faster. Rarity
sums are still write-bound in the matrix path: one process writes 3.9 billion
rows while the workers wait at 34% utilization.

### Second run, after optimization

The same sandbox class and inputs, later on 10 November, with four changes:

- **Rarity sums are written by the workers.** Each worker encodes and writes
  its own partition, so resolution-7 rarity sums are now a directory,
  `rarity_sums_res7/base_<n>.parquet` (122 partitions, 1.6 GB), not one file.
  Rows keep the SQL builder's order within a partition, and partitions are in
  base-cell order. Nothing else in the repository reads that output.
- **Label columns are dictionary-encoded while writing.** Readers still see
  plain strings.
- **The resolution-3 union scatters into a small table** instead of sorting
  every entry.
- **Source support is reduced in one pass**, and the scheduling window is wider.

| Phase | First run | Second run |
| --- | ---: | ---: |
| Matrix build (unchanged) | 620 s | 619 s |
| Resolution 3 | 268 s | 162 s |
| Zones (unchanged) | 265 s | 262 s |
| Denominators | 296 s | 286 s |
| Rarity and weighted sums | 941 s at 19% utilization | 202 s at 82% |
| Analytics with rarity sums, total | 1,238 s | 489 s |

| Comparison | SQL | Matrix | Ratio |
| --- | ---: | ---: | ---: |
| Stage as it runs today, with rarity sums | 14,247 s | 751 s (zones 262 + analytics 489) | 19.0× |
| The same, counting the one-off matrix build | 14,247 s | 1,370 s | 10.4× |
| Without rarity sums | 1,189 s | about 550 s (zones 262 + denominators 286) | 2.2× |

What was checked in this run:

- Resolution-3 lists and omitted species are row-identical to the stored
  25 October outputs; species ranges and stewardship are within 1e-12.
- Rarity sums have the same row counts as the first run (3,938,977,108 and
  1,875,807) over the same cells (96,631,588 and 40,383), with string label
  columns and the expected labels.
- Each (species, system) pair spreads one unit over its cells, so rarity plus
  point-only rarity must total 246,210. Resolution 3 totals 246,209.99999995;
  resolution 7, summed by DuckDB over 3.9 billion rows, totals
  246,210.00002837 (relative 1.2e-10). Per bucket the two resolutions agree
  within 1.7e-10.

What was not checked: the second run's rarity sums were not compared row by
row with the SQL stage, because that reference took four hours to produce and
was not kept. The evidence that values are unchanged is local: on a
22-million-row synthetic matrix the new output is bit-identical to the
first-run code's output. The 1e-10 residuals above are attributed to DuckDB's
summation over billions of small values, which is plausible but not verified.

The denominators phase barely moved, so source support was not its limit at
scale. It and zones (262 s of polygon intersection, shared with today's
stage) are now the largest parts of the stage.

### Step 3 gate on the fixture

Same sandbox class, fast mode, 1,000 sampled polygons of 866 species. The
reference is the wrapped `pairs` and `lists` stages of the same build; the
step-1 gate had already shown those rows equal the `redesign-baseline` run.

| Check | Result |
| --- | --- |
| Matrix from covers against matrix from today's lists, by content hash | Equal: species dimension and all 122 partitions |
| Today's pair file against the cover-built matrix | Equal sets: 447,288,602 pairs, 866 species, none only on either side |
| Step-2 gate, now including fine metrics | Passed: 122 metric partitions and resolution-3 lists row-identical, analytics within 1e-12 |
| Incremental build (766 of 866 units reused) against a clean build | Same content hash |

| Stage | Today | From covers |
| --- | ---: | ---: |
| Coverage | pairs 156 s | covers 154 s (kernel time 1,019 core-seconds) |
| To a matrix | lists 54 s + matrix 12 s | assembly 13 s |
| Stored | pairs 94 MB, lists 467 MB | covers 93 MB |

Coverage costs the same, as intended: the kernel is unchanged. The list
export disappears. A build that adds 100 units to 766 existing ones ran the
kernel for those 100 only.

The first run of this gate failed and found a bug: Parquet splits a row group
above 2²⁶ rows silently, so the largest species were stored in several groups
while the index named one, and the assembled matrix lost entries. Units are
now written as whole numbered groups and read back with a row-count check; a
matrix work unit above that size raises instead of splitting.

The fixture holds polygons only. Points and basins are covered by local tests
against today's code, not by a sandbox gate.

Total sandbox cost of all runs: about $19 of the $150 budget at that point. By the
CoreWeave console it was about $35 before the 11 November runs, which reserve at
most $41 more (caps of $6.81, $17.02 and $17.02); the first of them stopped after
under an hour.


## Findings that affect the design

1. **Nonzeros: 30,954,332,879** resolution-7 memberships over 96,631,588
   cells, 18,492,398 at resolution 3. That is larger than the "several
   billion" the identity note assumed. Its three assumptions held in the
   sandbox: partitions were streamed, the densest partition (1.15 billion) fit,
   and resolution 3 is small. The stored matrix is 9.2 GB.
2. **Float sums cannot be byte-equal to the baseline.** The SQL engine's
   summation order is not fixed. The matrix path uses one fixed order, so it is
   deterministic, but area sums and fractions differ from the baseline in the
   last bits. Integer columns and cell fractions are exactly equal. The gate
   uses a relative tolerance (1e-12 locally, the tolerance the earlier replay
   used). Karl August accepted this on 10 November 2026; the rule is
   written into [redesign, Correctness](redesign.md#correctness).
3. **Some wrapped outputs are not byte-stable by construction**: files with
   timings or absolute paths (`selection.json`), DuckDB files and receipts.
   They lose early cutoff. DuckDB, PMTiles and Arrow files now compare by
   content (step 5); JSON manifests with paths still fail on bytes.
4. **`membership_generation` is the hash of a receipt with timestamps.** It is
   written into analytical outputs, so the `lists` record includes
   `receipt.json`, and two runs never agree on that column. The step-2 gate
   therefore compares matrix and SQL outputs inside one build, and the step-1
   gate excludes the column by name. Replacing the label with a content
   hash is an output change and belongs in its own stage.
5. **The benchmark fixture never builds rarity sums or weighted rarity.**
   They are covered only by the local comparison with the SQL builder.
6. **Per-core throughput is the limit, not spills.** Analytics processed about
   16 million memberships per core-second. The matrix path scales linearly and
   never spilled, but reading and decoding 31 billion entries costs about as
   much as the SQL engine's work on the compressed lists.

## Production graph

`serving_prepare` builds from sources through `ark build production`
(`ark_pipeline/graph/production.py`); there is no other route. Stages, in order: `cover_rows`, `covers`,
`matrix`, `lists` (the matrix exported as today's list generation, which the
unchanged builders read), `boundaries` (only without `--municipality`),
`metadata`, `coarse_db`, `coarse_cache`, `fine_metrics`, `zones`,
`spatial_analytics`, `prepared_inputs` and, with `--tiles`, `tiles`. Keys hold
placeholders such as `<run>` and `<crosswalk>`, never paths or runtime flags,
so a rerun after a failure reuses every finished stage. Outputs under
`benchmarks/` are refused. `tests/test_production_graph.py` checks the order,
the optional stages, the keys and that every subprocess entry point is
declared. The sandbox driver is
`sandbox/coreweave/results/redesign-gate/production_driver.py`. `ark build
production` stops at tiles, so after it the driver runs the three stages
`serving_prepare` appends: DNA evidence, global phylogenetic scores and
opportunity aggregates. Without them the bundle would lack the main score.

### Production run, 12–13 November (sandbox `4e1b7255`)

The first global `ark build production` passed on one 8-CPU, 32 GiB host:
6.13 h in total, about $10.4. The bundle is `ark-production-bundle:v0` in
the private store (16.0 GB). Stage times come from file times, because the
graph's stage records were not bundled. They are accurate to about a minute:

| Stage | Time |
| --- | --- |
| Restore inputs and foundation | 3.3 min |
| `cover_rows` | about 26 min |
| `covers` | about 3 h 45 min |
| `matrix` | about 12 min |
| `lists` | about 7 min |
| `metadata`, `coarse_db`, `coarse_cache` | 194 s, 4 s, 107 s |
| `fine_metrics`, `zones`, `spatial_analytics` | about 5 min, 4 s, about 4.5 min |
| `prepared_inputs` | about 13 min |
| `tiles` (retry) | 601.6 s |
| Serving validation, DNA, phylogenetic, opportunities | 1.2 s, 38.6 s, 149.3 s, 657.7 s |

- **Matrix.** 115,408 species, 96,631,588 cells, 30,954,332,879 nonzeros
  and 122 partitions, the same as the gate.
- **Phylogenetic generation** (`1ed9b572…`, `rooted-gap-bounds-v2`). It has
  2,294,776 tree tips, 171,604 species and 150,270 assessed scored tips, and
  it fills `gap_upper_myr`. It replaces the stale 25 October generation. The DNA
  generation is identical to October's.
- **Tiles crash.** The first `tiles` attempt died after tippecanoe with a
  DuckDB 1.5.3 segmentation fault in `validate_coarse_metrics`. That fault was
  in a second `read_prepared` call made after the build. The prepared files
  were already validated before the build, and `map_serving` now proves that
  every prepared file, including the report, is byte-unchanged (identity
  check) instead of revalidating. The retry passed. The DuckDB fault itself
  was not reproduced.
- **Served locally.** Granian and Vite served the bundle from an external
  drive. The backend accepted the new phylogenetic generation. All three
  score modes (buckets, expected loss, upper expected loss) answer
  `/api/species` in 13–74 ms. `/api/stats` reports 173,498 species and
  96,631,588 resolution-7 cells.
- **Coarse cache: not ported (decided).** `coarse_cache` takes 107 s and
  `lists` about 7 min, against 5 h 10 min for the graph stages. Porting the
  list consumers to read the matrix would save at most about 2%, and it
  would add a second implementation that has to be gated. `lists` stays as
  the adapter. Covers is where speed matters.

### Speed: parent-side sort of covers

Covers dominated the 12 November global gate: 5 h 8 min, 116,545 kernel
CPU-seconds at 0.76 utilization. The parent merges each unit's rows
with a cell-then-code `lexsort`. It now packs both into one `uint64` key: a
resolution-r H3 cell varies only in its 7 + 3r base-cell and digit bits, and
the code needs 25 bits (route bit and three attribute bytes), so one in-place
sort orders both for r ≤ 10 (`covers/build.py`, `_sorted_unique`). It falls
back to `lexsort` above that, and returns already-sorted single-code input
unchanged. Measured locally on 10 million rows: 3.34 s to 0.5 s for unordered
input, 0.4 s to 0.11 s for ordered input. The order and output are identical
to `lexsort` (`tests/test_covers.py`, resolutions 0–11). The production run
started after this change and took about 3 h 45 min for covers, compared with
5 h 8 min in the gate (−27%). The inputs were the same. The gate's host
reported nine cores, so not all of the drop can be credited to the sort.

## Retirement, 14 November

Each replaced stage was retired only after its replacement was equal on the
fixture and, where it runs globally, on the global data:

- **Lists.** The 12 November production run's list generation, exported from
  `A`, equals the 25 October generation built by the pair aggregator: 489 of
  489 Parquet files, 31,069,537,631 rows, identical per-file row multisets
  (count, hash sum and hash xor) and schemas. The covers matrix matched today's
  in all 123 partitions (step 3).
- **Spatial analytics.** The graph's `zones` and `spatial_analytics` stages
  equal the SQL builder within 1e-12 relative tolerance (step 2 gate).
- **Removed:** `cli/spatial_pairs.py`, `spatial_aggregate.py`,
  `cli/spatial_analytics.py`, `benchmark_pipeline.py`, `benchmark_stage.py`,
  `sources_check_hydrobasins.py` (replaced by `just spatial-doctor`),
  `sources_sync.py`, the GoaT downloader, and the PostgreSQL loader and schema. `just data-benchmark OUTPUT` now runs
  `ark build fixture`; `data-build` runs only the graph.
- **Kept as test references:** the SQL builder
  (`builders/spatial_analytics.py`) and `aggregation/species_lists.export_serving_lists`,
  which the equality tests compare the matrix path against.
- **Retirement gate (sandbox `8e1d12be`, 14 November, 1.5 h, about $2.6):
  passed.** The `redesign-baseline` fixture run against `ark build fixture`
  from the retired tree, every declared stage at rtol 1e-12 (ignoring
  `membership_generation` and `iucn_metadata_provenance`, added columns
  allowed): lists 489/489 files with identical rows; metadata, coarse DB and
  cache, 257 tile files and 122 fine-metric partitions identical in content;
  spatial analytics identical except `species_ranges` and `stewardship`, whose
  float sums are within tolerance. At rtol 0 only those two files differ
  (summation order). Pairs against the matrix: 447,288,602 = 447,288,602
  entries, 866 species, none on one side only. A second build over the same
  store reused every stage in 4.4 s. Baseline 36.5 min, graph build 21.4 min.

## Running the gates (needs authorization for a sandbox run)

```sh
# Baseline reference, once, from the redesign-baseline tag (its recipe syntax):
just data-benchmark --output-root BASELINE
# One graph build runs today's stages and the matrix stages into RUN:
just ark build fixture --output-root RUN --build fixture
# Step 1: wrapped stages against the baseline. The membership label differs
# between any two runs (finding 4), so it is excluded and listed in the result.
just ark gate fixture BASELINE RUN --ignore-column membership_generation --rtol 1e-12
# Step 2: matrix outputs against today's outputs of the same build, which
# share one membership generation:
just ark gate fixture RUN RUN --stage matrix_res3 --stage spatial_analytics_matrix --rtol 1e-12
# Steps 1, 2, 4 and 5 at once: every declared stage, including serving rebuilt
# from the matrix, against the baseline (what the step-4/5 sandbox run does).
# `iucn_metadata_provenance` embeds the reviewed-evidence file's absolute path,
# which differs when the two builds run from different code directories. Pass
# every stage but `boundaries` with --stage when the fixture supplies boundaries.
just ark gate fixture BASELINE RUN --ignore-column membership_generation \
    --ignore-column iucn_metadata_provenance --rtol 1e-12 --allow-added-columns
# Byte stability and staleness: build again elsewhere and diff the manifests.
just ark diff STORE/manifests/fixture.json STORE/manifests/second.json
```

Per-stage and per-unit timings are in each record's `profile`.

## Next

1. Retirement is done (see Retirement); the global production run and the
   local serving of its bundle are done (see Production run).
2. Seed the cloud store on the next production build that has new inputs. The
   private production driver now passes `--cloud-store`, so its records, covers
   (7.0 GB) and tiles persist and later updates reuse units. Rerunning the
   unchanged 12 November build only to seed it would cost about $10 and 6 h for
   no new data. The coarse-cache port is dropped (see Production run).
3. Further speed: profile the denominators phase at scale (it did not respond
   to the local hot spot). Storing the matrix in list form was measured
   locally and does not read faster, so it is dropped.
4. GBIF: a review of the outside-range and concordance wording before any of
   it reaches the site, and `isSequenced` when the marker-diversity work
   needs it. Synonym mapping (`col-synonym`) and the footprint test are done
   (redesign §17); the global footprint run puts 31.4 M of 245.4 M records of
   mapped species beyond their range and stated uncertainty.
5. Step 8: each blocked stage needs the input or review named in its row.
