# Data download and updates

For agents using browser or computer control, follow the short
[IUCN browser-download instructions](03_iucn_browser_download.md).

Ark-IV acquires sources through one command:

```console
just sources-update
```

It walks the required sources in a profile (default `authorized`) and handles
each stale one. An automatic source is fetched, validated and kept as a new
version. A manual source is registered when its files are waiting in its
incoming directory and the run is authorized. A source is current when the
release the provider names is already retained and its newest version is inside
its refresh interval, so rerunning is safe and current files are not fetched
again. Add `--profile NAME` for another profile in `config/data_sources.toml`.

For a read-only view of the same staleness, run:

```console
just sources-status --profile authorized
```

This downloads nothing and registers nothing. Each row is `current` or `stale`
with the reason, such as `release 2026-2 is not retained`. Use
`--profile taxonomy-review` or `--profile phylogenetic` for the optional
taxonomy packs. A new COL XR or OTT release makes the pinned source stale;
acquiring it is refused until the catalogue pin is advanced on purpose.

For the complete build through spatial processing, metadata, metrics and map
tiles, use `just data-build` (the selected source versions) or `just data-update`
(which runs `sources-update` first). These refresh the species crosswalk before
spatial pair processing. Preview the steps with `just data-build --dry-run`. A
missing-file or authorization action returns exit code 2, so dependent stages
stop. `just data-status` inspects readiness without updating anything. See
[the complete workflow](01_data_pipeline.md) and, for the version store, the
[sources plan](redesign_sources.md).

## Storage and setup

Set a writable large-data directory in the ignored `.env` file:

```dotenv
GLOBAL_DATA_ROOT=/path/to/Ark-IV_data
IUCN_DATA_AUTHORIZED=false
```

Without configuration, the portable data root is `./data/external`. A complete
raw acquisition currently needs about 39 GB, while derived map products need
additional space. The selected versions are listed in
`$GLOBAL_DATA_ROOT/acquisition/current.json`; every retained version sits in
`acquisition/snapshots/<source>/<release>--<sha12>/` with its `version.json`.

## First download

Run:

```console
just sources-update
```

It fetches the public sources, including HydroBASINS, GoaT, NCBI Taxonomy,
geoBoundaries and the pinned GBIF Backbone. It then checks the restricted IUCN
sources.

IUCN does not provide a supported bulk spatial API. If authorized files are
missing, the command creates
`$GLOBAL_DATA_ROOT/acquisition/incoming/<source>/<release>/` and writes:

```text
$GLOBAL_DATA_ROOT/acquisition/action-required.json
```

That plan contains the release, official page, exact provider filenames and
destination for every outstanding IUCN source; `ark sources checklist SOURCE`
prints one source's list. The account holder must log into IUCN, accept its
terms, submit a truthful intended-use statement, and download the files through
the official website route into that directory.

Keep browser downloads on the large-data disk. The spatial polygon archives
alone are about 33 GB. Do not commit raw IUCN files or credentials.

Once the files are present, record the account holder's authorization in
`.env`:

```dotenv
IUCN_DATA_AUTHORIZED=true
```

Then rerun the same command (or pass `--authorized`). It validates the files,
copies them into a retained version and selects it. Files elsewhere can be
registered directly with `ark sources register SOURCE --from DIR --authorized`.

## Updates

Rerun `just sources-update`. For each source it:

1. Compares the release the provider names with the retained versions. COL XR
   and OTT read their release listings; geoBoundaries and HydroBASINS compare the
   provider's current boundary IDs and archive links with the inventory, and a
   difference becomes a `changed-<sha12>` release that needs inventory review
   rather than silently selecting new geometry.
2. Refetches sources whose newest version is older than their interval, such as
   GoaT and NCBI Taxonomy every 28 days.
3. Asks the IUCN API for the current Red List version when
   `IUCN_REDLIST_API_KEY` (or the legacy `IUCN_REDLIST_KEY`) is set. A newer
   release makes every Red List source stale and lists its files in
   `action-required.json`. Without a token the configured inventory release is
   used, so compare it with the published release before changing inventories.
4. Registers a newly staged authorized IUCN release.

A failed provider check falls back to the refresh interval when the source has
one and otherwise reports `action-required`. Anything that needs a person stops
the command with exit code 2 and stays in `action-required.json`. A release
check does not verify changed archive contents under unchanged URLs or versions,
nor does it discover updates to the separately pinned IUCN islands geometry or
research inputs.

## Idempotence and failure behavior

Every retained file has a byte size and SHA-256 checksum, and every version is
named by the hash of its file listing. Sources can also declare column,
archive-member, and exact-size requirements. Fetches are written to a staging
directory first; nothing is kept and the selection does not change until the
complete source passes validation. Retained versions are never overwritten, and
a store (`--store` or `--cloud-store`) receives each new version plus an index
entry so another machine can `ark sources pull` it.

`uv run python -m ark_pipeline.cli.sources_acquire doctor --root ... --deep`
rechecks every selected file's size, checksum and source contract.

Selection updates merge completed sources under a short filesystem lock.
Independent acquisitions preserve one another's selections; competing changes
to the same source fail instead of silently replacing the newer selection.

Public HTTP transfers retain a small `.download.json` receipt beside partial
files. Known content lengths must reconcile before validation. A retry resumes
only when the request URL, retained byte count, and an HTTP validator support it;
`If-Range` protects against mixing representations. A changed representation is
downloaded afresh, and a mismatched range is rejected without appending bytes.
Unidentified partial files are not assumed safe to resume.

## COL XR and legacy GBIF review

The legacy 2023 GBIF backbone remains registered for its own numeric identifiers.
The maintained taxonomy used by GBIF is Catalogue of Life XR. The optional
`col-xr` source pins the **2026-10-16 XR** Darwin Core Archive from ChecklistBank;
it does not replace application IUCN identities, existing crosswalk decisions,
or legacy `gbif_taxon_id` values.

```console
uv run python -m ark_pipeline.cli.ark sources acquire col-xr --root "$GLOBAL_DATA_ROOT"
just sources-status --profile taxonomy-review
just taxonomy-review /private/crosswalk/gbif_review_input.json /private/review/col-xr.json --limit 100
```

The review consumes the current matcher's candidate JSON array. It streams both
registered archives, compares exact canonical species names and documented
synonyms, and requires accepted species targets with compatible supplied kingdom
and family. Missing targets, missing lineage, homonyms and conflicting concepts
remain unresolved or ambiguous. COL generic/specific-epithet fields are used
instead of stripping authorship with a name heuristic.

The report records the queue hash, source release/hash identities, input and
reviewed denominators, and distinct `col_xr`/`legacy_gbif` namespaces. Canonical
agreement is **not an identifier mapping**: `identifier_identity_confirmed` and
`eligible_for_trait_transfer` remain false. This report is not accepted as the
matcher's external-confirmation input. It is the migration review surface before
adding independently confirmed IUCN/NCBI/COL identifier evidence. The COL19 ID
mapping download is a mapping from the 2019 COL checklist, not from GBIF IDs.
All queues and generated reports remain private under the data policy.

Freshness checks query ChecklistBank's latest issued `xrelease` for COL source 3,
rather than the rolling `xr_latest` download alias, which can lag a published
monthly archive. The download directory may reject automated listing requests;
the public JSON metadata API exposes the release identity independently.
An unavailable COL/OTT release check is reported as an error for that source;
it does not affect sources in other profiles.

## OTT freshness and new releases

The optional dated-tree input remains paired with the reviewed **OTT 3.7.3** pin.
`just sources-status --profile phylogenetic` compares that pin with numeric stable
release directories on the official [OTT download server](https://files.opentreeoflife.org/ott/).
Draft directory names and the `current/` alias are not used to choose a version.

On 2026-10-27, 3.7.3 was still the newest versioned archive. The live
`POST https://api.opentreeoflife.org/v3/taxonomy/about` endpoint reported version
`3.7` / source `ott3.7draft3`; that deployed service response does not resolve the
newer downloadable patch number. The published
[3.7.3 release notes](https://tree.opentreeoflife.org/about/taxonomy-version/ott3.7.3)
date the patch to 20 June 2025.

When a newer archive appears, stage its explicit versioned URL separately,
record/check its SHA-256 and internal version, and compare `taxonomy.tsv`,
`synonyms.tsv`, and retired-ID mappings in `forwards.tsv`. Review changes against
the dated tree's OTT tips before advancing the acquisition and prototype pins
together. Retain the previous snapshot and receipts. New taxonomy alone neither
updates the dated phylogeny nor justifies moving biological/genomic evidence to
a different species concept.

For IUCN, the configured inventories currently describe Red List 2026-1:

- 30 polygon archives;
- 17 point archives;
- 14 HydroBASINS relationship-table archives;
- the authorized assessment and taxonomy tables.

HydroSHEDS HydroBASINS geometry is a separate public source: standard revision
v1c, standard and customized-with-lakes archives for all nine regions, levels
1-12. Its server does not provide useful stable HTTP validators, so its versioned
inventory is authoritative: the version is current while the provider's archive
links match it.

Interrupted or invalid downloads never replace a working selection. Rerunning
the same command resumes from what was kept and reports one consolidated status
for all required sources.

## Offline-verifiable acquisition safeguards

GoaT is fetched by its own adapter (`ark_pipeline/sources/goat.py`), which
requests every attribute GoaT publishes, retains field provenance separately
from values, and checks unique IDs and a stable total before keeping a version.
Its pages are checkpointed so an interrupted crawl resumes, and the projection
the build reads keeps the earlier column contract. The crawl and its measured
cost are described in [the sources plan](redesign_sources.md).

The optional IUCN catalogue requires exact unique-row reconciliation against a
stable advertised total for each kingdom. Early empty pages, overshoot, repeated
pages, changing totals, or release drift abort before replacing the selected
catalogue. Without an advertised total, an empty page terminates pagination.
Advertised totals remain in metadata; complete current-release catalogues remain
reusable under metadata schema 2; legacy completion metadata is refreshed because
it does not prove total reconciliation. Interrupted runs reuse completed pages for
the same release. Page, catalogue, and metadata writes use independent temporary
files and atomic replacement, so writers cannot collide on a shared `.part` file.
Versioned public inventories also check required filenames and expected sizes.

`sources_fetch_iucn_details` (invoked with `uv run python -m
ark_pipeline.cli.sources_fetch_iucn_details`) takes `--queue /path/to/queue.json`
and `--output-dir /path/to/private/evidence` and fetches explicitly queued `sis_ids` and
`assessment_ids`. Add `--include-latest-global` to fetch latest global assessments
only when the returned SIS identity agrees. Cached responses must match both
endpoint and release. Missing IDs remain explicit; authentication errors and
release drift abort. Retrieval does not reconcile taxonomic identities, and all
responses and reports remain private under the data policy.
