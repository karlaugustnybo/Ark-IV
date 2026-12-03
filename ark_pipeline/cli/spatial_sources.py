"""Registered spatial sources: inventory, inspection, row policy and the geometry worker.

The covers stages (`ark_pipeline.covers`) read sources through these helpers
and fill geometries through `_polyfill_wkb`. The command line only inspects:

    uv run python -m ark_pipeline.cli.spatial_sources doctor --root <data root> [--deep]
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import time
import tomllib
import zipfile
from collections import Counter
from collections.abc import Iterable
from concurrent.futures import FIRST_COMPLETED, wait
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterator

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv
import pyogrio
import shapely
from h3ronpy import compact, uncompact

from ark_pipeline.runtime.progress import emit
from ark_pipeline.runtime.provenance import (
    atomic_json,
    iso_now,
    sha256,
)
from ark_pipeline.runtime.resources import configured_count
from ark_pipeline.spatial.coverage import (
    NativeCoverageResult,
    SpatialProfile,
    configure_full_tile_cache,
    exact_intersecting_cells_native,
    load_spatial_profile,
)
from ark_pipeline.spatial.tile_parallel import TileBudget

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


DEFAULT_PROFILE = REPOSITORY_ROOT / "config" / "profiles/richness-v3.toml"


REQUIRED_FIELDS = {"id_no", "presence", "origin", "seasonal"}


PAIR_SCHEMA = pa.schema(
    [
        ("h3_index", pa.uint64()),
        ("iucn_sis_id", pa.int64()),
    ]
)


SUPPLEMENTAL_REQUIRED_FIELDS = {
    "point": {"id_no", "presence", "origin", "seasonal", "dec_lat", "dec_long"},
    "hydrobasin": {"hybas_id", "id_no", "presence", "origin", "seasonal"},
}


HYDROBASIN_REGION_CODES = {
    1: "af",
    2: "eu",
    3: "si",
    4: "as",
    5: "au",
    6: "sa",
    7: "na",
    8: "ar",
    9: "gr",
}


_WORKER_PROFILE: SpatialProfile | None = None


_WORKER_SLOTS = None


_TILE_WORKERS = 1


GIB = 1024**3


@dataclass(frozen=True)
class GeometryWorkerFailure:
    message: str
    wall_seconds: float


@dataclass(frozen=True)
class GeometryWorkerSuccess:
    coverage: NativeCoverageResult
    wall_seconds: float
    cells_compacted: bool = False


def _initialize_worker(profile: SpatialProfile, slots=None, tile_workers: int = 1, full_tiles=None) -> None:
    global _WORKER_PROFILE, _WORKER_SLOTS, _TILE_WORKERS
    _WORKER_PROFILE = profile
    _WORKER_SLOTS, _TILE_WORKERS = slots, tile_workers
    configure_full_tile_cache(full_tiles)


def _polyfill_wkb(wkb: bytes | tuple) -> GeometryWorkerSuccess | GeometryWorkerFailure:
    with _WORKER_SLOTS if _WORKER_SLOTS is not None else contextlib.nullcontext():
        return _polyfill_reserved(wkb)


def _polyfill_reserved(wkb: bytes | tuple) -> GeometryWorkerSuccess | GeometryWorkerFailure:
    from ark_pipeline.runtime.progress import emit, scope

    context = {}
    if isinstance(wkb, tuple):
        wkb, context = wkb
    started = time.perf_counter()
    if _WORKER_PROFILE is None:
        return GeometryWorkerFailure(
            "spatial worker has no semantic profile", time.perf_counter() - started
        )
    try:
        geometry = shapely.from_wkb(wkb)
        from bisect import bisect_right

        from ark_pipeline.runtime.benchmark_estimates import SIZE_BREAKS

        bounds = geometry.bounds
        area = max(0, bounds[2] - bounds[0]) * max(0, bounds[3] - bounds[1])
        context = {"id": f"{os.getpid()}:{time.monotonic_ns()}", "size_bin": bisect_right(SIZE_BREAKS, area),
                   "forced_extreme": False, **context}
        with scope(task=f"geometry:{os.getpid()}", **context):
            emit("geometry_start", phase=f"Polygon {context['id']} · size band {context['size_bin']}")
            budget = TileBudget(_WORKER_SLOTS, _TILE_WORKERS) if _TILE_WORKERS > 1 else None
            coverage = exact_intersecting_cells_native(geometry, _WORKER_PROFILE, tile_budget=budget)
            output_cells = int(coverage.cells.size)
            cells_compacted = _TILE_WORKERS > 1 and output_cells >= 250_000
            if cells_compacted:
                # Transport complete H3 subtrees, not hundreds of MB of child
                # IDs through multiprocessing's pickle buffers. This is exact
                # index compaction, unrelated to polygon simplification.
                coverage = replace(coverage, cells=np.asarray(compact(coverage.cells), dtype=np.uint64))
            elapsed = time.perf_counter() - started
            emit("geometry_done", kernel_seconds=elapsed, output_pairs=output_cells,
                 tile_workers=budget.peak_workers if budget else 1,
                 simplification=coverage.decision_simplification_audit)
        return GeometryWorkerSuccess(coverage, elapsed, cells_compacted)
    except Exception as error:
        return GeometryWorkerFailure(
            f"{type(error).__name__}: {error}", time.perf_counter() - started
        )


def load_acquisition_manifest(data_root: Path) -> dict[str, Any]:
    path = data_root / "acquisition" / "current.json"
    if not path.is_file():
        raise ValueError(f"active acquisition manifest is missing: {path}")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if manifest.get("schema_version") != 1:
        raise ValueError("unsupported acquisition manifest schema")
    return manifest


def resolve_input(data_root: Path, stored_path: str) -> Path:
    root = data_root.resolve()
    path = Path(stored_path)
    resolved = path.resolve() if path.is_absolute() else (root / path).resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"manifest path escapes data root: {stored_path}")
    return resolved


def spatial_files(data_root: Path, manifest: dict[str, Any]) -> list[dict[str, Any]]:
    source = manifest.get("sources", {}).get("iucn-spatial")
    if source is None or source.get("validation_status") != "passed":
        raise ValueError("iucn-spatial is not registered with passed validation")
    records = []
    for item in source.get("files", []):
        path = resolve_input(data_root, item["path"])
        records.append(
            {
                **item,
                "resolved_path": path,
                "release": source.get("release"),
                "source_id": "iucn-spatial",
                "format": "polygon",
            }
        )
    if not records:
        raise ValueError("iucn-spatial contains no files")
    return sorted(records, key=lambda item: item["logical_name"])


def _configured_inventory_path(source_id: str) -> Path:
    catalogue_path = REPOSITORY_ROOT / "config/data_sources.toml"
    catalogue = tomllib.loads(catalogue_path.read_text(encoding="utf-8"))
    configured_source = next(
        (item for item in catalogue["sources"] if item["id"] == source_id), None
    )
    if configured_source is None or not configured_source.get("inventory_file"):
        raise ValueError(f"{source_id} has no configured inventory")
    path = (REPOSITORY_ROOT / configured_source["inventory_file"]).resolve()
    if not path.is_relative_to(REPOSITORY_ROOT):
        raise ValueError(f"{source_id} inventory escapes the repository")
    return path


def supplemental_files(data_root: Path, manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Resolve configured IUCN point and HydroBASINS relationship tables."""
    source = manifest.get("sources", {}).get("iucn-spatial-tables")
    if source is None:
        return []
    if source.get("validation_status") != "passed":
        raise ValueError("iucn-spatial-tables is not registered with passed validation")
    inventory_path = _configured_inventory_path("iucn-spatial-tables")
    inventory = tomllib.loads(inventory_path.read_text(encoding="utf-8"))
    formats = {item["logical_name"]: item["format"] for item in inventory["files"]}
    records = []
    for item in source.get("files", []):
        logical_name = item["logical_name"]
        source_format = item.get("format") or formats.get(logical_name)
        if source_format not in SUPPLEMENTAL_REQUIRED_FIELDS:
            raise ValueError(f"unconfigured IUCN spatial-table archive: {logical_name}")
        records.append(
            {
                **item,
                "resolved_path": resolve_input(data_root, item["path"]),
                "release": source.get("release"),
                "source_id": "iucn-spatial-tables",
                "format": source_format,
            }
        )
    if not records:
        raise ValueError("iucn-spatial-tables contains no files")
    return sorted(records, key=lambda item: item["logical_name"])


def hydrobasin_files(data_root: Path, manifest: dict[str, Any]) -> list[dict[str, Any]]:
    source = manifest.get("sources", {}).get("hydrobasins")
    if source is None:
        return []
    if source.get("validation_status") != "passed":
        raise ValueError("hydrobasins is not registered with passed validation")
    records = [
        {
            **item,
            "resolved_path": resolve_input(data_root, item["path"]),
            "release": source.get("release"),
            "source_id": "hydrobasins",
            "format": "basin-geometry",
        }
        for item in source.get("files", [])
    ]
    islands = manifest.get("sources", {}).get("hydrobasins-iucn-islands")
    if islands is not None:
        if islands.get("validation_status") != "passed":
            raise ValueError("hydrobasins-iucn-islands is not registered with passed validation")
        records.extend(
            {**item, "resolved_path": resolve_input(data_root, item["path"]),
             "release": islands.get("release"), "source_id": "hydrobasins-iucn-islands",
             "format": "basin-geometry"}
            for item in islands.get("files", [])
        )
    if not records:
        raise ValueError("hydrobasins contains no files")
    return sorted(records, key=lambda item: item["logical_name"])


def all_pair_files(data_root: Path, manifest: dict[str, Any]) -> list[dict[str, Any]]:
    return [*spatial_files(data_root, manifest), *supplemental_files(data_root, manifest)]


def inspect_archive(record: dict[str, Any], *, deep: bool) -> dict[str, Any]:
    path: Path = record["resolved_path"]
    errors = []
    if not path.is_file():
        errors.append("missing")
    elif path.stat().st_size != record.get("bytes"):
        errors.append("size changed")
    elif deep and sha256(path) != record.get("sha256"):
        errors.append("checksum changed")
    layer_results: list[dict[str, Any]] = []
    if not errors:
        try:
            layers = pyogrio.list_layers(path)
            if not len(layers):
                errors.append("archive contains no spatial layers")
            for layer_name, listed_geometry_type in layers:
                info = pyogrio.read_info(path, layer=str(layer_name))
                missing_fields = sorted(REQUIRED_FIELDS - set(info["fields"]))
                layer_errors = []
                if missing_fields:
                    layer_errors.append("missing fields: " + ", ".join(missing_fields))
                if info.get("crs") != "EPSG:4326":
                    layer_errors.append(f"expected EPSG:4326, found {info.get('crs')}")
                if "Polygon" not in str(info.get("geometry_type")):
                    layer_errors.append(
                        f"expected polygonal geometry, found {info.get('geometry_type')}"
                    )
                errors.extend(f"{layer_name}: {error}" for error in layer_errors)
                layer_results.append(
                    {
                        "name": str(layer_name),
                        "status": "failed" if layer_errors else "ready",
                        "errors": layer_errors,
                        "features": int(info["features"]),
                        "fields": [str(field) for field in info["fields"]],
                        "geometry_type": str(info.get("geometry_type") or listed_geometry_type),
                        "crs": info.get("crs"),
                    }
                )
        except Exception as error:
            errors.append(f"cannot inspect archive: {error}")
    return {
        "logical_name": record["logical_name"],
        "status": "failed" if errors else "ready",
        "errors": errors,
        "features": sum(layer["features"] for layer in layer_results),
        "layers": layer_results,
        "bytes": record.get("bytes"),
        "sha256": record.get("sha256"),
    }


def _zip_csv_members(path: Path) -> list[str]:
    with zipfile.ZipFile(path) as archive:
        return sorted(
            item.filename
            for item in archive.infolist()
            if not item.is_dir() and item.filename.lower().endswith(".csv")
        )


def inspect_supplemental_archive(
    record: dict[str, Any], *, deep: bool
) -> dict[str, Any]:
    path: Path = record["resolved_path"]
    errors: list[str] = []
    members: list[dict[str, Any]] = []
    if not path.is_file():
        errors.append("missing")
    elif path.stat().st_size != record.get("bytes"):
        errors.append("size changed")
    elif deep and sha256(path) != record.get("sha256"):
        errors.append("checksum changed")
    if not errors:
        try:
            required = SUPPLEMENTAL_REQUIRED_FIELDS[record["format"]]
            with zipfile.ZipFile(path) as archive:
                csv_members = [
                    item
                    for item in archive.infolist()
                    if not item.is_dir() and item.filename.lower().endswith(".csv")
                ]
                if not csv_members:
                    errors.append("archive contains no CSV tables")
                for item in csv_members:
                    with archive.open(item) as stream:
                        header = stream.readline().decode("utf-8-sig").strip()
                    fields = {field.strip().lower() for field in header.split(",")}
                    missing = sorted(required - fields)
                    if missing:
                        errors.append(f"{item.filename}: missing fields: {', '.join(missing)}")
                    members.append(
                        {
                            "name": item.filename,
                            "uncompressed_bytes": item.file_size,
                            "status": "failed" if missing else "ready",
                        }
                    )
        except (OSError, UnicodeDecodeError, zipfile.BadZipFile) as error:
            errors.append(f"cannot inspect archive: {error}")
    return {
        "logical_name": record["logical_name"],
        "format": record["format"],
        "status": "failed" if errors else "ready",
        "errors": errors,
        "members": members,
        "bytes": record.get("bytes"),
        "sha256": record.get("sha256"),
    }


def resolve_hydrobasin_id_field(fields: Iterable[str], *, layer: str) -> str:
    """Require one HYBAS_ID field and preserve its spelling for Arrow lookup."""
    matches = [str(field) for field in fields if str(field).casefold() == "hybas_id"]
    if not matches:
        raise ValueError(f"{layer}: missing HYBAS_ID")
    if len(matches) != 1:
        raise ValueError(f"{layer}: ambiguous HYBAS_ID fields: {', '.join(matches)}")
    return matches[0]


def inspect_hydrobasin_archive(
    record: dict[str, Any], *, deep: bool
) -> dict[str, Any]:
    path: Path = record["resolved_path"]
    errors: list[str] = []
    layers: list[dict[str, Any]] = []
    if not path.is_file():
        errors.append("missing")
    elif path.stat().st_size != record.get("bytes"):
        errors.append("size changed")
    elif deep and sha256(path) != record.get("sha256"):
        errors.append("checksum changed")
    if not errors:
        try:
            available = pyogrio.list_layers(path)
            expected_layers = 1 if record.get("source_id") == "hydrobasins-iucn-islands" else 12
            if len(available) != expected_layers:
                errors.append(f"expected {expected_layers} HydroBASINS levels, found {len(available)}")
            for layer_name, listed_geometry_type in available:
                info = pyogrio.read_info(path, layer=str(layer_name))
                layer_errors = []
                try:
                    resolve_hydrobasin_id_field(info["fields"], layer=str(layer_name))
                except ValueError as error:
                    layer_errors.append(str(error).removeprefix(f"{layer_name}: "))
                if info.get("crs") != "EPSG:4326":
                    layer_errors.append(f"expected EPSG:4326, found {info.get('crs')}")
                if "Polygon" not in str(info.get("geometry_type")):
                    layer_errors.append(
                        f"expected polygonal geometry, found {info.get('geometry_type')}"
                    )
                errors.extend(f"{layer_name}: {error}" for error in layer_errors)
                layers.append(
                    {
                        "name": str(layer_name),
                        "features": int(info["features"]),
                        "geometry_type": str(
                            info.get("geometry_type") or listed_geometry_type
                        ),
                        "status": "failed" if layer_errors else "ready",
                    }
                )
        except Exception as error:
            errors.append(f"cannot inspect archive: {error}")
    return {
        "logical_name": record["logical_name"],
        "status": "failed" if errors else "ready",
        "errors": errors,
        "layers": layers,
        "bytes": record.get("bytes"),
        "sha256": record.get("sha256"),
    }


def doctor(data_root: Path, profile: SpatialProfile, *, deep: bool) -> dict[str, Any]:
    manifest = load_acquisition_manifest(data_root)
    files = spatial_files(data_root, manifest)
    results = [inspect_archive(record, deep=deep) for record in files]
    supplemental = supplemental_files(data_root, manifest)
    supplemental_results = [
        inspect_supplemental_archive(record, deep=deep) for record in supplemental
    ]
    hydro_records = hydrobasin_files(data_root, manifest) if supplemental else []
    hydro_results = [
        inspect_hydrobasin_archive(record, deep=deep) for record in hydro_records
    ]
    if any(record["format"] == "hydrobasin" for record in supplemental) and not hydro_records:
        supplemental_results.append(
            {
                "logical_name": "hydrobasins",
                "format": "basin-geometry",
                "status": "failed",
                "errors": ["HydroBASINS geometry source is not registered"],
            }
        )
    failures = sum(
        item["status"] == "failed"
        for item in [*results, *supplemental_results, *hydro_results]
    )
    return {
        "schema_version": 1,
        "checked_at": iso_now(),
        "status": "failed" if failures else "ready",
        "semantic_profile": {
            "id": profile.profile_id,
            "sha256": profile.digest,
        },
        "source_release": files[0]["release"],
        "archives": results,
        "supplemental_archives": supplemental_results,
        "hydrobasin_archives": hydro_results,
        "totals": {
            "polygon_archives": len(results),
            "supplemental_archives": len(supplemental_results),
            "hydrobasin_archives": len(hydro_results),
            "features": sum(item.get("features") or 0 for item in results),
            "bytes": sum(
                item.get("bytes") or 0
                for item in [*results, *supplemental_results, *hydro_results]
            ),
            "failures": failures,
        },
    }


def iter_arrow_batches(
    path: Path, batch_rows: int
) -> Iterator[tuple[str, str, str, pa.RecordBatch]]:
    for layer_name, _ in pyogrio.list_layers(path):
        layer = str(layer_name)
        with pyogrio.open_arrow(
            path,
            layer=layer,
            columns=["id_no", "presence", "origin", "seasonal"],
            return_fids=True,
            batch_size=batch_rows,
            use_pyarrow=True,
        ) as (metadata, reader):
            geometry_name = metadata["geometry_name"] or "wkb_geometry"
            fid_name = metadata["fid_column"]
            for batch in reader:
                yield layer, geometry_name, fid_name, batch


def exclusion_reason_values(
    iucn_sis_id: int | None,
    geometry_wkb: bytes | None,
    presence: int | None,
    origin: int | None,
    profile: SpatialProfile,
    *,
    seasonal: int | None = None,
) -> str | None:
    if iucn_sis_id is None:
        return "null_iucn_sis_id"
    if geometry_wkb is None or not geometry_wkb:
        return "null_geometry"
    if presence not in profile.presence:
        return "presence_policy"
    if origin not in profile.origin:
        return "origin_policy"
    if profile.seasonality and seasonal not in profile.seasonality:
        return "seasonality_policy"
    return None


def _process_tagged_bounded(executor, work, *, max_pending_factor=2):
    """Stream (metadata, WKB) jobs across input batches with bounded lookahead."""
    if executor is None:
        for tag, payload in work:
            yield tag, _polyfill_wkb(payload)
        return
    max_pending = max(1, executor._max_workers * max_pending_factor)
    task_iter = iter(work)
    pending: dict[Any, Any] = {}

    def submit_one() -> bool:
        try:
            index, wkb = next(task_iter)
        except StopIteration:
            return False
        pending[executor.submit(_polyfill_wkb, wkb)] = index
        return True

    for _ in range(max_pending):
        submit_one()
    while pending:
        done, _ = wait(pending, return_when=FIRST_COMPLETED)
        for future in done:
            index = pending.pop(future)
            submit_one()
            result = future.result()
            if isinstance(result, GeometryWorkerSuccess) and result.cells_compacted:
                cells = np.asarray(uncompact(result.coverage.cells, 7), dtype=np.uint64)
                cells.sort(kind="quicksort")
                result = replace(result, coverage=replace(result.coverage, cells=cells), cells_compacted=False)
            yield index, result


def default_duckdb_memory_limit() -> str:
    """Reserve headroom for the OS, filesystem cache, and other applications."""
    from ark_pipeline.runtime.resources import effective_limits

    limits = effective_limits()
    physical_gib = max(1, int(limits['memory_bytes'] // GIB))
    available_gib = max(1, int(limits['available_memory_bytes'] // GIB))
    limit_gib = max(1, min(8, physical_gib // 4, available_gib // 2))
    return f"{limit_gib}GB"


def default_duckdb_threads() -> int:
    return configured_count("DUCKDB_THREADS")


def _iter_zipped_csv_batches(
    record: dict[str, Any], columns: list[str], batch_rows: int
) -> Iterator[tuple[str, pa.RecordBatch]]:
    column_types = {
        "id_no": pa.int64(),
        "presence": pa.int64(),
        "origin": pa.int64(),
        "seasonal": pa.int64(),
        "hybas_id": pa.int64(),
        "dec_lat": pa.float64(),
        "dec_long": pa.float64(),
    }
    with zipfile.ZipFile(record["resolved_path"]) as archive:
        members = [
            item
            for item in archive.infolist()
            if not item.is_dir() and item.filename.lower().endswith(".csv")
        ]
        for member in members:
            with archive.open(member) as stream:
                reader = pacsv.open_csv(
                    stream,
                    read_options=pacsv.ReadOptions(
                        block_size=max(1 << 20, batch_rows * 192),
                        use_threads=True,
                    ),
                    parse_options=pacsv.ParseOptions(newlines_in_values=True),
                    convert_options=pacsv.ConvertOptions(
                        include_columns=columns,
                        column_types={name: column_types[name] for name in columns},
                        strings_can_be_null=True,
                    ),
                )
                for batch in reader:
                    emit(
                        "detail",
                        task=f"csv:{record['logical_name']}",
                        phase=f"Stream {record['format']} table · {member.filename}",
                        fraction=min(1.0, stream.tell() / max(1, member.file_size)),
                        unit="uncompressed CSV",
                    )
                    yield member.filename, batch
            emit("task_end", task=f"csv:{record['logical_name']}")


def _true_mask(length: int) -> pa.Array:
    return pa.array(np.ones(length, dtype=np.bool_))


def _valid_set(values: pa.Array, allowed: tuple[int, ...]) -> pa.Array:
    return pc.fill_null(
        pc.is_in(values, value_set=pa.array(allowed, type=pa.int64())), False
    )


def _policy_mask(
    batch: pa.RecordBatch,
    profile: SpatialProfile,
    leading_conditions: list[tuple[str, pa.Array]],
) -> tuple[pa.Array, Counter[str]]:
    remaining = _true_mask(batch.num_rows)
    decisions: Counter[str] = Counter()
    conditions = [
        *leading_conditions,
        ("presence_policy", _valid_set(batch["presence"], profile.presence)),
        ("origin_policy", _valid_set(batch["origin"], profile.origin)),
        ("seasonality_policy", _valid_set(batch["seasonal"], profile.seasonality)),
    ]
    for name, valid in conditions:
        valid = pc.fill_null(valid, False)
        rejected = pc.and_(remaining, pc.invert(valid))
        decisions[name] += int(pc.sum(pc.cast(rejected, pa.int64())).as_py() or 0)
        remaining = pc.and_(remaining, valid)
    decisions["included"] += int(pc.sum(pc.cast(remaining, pa.int64())).as_py() or 0)
    return remaining, decisions


def _hybas_region_level(hybas_id: int) -> tuple[int, int]:
    if hybas_id <= 0:
        raise ValueError(f"invalid HYBAS_ID: {hybas_id}")
    # IUCN's added islands use a separate ID namespace, shared across levels.
    # Resolve their exact IDs from the IUCN layer; never infer a continent/level.
    if 100_000_000 <= hybas_id < 200_000_000:
        return 0, 0
    region = hybas_id // 1_000_000_000
    level = (hybas_id // 10_000_000) % 100
    if region not in HYDROBASIN_REGION_CODES or not 1 <= level <= 12:
        raise ValueError(f"unsupported HYBAS_ID encoding: {hybas_id}")
    return region, level


def hydrobasin_records_by_code(records: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Order exact-ID sources: lake first, standard fallback, separate islands."""
    by_code = {
        code: sorted(
            (record for record in records
             if f"hybas_{code}_" in record["logical_name"].lower()
             or f"hybas_lake_{code}_" in record["logical_name"].lower()),
            key=lambda record: ("hybas_lake_" not in record["logical_name"].lower(), record["logical_name"]),
        )
        for code in HYDROBASIN_REGION_CODES.values()
    }
    by_code["islands"] = [
        record for record in records
        if record.get("source_id") == "hydrobasins-iucn-islands"
    ]
    return by_code


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Inspect every registered spatial input before a build.")
    commands = result.add_subparsers(dest="command", required=True)
    doctor_command = commands.add_parser("doctor", help="inspect all spatial inputs")
    doctor_command.add_argument("--root", type=Path, default=Path(os.environ.get("GLOBAL_DATA_ROOT", "data/external")))
    doctor_command.add_argument("--profile", type=Path,
                                default=Path(os.environ.get("SPATIAL_PROFILE", str(DEFAULT_PROFILE))))
    doctor_command.add_argument("--deep", action="store_true")
    doctor_command.add_argument("--output", type=Path)
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        report = doctor(args.root.expanduser().resolve(), load_spatial_profile(args.profile), deep=args.deep)
    except (OSError, ValueError) as error:
        print(json.dumps({"status": "failed", "error": str(error)}, indent=2))
        return 1
    if args.output:
        atomic_json(args.output, report)
    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
