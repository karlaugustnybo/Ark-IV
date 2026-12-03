from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

import duckdb
import h3
import pyarrow.parquet as pq
from litestar import Litestar, Request, Response, get
from litestar.config.compression import CompressionConfig
from litestar.config.cors import CORSConfig
from litestar.datastructures import State
from litestar.exceptions import HTTPException, NotFoundException
from litestar.openapi.config import OpenAPIConfig
from litestar.params import FromPath, FromQuery, QueryParameter
from litestar.response import File, Stream

from ark_pipeline.spatial.boundaries import load_jurisdiction_index
from backend.analysis import assessment_details, phylogenetic_scenario
from backend.config import get_settings
from backend.coverage_profiles import (
    CoverageProfileMiddleware,
    ProfileId,
    RequestSettings,
    current_profile,
)
from backend.dna_analysis import dna_evidence_scenario
from backend.models import (
    CellBoundaryMembership,
    CellDetailsResponse,
    CellStats,
    CoverageProfile,
    CoverageProfilesResponse,
    HealthResponse,
    SpeciesCellsResponse,
    SpeciesPage,
    SpeciesSuggestions,
    StatsResponse,
)
from backend.res7_tiles import SYSTEM_NAMES, aggregate_coverage, render_tile
from backend.spatial_analysis import source_support_details, species_range_details
from backend.store import get_store, serving_lifespan, wait_for_stores

settings = RequestSettings()
CELL_BOUNDARY_FRAMEWORKS = (
    ("admin0", "Countries & territories", "jurisdictions_path"),
    ("admin1", "States, regions & provinces", "admin1_boundaries_path"),
    ("municipality", "Municipalities & local areas", "municipality_boundaries_path"),
    ("eez", "Exclusive economic zones", "eez_boundaries_path"),
    (
        "conservation_framework",
        "Conservation frameworks",
        "conservation_boundaries_path",
    ),
)
VALID_SYSTEMS = {"Terrestrial", "Freshwater", "Marine"}
VALID_REDLIST_FILTERS = {
    "Critically Endangered",
    "Endangered",
    "Vulnerable",
    "Near Threatened",
    "Data Deficient",
    "Least Concern",
    # Not assessed, extinct, extinct in the wild, and legacy Lower Risk categories.
    "Other",
}
VALID_DNA_FILTERS = {"goat_data_deficient", "missing_family", "missing_genus", "missing_species", "sampled"}
# `expected-loss-share`, the default, is the species' term in the map's gap
# layer: extinction probability × its fair share of the uncovered branches above
# it (`gap_share_upper_myr`), so the table and the cell colours rank by the same
# quantity and sisters split a shared stem instead of each claiming all of it.
# `expected-loss-upper` answers "what does sequencing only this species gain?":
# extinction probability × its marginal gap (`gap_upper_myr`), withheld species
# counted as unsequenced. `expected-loss` uses stored gaps only (`gap_myr`) and
# is null for withheld species. All three stay null without a tree placement.
# `buckets` is the original categorical score (custom weights).
ScoreMode = Literal["buckets", "expected-loss", "expected-loss-upper", "expected-loss-share"]
Weight = Annotated[float, QueryParameter(ge=0)]
# Mirrors backend.store.VALID_SORTS; Litestar rejects anything else with a 400.
SpeciesSort = Literal[
    "species_name", "family", "redlist_category", "threat_score", "dna_level",
    "unsequenced_myr", "unsequenced_myr_upper", "unsequenced_myr_share", "edge2", "range_cells", "priority",
]
MAX_SEARCH_LENGTH = 120


def _clean_search(value: str) -> str:
    """Normalize user text without treating it as SQL or regular-expression syntax."""
    query = " ".join(value.split())
    if len(query) > MAX_SEARCH_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Search text must be {MAX_SEARCH_LENGTH} characters or fewer",
        )
    if any(unicodedata.category(character) == "Cc" for character in query):
        raise HTTPException(
            status_code=400,
            detail="Search text contains unsupported control characters",
        )
    return query


def _comma_values(value: str, allowed: set[str]) -> list[str] | None:
    values = list(dict.fromkeys(item.strip() for item in value.split(",") if item.strip()))
    return values if values and set(values) <= allowed else None


def _h3_to_bigint(value: str) -> int:
    try:
        if not re.fullmatch(r"[0-9a-fA-F]{15}", value) or not h3.is_valid_cell(value.lower()):
            raise ValueError(value)
        return h3.str_to_int(value.lower())
    except ValueError as exc:
        raise NotFoundException(detail="Invalid H3 index") from exc


def _res7_partition_path(h3_value: int) -> Path | None:
    """Resolve the base-cell partition file for one fine cell, or None."""
    if settings.res7_parts_dir is None:
        return None
    base_cell = (h3_value >> 45) & 127
    partition = settings.res7_parts_dir / f"base_{base_cell}.parquet"
    return partition if partition.is_file() else None


def _external_res7_species_ids(h3_value: int) -> list[str] | None:
    """Read one res-7 list from its base-cell Parquet partition.

    These globally large lists stay on the mounted data disk; Parquet row-group
    statistics make a selected-cell lookup cheap without importing 96 million
    rows into the serving store.
    """
    partition = _res7_partition_path(h3_value)
    if partition is None:
        return None
    connection = duckdb.connect()
    try:
        row = connection.execute(
            "SELECT species_ids FROM read_parquet(?) WHERE h3_cell = ? LIMIT 1",
            [str(partition), h3_value],
        ).fetchone()
    finally:
        connection.close()
    return [str(species_id) for species_id in row[0]] if row else None


def _external_res7_cell_count(parts_dir: Path | None) -> int | None:
    """Reuse footer counts until the consumed files or selected generation change."""
    if parts_dir is None:
        return None
    selected = parts_dir.resolve()
    records = []
    for path in sorted(selected.glob("base_*.parquet")):
        stat = path.stat()
        records.append(
            (str(path), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        )
    return _partition_count(tuple(records))


@lru_cache(maxsize=16)
def _partition_count(records: tuple[tuple, ...]) -> int | None:
    return (
        sum(pq.ParquetFile(record[0]).metadata.num_rows for record in records) if records else None
    )


@get("/api/coverage-profiles", operation_id="getCoverageProfiles", opt={"store_free": True})
async def coverage_profiles(state: State, coverage_profile: FromQuery[ProfileId] = "resident") -> CoverageProfilesResponse:
    from backend.coverage_profiles import LABELS, PROFILE_IDS

    registry = getattr(state, "coverage_settings", {"resident": get_settings()})
    return CoverageProfilesResponse(
        selected=current_profile.get(),
        profiles=[
            CoverageProfile(id=key, label=LABELS[key], available=key in registry)
            for key in PROFILE_IDS
        ],
    )


@get("/api/health", operation_id="getHealth")
async def health(state: State, coverage_profile: FromQuery[ProfileId] = "resident") -> HealthResponse:
    # "database" reports the in-process serving store.
    database = "ok"
    try:
        await asyncio.to_thread(get_store(state).ping)
    except Exception:
        database = "unavailable"
    tiles = "ok" if settings.pmtiles_path.is_file() else "missing"
    return HealthResponse(
        status="ok" if database == tiles == "ok" else "degraded", database=database, tiles=tiles
    )


@get("/api/stats", operation_id="getStats")
async def stats(state: State, coverage_profile: FromQuery[ProfileId] = "resident") -> StatsResponse:
    values = get_store(state).stats()
    external_res7_cells = await asyncio.to_thread(_external_res7_cell_count, settings.res7_parts_dir)
    if external_res7_cells is not None:
        values["res7_cells"] = external_res7_cells
    return StatsResponse(**values)


def _codes(value: str, *, upper: bool = False) -> tuple[str, ...]:
    """Deduplicated comma-separated boundary codes, at most 30 per framework."""
    codes = tuple(dict.fromkeys(
        (item.strip().upper() if upper else item.strip()) for item in value.split(",") if item.strip()
    ))
    if len(codes) > 30:
        raise HTTPException(status_code=400, detail="Select at most 30 boundaries per framework")
    return codes


@get("/api/species", operation_id="getSpecies")
async def species_page(
    state: State,
    search: FromQuery[str] = "",
    sort: FromQuery[SpeciesSort] = "priority",
    order: FromQuery[Literal["asc", "desc"]] = "desc",
    page: Annotated[int, QueryParameter(ge=1)] = 1,
    per_page: Annotated[int, QueryParameter(ge=1, le=100)] = 10,
    cr: Weight = 4.0,
    en: Weight = 3.0,
    vu: Weight = 2.0,
    nt: Weight = 1.0,
    dd: Weight = 2.0,
    lc: Weight = 0.1,
    sp: Weight = 2.0,
    gen: Weight = 3.0,
    fam: Weight = 4.0,
    gdd: Weight = 4.0,
    samp: Weight = 0.0,
    redlist: FromQuery[str] = "",
    dna: FromQuery[str] = "",
    systems: FromQuery[str] = "",
    admin0: FromQuery[str] = "",
    admin1: FromQuery[str] = "",
    municipality: FromQuery[str] = "",
    eez: FromQuery[str] = "",
    conservation_framework: FromQuery[str] = "",
    score: FromQuery[ScoreMode] = "expected-loss-share",
    # `range_rarity` divides any score mode by the species' global count of mapped
    # resolution-7 cells, so a species' table value equals its per-cell contribution
    # to the range-rarity cell aggregate. Species without a loaded range stay null,
    # as do point-only species (mapped only from IUCN points) unless
    # `include_point_only` is set: one point cell is a mapping method, not a range.
    range_rarity: FromQuery[bool] = False,
    include_point_only: FromQuery[bool] = False,
    coverage_profile: FromQuery[ProfileId] = "resident",
) -> SpeciesPage:
    if not all(
        math.isfinite(value) for value in (cr, en, vu, nt, dd, lc, sp, gen, fam, gdd, samp)
    ):
        raise HTTPException(status_code=400, detail="Score weights must be finite")
    if any(
        not math.isfinite(threat * dna_weight)
        for threat in (cr, en, vu, nt, dd, lc)
        for dna_weight in (sp, gen, fam, gdd, samp)
    ):
        raise HTTPException(status_code=400, detail="Score products must fit finite numbers")
    store = get_store(state)
    if range_rarity and not store.ranges_loaded:
        raise HTTPException(status_code=503, detail="Range rarity is unavailable")
    query = _clean_search(search)
    redlist_values = _comma_values(redlist, VALID_REDLIST_FILTERS)
    dna_values = _comma_values(dna, VALID_DNA_FILTERS)
    system_values = _comma_values(systems, VALID_SYSTEMS)
    if redlist.strip() and redlist_values is None:
        raise HTTPException(status_code=400, detail="Invalid Red List filter")
    if dna.strip() and dna_values is None:
        raise HTTPException(status_code=400, detail="Invalid DNA filter")
    if systems.strip() and system_values is None:
        raise HTTPException(status_code=400, detail="Invalid ecosystem filter")
    boundaries = dict(
        admin0=list(_codes(admin0, upper=True)),
        admin1=list(_codes(admin1)),
        municipality=list(_codes(municipality)),
        eez=list(_codes(eez, upper=True)),
        conservation_framework=list(_codes(conservation_framework)),
    )
    return await asyncio.to_thread(
        store.species_page,
        search=query, sort=sort, order=order, page=page, per_page=per_page,
        cr=cr, en=en, vu=vu, nt=nt, dd=dd, lc=lc, sp=sp, gen=gen, fam=fam, gdd=gdd, samp=samp,
        redlist=redlist_values, dna=dna_values, systems=system_values, score=score,
        range_rarity=range_rarity, include_point_only=include_point_only, **boundaries,
    )


@get("/api/species/suggestions", operation_id="getSpeciesSuggestions")
async def species_suggestions(
    state: State,
    search: FromQuery[str] = "",
    limit: Annotated[int, QueryParameter(ge=1, le=20)] = 8,
    coverage_profile: FromQuery[ProfileId] = "resident",
) -> SpeciesSuggestions:
    """Return compact, ranked autocomplete matches without table scoring or counts."""
    query = _clean_search(search)
    return await asyncio.to_thread(get_store(state).species_suggestions, query, limit)


@get("/api/species/{ark_id:int}/cells", operation_id="getSpeciesCells")
async def species_cells(
    state: State,
    ark_id: FromPath[int],
    resolution: FromQuery[int] = 3,
    include_passage: FromQuery[bool] = False,
    coverage_profile: FromQuery[ProfileId] = "resident",
) -> SpeciesCellsResponse:
    if resolution not in (3, 7):
        raise NotFoundException(detail="Resolution must be 3 or 7")
    store = get_store(state)
    passage_available = store.passage_available
    if include_passage and not passage_available:
        raise HTTPException(
            status_code=503, detail="Passage coverage has not been built for this dataset"
        )
    found = store.species_cells(ark_id, resolution, include_passage)
    if found is None:
        raise NotFoundException(detail="Species not found")
    species_name, actual_resolution, cells = found
    return SpeciesCellsResponse(
        ark_id=ark_id,
        species_name=species_name,
        resolution=actual_resolution,
        cells=cells,
        include_passage=include_passage,
        passage_available=passage_available,
    )


@get("/api/cells/{h3_index:str}/species", operation_id="getCellSpecies")
async def cell_species(
    state: State,
    h3_index: FromPath[str],
    resolution: FromQuery[int] = 3,
    system: FromQuery[str] = "",
    coverage_profile: FromQuery[ProfileId] = "resident",
) -> CellDetailsResponse:
    if resolution not in (3, 7):
        raise NotFoundException(detail="Resolution must be 3 or 7")
    h3_value = _h3_to_bigint(h3_index)
    h3_index = h3.int_to_str(h3_value)
    if h3.get_resolution(h3_index) != resolution:
        raise HTTPException(status_code=400, detail="H3 cell resolution does not match resolution")
    if system and system not in VALID_SYSTEMS:
        raise HTTPException(status_code=400, detail="Invalid ecosystem system")
    store = get_store(state)
    members = store.cell_list(h3_value)
    boundaries = await asyncio.to_thread(_cell_boundary_memberships, h3_index)
    partition = None
    if members is None and resolution == 7:
        partition = await asyncio.to_thread(_res7_partition_path, h3_value)
        if partition is not None:
            species_ids = await asyncio.to_thread(_external_res7_species_ids, h3_value)
            members = None if species_ids is None else store.indexes(species_ids)
    # Only a missing generated partition makes the empty list a data gap; a
    # configured partition simply not containing this cell is a real answer.
    species_data_unavailable = resolution == 7 and members is None and partition is None
    if members is None or not len(members):
        return CellDetailsResponse(
            h3_index=h3_index,
            resolution=resolution,
            boundaries=boundaries,
            species=[],
            stats=None if species_data_unavailable else CellStats(),
            species_data_unavailable=species_data_unavailable,
        )
    rows, cell_stats = await asyncio.to_thread(store.cell_details, members, system or None)
    return CellDetailsResponse(
        h3_index=h3_index,
        resolution=resolution,
        boundaries=boundaries,
        species=rows,
        stats=cell_stats,
    )


def _cell_boundary_memberships(h3_index: str) -> list[CellBoundaryMembership]:
    memberships: list[CellBoundaryMembership] = []
    for framework, framework_name, setting_name in CELL_BOUNDARY_FRAMEWORKS:
        path = Path(getattr(settings, setting_name))
        if not path.is_file():
            continue
        index = load_jurisdiction_index(str(path))
        codes = sorted(
            set(index.codes_for_cell(h3_index)),
            key=lambda code: (index.names.get(code, code), code),
        )
        memberships.extend(
            CellBoundaryMembership(
                framework=framework,
                framework_name=framework_name,
                code=code,
                name=index.names.get(code, code),
            )
            for code in codes
        )
    return memberships


def _aggregate_coverage() -> tuple[tuple[int, ...], int]:
    return aggregate_coverage(settings.res7_aggregate_parts_dir)


def _validate_tile_boundary_filters(
    filters: tuple[tuple[tuple[str, ...], Path, str], ...],
) -> None:
    """Validate only boundary catalogues that participate in this tile request."""
    for selected_codes, path, error_detail in filters:
        invalid = set(selected_codes) - set(load_jurisdiction_index(str(path)).codes)
        if invalid:
            raise HTTPException(status_code=400, detail=error_detail)


@get("/api/tiles/res7/{z:int}/{x:int}/{y:int}", include_in_schema=False, opt={"store_free": True})
async def resolution7_tile(
    z: FromPath[int],
    x: FromPath[int],
    y: FromPath[int],
    system: FromQuery[str] = "all",
    jurisdictions: FromQuery[str] = "",
    admin0: FromQuery[str] = "",
    admin1: FromQuery[str] = "",
    municipality: FromQuery[str] = "",
    eez: FromQuery[str] = "",
    conservation_framework: FromQuery[str] = "",
    v: FromQuery[str] = "",
) -> Response[bytes]:
    del v  # Browser cache-busting token supplied by map metadata.
    if settings.res7_aggregate_parts_dir is None:
        raise NotFoundException(detail="Resolution-7 aggregate directory is not configured")
    if z < 8 or z > 12 or x < 0 or y < 0 or x >= 2**z or y >= 2**z:
        raise NotFoundException(detail="Invalid resolution-7 tile")
    normalized_system = system.lower()
    if normalized_system not in SYSTEM_NAMES:
        raise HTTPException(status_code=400, detail="Invalid ecosystem system")
    # (codes, catalogue, error) per framework, in `render_tile`'s argument order.
    filters = (
        (_codes(f"{jurisdictions},{admin0}", upper=True), settings.jurisdictions_path,
         "Invalid jurisdiction code"),
        (_codes(admin1), settings.admin1_boundaries_path, "Invalid state or province code"),
        (_codes(municipality), settings.municipality_boundaries_path, "Invalid municipality code"),
        (_codes(eez, upper=True), settings.eez_boundaries_path, "Invalid EEZ code"),
        (_codes(conservation_framework), settings.conservation_boundaries_path,
         "Invalid conservation framework code"),
    )
    active_boundary_filters = tuple(item for item in filters if item[0])
    if active_boundary_filters:
        await asyncio.to_thread(_validate_tile_boundary_filters, active_boundary_filters)
    _, coverage_version = _aggregate_coverage()
    content = await asyncio.to_thread(
        render_tile,
        str(settings.res7_aggregate_parts_dir),
        z,
        x,
        y,
        normalized_system,
        coverage_version,
        *(arg for codes, path, _ in filters for arg in (str(path) if codes else "", codes)),
        **_gap_tile_arguments(),
    )
    return Response(
        content=content,
        media_type="application/json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


def _gap_tile_arguments() -> dict[str, str]:
    """Append the gap columns to fine tiles when the layer is configured."""
    gap = _gap_metadata()
    if gap is None:
        return {}
    return {"gap_dir_string": str(settings.gap_metrics_generation_path), "gap_version": gap["version"]}


@get("/tiles/{filename:str}", include_in_schema=False, opt={"store_free": True})
async def tiles(request: Request, filename: FromPath[str]) -> File | Response[bytes] | Stream:
    if filename == settings.map_metadata_path.name:
        if not settings.map_metadata_path.is_file():
            raise NotFoundException(detail="Map metadata build artifact not found")
        metadata = json.loads(settings.map_metadata_path.read_text())
        metadata["coverage_profile"] = current_profile.get()
        if settings.pmtiles_path.is_file():
            metadata["archive_version"] = _archive_version(settings.pmtiles_path.stat())
        aggregate_cells, aggregate_version = _aggregate_coverage()
        if settings.res7_aggregate_parts_dir is not None:
            metadata["res7_delivery"] = "dynamic-h3-v1"
            metadata["res7_base_cells"] = list(aggregate_cells)
            metadata["res7_coverage_version"] = aggregate_version
            available = set(metadata.get("available_resolutions", [])) - {7}
            if aggregate_cells:
                available.add(7)
            metadata["available_resolutions"] = sorted(available)
            source_cells = []
            if settings.res7_parts_dir is not None:
                source_cells = [
                    int(match.group(1))
                    for path in settings.res7_parts_dir.glob("base_*.parquet")
                    if (match := re.fullmatch(r"base_(\d+)\.parquet", path.name))
                ]
            complete = set(metadata.get("complete_resolutions", [3])) - {7}
            if source_cells and set(source_cells) == set(aggregate_cells):
                complete.add(7)
            metadata["complete_resolutions"] = sorted(complete)
        gap = _gap_metadata()
        if gap is not None:
            metadata["gap"] = gap
        body = json.dumps(metadata, separators=(",", ":")).encode()
        # Revalidated on every load; the body carries the profile and every
        # generation token, so its hash is the validator.
        etag = f'"{hashlib.sha256(body).hexdigest()[:32]}"'
        headers = {"Cache-Control": "no-cache", "ETag": etag}
        if request.headers.get("if-none-match") in ("*", etag):
            return Response(content=b"", status_code=304, headers=headers)
        return Response(content=body, media_type="application/json", headers=headers)
    if re.fullmatch(r"res3-priorities-[0-9a-f]{16}\.arrow", filename):
        path = settings.tile_dir / filename
        if not path.is_file():
            raise NotFoundException(detail="Coarse map snapshot not found")
        return File(
            path=path,
            media_type="application/vnd.apache.arrow.file",
            content_disposition_type="inline",
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )
    if re.fullmatch(r"res3-gap-[0-9a-f]{16}\.arrow", filename):
        gap = _gap_metadata()
        if gap is None or gap["res3"]["url"] != f"/tiles/{filename}":
            raise NotFoundException(detail="Coarse gap layer not found")
        return File(
            path=settings.gap_metrics_generation_path / "res3.arrow",
            media_type="application/vnd.apache.arrow.file",
            content_disposition_type="inline",
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )
    # Keep the browser-facing URL stable when a preview archive has a more
    # descriptive on-disk filename (for example priorities-res3-res7.pmtiles).
    if filename not in {"priorities.pmtiles", settings.pmtiles_path.name}:
        raise NotFoundException()
    path = settings.pmtiles_path
    if not path.is_file():
        raise NotFoundException(detail="PMTiles build artifact not found")
    return await asyncio.to_thread(
        _archive_response, path, request.headers, request.query_params.get("v")
    )


def _gap_metadata() -> dict | None:
    """The map's phylogenetic-gap layer (`ark_pipeline.matrix.gap`), when configured.

    The res3 URL carries the file's content hash, so it is served immutable;
    `version` keys the res7 tile cache to the generation.
    """
    root = settings.gap_metrics_generation_path
    if root is None:
        return None
    summary_path = root / "gap.json"
    if not summary_path.is_file():
        raise NotFoundException(detail="Configured gap layer has no gap.json")
    return _read_gap_summary(str(summary_path), summary_path.stat().st_mtime_ns)


@lru_cache(maxsize=8)
def _read_gap_summary(path: str, modified_ns: int) -> dict:
    summary = json.loads(Path(path).read_text())
    return {
        "measures": summary["measures"],
        "systems": summary["systems"],
        "score_domains": summary["score_domains"],
        "species_normalized_score_domains": summary["species_normalized_score_domains"],
        "res3": {
            "url": f"/tiles/res3-gap-{summary['res3']['sha256'][:16]}.arrow",
            "cells": summary["res3"]["cells"],
        },
        "version": str(modified_ns),
    }


def _archive_version(stat: os.stat_result) -> str:
    """Opaque representation identity under ordinary filesystem publication."""
    identity = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    return hashlib.sha256(repr(identity).encode()).hexdigest()[:32]


def _archive_response(path: Path, headers, version: str | None) -> Response | Stream:
    # Open once so validators and range bytes refer to one inode even if current
    # switches while the response is being prepared. Managed producers replace
    # published files atomically; in-place concurrent writes are unsupported.
    stream = path.open("rb")
    stat = os.fstat(stream.fileno())
    token = _archive_version(stat)
    etag = f'"{token}"'
    common = {"ETag": etag, "Accept-Ranges": "bytes", "Cache-Control": "no-cache"}
    if version and version != token:
        stream.close()
        raise HTTPException(
            status_code=409, detail="Map archive generation changed; reload map metadata"
        )
    if headers.get("if-match") not in (None, "*", etag):
        stream.close()
        return Response(content=b"", status_code=412, headers=common)
    if headers.get("if-none-match") in ("*", etag):
        stream.close()
        return Response(content=b"", status_code=304, headers=common)
    size = stat.st_size
    range_header = headers.get("range")
    if headers.get("if-range") not in (None, etag):
        range_header = None
    if range_header:
        match = re.fullmatch(r"bytes=(\d+)-(\d*)", range_header.strip())
        if not match:
            stream.close()
            return Response(
                content=b"", status_code=416, headers={**common, "Content-Range": f"bytes */{size}"}
            )
        start = int(match.group(1))
        end = min(int(match.group(2)) if match.group(2) else size - 1, size - 1)
        if start > end or start >= size:
            stream.close()
            return Response(
                content=b"", status_code=416, headers={**common, "Content-Range": f"bytes */{size}"}
            )
        try:
            stream.seek(start)
            content = stream.read(end - start + 1)
        finally:
            stream.close()
        return Response(
            content=content,
            status_code=206,
            media_type="application/vnd.pmtiles",
            headers={
                **common,
                "Content-Range": f"bytes {start}-{end}/{size}",
                "Content-Length": str(len(content)),
            },
        )

    def chunks():
        try:
            while chunk := stream.read(1024 * 1024):
                yield chunk
        finally:
            stream.close()

    return Stream(
        chunks(),
        media_type="application/vnd.pmtiles",
        headers={**common, "Content-Length": str(size)},
    )


app = Litestar(
    route_handlers=[
        dna_evidence_scenario,
        phylogenetic_scenario,
        source_support_details,
        species_range_details,
        assessment_details,
        coverage_profiles,
        health,
        stats,
        species_page,
        species_suggestions,
        species_cells,
        cell_species,
        resolution7_tile,
        tiles,
    ],
    lifespan=[serving_lifespan],
    before_request=wait_for_stores,
    middleware=[CoverageProfileMiddleware],
    cors_config=CORSConfig(allow_origins=[settings.frontend_origin]),
    compression_config=CompressionConfig(backend="gzip", minimum_size=1_024, gzip_compress_level=4),
    openapi_config=OpenAPIConfig(
        title="Ark-IV API",
        version="1.0.0",
        description=(
            "Typed serving API for species and H3 cell details. Coarse map data "
            "uses Arrow/PMTiles and fine global cells use cached on-demand tiles. "
            "coverage_profile selects matching SQL and map artifacts. Score weights "
            "and threat/DNA products must be finite. Cell IDs must be valid H3 cells "
            "matching resolution; nonempty ecosystem filters must be canonical."
        ),
        path="/schema",
    ),
)
