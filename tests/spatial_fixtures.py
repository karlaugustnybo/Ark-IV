"""Registered source packs for spatial tests, and the native build from rows to lists."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import geopandas as gpd
import pyarrow.parquet as pq
import pyogrio
from shapely.geometry import box

from ark_pipeline.runtime.provenance import sha256

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
LISTS = "spatial/serving/current"


def _register(root: Path, manifest: dict, source_id: str, release: str, archive: Path,
              format_name: str | None = None) -> None:
    record = {"logical_name": archive.name, "path": str(archive.relative_to(root)),
              "bytes": archive.stat().st_size, "sha256": sha256(archive)}
    if format_name is not None:
        record["format"] = format_name
    source = manifest["sources"].setdefault(source_id, {"release": release, "validation_status": "passed",
                                                        "files": []})
    source["files"].append(record)


def _zip_folder(folder: Path, archive: Path) -> None:
    archive.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive, "w") as handle:
        for member in folder.iterdir():
            handle.write(member, member.name)


def polygon_pack(root: Path) -> dict:
    """One range archive of five rows: two included (one duplicated), one per exclusion reason."""
    source = root / "source"
    source.mkdir()
    frame = gpd.GeoDataFrame({
        "id_no": [101, 101, 102, 103, 104], "presence": [1, 1, 2, 1, 1], "origin": [1, 1, 1, 3, 2],
        "seasonal": [1, 1, 1, 1, 1],
        "geometry": [box(12.5680, 55.6760, 12.5682, 55.6762), box(12.5680, 55.6760, 12.5682, 55.6762),
                     box(12.6, 55.6, 12.61, 55.61), box(12.7, 55.7, 12.71, 55.71), None]}, crs="EPSG:4326")
    pyogrio.write_dataframe(frame, source / "fixture.shp")
    archive = root / "acquisition/incoming/iucn-spatial/test-1/fixture.zip"
    _zip_folder(source, archive)
    manifest = {"schema_version": 1, "updated_at": "2026-08-30T00:00:00Z", "sources": {}}
    _register(root, manifest, "iucn-spatial", "test-1", archive)
    (root / "acquisition/current.json").write_text(json.dumps(manifest), encoding="utf-8")
    return manifest


def mixed_source_pack(root: Path) -> dict:
    """`polygon_pack` plus a point table, a basin relationship table and the basins it names.

    Points: 201 included, 202 excluded by presence, 203 out of range. Basin
    relationships: 204 twice (one distinct relationship), 205 excluded by origin.
    """
    manifest = polygon_pack(root)
    tables = root / "acquisition/incoming/iucn-spatial-tables/test-1"
    tables.mkdir(parents=True)
    for name, format_name, text in (
            ("points_fixture.zip", "point", "id_no,presence,origin,seasonal,dec_lat,dec_long\n"
             "201,1,1,1,55.6761,12.5683\n202,2,1,1,55.6761,12.5683\n203,1,1,1,91,12.5683\n"),
            ("hydro_fixture.zip", "hydrobasin", "hybas_id,id_no,presence,origin,seasonal\n"
             "1080000010,204,1,1,1\n1080000010,204,1,1,1\n1080000010,205,1,3,1\n")):
        with zipfile.ZipFile(tables / name, "w") as handle:
            handle.writestr(f"{format_name}.csv", text)
        _register(root, manifest, "iucn-spatial-tables", "test-1", tables / name, format_name)
    basins = root / "basin-source"
    basins.mkdir()
    for level in range(1, 13):
        pyogrio.write_dataframe(gpd.GeoDataFrame({"HYBAS_ID": [int(f"1{level:02d}0000010")],
                                                  "geometry": [box(12.56, 55.67, 12.57, 55.68)]}, crs="EPSG:4326"),
                                basins / f"hybas_af_lev{level:02d}_v1c.shp")
    archive = root / "acquisition/incoming/hydrobasins/v1c/hybas_af_lev01-12_v1c.zip"
    _zip_folder(basins, archive)
    _register(root, manifest, "hydrobasins", "v1c", archive)
    (root / "acquisition/current.json").write_text(json.dumps(manifest), encoding="utf-8")
    return manifest


def native_generation(root: Path, output: Path, profile, *, workers: int = 1) -> dict:
    """The production path from registered sources to a list generation, as the graph runs it.

    Returns the stage reports and the paths of the matrix and the list generation.
    """
    from ark_pipeline.covers.assemble import assemble_matrix
    from ark_pipeline.covers.build import build_covers
    from ark_pipeline.covers.rows import ingest, production_inputs
    from ark_pipeline.matrix.lists import export_lists

    rows = ingest(production_inputs(root, profile), output / "cover-rows")
    covers = build_covers(production_inputs(root, profile).sources, output / "cover-rows/rows.parquet",
                          output / "covers", profile, "fixture", workers=workers)
    relations = output / "cover-rows/basin_species.parquet"
    matrix = assemble_matrix(output / "covers", relations if relations.is_file() else None, output / "matrix",
                             workers=workers)
    lists = export_lists(output / "matrix", output / LISTS, profile_id=profile.profile_id, workers=workers)
    return {"rows": rows, "covers": covers, "matrix": matrix, "lists": lists,
            "matrix_root": output / "matrix", "lists_root": output / LISTS}


def cover_audit(covers: Path) -> list[dict]:
    """Every audit row the covers stage recorded."""
    return [row for path in sorted((covers / "packs").glob("*.audit.parquet"))
            for row in pq.read_table(path).to_pylist()]
