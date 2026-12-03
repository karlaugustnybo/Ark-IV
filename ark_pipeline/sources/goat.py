"""Genomes on a Tree (redesign_sources.md §1 fit check and §3 GoaT).

The version keeps GoaT's answers as received:

- `fields.json`: the `resultFields` response, holding the release and every field's schema;
- `pages/<n>.json.gz`: each attribute page body for every field, in taxon ID order;
- `request.json`: the exact query, parameters, field list and reported total;
- `tol_species_all_ranks.tsv`: the 51-field projection today's consumers read,
  identical to the retired Bun downloader's output.

The crawl lists one page of IDs under the root, then asks for every field of
exactly those IDs, so attribute aggregation is not repeated over the whole tree
per page. Each page and the cursor after it are committed before the next
request, so an interrupted run resumes in staging.

`tables` turns the pages into `taxa.parquet` (one row per taxon, one column per
field, typed from `processed_type` and widened when the values need it) and
`provenance.parquet` (one row per taxon and field with a value).
"""

from __future__ import annotations

import gzip
import json
import os
import random
import re
import time
import urllib.error
import urllib.request
from collections.abc import Iterator, Mapping
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from ark_pipeline.cli.sources_acquire import USER_AGENT, Source, atomic_json
from ark_pipeline.sources.automatic import _Automatic
from ark_pipeline.sources.contract import Fetched, Release, Validation

API = os.environ.get("GOAT_API_BASE", "https://goat.genomehubs.org/api").rstrip("/")
FIELDS_URL = f"{API}/v2/resultFields?result=taxon&taxonomy=ncbi"
SEARCH_URL = f"{API}/v3/search"
MAX_PAGE = 9990
ATTEMPTS = 8
_NUMERIC = re.compile(r"-?(?:[0-9]+\.?[0-9]*|\.[0-9]+)")
RANKS = ("species", "genus", "family", "order", "class", "phylum", "kingdom", "domain")
PROJECTION = "tol_species_all_ranks.tsv"
# The fields today's consumers read, in the projection's column order.
PROJECTED_FIELDS = (
    "assembly_level", "assembly_span", "bioproject", "busco_completeness", "chromosome_count", "chromosome_number",
    "contig_n50", "ebp_standard_criteria", "gene_count", "genome_size", "haploid_number", "in_progress",
    "insdc_submitted", "published", "resampling_required", "sample_acquired", "sample_available", "sample_collected",
    "sample_location", "scaffold_n50", "sequencing_status", "sequencing_status_ebp", "other_priority",
    "family_representative", "redlist_category", "redlist_population_trend", "redlist_scopes", "country_list",
    "cites_category", "conservation_list", "biosample", "sra_accession", "run_accession", "sex_determination",
    "ploidy", "c_value", "long_list", "in_assembly", "insdc_open", "open", "total_runs", "reads", "assembly_date",
    "submitted", "genome_size_kmer", "genome_size_draft", "mitochondrion_assembly_span", "mitochondrion_gc_percent",
    "plastid_assembly_span", "plastid_gc_percent", "number_acquired",
)


# --- HTTP -----------------------------------------------------------------

def _request(url: str, body: dict[str, Any] | None = None) -> bytes:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json",
               **({"Content-Type": "application/json"} if data else {})}
    for attempt in range(1, ATTEMPTS + 1):
        try:
            request = urllib.request.Request(url, data=data, method="POST" if data else "GET", headers=headers)
            with urllib.request.urlopen(request, timeout=180) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if 400 <= error.code < 500 and error.code not in (408, 429) or attempt == ATTEMPTS:
                raise
            retry_after = error.headers.get("Retry-After", "")
            delay = int(retry_after) if retry_after.isdigit() else None
        except (urllib.error.URLError, TimeoutError):
            if attempt == ATTEMPTS:
                raise
            delay = None
        wait = delay if delay is not None else min(60.0, 2.0 ** (attempt - 1)) * (1 + random.random() / 4)
        time.sleep(wait)
    raise AssertionError("unreachable")


def _search(query: dict[str, Any], params: dict[str, Any]) -> tuple[bytes, dict[str, Any]]:
    body = _request(SEARCH_URL, {"query_yaml": json.dumps(query), "params_yaml": json.dumps(params)})
    data = json.loads(body)
    if not data.get("status", {}).get("success"):
        raise ValueError(f"GoaT search failed: {json.dumps(data.get('status', data))[:500]}")
    return body, data


# --- The projection, formatted exactly as the Bun downloader did ----------

def _js_number(value: int | float) -> str:
    """ECMAScript Number#toString, so 12.0 is "12" and 1e-07 is "1e-7"."""
    if isinstance(value, int):
        return str(value)
    sign, digits, exponent = Decimal(repr(value)).normalize().as_tuple()
    if value == 0:
        return "0"
    text, k = "".join(map(str, digits)), len(digits)
    n = int(exponent) + k
    prefix = "-" if sign else ""
    if k <= n <= 21:
        return prefix + text + "0" * (n - k)
    if 0 < n <= 21:
        return prefix + text[:n] + "." + text[n:]
    if -6 < n <= 0:
        return prefix + "0." + "0" * -n + text
    mantissa = text[0] + ("." + text[1:] if k > 1 else "")
    return f"{prefix}{mantissa}e{'+' if n - 1 >= 0 else '-'}{abs(n - 1)}"


def _js_string(value: Any) -> str:
    if value is True or value is False:
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, int | float):
        return _js_number(value)
    if isinstance(value, list):
        return ",".join("" if item is None else _js_string(item) for item in value)
    if isinstance(value, dict):
        return "[object Object]"
    return str(value)


def _js_json(value: Any) -> str:
    """JSON.stringify: compact, key order kept, JavaScript number text."""
    if isinstance(value, dict):
        return "{" + ",".join(f"{json.dumps(key, ensure_ascii=False)}:{_js_json(item)}"
                              for key, item in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ",".join(_js_json(item) for item in value) + "]"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    return _js_string(value)


def _cell(value: str) -> str:
    if value == "" or _NUMERIC.fullmatch(value):
        return value
    return '"' + value.replace('"', '""') + '"'


def _row(values: list[str]) -> str:
    return "\t".join(_cell(value) for value in values) + "\n"


def _field_value(field: Any) -> str:
    value = field.get("value") if isinstance(field, dict) else field
    if value is None:
        return ""
    return ";".join(_js_string(item) for item in value) if isinstance(value, list) else _js_string(value)


def _projection_row(result: dict[str, Any]) -> tuple[str, str]:
    taxon_id = str(result.get("taxon_id") or "")
    # GoaT adds ENA placeholder taxa with accession-like IDs, so IDs are not numeric-only.
    if not taxon_id or any(c in taxon_id for c in "\t\r\n") or not result.get("taxon_rank") \
            or not result.get("scientific_name"):
        raise ValueError(f"GoaT returned incomplete taxon data: {json.dumps(result)[:300]}")
    lineage: dict[str, str] = {}
    for node in result.get("lineage") or []:
        if node.get("taxon_rank") and node.get("scientific_name"):
            lineage.setdefault(node["taxon_rank"], node["scientific_name"])
    fields = result.get("fields") or {}
    provenance = {name: {key: item for key, item in fields[name].items() if key != "value"}
                  for name in PROJECTED_FIELDS if isinstance(fields.get(name), dict)}
    provenance = {name: metadata for name, metadata in provenance.items() if metadata}
    return taxon_id, _row([taxon_id, str(result["taxon_rank"]), str(result["scientific_name"]),
                           *(lineage.get(rank, "") for rank in RANKS),
                           *(_field_value(fields.get(name)) for name in PROJECTED_FIELDS),
                           _js_json(provenance) if provenance else ""])


# --- Pages -----------------------------------------------------------------

def _pages(files: Mapping[str, Path]) -> list[Path]:
    return [files[name] for name in sorted(name for name in files if name.startswith("pages/"))]


def _results(pages: list[Path]) -> Iterator[dict[str, Any]]:
    for page in pages:
        with gzip.open(page, "rb") as handle:
            yield from (item["result"] for item in json.load(handle).get("results", []))


class GoatAdapter(_Automatic):
    """`root` and `page_size` default to the catalogue's `root_taxon_id` (Eukaryota) and 9990."""

    def __init__(self, source: Source, previous: dict[str, Path] | None = None, *,
                 root: str | None = None, page_size: int | None = None):
        super().__init__(source, previous)
        self.root = str(root or source.get("root_taxon_id") or "2759")
        self.page_size = int(page_size or source.get("page_size") or MAX_PAGE)
        if not 1 <= self.page_size <= MAX_PAGE:
            raise ValueError(f"GoaT pages hold 1-{MAX_PAGE} taxa")

    def detect(self) -> Release:
        return self._release(json.loads(_request(FIELDS_URL)))

    @staticmethod
    def _release(fields: dict[str, Any]) -> Release:
        label = str(fields["release"])
        try:
            described: date | None = date.fromisoformat(label.replace(".", "-"))
        except ValueError:
            described = None
        return Release(label, described, {"fields_url": FIELDS_URL, "data": str(fields.get("source", ""))})

    def _query(self, names: list[str] | None) -> tuple[dict[str, Any], dict[str, Any]]:
        query: dict[str, Any] = {"index": "taxon", "taxa": [self.root], "taxon_filter_type": "tree"}
        if names is not None:
            query["fields"] = [{"name": name} for name in names]
        params = {"size": self.page_size, "include_estimates": True, "include_lineage": names is not None,
                  "include_taxon_names": False, "sort_by": "taxon_id", "sort_order": "asc", "taxonomy": "ncbi"}
        return query, params

    def _total(self, names: list[str] | None) -> int:
        query, params = self._query(names)
        hits = int(_search(query, {**params, "size": 1})[1]["status"]["hits"])
        if hits < 1:
            raise ValueError(f"GoaT reports no taxa under {self.root}")
        return hits

    def fetch(self, release: Release, staging: Path) -> Fetched:
        fields_body = _request(FIELDS_URL)
        fields = json.loads(fields_body)
        if self._release(fields).label != release.label:
            raise ValueError(f"GoaT moved to {fields['release']} after {release.label} was detected")
        names = sorted(fields["fields"])
        query, params = self._query(names)
        total = self._total(None)
        # Requested fields can filter the tree; the ID pages must cover the same taxa.
        if self._total(names) != total:
            raise ValueError("GoaT's attribute and identity totals differ; ID pages would miss taxa")
        request = {"search_url": SEARCH_URL, "root": self.root, "release": release.label, "total": total,
                   "query": query, "params": params}

        checkpoint_path, pages = staging / "checkpoint.json", staging / "pages"
        state = json.loads(checkpoint_path.read_text()) if checkpoint_path.is_file() else None
        if state is None or state["request"] != request:
            for stale in pages.glob("*") if pages.is_dir() else []:
                stale.unlink()
            state = {"request": request, "rows": 0, "pages": 0, "search_after": None}
        pages.mkdir(parents=True, exist_ok=True)
        (staging / "fields.json").write_bytes(fields_body)
        while state["rows"] < total:
            identity_query, identity_params = self._query(None)
            if state["search_after"] is not None:
                identity_params["search_after"] = state["search_after"]
            _, identities = _search(identity_query, identity_params)
            if int(identities["status"]["hits"]) != total:
                raise ValueError("GoaT's taxon total changed during the crawl; restart it")
            ids = [str(item["result"]["taxon_id"]) for item in identities.get("results", [])]
            if not ids or len(set(ids)) != len(ids):
                raise ValueError(f"GoaT returned an empty or duplicated ID page after {state['rows']} taxa")
            body, data = _search(query, {**params, "id_set": ids})
            if [str(item["result"]["taxon_id"]) for item in data.get("results", [])] != ids:
                raise ValueError("GoaT's attribute page did not return the requested IDs in order")
            if state["rows"] + len(ids) < total and not isinstance(identities.get("search_after"), list):
                raise ValueError("GoaT omitted the next cursor")
            temporary = pages / f".{state['pages']:05d}.tmp"
            with temporary.open("wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as packed:
                packed.write(body)
            os.replace(temporary, pages / f"{state['pages']:05d}.json.gz")
            state.update(rows=state["rows"] + len(ids), pages=state["pages"] + 1,
                         search_after=identities.get("search_after"))
            atomic_json(checkpoint_path, state)
        if state["rows"] != total or self._total(None) != total:
            raise ValueError(f"GoaT changed during the crawl ({total} taxa at the start)")
        atomic_json(staging / "request.json", {**request, "fields": names})
        files = {"fields.json": staging / "fields.json", "request.json": staging / "request.json",
                 **{f"pages/{page.name}": page for page in sorted(pages.glob("*.json.gz"))}}
        self.project(_pages(files), staging / PROJECTION)
        checkpoint_path.unlink()
        return Fetched(release, {**files, PROJECTION: staging / PROJECTION})

    @staticmethod
    def project(pages: list[Path], destination: Path) -> int:
        """Write the compatibility TSV from the pages; returns its row count."""
        temporary = destination.with_name(destination.name + ".tmp")
        seen: set[str] = set()
        with temporary.open("w", encoding="utf-8", newline="") as output:
            output.write(_row(["taxon_id", "taxon_rank", "scientific_name", *RANKS, *PROJECTED_FIELDS,
                               "field_provenance_json"]))
            for result in _results(pages):
                taxon_id, row = _projection_row(result)
                if taxon_id in seen:
                    raise ValueError(f"GoaT returned taxon {taxon_id} twice")
                seen.add(taxon_id)
                output.write(row)
        os.replace(temporary, destination)
        return len(seen)

    def validate(self, files: Mapping[str, Path]) -> Validation:
        base = super().validate(files)
        errors = list(base.errors)
        try:
            request = json.loads(files["request.json"].read_text())
            fields = json.loads(files["fields.json"].read_text())
        except (KeyError, OSError, ValueError) as error:
            return Validation((*errors, f"request.json and fields.json must be readable: {error}"), base.counts)
        if request.get("fields") != sorted(fields.get("fields", {})):
            errors.append("request.json's field list does not match fields.json")
        ids = [str(result["taxon_id"]) for result in _results(_pages(files))]
        if len(ids) != request.get("total"):
            errors.append(f"pages hold {len(ids)} taxa; GoaT reported {request.get('total')}")
        if len(set(ids)) != len(ids):
            errors.append("pages repeat a taxon ID")
        return Validation(tuple(errors), {**base.counts, "taxa": len(ids), "pages": len(_pages(files)),
                                          "fields": len(request.get("fields", []))})

    def tables(self, snapshot: Path, out: Path) -> dict[str, Path]:
        version = json.loads((snapshot / "version.json").read_text())
        files = {item["path"]: snapshot / item["path"] for item in version["files"]}
        return goat_tables(files, out)


# --- Full tables -----------------------------------------------------------

_SCALARS = {"integer": pa.int64(), "long": pa.int64(), "short": pa.int64(), "float": pa.float64(),
            "half_float": pa.float64(), "1dp": pa.float64(), "2dp": pa.float64(), "date": pa.date32()}
_PROVENANCE = pa.schema([
    ("taxon_id", pa.string()), ("field", pa.string()), ("source", pa.list_(pa.string())), ("method", pa.string()),
    ("rank", pa.string()), ("from_taxon_id", pa.string()), ("count", pa.int64()), ("sp_count", pa.int64()),
    ("length", pa.int64()), ("min", pa.float64()), ("max", pa.float64()), ("mean", pa.float64()),
    ("median", pa.float64()), ("mode", pa.float64()), ("sum", pa.float64()), ("from", pa.string()),
    ("to", pa.string()),
])


def field_type(spec: Mapping[str, Any], *, lists: bool = False, fractions: bool = False) -> pa.DataType:
    """A GoaT field's column type: scalar from `processed_type`, a list when it summarises as one.

    `lists` and `fractions` widen the declared type when the values need it: a
    field that returned several values becomes a list, and an integer field
    holding a fractional median becomes float64. Nothing is truncated.
    """
    processed = spec.get("processed_type")
    summary = spec.get("summary") or []
    summaries = {summary} if isinstance(summary, str) else set(summary)
    element = _SCALARS.get(str(processed), pa.string())
    if fractions and pa.types.is_int64(element):
        element = pa.float64()
    if lists or processed == "geo_point" or spec.get("separator") or summaries & {"list", "mode_list"}:
        return pa.list_(element)
    return element


def _observed(pages: list[Path], names: list[str]) -> tuple[set[str], set[str]]:
    """Fields that returned a list, and fields that returned a fractional number."""
    lists: set[str] = set()
    fractions: set[str] = set()
    for result in _results(pages):
        for name, field in (result.get("fields") or {}).items():
            value = field.get("value") if isinstance(field, dict) else field
            items = value if isinstance(value, list) else [value]
            if isinstance(value, list):
                lists.add(name)
            if any(isinstance(item, float) and not item.is_integer() for item in items):
                fractions.add(name)
    return lists & set(names), fractions & set(names)


def _scalar(value: Any, kind: pa.DataType) -> Any:
    if value is None:
        return None
    if pa.types.is_int64(kind):
        if isinstance(value, float):
            if not value.is_integer():
                raise ValueError(f"fractional value {value} in an integer field")
            return int(value)
        return int(value)
    if pa.types.is_float64(kind):
        return float(value)
    if pa.types.is_date32(kind):
        return date.fromisoformat(str(value)[:10])
    return _js_string(value) if not isinstance(value, str) else value


def _value(value: Any, kind: pa.DataType) -> Any:
    if pa.types.is_list(kind):
        if value is None:
            return None
        return [_scalar(item, kind.value_type) for item in (value if isinstance(value, list) else [value])]
    return _scalar(value, kind)


def goat_tables(files: Mapping[str, Path], out: Path) -> dict[str, Path]:
    """`taxa.parquet` and `provenance.parquet` from a GoaT version's pages."""
    specs = json.loads(files["fields.json"].read_text())["fields"]
    names = json.loads(files["request.json"].read_text())["fields"]
    lists, fractions = _observed(_pages(files), names)
    types = {name: field_type(specs[name], lists=name in lists, fractions=name in fractions) for name in names}
    taxa_schema = pa.schema([("taxon_id", pa.string()), ("taxon_rank", pa.string()), ("scientific_name", pa.string()),
                             ("parent", pa.string()), *((rank, pa.string()) for rank in RANKS),
                             *((name, types[name]) for name in names)])
    out.mkdir(parents=True, exist_ok=True)
    paths = {"taxa": out / "taxa.parquet", "provenance": out / "provenance.parquet"}
    with pq.ParquetWriter(paths["taxa"], taxa_schema, compression="zstd") as taxa, \
            pq.ParquetWriter(paths["provenance"], _PROVENANCE, compression="zstd") as provenance:
        for page in _pages(files):
            rows, facts = [], []
            for result in _results([page]):
                lineage: dict[str, str] = {}
                for node in result.get("lineage") or []:
                    if node.get("taxon_rank") and node.get("scientific_name"):
                        lineage.setdefault(node["taxon_rank"], node["scientific_name"])
                fields = result.get("fields") or {}
                taxon_id = str(result["taxon_id"])
                row = {"taxon_id": taxon_id, "taxon_rank": result.get("taxon_rank"),
                       "scientific_name": result.get("scientific_name"),
                       "parent": None if result.get("parent") is None else str(result["parent"]),
                       **{rank: lineage.get(rank) for rank in RANKS}}
                for name in names:
                    field = fields.get(name)
                    try:
                        row[name] = _value(field.get("value") if isinstance(field, dict) else field, types[name])
                    except (TypeError, ValueError) as error:
                        raise ValueError(f"{taxon_id} {name}: {error}") from error
                    if isinstance(field, dict) and field.get("value") is not None:
                        source = field.get("aggregation_source")
                        facts.append({
                            "taxon_id": taxon_id, "field": name,
                            "source": None if source is None else [str(s) for s in
                                                                   (source if isinstance(source, list) else [source])],
                            "method": field.get("aggregation_method"), "rank": field.get("aggregation_rank"),
                            "from_taxon_id": field.get("aggregation_taxon_id"),
                            **{key: field.get(key) for key in ("count", "sp_count", "length")},
                            **{key: _stat(field.get(key)) for key in ("min", "max", "mean", "median", "mode", "sum")},
                            "from": field.get("from"), "to": field.get("to"),
                        })
                rows.append(row)
            taxa.write_table(pa.Table.from_pylist(rows, schema=taxa_schema))
            if facts:
                provenance.write_table(pa.Table.from_pylist(facts, schema=_PROVENANCE))
    return paths


def _stat(value: Any) -> float | None:
    """Numeric summaries; a non-numeric one (a keyword mode) is not a number and stays absent."""
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None
