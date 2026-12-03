from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import geopandas as gpd
import numpy as np
import pyogrio
from shapely.geometry import Point, Polygon, box

from ark_pipeline.cli.spatial_sources import (
    hydrobasin_files,
    inspect_hydrobasin_archive,
    resolve_hydrobasin_id_field,
)
from ark_pipeline.covers.build import build_covers
from ark_pipeline.covers.rows import BasinGeometries, Inputs, ingest
from ark_pipeline.covers.units import read_index, read_unit
from ark_pipeline.runtime.provenance import sha256
from ark_pipeline.spatial.coverage import (
    GeometryCoverageError,
    exact_intersecting_cells_native,
    load_spatial_profile,
)

PROFILE = Path("config/profiles/richness-v3.toml")
POLYGON = box(12.56, 55.67, 12.57, 55.68)


def covered(records: list[dict], requested: list[int], root: Path, profile) -> dict[int, set[int]]:
    """Cover the requested basins as the production rows and covers stages do; cells per HYBAS_ID."""
    basins = BasinGeometries(records, requested, profile)
    ingest(Inputs([basins]), root / "rows")
    build_covers([basins], root / "rows/rows.parquet", root / "covers", profile, "fixture")
    return {int(entry.unit_id.split(":")[1]): set(read_unit(root / "covers", entry)[0].tolist())
            for entry in read_index(root / "covers")}


class HydrobasinSourceTests(unittest.TestCase):
    def test_island_registration_and_crs_are_validated(self):
        manifest = {"sources": {
            "hydrobasins": {"validation_status": "passed", "files": []},
            "hydrobasins-iucn-islands": {"validation_status": "failed", "files": []},
        }}
        with self.assertRaisesRegex(ValueError, "islands.*passed validation"):
            hydrobasin_files(Path("."), manifest)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fixture.zip"
            path.write_bytes(b"synthetic-placeholder")
            record = {"resolved_path": path, "logical_name": path.name,
                      "bytes": path.stat().st_size, "source_id": "hydrobasins-iucn-islands"}
            info = {"fields": ["hybas_id"], "crs": "EPSG:3857",
                    "features": 1, "geometry_type": "Polygon"}
            with patch("pyogrio.list_layers", return_value=np.array([["fixture", "Polygon"]])), patch(
                "pyogrio.read_info", return_value=info,
            ):
                report = inspect_hydrobasin_archive(record, deep=False)
            self.assertEqual(report["status"], "failed")
            self.assertEqual(report["errors"], ["fixture: expected EPSG:4326, found EPSG:3857"])

    def test_invalid_missingness_policy_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profile.toml"
            path.write_text(f'extends = "{PROFILE.stem}"\n[spatial.hydrobasin_coverage]\n'
                            'missing_geometry_policy = "silent-zero"\n')
            with self.assertRaisesRegex(ValueError, "missing_geometry_policy"):
                load_spatial_profile(path)



class BasinSelectionTests(unittest.TestCase):
    """Real GDAL layers through the source inspector and the basin geometry reader."""

    @staticmethod
    def archive(root, prefix, identifiers, geometries, *, island=False, column=None, complete=False):
        layer = "HydroBASINS_level08_w_attributes_2023_08" if island else f"{prefix}_af_lev08_v1c"
        folder = root / layer
        folder.mkdir()
        column = column or ("hybas_id" if island else "HYBAS_ID")
        layers = [layer] if island or not complete else [f"{prefix}_af_lev{level:02d}_v1c" for level in range(1, 13)]
        for name in layers:
            pyogrio.write_dataframe(
                gpd.GeoDataFrame({column: identifiers, "geometry": geometries}, crs="EPSG:4326"),
                folder / f"{name}.shp",
                geometry_type="Point" if any(isinstance(geometry, Point) for geometry in geometries) else "Polygon",
            )
        path = root / (f"{layer}.zip" if island else f"{prefix}_af_lev01-12_v1c.zip")
        with zipfile.ZipFile(path, "w") as archive:
            for member in folder.iterdir():
                archive.write(member, member.name)
        return {"logical_name": path.name, "resolved_path": path,
                "source_id": "hydrobasins-iucn-islands" if island else "hydrobasins",
                "release": "synthetic", "bytes": path.stat().st_size, "sha256": sha256(path)}

    def test_accepted_key_casing_works_through_inspector_and_covers(self):
        profile = load_spatial_profile(PROFILE)
        cells = set(exact_intersecting_cells_native(POLYGON, profile).cells.tolist())
        for source in ("standard", "lake", "island"):
            for column in ("HYBAS_ID", "hybas_id", "HyBaS_Id"):
                with self.subTest(source=source, column=column), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    island = source == "island"
                    identifier = 100000010 if island else 1080000010
                    record = self.archive(root, "hybas_lake" if source == "lake" else "hybas", [identifier], [POLYGON],
                                          island=island, column=column, complete=True)
                    self.assertEqual(inspect_hydrobasin_archive(record, deep=True)["status"], "ready")
                    self.assertEqual(covered([record], [identifier], root, profile), {identifier: cells})

    def test_missing_key_fails_in_inspector_and_reader(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            record = self.archive(root, "hybas", [100000010], [POLYGON], island=True, column="OTHER_ID")
            report = inspect_hydrobasin_archive(record, deep=True)
            self.assertEqual(report["status"], "failed")
            self.assertEqual(report["errors"], [f"{Path(record['logical_name']).stem}: missing HYBAS_ID"])
            with self.assertRaisesRegex(ValueError, "missing HYBAS_ID"):
                BasinGeometries([record], [100000010], load_spatial_profile(PROFILE))

    def test_ambiguous_key_casing_is_rejected_by_shared_rule(self):
        with self.assertRaisesRegex(ValueError, "synthetic: ambiguous HYBAS_ID fields"):
            resolve_hydrobasin_id_field(["HYBAS_ID", "hybas_id"], layer="synthetic")

    def test_the_winning_source_is_covered_and_never_falls_back(self):
        basin = 1080000010
        # Invalid winning geometry must never trigger fallback to standard.
        cases = [
            ("standard-only", basin, [POLYGON], None, True),
            ("absent-lake-id", basin, [POLYGON], [POLYGON], True),
            ("valid-lake", basin, [None], [POLYGON], True),
            ("null-lake", basin, [POLYGON], [None], False),
            ("empty-lake", basin, [POLYGON], [Polygon()], False),
            ("nonpolygon-lake", basin, [POLYGON], [Point(12.56, 55.67)], False),
            ("missing-standard-geometry", basin, [None], None, False),
            ("valid-island", 100000010, [POLYGON], None, True),
            ("missing-island-geometry", 100000010, [None], None, False),
            ("unselected-standard-duplicates", basin, [POLYGON, POLYGON], [POLYGON], True),
        ]
        profile = load_spatial_profile(PROFILE)
        cells = set(exact_intersecting_cells_native(POLYGON, profile).cells.tolist())
        for name, identifier, standard, lake, usable in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                records = [self.archive(root, "hybas", [identifier] * len(standard), standard,
                                        island=identifier == 100000010)]
                if lake is not None:
                    lake_id = basin + 1 if name == "absent-lake-id" else basin
                    records.append(self.archive(root, "hybas_lake", [lake_id], lake))
                if usable:
                    self.assertEqual(covered(records, [identifier], root, profile), {identifier: cells})
                else:
                    with self.assertRaises(GeometryCoverageError):
                        covered(records, [identifier], root, profile)
                    self.assertEqual(read_index(root / "covers"), [])

    def test_selected_duplicates_fail(self):
        for island in (False, True):
            with self.subTest(island=island), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                identifier = 100000010 if island else 1080000010
                records = [self.archive(root, "hybas_lake", [identifier] * 2, [POLYGON, POLYGON], island=island)]
                with self.assertRaisesRegex(ValueError, "duplicate HYBAS_ID"):
                    BasinGeometries(records, [identifier], load_spatial_profile(PROFILE))


if __name__ == "__main__":
    unittest.main()
