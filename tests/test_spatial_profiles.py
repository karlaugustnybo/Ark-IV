"""Exercise opt-in seasonal profiles through all spatial evidence routes."""

from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path

import geopandas as gpd
import h3
import h3.api.numpy_int as h3_int
import pyogrio
from shapely.geometry import box

from ark_pipeline.aggregation.species_lists import SOURCE_BITS
from ark_pipeline.covers.build import build_covers
from ark_pipeline.covers.rows import production_inputs
from ark_pipeline.profiles import spatial_payload
from ark_pipeline.runtime.provenance import sha256
from ark_pipeline.spatial.coverage import exact_intersecting_cells_native, load_spatial_profile
from tests.spatial_fixtures import native_generation
from tests.test_covers import entries

CONFIG = Path(__file__).resolve().parents[1] / "config"
PROFILE_NAMES = ("profiles/richness-v3.toml", "profiles/richness-v3-partial-basins.toml",
                 "profiles/richness-v3-passage-partial-basins.toml")


class PartialSpatialProfileTests(unittest.TestCase):
    def test_seasonal_membership_and_identity_across_all_evidence_routes(self) -> None:
        profiles = [load_spatial_profile(CONFIG / name) for name in PROFILE_NAMES]
        geometry = box(12.5680, 55.6760, 12.5682, 55.6762)
        expected_cells = set(exact_intersecting_cells_native(geometry, profiles[0]).cells)
        self.assertTrue(expected_cells)
        self.assertEqual(len({profile.digest for profile in profiles}), 3)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sources = {}

            def register(source_id: str, archive: Path, format_name: str | None = None) -> None:
                record = {
                    "logical_name": archive.name, "path": archive.name,
                    "bytes": archive.stat().st_size, "sha256": sha256(archive),
                }
                if format_name is not None:
                    record["format"] = format_name
                source = sources.setdefault(source_id, {
                    "release": "v1c" if source_id == "hydrobasins" else "synthetic",
                    "validation_status": "passed", "files": [],
                })
                source["files"].append(record)

            # Every season has its own species, so unioning cannot hide passage.
            for layer, frame, archive_name, source in (
                ("ranges", gpd.GeoDataFrame({
                    "id_no": list(range(101, 106)), "presence": [1] * 5,
                    "origin": [1] * 5, "seasonal": list(range(1, 6)),
                    "geometry": [geometry] * 5,
                }, crs="EPSG:4326"), "ranges.zip", "iucn-spatial"),
                ("hybas_af_lev08_v1c", gpd.GeoDataFrame({
                    "HYBAS_ID": [1080000010], "geometry": [geometry],
                }, crs="EPSG:4326"), "hybas_af_lev01-12_v1c.zip", "hydrobasins"),
            ):
                folder = root / layer
                folder.mkdir()
                pyogrio.write_dataframe(frame, folder / f"{layer}.shp")
                archive = root / archive_name
                with zipfile.ZipFile(archive, "w") as handle:
                    for member in folder.iterdir():
                        handle.write(member, member.name)
                register(source, archive)
            for name, format_name, header, rows in (
                ("points.zip", "point", "id_no,presence,origin,seasonal,dec_lat,dec_long\n",
                 [f"{200 + season},1,1,{season},55.6761,12.5681\n" for season in range(1, 6)]),
                ("basins.zip", "hydrobasin", "hybas_id,id_no,presence,origin,seasonal\n",
                 [f"1080000010,{300 + season},1,1,{season}\n" for season in range(1, 6)]),
            ):
                archive = root / name
                with zipfile.ZipFile(archive, "w") as handle:
                    handle.writestr("fixture.csv", header + "".join(rows))
                register("iucn-spatial-tables", archive, format_name)
            (root / "acquisition").mkdir()
            manifest = {"schema_version": 1, "sources": sources}
            (root / "acquisition/current.json").write_text(json.dumps(manifest))
            point = h3_int.str_to_int(h3.latlng_to_cell(55.6761, 12.5681, 7))
            routes = ((100, SOURCE_BITS["polygon"], expected_cells), (200, SOURCE_BITS["point"], {point}),
                      (300, SOURCE_BITS["hydrobasin"], expected_cells))
            expected_seasons = ((1, 2, 3, 5), (1, 2, 3, 5), (1, 2, 3, 4, 5))
            for profile, seasons in zip(profiles, expected_seasons, strict=True):
                with self.subTest(profile=profile.profile_id):
                    self.assertEqual(profile.seasonality, seasons)
                    output = root / profile.profile_id
                    result = native_generation(root, output, profile)
                    self.assertEqual(entries(result["matrix_root"]), {
                        (int(cell), offset + season, bits)
                        for offset, bits, cells in routes for season in seasons for cell in cells})
                    reused = build_covers(production_inputs(root, profile).sources, output / "cover-rows/rows.parquet",
                                          output / "covers", profile, "fixture")
                    self.assertEqual(reused["units_computed"], 0)
            # The graph keys the spatial stages on this payload: each profile is its own build.
            payloads = [json.dumps(spatial_payload(CONFIG / name), sort_keys=True) for name in PROFILE_NAMES]
            self.assertEqual(len(set(payloads)), 3)
