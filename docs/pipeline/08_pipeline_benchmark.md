# Pipeline benchmark after acquisition

`just data-benchmark OUTPUT` runs `ark build fixture`: the stages of the
production graph, from cover rows to tiles, on the stratified IUCN polygon
sample instead of every registered source.

```bash
just data-benchmark RUN                        # every stage, PMTiles included
just data-benchmark RUN --workers 4            # one budget for the compute stages
just data-benchmark RUN --max-per-bin 10       # shorter, deterministic stratified subset
just data-benchmark RUN --no-tiles             # stop before PMTiles and dynamic H3 serving
just ark status fixture --output-root RUN      # current, stale or blocked per stage; read-only
```

`OUTPUT` is required and is the build's stable workspace; outputs, scratch and
logs stay inside it. Sources are read in place and nothing is downloaded or
selected for the live application. The default sample is
`data/spatial-test/benchmark-samples/iucn-polygons-stratified-1000.parquet`.
When the acquired sources or the row policy no longer match it, the build
selects a new content-addressed sample under `ROOT/benchmarks/samples/` with
the original deterministic size-band sampler; an explicit stale `--sample` is
refused. `--max-per-bin N` keeps at most N hash-selected rows per size band plus
the forced smallest and largest fixtures; it does not take the first N polygons.

The crosswalk, metadata and boundaries run at full reference size; only the
spatial rows are sampled. All five boundary inputs are required. Explicit
`--admin0`, `--admin1`, `--municipality`, `--eez` and `--conservation-framework`
files can be supplied; an explicit municipality file replaces ADM2 preparation.
Spatial analytics on a sample are partial denominators, never published
scientific results.

The fixture holds polygons only. Point archives, HydroBASINS relationships and
basin covers run in `just data-build`; local tests cover their equality.

## Resume, reuse and timings

A rerun with the same `OUTPUT` reuses every stage whose key (code, inputs and
result-affecting settings) is unchanged, and resumes covers per unit. Runtime
flags such as `--workers` and `--memory-limit` never enter a key. Records and
persisted blobs go to `ROOT/store` unless `--store` or `--cloud-store` is given.
Only covers and tiles are persisted by default; `--persist-all` uploads every
stage's outputs, so a build in a fresh workspace restores them instead of
recomputing (used with the uncapped ERDA store, `sandbox/erda/`).
`--deadline-minutes` starts no new stage after the limit; the next run continues.

Every record carries an always-on profile: nested spans with wall and CPU time,
peak RSS, work counts and per-unit timings. Compare two builds with
`just ark diff STORE/manifests/A.json STORE/manifests/B.json`. Profiles never
enter keys or artifact bytes. The fixture no longer projects a full-build total;
global timings come from measured production runs (see
[redesign progress](redesign_progress.md)). Fresh output directories do not
clear OS caches, and different hardware or worker settings prevent reading two
timings as a controlled speedup.

## Equality gate

`ark gate fixture BASELINE RUN` compares a fixture build stage by stage with the
retained `redesign-baseline` run of the same sample. Parquet, DuckDB, PMTiles and
Arrow outputs are compared by content; `--rtol` sets a float tolerance that is
reported per file. Replay one stage by rerunning the build after changing only
that stage: unchanged stages are reused, so only it and its dependants run.

## Fast and correct coverage

Correct coverage is the default. It includes exact edge and corner checks on
polygon and HydroBASINS boundaries. To opt into approximate native overlap,
select the fast profile with the existing profile option:

```bash
just data-benchmark --profile config/profiles/richness-v3-fast.toml
```

Use `--profile config/profiles/richness-v3.toml` for correct mode.
`ark build production` accepts the same `--profile` option, and full builds can
select it through `SPATIAL_PROFILE`. Fast mode may omit edge/corner-only
contacts; it retains row eligibility, geometry fixes and simplification rules.
Other profiles can opt in with `coverage_mode = "fast"` in `[algorithm]`.
Omitting the field selects correct mode; unknown values fail profile loading.

Use separate output directories for each mode. Profile hashes enter the
cover keys, so switching modes cannot reuse
incompatible coverage. Reports record the selected profile and its hash.
Runtime comparisons must use the same fixture and disclose the coverage mode;
a faster approximate run is not an equivalent-output optimization.

## Census implementation and verification

The implementation uses [Pyogrio's native bounds reader](https://pyogrio.readthedocs.io/en/latest/api.html#pyogrio.read_bounds)
with GDAL's documented [ring-organization setting](https://gdal.org/en/stable/user/configoptions.html#config-OGR_ORGANIZE_POLYGONS).
Skipping classification preserves the envelope of all ring coordinates, but is
not suitable for computing polygon area or cell coverage. The setting is scoped
to the dedicated census process and must not be used concurrently with other
GDAL work in threads. No additional Rust extension or build toolchain is required.

## Cover kernel and exact transport

Cover work streams across Arrow batches through a bounded queue, with larger WKB
payloads submitted first within each batch. `--reverse-bands` reverses the saved
sample's row-group/row order before that local scheduling; for the standard
size-band-sorted fixture this visits large bands first. It changes order only,
not sample selection or coverage policy. With a custom unsorted sample it does
not sort all rows into size bands.

Prepared tile predicates classify empty, complete and boundary-crossing tiles in
the producer. A ring-section index avoids repeated scans of polygons with many
holes. Complex overlaps are subdivided along closed windows before native fill,
then deduplicated. Complete tiles use a bounded build-local cache keyed by grid
position, tile size and resolution; worker initialization clears local cache
state and optionally shares compact tile entries through the build's manager.
The cache stores only H3 IDs and does not persist between builds.

Large resolution-7 results use lossless H3 index compaction for process transport.
The parent expands and sorts the fine cells before cover writing. Parquet uses
delta encoding for H3 IDs and dictionary encoding for species IDs; the read
schema and relationship values stay unchanged. Neither mechanism is polygon
simplification. Quoted CSV fields may contain newlines without splitting a
relationship into multiple records.

Synthetic checks compare subdivision/classification against an unsplit native
fill, verify holes/seams/polar tiles, and round-trip compact transport and delta
cover encoding. These establish output equivalence for those fixtures, not global
performance or geometric correctness for every provider range. A performance
comparison must first compare sorted `(h3_index, iucn_sis_id)` outputs, then record
hardware, dependency versions, resolution/profile, worker settings, fixture,
input/output storage, and cold/warm cache conditions. Fresh output directories
do not flush OS caches. Historical source-derived timings and reports remain local.

## Replaying coarse exports

On a graph build, changing `builders/coarse_cache.py` and rerunning the same
`OUTPUT` reruns only `coarse_cache` and its dependants, and their profiles give
the timings. For a single-threaded, hash-checked export replay, use
`scripts.benchmark_coarse_exports`. It reads the layout of the retired benchmark
runner, a `config.json` naming the boundaries beside `build.duckdb`, so it
applies to runs kept from that runner:

```sh
uv run --frozen python -m scripts.benchmark_coarse_exports \
  --benchmark-root /path/to/previous/benchmark \
  --output-root /path/to/new/export-replay
```

The database opens read-only and the output directory must be new. The replay
uses one DuckDB thread and the same boundary-index instances across cell-boundary
Parquet, coarse Arrow, map metadata and GeoJSON feature exports. Input/output
hashes, wall/CPU times and process peak RSS are recorded. Compare every output
hash and input identity before timing; use `--profile` only in separate matched
cProfile trials. Initial input hashing, aggregation, fine exports and Tippecanoe
compilation are outside the measured phases. Fresh processes do not clear OS
caches. See [the replay method](../performance/coarse_export_performance.md).
Generated reports and exports remain private under the data policy.
