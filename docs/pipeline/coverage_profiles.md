# Coverage profiles and coherent serving bundles

`data-tiles` prepares one coarse archive, optional content-hashed Arrow snapshot,
raw fine lists, fine aggregates, matching serving exports and boundary inputs
from the recorded preparation. Fine map cells are served dynamically. Use
`data-tiles --static-fine` for the optional full static fine archive, published
under `GLOBAL_PREVIEW_ROOT/tiles/static/current/` (or `OUTPUT_DIR/static/current/`
with an explicit tile-builder output directory). Its receipts, generations and
writer lock are separate from the default dynamic `tiles/current/` publication.
Static builds never select or replace the managed dynamic startup bundle; a
standalone static build still requires `data-tiles` before managed startup.
Static archives can be consumed directly through their published PMTiles and
metadata paths. A recorded coarse Arrow snapshot is copied into the static
generation and verified during reuse alongside its archive and metadata. Both
modes can be built first, refreshed, and reused independently.
`global-start`
selects a validated published bundle, or the compatible legacy preview;
`GLOBAL_SERVING_CONFIG` selects an explicit configuration. The API loads that
configuration's recorded exports at startup, rather than independently selected
paths. Builds run only when deliberately started by an authorized operator.

Files are pinned by hard link under the atomic replacement producer contract.
Cross-filesystem mutable inputs are copied; managed generation inputs can be
referenced. Concurrent in-place writes to published inodes are unsupported.
Preparation verifies recorded checksums and guards observed changes before
publication. Configuration validation checks schemas, expected base-cell sets,
boundary records and recorded size/modification versions. These are finite
validation checks, not a guarantee of crash atomicity or arbitrary reader safety.
A preparation without SQL exports can serve a map but cannot be loaded into SQL.
Recorded SQL lists and optional inverse/expanded membership exports are compared
with the prepared coarse membership, including species IDs and resolutions.
At both recording and consumption, the supplied species fields (including optional
identity/evidence metadata) and distinct canonical ecosystem relations must match
the coarse build's species dimensions. Fresh fine receipts alone do not establish
that connection. This check also applies when SQL exports are deliberately absent;
metadata-only changes require rebuilding the matching coarse preparation.
The raw coarse lists must also match the build's actual membership through the
explicit source-to-serving ID crosswalk used by the source builder. Recording
requires `--crosswalk`; the production graph supplies its selected crosswalk. Its
checksum is recorded and checked again on consumption. Old prepared reports
without this input require preparation again; old species metadata schemas can
still omit optional identity/evidence columns. A same-count species substitution
requires rebuilding the coarse preparation even with fresh fine receipts and
unchanged species dimensions, and even when SQL exports are absent.
Managed fine serving requires identity mappings for every actually used source
ID: its native fine metric lookup and selected-cell detail reader use raw SIS IDs
directly as serving keys. Both explicit crosswalk schemas and source-only identity
crosswalks remain supported; unused nonidentity rows do not prevent acceptance.
Numeric IDs and their canonical string representations denote the same key;
noncanonical strings such as `001` do not denote raw ID `1`. Optional species
identity metadata is not a substitute for the consumed mapping. The standalone
coarse source builder can still map to different numeric or string serving IDs,
but that capability does not establish end-to-end managed fine support.
Recording or reading a preparation with used nonidentity mappings rejects before
publication or reuse. Correct the preparation to use matching SIS-valued serving
keys and rebuild coarse/fine products; merely relabeling a crosswalk cannot repair
already-produced fine evidence. This gate changes acceptance, not taxonomy or scores.
Raw coarse membership is also reconciled bidirectionally with the distinct
resolution-3 parent/species relation of the selected fine lists, before the
shared source-to-serving mapping. This explicitly validates legacy/manual packs
without assuming that matching paths or base-cell sets prove a common generation.
It scans fine membership in DuckDB at recording and each prepared-report read,
including reuse; no global relationship table is materialized in Python.
Scored coarse aggregates must also match the current species dimensions and
mapped cell membership. At recording and each read, including reuse, the gate
recomputes all metric columns for every ecosystem one H3 base cell at a time
using the materializer's exact SQL predicates. This catches interrupted aggregate
refreshes even when new SQL exports and Arrow agree with the stale scored tables.
The reductions stay in DuckDB with its validation connection's memory/temp
defaults and configured thread count; the compiler's resource arguments do not
configure these reads. Global validation cost has not been measured. A completed
coarse refresh is required before accepting the preparation, including packs
without SQL exports or an Arrow snapshot.
A selected Arrow snapshot must have the producer descriptor/columns and the same
cell IDs and scored metric values as the validated coarse build. Its batches are
streamed through the producer's shared projection at recording and consumption;
content addressing alone does not establish that agreement. Snapshot absence
remains supported. Failed intake preserves the accepted preparation, and failed
consumption does not select a new dynamic or static publication. These checks do
not independently attest snapshot boundary memberships or colour domains.

## Whole-map selection

**Include passage in map scores** and the map's source button (IUCN ranges,
GBIF records, IUCN + GBIF) each select a complete serving dataset. Profiles are
`resident`, `with-passage`, `gbif` and `combined`; registration requires each
profile's map metadata to declare the matching `membership_source` (`iucn` for
the first two). The source button cycles only through configured profiles and
keeps passage for the IUCN source alone, since GBIF views have no passage
variant. Build a GBIF profile with `ark build production --membership gbif
--presence <G>` (or `combined`), into its own output root. Metadata,
Arrow, PMTiles, dynamic fine tiles, species queries, cell details, statistics and
SQL pools select the same profile. Profile selection is part of request URLs and
cache keys. Switching reloads the page; navigation retains the selected profile.
Without a profile manifest, only the resident dataset is available. Requests for
an unconfigured profile return HTTP 409, without a resident fallback.
Unknown or repeated profile selections return HTTP 400.

Build spatial membership and downstream metrics with the same spatial profile
throughout preparation. The existing default
`config/profiles/richness-v3.toml` accepts seasons `[1,2,3,5]`.
A passage profile must be a deliberately prepared, separately supplied profile
accepting `[1,2,3,4,5]`. Do not relabel a resident bundle as passage-inclusive.
New metadata records the spatial profile digest, presence, origin and seasons.
Registration requires these declared seasons; it does not independently prove
that upstream spatial membership applied them.

Each profile's serving configuration must name its own export directory;
registration rejects profiles that share one. At startup the API opens one
in-process serving store per profile from those exports, so memory grows with
the number of profiles. Set `COVERAGE_PROFILES_PATH` to a private JSON manifest:

```json
{
  "schema_version": 1,
  "profiles": {
    "resident": {
      "serving_config": "resident/serving.json"
    },
    "gbif": {
      "serving_config": "gbif/serving.json"
    },
    "combined": {
      "serving_config": "combined/serving.json"
    }
  }
}
```

Spatial-analysis, membership and gap paths are never inherited from the
default environment: set `SPATIAL_ANALYSIS_GENERATION_PATH`,
`MEMBERSHIP_GENERATION_PATH` and `GAP_METRICS_GENERATION_PATH` in each
profile's serving configuration, or leave them unset for that profile.

Relative configuration paths resolve against the manifest directory. Restart
after configuring profiles.
`/api/coverage-profiles` exposes only labels, availability and selected ID.

## Separate species-range supplement

The species-range **Include passage** control adds a coarse display supplement;
it does not alter default map richness or scores. Build this optional artifact
with `serving_metadata --build-passage` or `GLOBAL_SPECIES_PASSAGE=true`, or run
`python -m ark_pipeline.cli.species_passage` with explicit registered source root,
profile, species metadata and output paths. Eligible passage rows use season 4,
the selected presence/origin codes, and direct unsimplified resolution-3 any-touch
coverage. Explicit `iucn_sis_id` metadata maps source IDs to serving IDs; names and
numeric equality do not establish that relationship. Ambiguous mappings reject
the build. Preparation accepts the optional supplement beside species metadata
only with its matching producer receipt. A passage Parquet found only in the SQL
export directory is rejected; an explicit verified supplement takes precedence
over any export copy. Prepared inputs record and pin that artifact; the loader
replaces its SQL table transactionally alongside the ordinary exports.
The passage receipt binds the profile and species mapping observed around intake.
Their checksums and file identities are checked again before replacing output;
observed changes reject the attempt and preserve the previous supplement/receipt.
These checks assume atomic input replacement and do not guarantee detection of
every transient concurrent mutation.

Requests with `include_passage=true` return the union at resolution 3, including
species with only passage coverage. An absent supplement returns HTTP 503.
`include_passage=false` preserves ordinary available-resolution fallback.

## Missing evidence and cache contracts

Optional metadata fields preserve spatial-only records and historical assessment
markers. Source categories on unresolved spatial records are explanatory evidence,
not reassigned threat scores. Old exports remain loadable with existing defaults.

Absent raw fine directories or requested base partitions return
`species_data_unavailable=true`, empty species and `stats=null`. The details UI
shows unavailable evidence without zero statistics or an empty-community claim.
A valid partition with no requested cell returns an available empty result.
Aggregate fine map rendering remains independent of raw-list availability.

Fine count caching keys the resolved generation and observed partition identities;
replacement, growth and current-symlink switches invalidate cached footer totals.
Dynamic resolution-7 availability/completeness is recomputed from the active
aggregate source, removing inherited static flags. Completeness retains the
existing rule that nonempty raw and aggregate base-cell sets must match.

Archive format version and representation identity are separate. Metadata supplies
`archive_version`; the client includes it in its PMTiles URL. PMTiles full/range
responses use an opaque ETag and `Cache-Control: no-cache`. A stale `v` returns
409 rather than bytes from another generation. Conditional and range reads use
one open descriptor; an If-Range mismatch returns the full current representation.
Older mutable URLs are not promised immutable bytes. Arrow retains its content-
hashed URL, and dynamic fine delivery retains its coverage version/profile key.

Cell requests validate the H3 cell and requested resolution before lookup, normalize
valid IDs, and reject unsupported nonempty ecosystem filters. Score weights and
possible threat/DNA products must be finite; settled defaults are unchanged.
