# Pipeline redesign: artifact identity and partition model

This is the "Before implementing" design note for
[redesign §1](redesign.md#1-stage-graph-and-artifacts). It fixes the identity
scheme and the partition model, because every stored artifact sits under them.
It is a design decision, not an implementation, and authorizes no build, cloud
job or data transfer. Names, field names and layouts are illustrations unless
a line says **Decided here**. It respects every Decided item in the redesign;
the wording changes it led to are listed in
[Changes applied](#changes-applied-to-redesignmd).

## Decisions at a glance

| # | Decision | Why |
| --- | --- | --- |
| 1 | Every output has two hashes: a **key** (what was asked for) and a **content hash** (what came out) | One rule gives resume, staleness, provenance and determinism checks |
| 2 | A key refers to its inputs by their **content hash**, not by their key | An upstream change that produces identical bytes invalidates nothing downstream |
| 3 | Code is fingerprinted per stage as its **static import closure**, hashed per module | No hand-kept file lists or version numbers to forget; explanations name the module |
| 4 | A stage's key holds only the **settings it declares**, and it is handed only those | Scenarios share upstream outputs automatically; undeclared reads are impossible |
| 5 | Blobs are content-addressed; **records** map key → content; a **build manifest** lists records | Maps directly onto the existing `file-<sha256>` store and its catalogs |
| 6 | Partitioned outputs are **logical units in physical packs**; identity is defined over units | Per-species reuse without 115,000 cloud objects; incremental equals clean by hash |
| 7 | Coverage units are keyed by **source namespace and source ID**, permanently | Works before ARK IDs exist and makes taxonomy changes free for coverage |
| 8 | `A` at resolution 7 is **cell-major, partitioned by H3 parent cell** (base cell first) | Matches every consumer and today's `base_{n}.parquet`; assumed not to fit in memory |
| 9 | Step 1 writes final-format keys, records and manifests around unchanged stages | Later steps add stages and units, never a new scheme |

## 1. Artifact identity

### 1.1 Key and content hash

**Decided here.** Each output carries:

- **Key** = `sha256(canonical_json(preimage))`. The preimage states what was
  requested: stage, code, environment, settings and input content hashes.
- **Content hash** = `sha256` of the canonical file listing
  `[[relative_path, file_sha256, bytes], ...]`, sorted by path. Single files
  use the same form. File hashes are plain byte hashes, which is what the
  cloud store already uses.

A stage is current when a record exists for its key and the bytes with that
content hash are present (or the bytes are not needed, see §1.7).

Inputs enter a key by content hash. This is the main trade-off in the scheme:
it lets the code fingerprint be conservative (§1.3), since a broad code change
that reproduces the same bytes stops propagating at the first unchanged
output. The price is that a downstream key can only be computed once its
inputs have a record. That is fine for a sequential graph walk, and it gives
the natural explanation "stale because `coverage` must run first".

It depends on the Decided determinism requirement. A key that is built twice
and yields two content hashes is a determinism failure, and the executor
reports it rather than overwriting the record.

### 1.2 Key preimage

**Decided here.** Field set and meaning; spelling is illustrative.

```json
{
  "identity_schema": 1,
  "stage": "spatial_analytics",
  "code": {"ark_pipeline/builders/spatial_analytics.py": "<sha256>", "...": "..."},
  "env": {"python": "3.13", "machine": "x86_64-linux", "dists": {"duckdb": "1.5.2", "...": "..."}},
  "params": {"coverage_status": "complete", "...": "..."},
  "inputs": {"memberships": "<content hash>", "boundaries.adm2": "<content hash>"},
  "unit": null
}
```

- The **preimage is stored in the record**, not only its hash. Staleness
  explanation is then a structural diff of two preimages.
- `identity_schema` is bumped for any change to this scheme. An old record can
  then only miss, never collide.
- Never in a key: paths, hostnames, timestamps, git commit, build or profile
  names, worker counts, memory limits, scratch locations, licence class,
  reviewer names. Today's identities include absolute paths
  (`cli/spatial_analytics.py`) and hashes of receipts that contain
  `completed_at`. Both prevent reuse across machines and must not carry over.

### 1.3 Code fingerprint

**Decided here.** Per stage: the transitive closure of in-package imports from
the stage's declared entry modules, found statically with `ast`. Each module is
hashed as `sha256(ast.dump(ast.parse(source)))`, so comments and formatting do
not invalidate. The key holds the `{module: hash}` map.

| Option | False invalidation | Missed invalidation | Verdict |
| --- | --- | --- | --- |
| Whole package | Any edit reruns coverage (hours) | None | Too costly |
| Hand-listed files (today) | Low | A forgotten helper; lists already differ per stage | Rejected |
| Explicit stage versions | Lowest | A forgotten bump, silently | Rejected: fails the wrong way |
| **Import closure, per module** | Shared modules invalidate their importers | Only dynamic loading, closed below | **Chosen** |

Rules that close the remaining gaps:

- `ast.walk` sees imports nested in functions, so lazy imports count.
- Code reached without an import is declared: subprocess entry points
  (`python -m ark_pipeline.tile_stream_worker` and the `-m ark_pipeline.cli.*`
  calls in `serving_prepare.py`) and non-Python files that act as code. One
  test fails when a `-m ark_pipeline.` literal or `import_module` call has no
  matching declaration.
- Configuration and inventories (`config/*.toml`, `*.json`) are **inputs**
  (§1.5), not code.
- False invalidation is kept low by structure, not by exclusion lists. The
  function that computes one partition unit lives in a module whose closure is
  the kernel only. Today `spatial/coverage.py` imports just
  `spatial/boundaries.py` and `spatial/simplification.py`, so editing progress
  reporting or the executor cannot invalidate per-species covers. No module is
  ever marked "identity-neutral".

**Environment.** `env.dists` holds the versions of the third-party
distributions the closure imports and of everything they require (walked with
`importlib.metadata`). Python `major.minor` and OS/architecture are included,
because bitwise-equal GEOS results across arm64 and x86-64 are not shown. The
whole `uv.lock` is not used: the API server shares the dependency list, and a
`litestar` bump must not rerun coverage.

### 1.4 Canonical serialization and hashing

**Decided here.** Reuse the existing `canonical_json`
(`json.dumps(sort_keys=True, separators=(",", ":"))`, UTF-8) with
`allow_nan=False`. Allowed values: strings, integers, booleans, null, finite
floats, lists and string-keyed objects. Sets and tuples are converted to sorted
or ordered lists by the caller. SHA-256, full 64 hex digits, everywhere.
Floats rely on Python's shortest round-trip `repr`; that is safe while the
pipeline stays in Python (Decided 4).

### 1.5 Settings and the profile

**Decided here.**

- A profile resolves to a flat settings tree. Inheritance between profiles and
  scenarios is a convenience for writing them and is not part of identity.
- A stage **declares** the settings it reads and receives only those. Its key
  holds their resolved values. Two profiles that differ only under `scores.*`
  therefore share every coverage and matrix key with no extra mechanism.
- **In identity** (in the consuming stage only): everything that can change
  output bytes. Coverage mode, kernel and its tolerances, membership rule, edge
  semantics, simplification, basin policy, row policy, resolutions, partition
  resolution, zone frameworks, taxonomic scope, score definitions.
- **Never in identity**: profile name and description, prose `definition`
  strings, workers, threads, memory limits, batch and flush sizes, paths.
- Outputs must not depend on runtime settings. Row-group sizes and sort orders
  are stage code. A determinism test builds the synthetic world with two
  worker counts and two batch sizes and compares content hashes.
- Artifacts do not embed profile names, build names or timestamps. Those live
  in the record and the manifest.
- **Taxonomic scope selects which units exist; it is not in a unit's key.**
  Removing birds from the excluded taxa adds bird units and changes the
  assembly stages. No existing cover changes (§18, point 3).

### 1.6 Inputs and review decisions

- **Sources** enter by the SHA-256 that acquisition already records per file.
- **Stage outputs** enter by content hash.
- **Review decisions** are ordinary inputs. Default: the content hash of the
  decision set. Where a stage applies decisions per unit (a geometry repair
  exception for one species), only the decisions scoped to that unit enter the
  unit's input hash. That is how "a new decision invalidates exactly the
  affected outputs" is met.
- An input may later be narrowed to a declared projection (the columns a stage
  reads). This changes keys, not layout, so it waits until measured false
  invalidation justifies it.

### 1.7 Records, manifests and the cloud store

**Decided here.** Three kinds of object, all immutable:

| Object | Holds | In the cloud store |
| --- | --- | --- |
| Blob | One file's bytes | The existing `file-<sha256>` artifact, unchanged |
| Record | Key, preimage, content hash, file listing, counts, invariant results, licence class, resource use, git commit and dirty flag | Small JSON, carried inside the manifest |
| Build manifest | The resolved profile and every record the build used or made | One catalog per build, like today's inventory; written incrementally as the run journal ([redesign §15](redesign.md#15-execution)) |

- **Lookup is by manifest.** A sandbox pulls the manifests of the retained
  builds and unions their records. No separate index service or ledger.
- **Each stage has a persistence class**: persist (sources, cover packs,
  serving, decisions) or scratch (pairs, matrix partitions, spills). Records
  always persist. A scratch artifact whose bytes are gone but whose record
  exists still lets downstream keys be computed. If its bytes are needed it is
  rebuilt, and the rebuild must reproduce the recorded content hash.
- **Retention is a list of kept manifests.** Garbage is every blob no kept
  manifest references, which is exactly the cleanup rule in §16. Store use is
  the sum of unique blob sizes over kept manifests, computable offline as the
  dry-run listing. Content addressing means a file unchanged between the
  current and previous serving generation is stored once.
- **A serving generation** is a manifest subset naming the artifacts the API,
  tiles and client consume. Its ID is the content hash of that listing.
- Licence class is derived (most restrictive input) and recorded. It is not
  identity. Publishing refuses records with a dirty git flag.

### 1.8 How each requirement follows

| Requirement | Mechanism |
| --- | --- |
| Resume | Record exists for the key; for partitioned stages, per unit (§2.1) |
| Staleness explanation | Diff the wanted preimage against the latest record for that stage and unit: setting, module, dependency version or input |
| Provenance | The preimage names code, environment, settings and input hashes; follow input hashes to their records |
| Per-species reuse | Unit keys (§2.2) |
| Scenario sharing | Declared settings only (§1.5) |
| Determinism and equality gates | Same key twice must give the same content hash; gates compare content hashes |
| Optional `--phylogenetic`, `--dna-evidence`, `--spatial-analytics` | Enabled stages in the profile; no special cases |
| 200 GB cap | Deduplicated blobs, delta packs (§2.1), manifest-based retention |

## 2. Partition model

### 2.1 Logical units in physical packs

**Decided here.** A partitioned artifact is an **index** plus **packs**.

- A **unit** is the smallest reusable piece: one species' cover, one basin's
  cover, one matrix partition. It has a `unit_id`, a **unit key** and a **unit
  content hash**.
- `unit_key = sha256(stage_prefix, unit_id, unit_input_hash)`, where
  `stage_prefix` is the §1.2 preimage without inputs (code, environment,
  settings), computed once per build.
- Unit content hash = SHA-256 over the unit's rows in the declared sort order,
  as the schema signature followed by each column's little-endian fixed-width
  values. Unit tables hold fixed-width numeric columns only. This is
  independent of Parquet encoding and of which pack the unit sits in.
- A **pack** is a content-addressed file holding many units, sorted by
  `unit_id`. The **index** has one row per unit: `unit_id`, unit key, unit
  content hash, pack hash, location in the pack, row count.
- **The artifact's content hash is the hash of the sorted
  `(unit_id, unit content hash)` list.** Pack layout is physical and excluded.

Consequences:

- The cloud store keeps one object per file. 115,408 species as separate
  objects is not workable, and packs avoid it.
- An update looks every unit key up in the indexes of the retained builds.
  Hits are referenced in their existing pack. Misses are computed and written
  to a new delta pack. A source update costs storage and compute only for
  changed units.
- An incremental build and a clean build have different packs and the same
  artifact content hash. "Proving equivalence with clean builds" becomes one
  hash comparison.
- A partial index is a valid index. Resuming an interrupted run is the normal
  lookup, so unfinished-run checkpoints need no extra format.
- Repacking (dropping dead units from old packs) is an explicit maintenance
  step under the retention rule. It changes no key and no content hash.

### 2.2 Coverage units

**Decided here.**

- **Unit ID is `(source namespace, source ID)`**: `iucn_sis:<id_no>` for
  polygon and point ranges, `hybas:<hybas_id>` for basins. This is what the
  pipeline uses today (`iucn_sis_id` throughout; "no crosswalk is applied").
- **This does not change in migration step 4.** A range belongs to the source
  concept it was published for. ARK IDs are applied where sources meet, at
  matrix assembly, as a relabelling of columns through crosswalk edges.
  Taxonomy releases, crosswalk decisions, splits and lumps then never
  invalidate a cover; a lump is a union of columns. GBIF units are keyed by
  GBIF taxon key on the same principle.
- **Unit input hash** = SHA-256 over the sorted list of
  `(presence, origin, seasonal, route, sha256(geometry WKB))` for the rows the
  unit covers, plus any unit-scoped decisions. Geometry is hashed as the WKB
  the pinned reader returns, with no rounding or ring normalization: the
  kernel is not shown to be invariant under re-encoding, and correctness wins.
- The hash covers the rows **actually given to the kernel**. With today's
  eligible-rows-only policy, a species with no passage rows has the same key
  under the passage and no-passage profiles and is reused. If coverage later
  becomes policy-independent ("reduce late"), the same rule holds unchanged.
- **Unit output**: sorted unique `(cell uint64, attribute code)` rows, the
  attribute code identifying the presence/origin/seasonality/route combination.
  The species' membership is the union over selected codes, which is
  order-independent, so sorting input rows for the hash is sound.
- **Basins are their own units**, covered once per `hybas_id` as today.
  Species-to-basin relationships stay a small table; expanding them is an
  assembly step, not a cover.
- **Unit input hashes come from an ingest stage** keyed by the source file
  hash. An unchanged archive is a cache hit that yields every unit key without
  opening a geometry. A new release costs one scan, after which unchanged
  species hit.
- Shared kernel caches (the full-tile cache) must not affect output; the
  determinism test in §1.5 covers this.

### 2.3 The incidence matrix `A`

**Decided here.**

- **Resolution 7 is cell-major and partitioned by the H3 parent cell at a
  partition resolution `P`, with `P = 0` (base cell) first.** `P` is a setting
  in the matrix stage's key and the partition ID is the parent's H3 index, so
  changing `P` is a cache miss, not a redesign.
- Partitions use the unit model of §2.1, one unit per partition. Rows are
  sorted by cell; column indices are local integers with a dimension table
  (index → namespace and ID) stored in the artifact and covered by its hash.
  Row pointers are 64-bit.
- **The species-major form is the cover artifact.** It already exists, so both
  orientations are kept without storing the matrix twice.
- **Resolution 3 is one unpartitioned artifact**, derived per partition as a
  species union. A resolution-7 cell and its resolution-3 parent share a base
  cell, so the union never crosses partitions at `P = 0`.
- Matrix partitions are **scratch**: they are reassembled from covers.
- First implementation: a partition's input hash is the whole cover artifact's
  content hash, so any cover change reassembles every partition. Narrowing it
  to the units that touch the partition changes keys only (see open questions).

Why cell-major by base cell: every resolution-7 consumer is cell-wise (cell
detail, `A · s`, zone products, tiles); the partition function is pure bit
arithmetic (`(h3 >> 45) & 127`) with no geometry and so no antimeridian or
pentagon cases; and it is today's serving layout (`base_{n}.parquet`,
`_res7_partition_path`), which keeps the step-2 equality gate direct.

**What the scheme assumes.** Total nonzeros are not measured. One number is:
the densest base cell (52) holds 801,097,296 memberships in 823,543 cells
([resource evidence](13_resource_evidence.md)), and the generation has 96.6
million fine cells. So the global resolution-7 matrix is at least 0.8 billion
nonzeros and plausibly several billion. The scheme therefore assumes:

1. The whole resolution-7 matrix does **not** fit in memory. Work streams one
   partition at a time.
2. One partition **does** fit: base cell 52 is about 3.2 GB of 32-bit column
   indices plus one attribute byte per entry.
3. The resolution-3 matrix fits in memory whole.

Storage partitions are not work units. The skew (base cell 52 alone is a large
share of all memberships) means parallel work splits hot partitions further so
no single task sets the wall time
([CPU utilization](redesign.md#cpu-utilization)).

If measurement shows the matrix is small, the same partitions are simply loaded
together. If assumption 2 fails once worker count is considered, raise `P`.
Nothing stored elsewhere changes in either case.

### 2.4 Zones and GBIF

- **Zone matrices `Z`** are stored cell-major with the same partition function
  and `P` as `A`, **one artifact per zone framework**. Adding KBAs then leaves
  admin levels untouched. `Z` and `A` align by sorted cell ID within a
  partition, not by a shared local index.
- **Zone results that are unions are not additive across partitions.** A
  species in one zone across two base cells counts once. Partitions emit
  partial zone × species incidence and one reduce step unions it (about 93
  million jurisdiction memberships today, which fits in memory). Additive
  totals just sum.
- **`G`** follows `A`: units keyed by GBIF taxon key, cell-major partitions by
  the same function.

## 3. Landing in migration step 1

Step 1 wraps current stages unchanged. What it must fix now, so that nothing
is redone later:

1. **Key schema v1, records and build manifests in their final form.** Later
   steps add stages and partitioned artifacts; the formats do not change.
2. **A stage declaration** per wrapped command: name, entry modules (including
   subprocess entry points), inputs, settings, output file patterns and
   persistence class. Code fingerprints use the import closure from day one.
3. **Settings for a wrapped stage** are its normalized arguments without paths
   and runtime flags, plus the parsed content of each configuration file it is
   given (the canonical-JSON digest `load_spatial_profile` already computes).
   This is conservative: the whole semantics file counts, including prose and
   `[runtime]`. Stages narrow to declared settings as they are ported.
4. **Output content hashes cover data files only.** Receipts, logs and
   progress files hold timestamps and are excluded by the declared patterns.
5. **Sources** enter through the checksums in the acquisition manifest.
6. **Wrapped stages keep their own receipt checks**, generation directories
   and data layout. Nothing is moved, and no receipt is edited. The two
   mechanisms overlap until a stage is ported, at which point its receipt
   logic is deleted.
7. Every wrapped stage is one unpartitioned artifact. Units arrive in step 2
   (matrix partitions) and step 3 (covers) under the same record format.
8. **Build diff** in step 1 is the comparison of two manifests: which stages
   changed key, why (preimage diff), and which content hashes moved.

Because blobs are content-addressed, a later change to the key scheme loses
only records (cache misses). It never makes stored data wrong or unreadable.

## Changes applied to redesign.md

Adopted on 10 November 2026: source-ID keys for covers and the GBIF table
(§3, §4), the eligible-rows note (§6), the closed Open items (§1, §6, §16), and
worker/batch independence plus architecture in identity (Correctness).

## Open questions and the measurement that resolves each

| Question | Measurement | What it changes |
| --- | --- | --- |
| Are today's stage outputs byte-stable? | Run the baseline fixture twice in a sandbox; compare per-file SHA-256 | Unstable stages lose early cutoff (safe, slower) and gate on multiset equality until ported |
| Nonzeros at resolutions 7 and 3, per base cell | Speed-plan experiment 1 | Confirms assumptions 1–3 in §2.3, or sets `P` |
| Do persisted covers fit the budget? | Bytes of per-species covers on the fixture, extrapolated; compacted versus plain (pairs are 62 GB on the SSD today) | Persist covers, persist compacted covers, or recompute |
| Is per-partition reuse of `A` worth it? | Time full reassembly from covers (experiment 2/3) | If minutes, keep all-or-nothing; otherwise record each unit's partition set in the cover index and narrow partition input hashes |
| How much does a real IUCN release reuse? | Unit-key hit rate between two retained IUCN versions | If re-encoding defeats reuse, evaluate a proven-safe geometry normalization as its own stage with a fixture gate |
| Cover all rows or eligible rows only? | Count and cost of currently excluded rows on the fixture | Whether row policy moves fully to assembly |
| How many basin units? | Count referenced `hybas_id` values | Pack sizing only |
| Pack size | Upload and restore throughput per object (existing [storage speed test](../../sandbox/coreweave/docs/STORAGE_SPEED_TEST.md)) | A number; start near a few hundred MB |
| Are arm64 and x86-64 outputs bitwise equal? | Synthetic world on both | Only whether laptop-built fixtures can seed cloud builds; not needed |
