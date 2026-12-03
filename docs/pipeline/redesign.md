# Pipeline redesign

This is a design proposal, not an implementation specification, an adopted
architecture or measured performance. It does not authorize data acquisition,
global builds, cloud jobs, database loads or changes to scientific defaults.
Timings marked as targets are projections that need to be checked on the benchmark fixture.

## How to read this

The document fixes the **big decisions** and leaves the **implementation** open.
Whoever builds it is expected to design the details themselves, and may find
better ones than the sketches here.

- **Decided** marks a choice already made. Change it only with new evidence,
  and propose the change explicitly before acting on it.
- **Open** marks questions the implementer answers. Sketches, names, formats and
  command lines in this document are illustrations, not requirements.
- **Before implementing** marks the important parts. For each one, think through
  how it should be built, write the design down briefly (a short note or a section
  in this document), and check it against the decided constraints before
  writing code. Several of these choices are hard to reverse once data is
  stored in them.

## Goals

1. **Include the full research agenda.** The design has a defined place for every
   current stage, every optional enrichment and every item in
   [roadmap §8](../roadmap.md#8-long-horizon-research-and-engineering-problems):
   unified sequencing objective, backtesting, null models, gap distributions,
   probabilistic taxonomy, area of habitat (AOH), edge semantics, uncertainty
   propagation, browser aggregation, incremental builds and change tracking.
2. **Better.** Missing evidence, provenance, licence class and human review
   become structural properties rather than conventions maintained stage by stage.
3. **Much faster.** Everything after coverage should take minutes instead of hours,
   a source update should take minutes, and any new score should recompute globally
   in seconds. The geometry kernel stays as it is (targets, see [Speed plan](#speed-plan)).

**Non-goals.** The redesign itself changes no scientific default. New scores,
spatial profiles and evidence rules ship as separate stages, each with its own
diff report and biological review. They never ride along with an engineering change.

## Decided

The decisions every part of the design must respect:

1. **Reproduce first.** The new core first reproduces the current build exactly
   (see [The governing rule](#the-governing-rule)).
2. **Test in CoreWeave sandboxes**, except quick 1–2-core checks on the MacBook
   (see [Where tests run](#where-tests-run)).
3. **The geometry kernel stays.** h3ronpy, h3 and shapely/GEOS, unchanged. Fast
   mode is the default; correct mode is a manual, later build.
4. **No new language.** No Rust rewrite. Python with the existing native
   libraries, plus NumPy/SciPy-style array work. Compile a loop only when a
   profile proves it slow.
5. **A matrix-centred core.** Aggregation works on a sparse species × cell
   incidence matrix instead of relational joins and spills. This is the main
   speed idea, so it is decided. How the matrix is built and stored is open.
6. **Incremental by content.** Outputs are identified by their inputs, code and
   configuration, so unchanged work (especially per-species coverage) is reused.
7. **Cloud-first storage.** Sandbox disk is working space. The private cloud
   store (200 GB cap) holds only what must persist. The external SSD stops being
   the data root.
8. **Three data tiers.** Source as received, full tables keeping every field,
   and a lean serving projection.
9. **GBIF is a separate evidence layer**, built as a wide species × cell table on
   H3, never merged into IUCN range membership.
10. **Taxonomic scope is one setting.** Birds are excluded everywhere until
    bird range data is approved, and are added later as a clean extension.
11. **Acquisition is rewritten**, one adapter per source. IUCN spatial downloads
    stay a manual step with a checklist.
12. **Missing is not zero, and licences propagate.** Missing evidence keeps its
    reason. Outputs inherit the most restrictive licence of their inputs.
13. **Correct and fast, both.** Correctness is proven, not assumed, and speed is
    never bought by weakening a check (see [Correctness](#correctness)).

## The governing rule

The new core must first reproduce the current build exactly: identical membership
multisets, lists, metric columns, serving tables and tile contents on the
benchmark fixture. Only after that does any stage produce new output. This rule
is about debuggability, not scope. If outputs change during a rewrite, you cannot
otherwise tell a bug from a science change.

**The baseline** is the git tag `redesign-baseline`. Its reference outputs are
produced once, in fast mode, by running that commit's pipeline on the benchmark
fixture in a sandbox, and stored with their hashes. Every equality gate compares
against them. **No full global run is part of the redesign.** A full comparison
is optional, later, and needs its own authorization.

## Correctness

Speed is the reason for the redesign. Correctness is the condition for it. A
faster stage that cannot show it is correct does not ship. Every stage meets all
of these:

- **Equal to the baseline.** Byte-for-byte or multiset-equal outputs on the
  benchmark fixture before the old stage is retired. Any difference is a bug until
  proven otherwise. If a change in output is intended, it is a separate stage
  under the non-goals rule.
- **One stated exception: float sums.** Decided 10 November 2026. Columns that
  are sums of floats (mapped areas, area fractions, rarity sums) are compared
  with a relative tolerance of 1e-12, the tolerance the earlier
  [spatial analytics replay](../performance/spatial_analytics_optimization.md)
  used. The SQL engine adds in no fixed order, so the baseline's last bits are
  not reproducible even by the baseline. The new path adds in one fixed order
  (cell order within a work unit, then unit order) and is deterministic. The
  tolerance applies to float columns only: integer, string and boolean columns,
  row sets and row order stay exactly equal, and every gate result names the
  files that needed the tolerance.
- **A slow reference implementation.** Each matrix or tree operation has a
  short, obviously correct reference implementation (plain Python or SQL over
  the same inputs). Randomized tests compare the fast path with the reference on
  many small generated inputs. The reference stays in the test suite after the
  port, so later optimizations are checked against it too.
- **The hand-computable synthetic world** (§11). Expected values are written by
  hand, never generated by the code under test.
- **Spatial edge cases** for anything touching geometry or cells: edges,
  vertices, holes, antimeridian, poles, pentagons, and resolution 3 as a union
  rather than a sum.
- **Invariants checked at write time** (§11): counts reconcile, denominators
  match, IDs are unique and sorted where claimed, scores stay in bounds, no
  excluded taxon appears. A failed invariant stops the build. Nothing falls back
  silently.
- **Deterministic.** The same inputs, code and configuration give identical
  bytes, so a hash comparison is a valid equality check. Outputs do not depend
  on worker count, thread count or batch size; a test builds the synthetic world
  with different values of each and compares hashes. OS and CPU architecture
  are part of an output's identity, because bitwise-equal geometry results
  across arm64 and x86-64 are not shown.

Checks are designed to be cheap: invariants are computed while writing, from
data already in memory, and the expensive comparisons run in tests and gates,
not on every build. So correctness costs test time, not build time. When a
check and a speedup conflict, keep the check and find another speedup.

## Where tests run

**All redesign testing runs in a CoreWeave sandbox**, using the existing
[CoreWeave tooling](../../sandbox/coreweave/README.md) (`just cloud-run`,
`just cloud-watch`, `just cloud-stop`). The only exception is a check that uses
1–2 cores and finishes quickly, within a few minutes, on Karl August's MacBook.

| Runs locally | Runs in a CoreWeave sandbox |
| --- | --- |
| Unit tests and the hand-computable synthetic world | Benchmark-fixture runs and every migration equality gate |
| Single-stage checks on tiny fixtures | Speed experiments and any timing used as evidence |
| Lint, type checks, docs | Full-output comparisons and global builds |
| | Anything that needs more than 1–2 cores, large memory or long runtimes |

- **Timings count only from the cloud.** Performance numbers are measured on a
  recorded sandbox host class, so before/after comparisons use the same hardware.
  MacBook timings are not evidence.
- **The data policy applies to cloud transfers.** Review exact inputs and
  destinations before any upload. Keep payload manifests, logs and results in
  ignored `sandbox/coreweave/results/` or private storage, as
  [DATA_POLICY.md](../../DATA_POLICY.md) requires.
- **Stop sandboxes after each run** and confirm cleanup. Retain the manifests and
  resource samples the run produced.
- If a check is borderline, run it in the cloud.
- Sandboxes read from and write to the cloud store (§16). Large inputs such as
  GBIF snapshots never pass through the laptop.

## Where time goes today

From the [25 October FAST run report](14_fast_run_report_2026_10_25.md) and
[resource evidence](13_resource_evidence.md):

| Observation | Value |
| --- | --- |
| Continuation build (pairs and fine outputs reused) | 3 h 49 m |
| Spatial analytics share of that | 184.5 min, 80.6%, at 1–2 cores |
| Peak process RSS / container limit | ~28.5 GB / 32 GiB, with large DuckDB spills |
| Worker filesystem use | ~2 TB (not an isolated scratch measurement) |
| Tiles | 812.7 s |
| Prepared-input validation (re-scan) | 373.2 s |
| Species metadata scan | 272.0 s |
| Extreme single polygon coverage | ~188 s |
| Fine cells / mapped species / jurisdiction memberships | 96.6 M / 115,408 / 93.0 M |

No measured fresh end-to-end runtime exists. The pattern that stands out is that
general-purpose relational joins and spills operate over data that is really
one sparse cell × species matrix. The design is built around that matrix.

## Principles

These guide the open choices. They are not implementation rules.

- **One identity rule.** An output's identity follows from its code, inputs and
  configuration. Resume, staleness, provenance and incremental builds should
  all follow from that one rule rather than from separate mechanisms.
- **Integers in the hot path.** Species and cells as compact integers; strings
  stay in dimension tables.
- **Matrices over joins.** Tabular engines handle genuinely tabular work only.
- **Reduce late, and record each reduction.** Evidence type, seasonality and
  origin survive into the core membership. Every reduction is a named step.
- **Keep every field; serve a projection** (§3).
- **Missing has a reason.** Evidence fields carry typed states, never bare nulls.
- **Validate at write time.** Writers record counts, hashes and invariants as
  they write, so readers do not re-scan.
- **Everything is profiled.** Every stage reports detailed timing, work counts
  and resource use, down to phases and units (see [Profiling](#profiling)).
- **Use the cores you pay for.** See [CPU utilization](#cpu-utilization).

## Architecture

### 1. Stage graph and artifacts

**Decided.** Stages form a dependency graph. Each output is immutable and
identified by its stage, code, inputs and configuration, so a build reuses
anything unchanged and reruns the rest. Per-species (or otherwise partitioned)
work must be reusable at that granularity. Every output records what it was
made from, its counts and hashes, and its resource use.

This should replace today's per-stage receipt checks, checkpoint logic,
generation compatibility checks and the special handling of optional
`--phylogenetic`, `--dna-evidence` and `--spatial-analytics` flags.

**Decided in [identity and partitions](redesign_identity_partitions.md):** keys
of stage, code, environment, declared settings and input content hashes, with
code fingerprinted as each stage's import closure; per-unit reuse through
content-addressed packs; staleness explained as a diff of stored key preimages.

**Open.** Whether the graph is in-house or a small existing library; the earlier
sketch assumed a few hundred lines in-house with no heavy orchestrator.

### 2. Profiles

**Decided.** A build is described by one declarative, versioned profile:
sources and versions, spatial semantics, resolutions, zone frameworks, enabled
stages and scores. The six former `spatial_semantics_*.toml` files are now
profiles in `config/profiles/`, with `extends` for shared settings (step 6; see
[sources and profiles](redesign_sources.md#4-profiles)). The benchmark fixture, the synthetic public pack, the full
global build, historical backtest builds and robustness scenarios are all
profiles, and a scenario shares every upstream output it does not change.

Parameters the profile must be able to express:

| Parameter | Values |
| --- | --- |
| Coverage mode | fast (default), correct (manual) |
| Membership | any-touch, overlap-threshold |
| Edge semantics | planar (today), geodesic (reserved) |
| Simplification | none, tolerance |
| Basins | full, partial |
| Passage | on, off |
| Habitat | range, area of habitat |
| Excluded taxa | birds by default (§18) |
| Occurrences | off, GBIF (§17) |

**Open.** File format, naming, inheritance between profiles and scenarios, and
which settings are part of an output's identity.

### 3. Sources and history

**Decided.**

- Every source goes through one common adapter contract: detect a release,
  fetch it or register a manual download, validate it, record its licence class
  and report whether it is stale.
- **Every acquired version is retained**, indexed by source version and by the
  date it describes. Backtesting and change tracking depend on this, and
  historical versions cannot be recovered later.
- Provider terms and authorization stay manual. The adapter only records that
  they were satisfied.

**Three data tiers.** Every source passes through the same tiers:

| Tier | Holds | Read by |
| --- | --- | --- |
| Source | The download exactly as received, immutable, with version, checksum and citation | Rebuilds, audits |
| Full tables | Every field the source provides, cleaned and keyed by source ID (and cell, where spatial), with ARK IDs attached through the crosswalk, in a columnar format | Stages, notebooks, new features |
| Serving | Only the columns the map and API use | The website |

A columnar format means an unused column costs storage, never compute. A new
feature should be a new projection, not a new download.

**Acquisition requests every field a provider offers.** GoaT is the first case:
the downloader requests 51 of the 146 taxon fields GoaT offers (checked 10
November 2026). The missing 95 are mostly per-project sequencing status (about
70 projects, such as VGP, DToL, ERGA, B10K), plus first-assembly dates, BUSCO
and assembly details, sample collectors, inferred ploidy and UK legislation
lists. Per-project status and first-assembly dates matter for sequencing
evidence and backtesting.

**Acquisition is rewritten, not patched.** Today it is about 2,900 lines across
eight scripts in two languages (`sources_acquire.py`, `sources_sync.py`, the
IUCN, ADM2, HydroBASINS and GoaT downloaders, and the GoaT provenance and IUCN
detail fetchers). There are two kinds of source:

- **Automatic sources** (GoaT, NCBI, COL, GBIF, geoBoundaries, HydroBASINS, the
  IUCN assessment API) run in a sandbox and write straight to the cloud store.
- **Manual sources** (IUCN spatial data, later BirdLife bird ranges) need an
  account, an approved request and the website's download flow. Earlier attempts
  to script that flow failed ([IUCN browser downloads](03_iucn_browser_download.md)),
  so it stays a person or browser-agent step. The adapter makes everything
  around it cheap: detect a new release through the IUCN API, list exactly what
  to download, then validate, upload once and verify. IUCN releases come about
  twice a year, so the goal is a checklist, not automation.

**Open.** The contract's exact interface, the full-table schemas per source, the
language of each adapter, how releases are detected per provider, and how field
provenance (such as GoaT's direct/ancestor/descendant values) is represented.

**Before implementing:** design the adapter contract and the full-table layout
for two very different sources (for example GoaT and IUCN spatial) before
writing any adapter. If the contract fits both, it will fit the rest.

### 4. Identity and taxonomy

**Decided.**

- One ARK species ID is the only identifier downstream of identity resolution.
  Per-source work beside it, such as range covers and the GBIF table, stays
  keyed by source ID (`iucn_sis:<id>`, GBIF taxon key) permanently. ARK IDs are
  applied downstream of that work (at serving load since step 5), so taxonomy
  releases, splits and lumps never invalidate a cover.
- Source identifiers (IUCN SIS, NCBI, GoaT, OTT, COL, GBIF) stay in their own
  namespaces. The SIS-valued `gbif_accepted_id` alias is retired.
- The crosswalk is stored as edges between ARK IDs and source IDs. The edges can
  express equal, split, lumped, overlapping and unresolved concepts, with
  evidence and a link to the review decision behind them.
- Permission to transfer evidence across an edge is explicit and follows the
  reviewed rules. A match probability alone never grants transfer.

**Decided in step 4 (10 November 2026).** ARK IDs start one-to-one with SIS IDs
in SIS order. A split or lump retires every concept involved and mints new IDs
with `split`/`lump` lineage links; IDs are never reused, and a name or authority
change keeps the ID. Edges are `(ark_id, namespace, source_id, relation,
transfer, evidence, decision_id, release)`, with relations `equal`, `lumped`
and `unresolved` so far ([methodology §4](../../methodology.md#ark-species-ids-pipeline-redesign-step-4)).

**Decided in step 5 (11 November 2026).** The API names species only by ARK ID
(`ark_id` in rows and suggestions, `/api/species/{ark_id}/cells` and
`/assessment`). The serving store attaches ARK IDs when it loads a generation,
from a registry snapshot named by `CONCEPT_REGISTRY_PATH`, and refuses a
generation with a species the registry does not cover. The matrix and the
serving exports keep SIS-valued source IDs, so the matrix is not where ARK IDs
are applied after all: like covers, it is per-source work, and keeping it
source-keyed means a taxonomy release changes no gated matrix or export hash.
The SIS-valued `gbif_accepted_id` column survives only inside the builders and
exports. Analysis endpoints still take SIS IDs (`species_id`).

**Open.** Where a future match probability is stored; `split` and
`overlapping` edge relations, which today's one-taxon-per-SIS crosswalk cannot
produce.

**Before implementing:** design ARK ID stability first. Backtesting and change
tracking need the same species to keep the same ID across years of releases,
including through splits and lumps.

### 5. Coverage

**Decided.** The geometry calculations stay as they are. `spatial/coverage.py`
already runs on optimized native libraries: h3ronpy (Rust) for polygon fill, h3
(C) and shapely/GEOS (C++). The measured slowness is downstream of coverage, not
in these kernels. The redesign changes only what happens around the kernel.

- **Fast mode is the default.** It returns h3ronpy's native-overlap
  resolution-7 cells directly and may omit exact edge and corner contacts. Every
  redesign build, fixture gate and speed experiment uses fast mode.
- **Correct mode** (exact closed-touch any-touch, `just cloud-run --precise`
  today) is a manual, separately run build for later. It already skips interior
  work: fully covered tiles reuse a cached compact fill, contained cells are
  accepted without tests, and only the boundary frontier is checked with GEOS.
- Equality gates compare the new pipeline with today's output in the same mode.
- Coverage is reused per species when the species' geometry and semantics are
  unchanged.

**Open.**

- Output format per species. Sorted, unique covers would remove today's global
  pair sort and deduplication.
- Whether to store compacted covers. Compacting verified leaves into complete
  ancestors is always valid, as the [exact cover pilot](../performance/h3_tree.md) showed.
- How geometry is normalized for cache identity.
- How points and HydroBASINS covers (computed once per basin today) fit in.
- Edge semantics stays a reserved setting. Planar is the only implemented
  value; a geodesic variant is a later research stage.

### 6. The incidence matrix

**Decided.** The species × cell membership is one central sparse matrix `A`,
per system and resolution. Aggregations become matrix operations over it.
Evidence type, seasonality, presence and origin travel with each membership,
so reductions such as "polygon only" or "breeding season" are filters rather
than separate rebuilds. Resolution 3 is a species union of resolution-7
membership, not a sum.

This holds for the rows that are covered. Today's kernel drops ineligible rows
(by presence, origin and seasonality under the profile) before coverage, and
the redesign keeps that. Covering every row so the filter moves to assembly is
new compute and a separate decision; the unit keys support both.

**Decided in [identity and partitions](redesign_identity_partitions.md):**
resolution 7 is cell-major, partitioned by H3 parent cell (base cell first),
streamed one partition at a time; the per-species covers are the species-major
form; resolution 3 is one in-memory artifact.

**Open.** Encoding details and the final partition resolution, after the
nonzero measurement below.

**Before implementing:** measure the number of nonzeros at resolutions 7 and 3
first (step 1 of the [speed experiments](#speed-plan)). It decides memory,
partitioning and whether streaming is required from the start.

### 7. Zones and cell attributes

**Decided.** Zones (admin levels, EEZ, ecoregions, KBAs, protected areas,
municipalities) are zone × cell matrices `Z`, so zone totals are matrix
products. Cell attributes (land cover, elevation, area, realm, and later human
pressure, cost and climate layers) are computed once per cell.

**Open.** How rasters reach H3, partial-cell handling for zones, and which
attributes come first.

### 8. Tree

**Decided.** The dated tree is a core artifact. Phylogenetic diversity, marginal
gaps, fair shares, ED/EDGE and the expected-loss objective are tree passes over
it. The mammal prototype remains a comparison profile.

**Open.** Representation, how tree samples are stored, and how the `edge_*.py`
research modules are reorganized.

### 9. Scores

**Decided.** Scores are declared once and the API, `openapi.json` and frontend
types follow from the declarations. Additive scores are species vectors, so
cell scores are `A · s`, zone totals `Z · A · s`, and score draws a species ×
draws matrix. Non-additive scores (such as the sequencing objective) run on the
tree. Bucket joint counts remain available for compatibility.

**Open.** Declaration format, versioning, how user-adjustable weights are
expressed, and where non-additive scores run.

**Before implementing:** design the score declaration against three real cases
(the current bucket score, an expected-loss bound and the tree-based sequencing
objective) before building the registry.

### 10. Serving

**Decided.** A serving generation is immutable and names every artifact the API,
tiles and client consume. API responses identify their generation.

**Decided in step 5 (10 November 2026): tile strategy.** Today's design
already is the sketch, so it stays. Resolution-7 tiles are rendered on demand,
per web tile, from per-base-cell aggregate partitions sorted by cell; the
matrix writes exactly those partitions (`A·F`, row-identical to today's). The
resolution-3 layer is about 40,000 cells, so one tippecanoe pass over the
matrix's resolution-3 union stays. The serving builders read matrix outputs by
path and need no matrix awareness. Tile equality is checked by decoded content
(features and properties per tile), not archive bytes, which depend on
feature order and generator metadata.

**Decided in step 5 (11 November 2026): DuckDB in process, no PostgreSQL.**
Karl August's rule was that the faster backend wins, with DuckDB tuned as
thoroughly as PostgreSQL. A sandbox benchmark (8 CPU, 32 GiB, the 25 October
full candidate) ran both on the same 25 request cases. Results were equal in
all 25 cases. DuckDB was faster at the median in 20 of 25 (default species page
134 → 9 ms, a large country filter 184 → 19 ms, resolution-7 cell detail
19 → 9 ms). PostgreSQL was faster only on contains and fuzzy search and
suggestions, by 2 to 16 ms. Under 16 concurrent clients DuckDB served 152
requests/s against PostgreSQL's 36. The serving generation's Parquet files
are loaded once at startup (17 s, 1.9 GB resident), so the database load,
its schema and migrations disappear.

**Open.**

- Shipping the resolution-3 matrix to the browser so additive scores recompute
  client-side. This needs a publication decision first (§12).

### 11. Validation and diffs

**Decided.**

- Invariants are checked by the pipeline itself: count reconciliation,
  aggregation denominators, H3 resolution, unions versus sums at resolution 3,
  score bounds and excluded-taxa checks.
- A hand-computable synthetic world, with expected outputs written by hand
  rather than generated.
- A build diff between two generations is required for every release and every
  new stage: species added, removed and changed, cells whose scores moved, and
  the input change responsible. Over time it doubles as change tracking.
- Fast-versus-correct mode comparison is scientific calibration, run when a
  manual correct-mode build happens. It is not a gate on the default build.
- Scientific acceptance (methodology §18) stays a human gate. Passing invariants
  is engineering evidence, not scientific validation.

**Open.** How the diff is computed and presented, and which invariants run on
every build versus on demand.

### 12. Licence classes

**Decided.** Every source carries a licence class, and every output inherits the
most restrictive class among its inputs. Publishing, tile export and any
external copy refuse restricted outputs unless a recorded permission covers
them. This enforces [DATA_POLICY.md](../../DATA_POLICY.md) mechanically. It does
not settle what the policy permits.

**Decided in step 4.** Three classes, `open` < `noncommercial` < `restricted`,
with each source's licence text kept beside its class. Permissions are
`permission` decisions (§13) naming one output's stage, content hash and
targets. An unknown class is never open.

**Open.** Per-record licences inside one source (GBIF mixes CC0, CC BY and
CC BY-NC), in step 7.

### 13. Review decisions

**Decided.** Taxonomy reviews, the screened crosswalk, reviewed ecosystem
evidence, geometry repair exceptions and score adoptions are stored as
decisions (scope, decision, reviewer, date, rationale, evidence, what they
supersede). Stages consume them like any other input, so a new decision
invalidates exactly the affected outputs.

**Decided in step 4.** Hand-written decisions are TOML files in
`config/decisions/`, tracked in Git; large machine-made sets stay versioned
artifacts that a decision names by sha256. A stage reads the active decisions
of one kind as a hashed input.

**Open.** The review workflow (who reviews, and how a proposed decision is
discussed before it is recorded).

### 14. Missing values

**Decided.** Evidence fields distinguish known true, known false, unknown and
withheld, with a reason (such as unsafe identity, no tree tip or not assessed).
Aggregates report counts per state alongside values. This replaces
nullable-boolean conventions such as `IS DISTINCT FROM false`.

**Decided in step 4.** `<field>_state` and `<field>_reason` string columns
beside the unchanged boolean; reasons are listed in
`ark_pipeline/evidence_states.py` and [methodology §10](../../methodology.md#evidence-states).

**Open.** Per-state counts in coarse cells and serving, once a view uses them.

### 15. Execution

**Decided.** Builds are deterministic, with pinned geometry library versions and
the environment recorded. Every stage is profiled as described in
[Profiling](#profiling), extending the existing runtime monitoring
(`ark_pipeline/runtime/`). Existing `justfile` data recipes end up as thin
wrappers.

**Resume.** A failed or stopped sandbox run loses at most a few minutes of
work. The 22 October build lost its spatial-analytics progress to a deadline,
and its continuation crashed with exit 139; neither should cost more than the
unit in flight.

- **Progress is persisted during the run, not at its end.** Sandbox disk dies
  with the sandbox, so finished units are uploaded to the cloud store as they
  complete, in packs flushed every few minutes or few GB, whichever comes first.
- **A run journal** in the cloud store is appended after each flush: the
  records of everything completed so far. The build manifest is the journal's
  final state. A new sandbox resumes by reading the journal and computing only
  the keys it lacks. This is the normal lookup, not a separate restore mode.
- **Crash-safe ordering.** A blob is uploaded and its checksum verified before
  the journal names it, and the journal is replaced atomically. A crash at any
  point leaves a valid, slightly shorter journal; an unreferenced blob is
  garbage for the cleanup step, never a corrupt input.
- **Scratch that is expensive is checkpointed.** Persistence classes (see
  [identity and partitions](redesign_identity_partitions.md)) decide what a
  finished build keeps. During a run, any scratch output that took longer than
  a few minutes to compute is flushed too, and becomes deletable once the build
  completes. Cheap scratch is recomputed.
- **Deadlines end runs cleanly.** A run watches the sandbox's time limit and
  stops taking new units early enough to finish and flush the ones in flight.
  It also flushes on termination signals where it can.
- **Granularity matches the work.** Long stages are split into units small
  enough (a species cover, a matrix partition, a tile batch) that the unit in
  flight is never a large share of the stage. A stage that cannot be split
  checkpoints its own phases.
- **Resume is tested.** A test kills a fixture build at random points, resumes
  it, and requires the same content hashes as an uninterrupted build. A
  resumed build that differs is a bug.
- **Status shows progress.** Status reads the journal and reports, per stage,
  units done, remaining and the estimated time left from per-unit profiles.

**Open.** Command-line design (a single `ark` command with build, status,
explain, diff, publish and bench is the sketch), parallelism and memory
budgeting, flush interval and pack size (from the storage speed test), and
generated documentation.

### 16. Cloud-first storage

**Decided.** All persistent pipeline data lives in the private CoreWeave/W&B
artifact store used by the existing
[cloud storage tooling](../../sandbox/coreweave/README.md). The external SSD
stops being the working data root.

- **Sandbox disk is the working space.** It is much larger than the store and
  disappears when the sandbox stops. Pairs, sort spills, encoded covers and
  other intermediates live there for the length of the run.
- **The cloud store is the persistent space**, capped at 200 GB. It holds only
  what must outlive a sandbox, chosen by recompute cost and reuse.
- **Sources upload once, at acquisition**, and are verified by checksum. Manual
  downloads are uploaded from the laptop, after which the local copy is optional.
- **The laptop pulls only what it uses**: a serving generation for local
  development, plus small fixtures.
- **Retention is explicit.** Nothing is deleted without an explicit cleanup
  step and a dry-run listing first. Catalogs only point at content-addressed
  `file-<sha256>` artifacts, so cleanup must also remove files no kept catalog
  references, after the catalogs that reference them.
- [DATA_POLICY.md](../../DATA_POLICY.md) applies to every upload. The project
  stays private, and storage there does not grant redistribution rights.

A first budget for the persistent store:

| Persisted | Budget |
| --- | ---: |
| Source snapshots, all retained versions | ~50 GB today |
| Per-species coverage covers | measure |
| GBIF wide table (§17) | measure in the pilot |
| Current and previous serving generations | ~2 × 22 GB |
| Review decisions, manifests, receipts | small |

**Decided in [identity and partitions](redesign_identity_partitions.md):**
records map keys to content hashes, build manifests list records over the
existing `file-<sha256>` blobs, and a partial unit index is the checkpoint of
an unfinished run.

**Open.** The pull command and the retention policy beyond "current and
previous".

**Before implementing:** check the budget against measured sizes of coverage
covers and the GBIF table. If they don't fit in 200 GB alongside sources, the
persist-or-recompute choices need revisiting.

**Inventory** (read-only listings, 9–10 November 2026):

| Location | Contents | Size |
| --- | --- | ---: |
| Cloud store | Inputs of 2 October (42.9 GB), the 25 October final candidate (21.7 GB), the 3 October results and aggregation checkpoint, 20 October scoring stages and profiling runs. Interrupted runs, early checkpoints and smoke runs (49.2 GB) were deleted on 10 November. | 73.7 GB |
| Cloud store, missing | Source snapshots acquired after 2 October and not yet uploaded: GoaT species (4.96 GB), COL XR (0.91 GB), NCBI taxonomy (0.64 GB), geoBoundaries ADM2, IUCN assessment catalogue, screened crosswalk | ~6.7 GB |
| External SSD data root | Encoded covers (167 GB), benchmarks (87 GB), pairs (62 GB), aggregated lists (53 GB), acquisition (49 GB), crosswalk investigation (43 GB), restored 25 October run (42 GB), smaller files | ~507 GB |

The ~6.7 GB of missing source snapshots are the first upload. Most of the
remaining SSD contents are intermediates and historical runs that are already
in the cloud or reproducible there. The crosswalk investigation and benchmark
folders need a review: keep the parts that are inputs to review decisions.

### 17. GBIF occurrence evidence

**Decided.**

- GBIF occurrences are a separate evidence layer, never merged into IUCN range
  membership. This follows the
  [GBIF–IUCN concordance proposal](../GBIF%E2%80%93IUCN%20Concordance%20Extension%20Idea.md):
  an occurrence outside a range can mean an error, a vagrant, a captive record or
  a real range gap, and absence of records is not evidence of absence.
- The full tier is a **wide species × resolution-7 H3 cell table**: one row per
  species and cell, keeping per-entry summaries that future features are likely
  to need. The extracted records are kept beside it as a private record-level
  table (decided 12 November, below).
- Its presence entries form a matrix `G` beside `A`. Concordance, records outside
  mapped ranges and mapped ranges without records are comparisons of the two,
  reported with the wording rules of the concordance proposal.
- H3 stays the grid. GBIF's own grids (EQDG, DMSG, ISEA3H, MGRS and two
  Europe-only grids) don't match the rest of ARK. Computing H3 from coordinates
  in the sandbox is cheap.
- Birds are excluded until §18 changes, and the layout lets birds be added
  without rebuilding other classes.
- Explicit absence records are never treated as presences.
- Every release that uses GBIF cites the snapshot DOI, and non-commercial
  records propagate their licence class (§12).

**Facts checked on 10 November 2026:**

- **Scale (GBIF API):** 3.89 billion records, 2.27 billion of them birds, so
  about 1.62 billion non-bird records before filtering. 137 million are explicit
  absences, and 166 million are flagged as sequenced.
- **Cloud snapshots:** GBIF publishes a monthly Parquet snapshot of all
  occurrences to public AWS buckets (`s3://gbif-open-data-<region>/occurrence/YYYY-MM-DD/`).
  Every snapshot since 13 April 2021 is still there; GBIF publishes no retention
  policy, so that is observed, not guaranteed. The 1 November 2026 snapshot is
  271.8 GB in 10,346 files, with a `citation.txt` holding its DOI.
- **Snapshot contents:** 50 columns, covering taxonomy and keys, coordinates and
  uncertainty, elevation and depth, dates, basis of record, occurrence status,
  establishment means, individual count, dataset and institution keys, licence
  and quality-issue flags. CC0, CC BY and CC BY-NC are all included. Column
  types have changed between snapshots (keys became strings in August 2025).
- **Not in the snapshot:** `isSequenced`, among others. It marks records whose
  specimen or sample has linked sequence data, mostly barcodes and eDNA, which
  is different from GoaT's genome status. It gives the "geographic coverage of
  genomic sampling" state in the roadmap's population-genetic ontology, and the
  sampling layer for the marker-diversity tranche
  ([intraspecific variation](../roadmap.md#add-intraspecific-variation-and-distinctiveness)).
  Diversity itself needs the sequences, from BOLD or GenBank.
- **GBIF's SQL download API** has no H3 function.

**Decided after the pilot and the full extract (11 November 2026).** Code:
`ark_pipeline/occurrences/` (`gbif.py`, `mapping.py`, `presence.py`,
`concordance.py`).

- **Route: the snapshot is queried in place** from a CoreWeave sandbox with
  DuckDB over S3, reading only the columns the wide table needs. No raw copy
  is kept. The profile's `[occurrences]` table names the snapshot date, and
  the build cites that snapshot's DOI from `citation.txt`. The download API
  stays a fallback for fields the snapshot lacks.
- **Vanishing snapshots don't break builds.** The persisted wide table is the
  build input, stored in the private store under the snapshot date. A later
  snapshot is a new source version with its own build diff. A rebuild never
  needs to re-read an old snapshot.
- **The extract runs in chunks.** It reads 400 snapshot files per chunk, each
  chunk in its own process with a deadline, and kills and retries a chunk
  that stalls. The pilot showed why. A 100-file sample read in 14.2 s, but one
  query over all 10,346 files stalled for more than 25 minutes with no error
  and no progress, and the sandbox had to be stopped. A finished chunk writes
  `points/<class>/<chunk>.parquet` and then a marker, so a rerun resumes.
  Four chunks run at once by default in the sandbox build, each with its own
  DuckDB memory limit (6 GB) and spill directory.
- **Filters drop only records that can't be a located presence.** A record is
  dropped when:
  - it has no species key or no coordinates;
  - its `occurrenceStatus` is not `PRESENT`;
  - it carries a fatal coordinate flag (`ZERO_COORDINATE`,
    `COORDINATE_OUT_OF_RANGE`, `COORDINATE_INVALID` or
    `COUNTRY_COORDINATE_MISMATCH`);
  - its basis of record is `FOSSIL_SPECIMEN` or `LIVING_SPECIMEN` (zoos and
    gardens);
  - it has no class, or its class is excluded (§18).

  Coordinate uncertainty and introduced status are **not** filters. They are
  columns, so a later choice is a filter on the wide table, not a rebuild. `G`
  marks precise support and introduced support as bits. PRECISE means at
  least one record that itself passes the positional screen
  (`precise_records > 0`: uncertainty above 0 and at most 1 km, not suspected
  coarse, no suspect-coordinate flag); see the decision at the end of this
  section.
- **The wide table has one row per GBIF species key and resolution-7 cell,**
  with these columns:
  - `records`, `first_year`, `last_year` and `month_records[12]`;
  - counts by basis of record: `human_observation`, `specimen` (preserved
    specimen, material sample and material citation) and
    `machine_observation`;
  - counts by establishment means: `introduced` (introduced, invasive,
    naturalised or managed) and `native`;
  - `best_uncertainty_m` and `records_without_uncertainty`;
  - `datasets` and `licence_class` (the most restrictive record: 0 CC0, 1 CC BY,
    2 other);
  - record quality, added on 12 November: `worst_uncertainty_m`; counts by
    stated uncertainty (`uncertainty_1km`, `_10km`, `_100km`, `_over_100km`,
    and `records_zero_uncertainty` and `uncertainty_invalid` apart from the
    missing count); `suspected_coarse` (declared precision of 0.1° or coarser,
    or both coordinates on a 0.1° grid); `suspect_coordinate` (a continent
    mismatch, a presumed swapped or negated coordinate, a failed or suspicious
    reprojection or a footprint mismatch); `fuzzy_taxon_match`; `with_media`;
    `precise_records` (uncertainty above 0 and at most 1 km, not suspected
    coarse, no suspect flag); and `dataset_keys`, the sorted dataset IDs.
    GBIF's `COORDINATE_ROUNDED` is not used: it marks GBIF's own rounding to
    five decimals, not a coarse source coordinate.

  It is written as one file per class, sorted by key and cell.
- **GBIF species keys are strings.** In the 2026 snapshots they are
  Catalogue of Life–style identifiers of 4–5 characters (`6WR99` is *Rana
  temporaria*). Only 32,070 of the 11.75 million kept amphibian records have a
  key that parses as an integer. The wide table, the mapping and the
  unresolved report all keep `taxon_key` as text. Casting it to an integer
  failed the first bird-free run at the wide step. They are COL XR taxon IDs:
  `6WR99` is the accepted *Rana temporaria* in the pinned COL XR 2026-10-16
  archive too (checked 14 November).
- **The mapping is an exact binomial match within one kingdom** to IUCN species
  rows, excluding infraspecific rows. A key that matches two IUCN species
  stays unmapped, and two keys of one species are merged. Every key that
  doesn't reach exactly one species of `A`'s dimension goes to
  `g/unresolved.parquet`, with its record and cell counts and a reason:
  `unmapped`, or `no-range` (an IUCN species without cells in `A`). A second
  rule, `col-synonym`, was added on 14 November (below); each row records its
  rule.

**Decided on 12 November 2026: how uncertain locations are represented.** Two
independent reviews, given the same neutral brief, reached the same answer:

- **A record stays in the cell of its stated point,** and uncertainty stays
  visible as tiers: precise, coarse, unknown and suspect. Missing uncertainty
  is unknown, never zero or small.
- **Records are not spread over their uncertainty radius.** A footprint is
  where the record could be, not where the species is, so spreading inflates
  presence. Fractional weights assume a location distribution the radius does
  not give, and the cost grows with the radius squared. Assigning a coarser
  cell from the uncertainty is not a fix either: a parent cell need not contain
  the uncertainty circle.
- **Stronger outside-range claims need a footprint test,** not shared parent
  cells. The current concordance bins describe grid relationships, not
  distances. A claim of "outside the mapped range beyond the stated
  uncertainty" needs the record's whole footprint disjoint from the range.
  Overlap means unresolved, not concordant. Implemented on 14 November
  (`occurrences/footprint.py`; see "The footprint test" below).
- **So the extracted records are kept** as a private record-level table: GBIF
  ID, exact coordinates, uncertainty, declared precision, the full issue list,
  media, dataset, date, basis, establishment means and licence, partitioned by
  class like the extract. Bands cannot recover individual radii or positions
  within a cell, and GBIF does not promise to keep old snapshots. The table is
  private build input, never served.

**Measured on the 1 November 2026 snapshot (bird-free).**

- **Filter funnel** on a seeded sample of 200 of 10,346 files. Each column is
  the share of all records still kept after that stage and every earlier one.

  | Records | All | Species key | Coordinates | Present | No fatal flag | Basis |
  | --- | ---: | ---: | ---: | ---: | ---: | ---: |
  | Amphibia | 167,589 | 94.4% | 91.2% | 91.1% | 91.0% | 91.0% |
  | Other non-bird classes | 26,815,241 | 82.3% | 77.5% | 68.6% | 68.5% | 68.3% |

  The largest losses are records without a species key and records that are
  not presences. Records with no class are 1.08 million in the sample. Only
  8,476 of them would pass the other filters, under 0.05% of the kept
  records, and they are dropped because they can't be partitioned.
- **Full extract.** It took 3,204 s on 8 CPUs and 32 GiB, and received
  59.4 GB of the 271.8 GB snapshot. It kept 1,065,662,162 non-bird records in
  440 classes, written as 15.2 GB of zstd Parquet.
  - The largest classes are Magnoliopsida (376.7 M records), Insecta (269.9 M),
    Liliopsida (103.0 M), Teleostei (81.6 M) and Mammalia (46.5 M).
  - Amphibia has 11.75 M records.
  - One chunk at a time kept the load average near 1: the chunks are bound by
    network latency, not cores. Rerun with four chunks at once (same host
    class, same snapshot), the extract took 1,059 s (3.0× faster), received
    62.1 GB and wrote the same 1,065,662,162 records in the same 440 classes.
- **Wide table** (405 s): 276,920,756 species × cell rows for 1,278,293 GBIF
  species keys, 2.16 GB of zstd Parquet. The largest classes are Magnoliopsida
  (111.0 M rows), Insecta (59.4 M) and Liliopsida (30.0 M).
- **Record quality** (rerun on 12 November in the same sandbox, same snapshot):
  - The extract with the record fields took 1,856 s and wrote the same
    1,065,662,162 records in 440 classes (20.6 GB of points).
  - The first wide rebuild ran out of memory on Insecta (4.7 GB of points, over
    the 20 GB limit). The per-cell dataset-key list is an aggregate state that
    DuckDB keeps in memory. Classes over 1 GiB of points are now grouped one
    species-key hash bucket at a time and merged by a sort that can spill. On a
    synthetic fixture the result is identical to one pass in rows and order. The
    rebuild took 1,288 s, with a peak RSS of 23.3 GB, and wrote 3.17 GB for the
    same 276,920,756 rows and 1,278,293 keys.
  - Every column of the corrected table is row-identical in the new one, in all
    440 classes, so `G` and the concordance stand without a rebuild.
  - Uncertainty across all records: unstated for 26.4%, ≤1 km for 39.9%,
    1–10 km for 31.6%, 10–100 km for 1.9% and over 100 km for 0.13%. No record
    states 0 m. GBIF flags 0.19% as invalid uncertainty.
  - `precise_records` covers 418.0 M records (39.2%) and reaches 133.2 M of the
    276.9 M rows (48.1%).
  - Suspected coarse: 1.84%. A suspect-coordinate flag: 1.46%. A fuzzy or
    higher-rank name match: 0.70%. With media: 18.7%. The records come from
    66,185 datasets.
  - The compacted record-level table holds 440 files, one per class, sorted by
    species key and cell: 1,065,662,162 rows in 15.65 GB, compacted in 639 s.
  - The wide table went up as a new version of the private
    `gbif-2026-11-01-bird-free` artifact, and the record-level table as the
    private `gbif-2026-11-01-bird-free-points`. Both uploads have passing
    receipts. At about 12 MB/s from the sandbox, the 440 small record files
    came close to the sandbox's 6 h limit, so most were sent by side uploads
    (`-staging`) and the main upload reused them by content hash.
- **Mapping:** 135,001 keys reach 134,610 IUCN species exactly once, carrying
  336.6 M records (31.6%); none is ambiguous. 37,017 of those keys belong to
  species without cells in `A` (96.6 M records), so 240.0 M records (22.5%)
  reach a species with a mapped range. The other 1,143,292 keys
  (729.1 M records) are unmapped. The largest are common European butterflies
  and grassland plants (*Maniola jurtina* 4.6 M records, *Pieris rapae*
  3.7 M, *Plantago lanceolata* 1.9 M). Whether they are missing from the IUCN
  table or missed by the exact match has not been checked.
- **`G`** (9 s, beside the 25 October `A`): 47,556,529 species × cell entries
  for 97,757 of `A`'s 115,408 species.
- **Concordance** (181 s on 9 cores): of the 47,556,529 occurrence cells,
  32,930,612 (69.2%) are inside the species' mapped range. Of the 14,625,917
  outside, 2,394,529 share the range's resolution-5 parent, 3,882,485 its
  resolution-3 parent and 8,348,903 neither. 480,650 outside cells have an
  introduced record. Per species, the median share of occurrence cells inside
  the range is 0.65. 10,523 species have every occurrence cell inside, and
  74,676 have cells beyond the range's resolution-3 parents (35,596 counting
  only precise cells, 36,634 under the earlier PRECISE definition; see below). Records cover a median 0.95% of a range's cells, and
  17,651 range species have no record at all. These are grid comparisons of
  stated points, not distances; see the uncertainty decision above.
- **Two bugs found at scale.** The first concordance would have taken about
  6.5 h. It sorted every range entry of each unit. It now drops range entries
  of species without records in the unit before searching, searches the few
  distinct record cells instead of sorting the range, and spreads units over
  all cores: 176 s. Separately, `introduced` and `native` were zero
  everywhere, because the snapshot writes establishment means in lower case.
  The comparison is now case-insensitive. The extract, wide table, `G` and
  concordance were rebuilt (extract 1,891 s, one chunk stalled and was
  retried). Only the introduced and native counts changed.

**Decided on 14 November 2026: synonym links, and which taxonomy supplies them.**

- **Rule `col-synonym`.** For a key the exact rule left unmapped, an IUCN
  species name that COL XR lists as a species-rank synonym (plain, homotypic
  or heterotypic; never ambiguous, pro parte or misapplied) of that key, in
  the same kingdom, links the key to that IUCN species. It applies only when
  the key reaches one IUCN species and that species reaches one key. Lumps and
  splits stay unmapped and reported, never resolved by choosing one side.
- **COL XR, not the 2023 GBIF Backbone.** GBIF has interpreted occurrences
  against COL XR since 2025, so the snapshot's keys are COL XR taxon IDs. The
  first implementation read synonyms from the 2023 backbone, on the assumption
  that its IDs were the records' keys. Its integer IDs would have joined
  nothing; the check above caught it before the run reached the mapping step.
  The legacy backbone stays registered for its own identifiers (hotlinks and
  the crosswalk comparison) and is never joined to occurrence keys.
- **One pinned release.** Synonyms come from the pinned COL XR 2026-10-16
  archive, a fortnight before the 1 November snapshot. COL IDs are stable
  across releases; a key the pinned release lacks just gets no synonym link.
- **Measured (sandbox `b12d58fd`, 14 November).** Of 1,278,293 GBIF taxa
  (1,065,662,162 bird-free records), the exact rule maps 135,001 taxa
  (336.6 M records). Synonyms add 7,177 taxa and 19.3 M records, giving
  142,178 taxa, 355.9 M records (33.4%) and 141,346 IUCN species reached.
  302 keys reached more than one species through synonyms and stay unmapped.
  The largest unmapped names are common European butterflies and grasses
  (*Maniola jurtina*, *Pieris rapae*, *Plantago lanceolata*); why each is
  unmatched is not yet checked.
- **The views it feeds.** The served map now offers IUCN ranges, GBIF records
  and both combined (`--membership iucn|gbif|combined`, one coverage profile
  each; [coverage profiles](coverage_profiles.md)). Records marked introduced
  are left out, as before.

**The footprint test (14 November).** `occurrences/footprint.py` reads the
record-level table, one record at a time, for mapped species, and puts each
record in one class per species:

- *inside*: its resolution-7 cell is in the species' `A`;
- *beyond*: outside, and its uncertainty disc misses every range cell;
- *overlapping*: outside, and the disc may reach a range cell. This is
  unresolved, not concordant;
- *untestable*: outside, with no stated radius, a radius of 0 or over 50 km,
  GBIF's invalid-uncertainty flag, suspected coarse coordinates or a suspect
  coordinate flag;
- *introduced outside*: outside and marked introduced; never tested, since
  IUCN ranges default to native origin.

The geometry is conservative, so *beyond* errs toward *overlapping*. Each
range cell is replaced by a 2 km disc around its centre; the largest
resolution-7 centre-to-vertex distance found was 1.55 km. Distances are
great-circle. Range cells come from the record's resolution-2 unit and its six
neighbours, which reach well past 50 km plus a cell. A test checks the classes
against a brute-force reference across unit edges, and checks that every
*beyond* disc misses densified cell boundaries. Nothing is served; the wording
review comes first.

*Measured (sandbox `b6f55f8d`, 15 November),* over the 115,408 species of the
12 November `A` and the exact-plus-synonym mapping. 101,738 species have
records; of their 245.4 M records:

| Class | Records | Species with any |
|---|---:|---:|
| inside | 186.6 M | |
| beyond | 31.4 M (12.8%) | 57,912 |
| beyond, radius ≤ 1 km | 23.5 M | 48,111 |
| overlapping | 3.8 M | |
| untestable | 21.7 M | |
| introduced outside | 1.9 M | |

The median share of *beyond* among a species' tested and inside records is
1.6%, and 9,962 species have more *beyond* than *inside* records. *Beyond*
says the record and the range map disagree beyond the stated uncertainty. It
does not say which is wrong: a vagrant, a misidentification, a mislabelled
coordinate or an out-of-date range all land here. The whole run, including
pulling sources and rebuilding `A`, took about 78 minutes on 8 CPUs; stage
timings and worker memory were not recovered, since the watcher lost its
connection.

**Still open.**

- `isSequenced` and the other fields the snapshot lacks. The plan is a
  download-API query with an `isSequenced` predicate when the marker-diversity
  work needs it. It is a research stage, not part of the core build.
- Wording for outside-range records, from the footprint classes, before any
  of it reaches the site.
- **PRECISE is per record (decided 12 November, after a two-model review).**
  It was "best stated uncertainty within the threshold", which let a suspect
  record supply a cell's only precise support. It is now
  `precise_records > 0`: at least one record passes the uncertainty,
  coarseness and coordinate-flag checks itself. Coarse or suspect records
  beside it neither set nor clear the bit; a share or majority rule was
  rejected because record counts track sampling effort and duplication. The
  wide table counts the predicate at 1 km, so a profile with another
  `precise_uncertainty_m` is refused. PRECISE is screened support, not a
  verified location, and it does not establish that a record's footprint lies
  outside the range: the footprint test must use one record's own
  uncertainty. RECORD and INTRODUCED are unchanged, and new PRECISE entries
  are a subset of the old ones.
- **Rebuilt with per-record PRECISE (12 November, sandbox `541a0e92`).**
  `A` from the 25 October lists (625 s), `G` (9 s) and the concordance
  (176 s). Entries, RECORD/INTRODUCED counts and every unscreened figure
  above are unchanged, as expected. Precise outside-range cells fell from
  6,765,892 to 6,589,725 (−176,167, −2.6%): same resolution-5 parent
  1,145,774 → 1,102,652 (−3.8%), same resolution-3 parent
  1,793,568 → 1,747,633 (−2.6%), farther 3,826,550 → 3,739,440 (−2.3%).
  Species with precise cells beyond the range's resolution-3 parents:
  36,634 → 35,596 (−1,038). So the screen removes few precise entries,
  and fewer far from the range than near it. Lost inside-range PRECISE
  entries and the per-class split were not counted; the concordance does
  not tally inside cells by precision. `g/unresolved` and the concordance
  are the latest version of the private GBIF artifact.

### 18. Taxonomic scope and birds

**Decided.** Birds are excluded until IUCN bird spatial data (distributed by
BirdLife) is approved. The exclusion is one profile setting applied identically
to every source: IUCN spatial, GBIF, assessments used for scoring and
phylogenetic denominators. No stage hard-codes birds. A build never mixes bird
occurrences with bird-free ranges, or the reverse, and validation checks that
no excluded taxon appears in any output.

When bird approval arrives:

1. Add the bird range source as a new adapter (§3), with its own licence class
   and version history.
2. Remove birds from the excluded taxa in a new profile.
3. Per-species reuse means only bird coverage and the GBIF bird partition are
   computed. Everything else is reused.
4. Ship it as its own release with a build diff. Adding about 11,000 species
   changes richness, normalized scores and hotspot ranks everywhere, so this is
   a visible scientific change, not a silent extension.

**Open.** How scope is expressed (by class name, taxon ID or a taxonomy query),
and how it interacts with taxonomy changes over time.

## Research stages on the core

Each is a stage or profile, ships with a build diff and changes no default. The
stage designs are first sketches; each needs its own design before
implementation.

| Item | Sketch | Main cost |
| --- | --- | --- |
| Unified expected-loss objective | Tree pass for `P(all descendants extinct)`, then lazy greedy (the objective is monotone submodular). A cell variant uses `A` for visit coverage. | Spec and review, not compute |
| Backtesting | Historical profiles from retained source versions, period-correct identity, then scores compared with later outcomes | Reconstructing historical sources and taxonomy |
| Null models | Range rotations at resolution 3, then per-cell quantiles | Re-coverage per permutation |
| Gap distributions | Taxonomy-constrained random placements as tree samples, then gap quantiles | Placement model and validation |
| Probabilistic taxonomy | A matcher assigns probabilities to crosswalk edges, calibrated on a gold set | Expert gold set |
| Area of habitat | Habitat and elevation filters over cell attributes, producing an alternative `A` | IUCN habitat → land-cover crosswalk |
| Edge semantics | Kernel setting compared on fixtures | One fixture, then a decision |
| Uncertainty propagation | `A · S` for score draws; range uncertainty as alternative `A` matrices | Correlated inputs, wording |
| Robustness grid | All specifications batched as one `A · S` | Negligible |
| Browser aggregation | Resolution-3 matrix shipped to the client, `A · s` client-side | Payload size, publication class |
| Incremental builds | Per-species coverage and partitioned matrices | Proving equivalence with clean builds |
| Change tracking | Build diffs across retained versions | Separating real change from reassessment |
| GBIF concordance | `A` versus `G` comparisons (§17) | Filters, wording, review |
| Existing enrichments | Range counts and areas, stewardship, DNA evidence, phylogenetic scores, opportunity aggregates | Ported, then verified identical |
| Roadmap §6 surfaces | Protection/KBA and threat composition, complementarity, climate and human pressure | Source acquisition and review |

## Speed plan

| Current cost | Direction | Expected effect |
| --- | --- | --- |
| Spatial analytics, 184.5 min at 1–2 cores, spilling | Matrix operations, multithreaded | Minutes (target) |
| Global pair sort and deduplication | Per-species covers assembled directly into the matrix | Removed |
| Coverage | Same kernel, reused per unchanged species | Unchanged on a fresh build; removed for unchanged species on updates |
| Tiles, 812.7 s | Parallel tile encoding from the matrix | Scales with cores (target) |
| Prepared-input validation, 373.2 s | Validation recorded at write time | Seconds |
| Species metadata scan, 272.0 s | Columnar dimension build | Seconds (target) |
| Database load | Removed (§10, step 5) | Serving loads the Parquet generation in process |
| ~2 TB scratch | No pair spill; partitioned matrices on sandbox disk | Bounded by matrix size |

**Targets** (projections, not measurements):

- Fresh global build: current coverage time plus minutes for everything
  downstream. Measured on 12 November: fresh global coverage through the
  cover route takes about 6 h on 8 CPUs (ingest 35 min, covers 5 h 8 min,
  assembly 20 min; [progress, step 3](redesign_progress.md#step-3-coverage)).
- Source update in minutes, proportional to changed species.
- Any additive score recomputes globally in seconds, including 256-draw
  distributions at resolution 3.

**Experiments that decide the targets**, suggested order, all in a CoreWeave sandbox:

1. Measure nonzeros at resolutions 7 and 3 on the current generation.
2. Build the matrix from existing memberships and time the spatial-analytics
   outputs as matrix operations. Compare full outputs for equality.
3. Make the current kernel emit per-species covers on the benchmark fixture.
   Compare the per-species multiset with today's pairs.
4. Time fresh coverage on the fixture to anchor the end-to-end target.

If step 2 does not cut spatial analytics by at least an order of magnitude,
revisit the design before restructuring anything else.

### CPU utilization

Today's spatial analytics ran at 1–2 cores on a larger sandbox. Where work can
be parallel, the target is close to 100% use of the sandbox's cores for the
length of that phase.

- **Every phase reports its utilization** (CPU time ÷ wall time × cores) from
  the existing resource samples. A heavy phase that leaves cores idle is a
  finding to fix or explain, the same as a slow one.
- **Work units are sized for balance, not storage.** Storage partitions follow
  the identity note, but memberships are heavily skewed: base cell 52 alone
  holds about 801 million. Parallel work splits hot partitions (finer H3
  parents, or species ranges) so no single task sets the wall time, and merges
  the results deterministically.
- **Parallelism never changes output bytes** (see [Correctness](#correctness)).
- **Memory bounds the worker count.** Size workers to fit the container limit
  with headroom; spilling or swapping usually costs more than fewer workers.
  Do not oversubscribe: native libraries with their own thread pools (DuckDB,
  Polars, BLAS) get explicit thread counts so total threads match cores.
- **When it does not make sense:** phases bound by I/O or network (cloud
  upload and restore), steps that finish in seconds, and the 1–2-core local
  checks. There, overlap work with transfer where it is simple, and otherwise
  accept the idle cores.

### Profiling

Every stage, including acquisition, validation, tiles and serving, is profiled
in detail. Without profiles, the speed claims in this document cannot be checked
and regressions cannot be found. Profiling has two layers, so that detail does
not cost build speed.

**Always on, in every build.** Cheap structured timing that lands in the
output's record (see [identity and partitions](redesign_identity_partitions.md)),
so every artifact says what it cost:

- **Nested spans** for stage → phase → sub-phase, each with wall time, CPU time
  (user and system), peak and mean RSS, bytes read and written, and spill bytes.
- **Work counts and throughput** per phase: rows, species, cells, nonzeros,
  units, bytes, and the rate per second and per core.
- **Per-unit timing** for partitioned work (each species cover, each matrix
  partition, each tile batch), so skew and outliers such as the ~188 s single
  polygon are visible without a rerun.
- **Utilization over time** from the existing resource sampler: CPU per core,
  memory, disk and network, aligned with the spans
  (see [CPU utilization](#cpu-utilization)).
- **Wait time** (I/O, locks, queues between workers) recorded separately from
  compute, so a phase that is slow because it waits is not mistaken for one that
  computes slowly.
- **Native engine detail** where an engine provides it, such as DuckDB's
  per-operator timings for every query a stage runs.

**On demand, for investigations.** One flag turns on deep profiling for a stage
or a single unit: a sampling profiler that sees native frames (GEOS, h3,
Arrow, NumPy) as well as Python, with flame graphs and per-function tables
saved next to the run's results. Sampling keeps overhead low enough to profile
the real workload, not a toy. Earlier cProfile work showed that Python-only
profiles miss native SQL time
([pair aggregation](../performance/pair_aggregation_performance.md)).

Rules:

- **Overhead is measured.** The always-on layer has an overhead budget (a
  target of about 1% of stage wall time, to be checked on the fixture). If it
  exceeds that, coarsen the spans rather than drop the stage's profile.
- **Profiles never affect outputs or identity.** They live in records and
  results, never in keys or artifact bytes.
- **Comparable by default.** Records name the sandbox host class, core count
  and memory limit, so the build diff can report time and utilization changes
  per phase between two generations, next to the data changes.
- **Timings count only from the cloud** ([Where tests run](#where-tests-run)).
  Local profiles are for finding hot spots, not for evidence.
- A ported stage is not done until its profile shows where its time goes and
  its utilization is explained.

## Technology

**Decided:** no new language; the native geometry libraries stay unchanged;
no heavy external orchestrator.

**Open, with current leanings:** NumPy and SciPy sparse for the matrix;
Arrow/Parquet for artifacts; Polars or DuckDB for tabular work; numba only for a
loop that profiling proves slow; WebGPU with a WASM fallback for client
aggregation.

## Coverage optimizations checked

No coverage optimization is currently known to be faster, so none is part of
the redesign. Two candidates were checked and dropped:

- **Interior shortcut.** Already implemented in correct mode: fully covered
  tiles and contained cells skip boundary tests.
- **Vectorizing the frontier ring** (correct mode only). Replacing the per-cell
  `grid_disk` loop in `_one_ring` with h3ronpy's vectorized `grid_disk` gave
  identical output but no speedup (0.9×) on a synthetic 80,514-cell boundary
  band, measured locally on 9 November 2026. At about 2 µs per cell, this loop is
  not a bottleneck.

Revisit only when a CoreWeave profile of fresh coverage shows a hot phase. Any
candidate must keep identical per-species multisets on edge, vertex, hole,
antimeridian, polar and pentagon fixtures.

## Current to new mapping

Indicative only. The implementer may draw the boundaries differently.

| Current | New |
| --- | --- |
| `sources_sync`, `sources_acquire`, provider downloaders | Source adapters with version history |
| `crosswalk_refresh`, `crosswalk_match`, `screened_crosswalk`, `crosswalk_evidence`, `crosswalk_catalogue` | Identity stage producing crosswalk edges; screening and review become decisions |
| `spatial_pairs`, `spatial/coverage.py` | Coverage stage with per-species covers |
| `spatial_aggregate`, `aggregation/pairs.py`, `species_lists.py` | Matrix build and resolution-3 derivation |
| `spatial_audit`, `spatial_validate` | Invariant checks |
| `species_metadata`, `spatial_metadata`, `iucn_metadata`, `source_database` | Dimension tables keyed by ARK ID |
| `coarse_cache`, `fine_metrics`, `aggregation/metrics.py` | Score engine; joint counts kept for compatibility |
| `administrative_boundaries`, `boundary_frameworks`, `spatial/boundaries.py` | Zone matrices |
| `spatial_analytics` | Matrix operations |
| `dna_prepare`, `dna_evidence.py` | Evidence stage with typed missing values |
| `phylogenetic_prepare`, `compact_phylogeny.py`, `phylogenetic_gap.py`, `edge_*.py` | Tree artifact and passes |
| `analytical_prepare`, `analytical_scores.py`, `robustness.py`, `scoring_compare` | Score scenarios and batched draws |
| `serving_tiles`, `tiles.py`, tile workers | Tile stage from the matrix |
| `map_serving`, `serving_prepare` | Serving generation |
| `runtime/*` (progress, resources, provenance, checkpoints) | Graph executor and output records; monitoring kept |
| `benchmark_sample`, `benchmark_pipeline` | Fixture profile and benchmarking |
| `justfile` data recipes | Thin wrappers |
| External SSD data root, `cloud_storage.py` catalogs | Cloud store as the data root (§16) |
| *(new)* | GBIF occurrence stage and matrix `G` (§17) |
| Bird exclusion handled per source | One scope setting (§18) |

## Migration

**Decided:** every step ends with an equality gate on the benchmark fixture
against the `redesign-baseline` reference outputs, run in a CoreWeave sandbox,
and meets every requirement in [Correctness](#correctness). No step needs a full
global run. Full comparisons are optional and need separate authorization.
Steps 1–2 must be useful on their own, so the rewrite can stop there if needed.

**Suggested order** (the implementer may reorder where dependencies allow):

1. **Graph shell.** Wrap current stages unchanged in the stage graph and add
   build diffs. Gate: identical outputs to today's commands.
2. **Matrix.** Build the matrix from current memberships and port spatial
   analytics, metrics and the resolution-3 derivation. Gate: equal full outputs.
   Measure speed.
3. **Coverage.** Make the unchanged kernel emit per-species covers, reused per
   species. Gate: per-species multiset equality.
4. **Identity, missing-value states, licence classes, decisions.** Restructure
   without changing which transfers occur. Gate: identical served values, with
   new fields added alongside.
5. **Tiles and serving.** Decide PostgreSQL or DuckDB (DuckDB won). Gate: tile content equality and API
   contract tests.
6. **Sources, profiles and cloud storage.** Rewrite acquisition as adapters,
   collapse the semantics files, retain versions, upload the missing source
   snapshots and make the cloud store the data root. Re-acquire GoaT with every
   field.
7. **GBIF occurrences.** One-class pilot, then the bird-free wide table, `G` and
   concordance outputs.
8. **Research stages.** Any order. Each ships with a build diff, documentation and
   review before any default changes.

## Risks

- **Matrix size.** If resolution-7 nonzeros exceed memory, everything must
  stream by partition from the start. Measure first.
- **Storage budget.** Coverage covers and the GBIF table may not fit in 200 GB
  alongside sources. Measure both before deciding what persists.
- **Rewrite stall.** Steps 1–2 deliver value on their own. Stop and reassess if
  step 2 misses its speed gate.
- **Publication.** Shipping the matrix to clients may count as redistributing
  derived range data. It needs a policy decision before release.
- **GBIF snapshot availability.** Old snapshots are kept today without a stated
  policy. Keep the wide table and the DOI so a rebuild does not depend on them.

## Related documents

- [Roadmap §7 and §8](../roadmap.md#7-pipeline-compute-performance)
- [GBIF–IUCN concordance proposal](../GBIF%E2%80%93IUCN%20Concordance%20Extension%20Idea.md)
- [Exact H3 cover and tree pilot](../performance/h3_tree.md)
- [Pair aggregation](../performance/pair_aggregation_performance.md)
- [Spatial analytics optimization](../performance/spatial_analytics_optimization.md)
- [Methodology](../../methodology.md)
