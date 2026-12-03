# Pipeline redesign: source adapters, retained versions and profiles

This is the "Before implementing" note for
[redesign §3](redesign.md#3-sources-and-history), §2 (profiles) and §16
(cloud-first storage). It tests one adapter contract against two very
different sources, GoaT and IUCN spatial, before any adapter is written.
**Decided here** marks a decision; other names are illustrations.

## Decisions at a glance

| # | Decision | Why |
| --- | --- | --- |
| 1 | One Python contract: `detect`, then `fetch` (automatic) or `checklist` (manual), then `validate` and `tables` | Fits an API crawl and a website download flow; one language |
| 2 | Licence class, citation and staleness come from the registry and common code, not from adapters | Adapters cannot forget them |
| 3 | A version is `(source, release, sha12 of its file set)`; versions are never overwritten or deleted by acquisition | Backtesting needs every version |
| 4 | Files live in the cloud store as `file-<sha256>` blobs; one append-only source index lists every version | Reuses the existing store; the laptop pulls only what it uses |
| 5 | The source tier is the provider's bytes. For GoaT that means the API's response pages, not a reformatted TSV | Exactly as received; reformatting moves to the table tier |
| 6 | Full tables are Parquet keyed by the provider's own ID. ARK IDs are joined through the crosswalk when a table is read | A new registry release never rewrites source tables |
| 7 | GoaT provenance is a long table beside a wide value table | Every field, any statistic, one schema |
| 8 | IUCN spatial full tables hold every attribute. Geometry stays in the source shapefiles | Coverage already reads them. A second geometry copy has no consumer |
| 9 | A profile is one TOML file with single `extends`. Its `[spatial]` table, once resolved, is exactly today's semantics payload | Profile digests, stage keys and outputs stay identical |

## 1. Adapter contract

**Decided here.**

```python
@dataclass(frozen=True)
class Release:
    label: str                 # "2026-1", "2026.11.10", "2026-10-28-XR"
    describes: date | None     # the date the data describes, for the date index
    upstream: dict[str, str]   # what was checked: API version, ETag, per-country build IDs

@dataclass(frozen=True)
class ExpectedFile:
    logical_name: str
    provider_filename: str
    size: str | None = None
    file_id: str | None = None

@dataclass(frozen=True)
class Checklist:               # manual sources: exactly what a person downloads
    release: Release
    url: str
    files: tuple[ExpectedFile, ...]

class Adapter(Protocol):
    source_id: str
    manual: bool
    def detect(self) -> Release: ...
    def fetch(self, release: Release, staging: Path) -> Fetched: ...   # automatic; resumable inside staging
    def checklist(self, release: Release) -> Checklist: ...            # manual
    def validate(self, files: Mapping[str, Path]) -> Validation: ...    # errors and counts, no side effects
    def tables(self, snapshot: Path, out: Path) -> dict[str, Path]: ... # full tables from a stored version

@dataclass(frozen=True)
class Fetched:
    release: Release           # may refine the detected release (a crawl's own red_list_version)
    files: dict[str, Path]     # logical name to staged file
```

Two changes from the first draft, made while implementing
(`ark_pipeline/sources/contract.py`):

- `fetch` returns `Fetched`. A crawl can only name its release after it has
  run (the IUCN catalogue reports `red_list_version` in its metadata), and the
  staged files are not always the logical names (archives extract members).
- `validate` takes the logical-name mapping, not a directory. Registration,
  acquisition and `pull` all validate the same mapping, wherever it lives.

Common code wraps every adapter:

- **Stale** means no version is retained, `detect().label` is not among the
  retained versions, or the newest version is at least the registry's
  `interval_days` old. A `pinned-discontinued` source is current once any
  version is retained. When a release check fails (`detect` raises), a source
  with `interval_days` is judged by the interval alone; one without reports the
  error.
- **Register** (manual) and **commit** (automatic) both hash the staged files,
  run `validate`, write `version.json`, move the files into the local cache,
  upload them and verify the upload by checksum.
- The licence class, citation and terms come from `config/data_sources.toml` and
  are copied into `version.json`. An adapter never sets them.
- Provider terms and authorization stay manual. `version.json` records the
  person or sandbox run that registered the version.

### Fit check

| Step | GoaT (automatic) | IUCN spatial (manual) |
| --- | --- | --- |
| detect | `resultFields` `release` (for example `2026.11.11`) and its field list. Only API v2 serves `resultFields`; search uses v3 | Red List API `red_list_version` when a token exists; otherwise the newest inventory |
| fetch / checklist | Crawl the taxon tree in ID-restricted pages, checkpointed per page | List provider filenames, file IDs and sizes from `config/iucn_spatial_<release>.toml` |
| validate | Page count and IDs match the reported total; no duplicate IDs; field list matches `fields.json` | Every inventory file is present, is a valid ZIP and contains `.shp`, `.dbf`, `.shx` and `.prj`; sizes match |
| tables | `taxa.parquet` and `provenance.parquet` | `attributes.parquet` |
| licence | open (CC0 GoaT data; cite GoaT) | restricted (IUCN terms) |

The contract fits both without either one carrying unused steps. The
remaining sources are variations:

- NCBI, the GBIF backbone, OTT, the dated tree, COL XR and HydroBASINS are
  downloads from a single URL (`UrlAdapter`). COL XR and OTT have a real
  release check (ChecklistBank's newest XR, the highest `ottX.Y.Z/` listing).
  Their download URL is pinned in the catalogue, so a newer release makes them
  stale and `fetch` refuses until a person updates the pin. Other URL sources
  use the configured release, or the date of the provider's `Last-Modified`
  (NCBI's monthly dump).
- HydroBASINS and geoBoundaries compare the provider's listing with the
  inventory: the levels 1-12 archive links on the HydroBASINS page, and
  geoBoundaries' current ADM2 boundary ID per country. While they match, the
  release is the configured label; otherwise it is `changed-<sha12>` of the
  listing, which makes the source stale and needs an inventory review before a
  fetch is accepted.
- geoBoundaries is a per-country crawl and the IUCN assessment catalogue an API
  crawl. Both run their existing crawlers (`CommandAdapter`); the catalogue is
  stale by `interval_days`.
- IUCN tabular, the IUCN spatial tables and HydroBASINS islands are manual
  checklists. The three Red List sources ask the IUCN API for
  `red_list_version` when a token exists, so a new Red List release makes them
  stale before anyone edits an inventory.

## 2. Retained versions and the store

**Decided here.**

- A version directory is `acquisition/snapshots/<source>/<release>--<sha12>/`,
  the layout already in use, so existing snapshots stay valid. `sha12` is the
  first 12 hex digits of the content hash of the file listing (identity note
  §1.1).
- `version.json` holds:
  - source, release, describes date, retrieved-at, the upstream check
  - adapter code fingerprint, files (`path`, `sha256`, `bytes`), validation counts
  - licence class, citation, who registered it
- The cloud store holds each file once as `file-<sha256>`. The **source index**
  is one catalog listing every version's `version.json`. It is append-only, and
  removing a version needs an explicit cleanup with a dry-run listing (§16).
- Indexes by release and by describes date are derived from the source index
  when it is read. Neither is stored.
- `ark sources pull <source> [--release R | --on DATE]` downloads one version
  into the local cache and verifies every checksum. `--profile P` pulls every
  source a catalogue profile requires and `--activate` selects them, so a new
  sandbox fills an empty data root from the store with one call. The external
  SSD is only a cache. The step-1 to step-5 gate drivers keep restoring the
  frozen 2 October inputs, because the gates compare against outputs built from
  exactly those.
- Until stages read source versions from graph records, activation still writes
  the current `acquisition/current.json` manifest that today's stages and
  receipts read.
- Release labels from the old `Last-Modified` form
  (`Mon,_28_Aug_2023_15-18-30_GMT`) are normalized to the ISO date. The old
  label stays in `upstream.legacy_release`.

### Commands

```
ark sources checklist SOURCE                 # what a person downloads (manual sources)
ark sources register SOURCE --from DIR --authorized --root R [store]
ark sources acquire SOURCE --root R [--force] [store]   # automatic sources, only when stale
ark sources update --root R [--profile P] [--authorized] [store]   # every stale source in a profile
ark sources status --root R [--source S ... | --profile P] [store]
ark sources pull [SOURCE ...] [--profile P] [--pins BUILD_PROFILE] --root R [--release X | --on DATE] [--activate] [store]
ark sources adopt --manifest current.json --store DIR [--cloud-store E/P]
```

`[store]` is `--store DIR`, plus `--cloud-store entity/project` for the private
cloud store. `adopt` indexes the selections of an older `current.json` whose
blobs are already stored. It reads and uploads nothing, records the manifest's
hash and fails if any blob is missing. Building never acquires or uploads.

`update` is what `just sources-update` and `just data-update` run. It acquires
each stale automatic source and registers a manual one whose files a person put
in `acquisition/incoming/<source>/<release>/`, when they validate and the run is
authorized (`--authorized` or `IUCN_DATA_AUTHORIZED`). Everything else goes to
`acquisition/action-required.json` with the checklist, and the exit code is 2.
It replaces `sources_sync` and the `sources_acquire` register, update, plan and
targets commands; `sources_acquire doctor` remains as the deep check of the
selected files.

## 3. Full tables

**Decided here.** A full table is Parquet under
`tables/<source>/<release>--<sha12>/` (compression is zstd). It is produced by a
graph stage keyed by the version's content hash. It can always be rebuilt from
the source tier, so persisting it is a cost choice. Each table is keyed by the
provider's ID column (`taxon_id` for GoaT, `sis_id` for IUCN). ARK IDs are
attached by joining the crosswalk when the table is read.

Full tables are persisted. GoaT's two tables are 219 MB together and take
460 s to build from the pages (measured 11 November 2026, 2,520,499 taxa), so
storing them per release is cheaper than rebuilding them in every build. The
stage that stores them arrives with their first consumer.

### GoaT

Source tier:

- `fields.json`: the `resultFields` response, holding the schema and release.
- `request.json`: the exact query and parameters.
- `pages/<n>.json.gz`: each attribute response body as received (gzip with a
  zero mtime, so the bytes are reproducible).

The crawl takes an identity page (IDs only, `search_after`), then the
attribute page for exactly those IDs. Both totals must agree. A
`checkpoint.json` in staging (request fingerprint, pages, cursor) lets an
interrupted crawl resume at the next page.

| Table | Rows | Columns |
| --- | --- | --- |
| `taxa.parquet` | one per taxon | `taxon_id`, `taxon_rank`, `scientific_name`, `parent`, one column per lineage rank, then one value column per field |
| `provenance.parquet` | one per taxon and field with a value | `taxon_id`, `field`, `source` (list: direct, ancestor, descendant), `method`, `rank`, `from_taxon_id`, `count`, `sp_count`, `length`, `min`, `max`, `mean`, `median`, `mode`, `sum` (float64), `from`, `to` |

Value types follow GoaT's `processed_type`:

| `processed_type` | Column type |
| --- | --- |
| `integer`, `long`, `short` | int64 |
| `float`, `half_float`, `1dp`, `2dp` | float64 |
| `date` | date32 |
| `keyword` with a `separator` or a `list` summary | list of strings |
| other keyword and `ordered_keyword` | string |
| `geo_point` | list of strings, kept as GoaT gives it |

A field GoaT adds later becomes a new column, not a code change. The live
API disagrees with `processed_type` in two ways, so the table builder reads
the pages twice. A field that returned a list anywhere becomes a list column,
and an integer field with fractional values becomes float64. `provenance`
gained `length`, `mean` and `sum` because the API returns them, and `source`
is a list because one value can combine several.

**Compatibility.** Today's consumers read `tol_species_all_ranks.tsv` (51
fields plus `field_provenance_json`). The adapter writes that file as a
projection from the pages until the consumers read `taxa.parquet`. Before the
cut-over, the old downloader and the new adapter are run against the same
small clade within minutes of each other, and their outputs must be identical.

Measured on 2026-11-11 (GoaT `2026.11.11`): Hominidae (44 rows) and Primates
(1,311 rows, 4 pages at page size 400) are byte-identical between the old
Node downloader and the adapter's projection. Numbers follow ECMAScript
`Number#toString` and the provenance JSON matches `JSON.stringify`. The adapter
took 5.8 s and 10.6 s against 2.3 s and 4.8 s, because it requests every field
(146) and projects the 51 locally.

### IUCN spatial

- **Source tier:** the class archives exactly as downloaded.
- **Table:** `attributes.parquet` has one row per shapefile feature and every
  DBF column. It adds `archive` (logical name), `feature` (row index in that
  shapefile) and `sis_id` (int64). The archive and feature pair points back
  into the source geometry.
- **Geometry** is not copied, because coverage reads the shapefiles and records
  its own receipts.

## 4. Profiles

**Decided here.**

- A profile is `config/profiles/<name>.toml` with optional `extends = "<name>"`.
  Tables merge key by key, and arrays and scalars replace.
- The resolved `[spatial]` table is the spatial semantics payload. For the six
  existing semantics files it is exactly their payload, so `profile.digest`, the
  stage keys and the outputs do not change. Tests assert this for all six.
- `[sources]` optionally pins a release per source, which `ark sources pull
  --pins PROFILE` uses. Unpinned sources get the newest indexed version.
- Every resolved setting is part of identity, including `[spatial.runtime]`,
  because today's digest includes it. Moving runtime batch sizes out of
  identity changes every key once, so it waits for a scoring change that
  changes keys anyway.

Profiles and their parents:

| Profile | Extends | Changes |
| --- | --- | --- |
| `any-touch-v2` | — | the v2 any-touch semantics |
| `richness-v3` | — | the v3 correct semantics |
| `richness-v3-fast` | `richness-v3` | fast coverage mode and its wording |
| `richness-v3-partial-basins` | `richness-v3` | partial basins |
| `richness-v3-fast-partial-basins` | `richness-v3-fast` | partial basins (the fixture and global default) |
| `richness-v3-passage-partial-basins` | `richness-v3-partial-basins` | passage |

## 5. Implementation order

1. Profiles. This is pure refactoring with digest-equality tests.
2. Contract, store and common code, with the manual adapter driven by the
   inventory TOMLs (IUCN spatial, tabular and tables, HydroBASINS islands).
3. The URL adapter for single-file sources, then geoBoundaries and the IUCN
   assessment catalogue.
4. The GoaT adapter, checked against the old downloader on a small clade.
5. Upload the missing snapshots. The source index becomes the store of record.
6. Re-acquire GoaT with every field in a sandbox and build its full tables.
7. Retire the old scripts, `justfile` recipes and docs.

## Open

- Moving runtime settings out of identity (§4).
