"""Per-unit covers: reuse, resume, and equality with today's pair pipeline."""

from __future__ import annotations

import tempfile
import unittest
import zipfile
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import h3
import numpy as np
import pyarrow.parquet as pq
import shapely
from shapely.geometry import box

from ark_pipeline.aggregation.species_lists import SOURCE_BITS
from ark_pipeline.cli import spatial_sources
from ark_pipeline.covers.assemble import assemble_matrix
from ark_pipeline.covers.build import _sorted_unique, build_covers
from ark_pipeline.covers.rows import (
    NULL,
    SPECIES,
    Batch,
    Inputs,
    attribute_codes,
    code_routes,
    ingest,
    production_inputs,
    unit_inputs,
)
from ark_pipeline.covers.units import read_index, read_unit
from ark_pipeline.matrix.incidence import iter_blocks, partition_base, read_dimension
from ark_pipeline.profiles import spatial_payload
from ark_pipeline.spatial.coverage import exact_intersecting_cells_native, load_spatial_profile

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
FAST_PROFILE = REPOSITORY_ROOT / "config/profiles/richness-v3-fast.toml"
POLYGON, POINT = SOURCE_BITS["polygon"], SOURCE_BITS["point"]


class ListSource:
    """Rows held in memory: (species, presence, geometry or (latitude, longitude))."""

    def __init__(self, name: str, kind: str, rows: list[tuple], batch: int = 2):
        self.name, self.kind, self.rows, self.batch = name, kind, rows, batch
        self.excluded: list[dict] = []
        self.decisions: Counter = Counter()

    def batches(self):
        for start in range(0, len(self.rows), self.batch):
            rows = self.rows[start:start + self.batch]
            ones = np.ones(len(rows), dtype=np.int16)
            common = (self.name, "layer", SPECIES, POLYGON if self.kind == "polygon" else POINT,
                      np.array([row[0] for row in rows], dtype=np.int64), np.arange(start, start + len(rows)),
                      np.array([row[1] for row in rows], dtype=np.int16), ones, ones)
            if self.kind == "polygon":
                yield Batch(*common, wkb=[shapely.to_wkb(row[2]) for row in rows])
            else:
                yield Batch(*common, points=np.array([row[2] for row in rows], dtype=np.float64))


def world(shift: float = 0.0) -> list[ListSource]:
    """Three species over two base cells; species 7 has two presence codes and a point."""
    return [
        ListSource("points", "point", [(7, 1, (55.70, 12.50)), (9, 1, (-33.9, 18.4)), (9, 1, (-33.9, 18.4))]),
        ListSource("ranges", "polygon", [
            (7, 1, box(12.4, 55.6, 12.7, 55.8)), (7, 4, box(12.6 + shift, 55.7, 12.9 + shift, 55.9)),
            (8, 1, box(12.5, 55.65, 12.8, 55.85)), (9, 1, box(18.3, -34.0, 18.6, -33.8)),
            (8, 1, box(18.4, -34.1, 18.5, -33.9))]),
    ]


def entries(matrix: Path) -> set[tuple[int, int, int]]:
    """The matrix as (cell, species ID, support) triples."""
    dimension = read_dimension(matrix / "species.parquet")
    found = set()
    for path in sorted((matrix / "res7").glob("base_*.parquet"), key=partition_base):
        for block in iter_blocks(path):
            cells = np.repeat(block.cells, block.row_lengths)
            found |= set(zip(cells.tolist(), dimension[block.species].tolist(), block.support.tolist(), strict=True))
    return found


def cover_stages(output: Path) -> list:
    """The graph's spatial core over the sample rows `output/selection.json` names, as the fixture build runs it."""
    import json

    from ark_pipeline.covers.rows import SampleSource
    from ark_pipeline.graph.production import native_stages

    def inputs() -> Inputs:
        selection = json.loads((output / "selection.json").read_text(encoding="utf-8"))
        return Inputs([SampleSource(Path(selection["path"]), {row["sample_id"] for row in selection["rows"]}, 1000)])

    core, _ = native_stages(output, inputs, ("source_scan", "sample"), FAST_PROFILE, {}, workers=1,
                            coverage_status="partial", weights=None, root=None)
    return core


class CoverCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.profile = load_spatial_profile(FAST_PROFILE)

    def covers(self, name: str, sources: list[ListSource], **options) -> dict:
        ingest(Inputs(sources), self.root / name / "rows")
        return build_covers(sources, self.root / name / "rows/rows.parquet", self.root / name / "covers",
                            self.profile, "prefix", **options)


class Covers(CoverCase):
    def test_units_hold_the_kernel_output_per_attribute_code(self):
        counts = self.covers("a", world())
        self.assertEqual((counts["units"], counts["units_computed"], counts["units_reused"]), (3, 3, 0))
        index = {entry.unit_id: entry for entry in read_index(self.root / "a/covers")}
        cells, codes = read_unit(self.root / "a/covers", index["iucn_sis:7"])
        expected = set()
        for presence, geometry in ((1, box(12.4, 55.6, 12.7, 55.8)), (4, box(12.6, 55.7, 12.9, 55.9))):
            code = int(attribute_codes(POLYGON, *(np.array([value], dtype=np.int16) for value in (presence, 1, 1)))[0])
            expected |= {(int(cell), code) for cell in exact_intersecting_cells_native(geometry, self.profile).cells}
        polygons = code_routes(codes) == POLYGON
        self.assertEqual(set(zip(cells[polygons].tolist(), codes[polygons].tolist(), strict=True)), expected)
        self.assertEqual(int((~polygons).sum()), 1)
        rows = list(zip(cells.tolist(), codes.tolist(), strict=True))
        self.assertEqual(rows, sorted(set(rows)))
        # The duplicate point of species 9 is one row of its unit.
        cells, codes = read_unit(self.root / "a/covers", index["iucn_sis:9"])
        self.assertEqual(int((code_routes(codes) == POINT).sum()), 1)
        audit = [row for path in (self.root / "a/covers/packs").glob("*.audit.parquet")
                 for row in pq.read_table(path).to_pylist()]
        self.assertEqual(len(audit), 8)

    def test_units_larger_than_one_row_group_read_back_whole(self):
        clean = self.covers("a", world())
        split = self.covers("b", world(), group_rows=7)
        self.assertEqual(split["units_hash"], clean["units_hash"])
        self.assertGreater(max(entry.row_groups for entry in read_index(self.root / "b/covers")), 1)
        for name in ("a", "b"):
            assemble_matrix(self.root / name / "covers", None, self.root / name / "matrix")
        self.assertEqual(entries(self.root / "a/matrix"), entries(self.root / "b/matrix"))

    def test_spilled_partial_units_give_the_same_covers(self):
        # Species 7 and 8 span points, two batches and interleaved rows, so they are open across spills.
        clean = self.covers("a", world())
        spilled = self.covers("b", world(), spill_bytes=0)
        self.assertEqual(clean["spilled_rows"], 0)
        self.assertGreater(spilled["spilled_rows"], 0)
        self.assertEqual(spilled["units_hash"], clean["units_hash"])
        self.assertEqual(sorted(path.name for path in self.root.joinpath("b").iterdir()), ["covers", "rows"])

    def test_a_changed_species_is_the_only_unit_recomputed(self):
        first = self.covers("a", world())
        changed = self.covers("b", world(shift=0.05), priors=(self.root / "a/covers",))
        self.assertEqual((changed["units_computed"], changed["units_reused"]), (1, 2))
        clean = self.covers("c", world(shift=0.05))
        self.assertEqual(clean["units_computed"], 3)
        self.assertEqual(changed["units_hash"], clean["units_hash"])
        self.assertNotEqual(changed["units_hash"], first["units_hash"])
        for unit_id in ("iucn_sis:7", "iucn_sis:8", "iucn_sis:9"):
            read = [{entry.unit_id: entry for entry in read_index(self.root / name / "covers")}[unit_id]
                    for name in ("b", "c")]
            for left, right in zip(read_unit(self.root / "b/covers", read[0]),
                                   read_unit(self.root / "c/covers", read[1]), strict=True):
                self.assertTrue(np.array_equal(left, right))

    def test_row_order_and_batching_do_not_change_unit_inputs(self):
        ingest(Inputs(world()), self.root / "a")
        reordered = world()
        reordered[1].rows.reverse()
        reordered[1].batch = 5
        ingest(Inputs(reordered), self.root / "b")
        self.assertEqual(unit_inputs(pq.read_table(self.root / "a/rows.parquet")),
                         unit_inputs(pq.read_table(self.root / "b/rows.parquet")))

    def test_a_stopped_build_resumes_to_the_same_hash(self):
        clean = self.covers("clean", world())
        real, calls = spatial_sources._polyfill_wkb, []

        def failing(payload):
            calls.append(1)
            if len(calls) == 4:
                return spatial_sources.GeometryWorkerFailure("stopped", 0.0)
            return real(payload)

        with patch.object(spatial_sources, "_polyfill_wkb", failing), self.assertRaises(ValueError):
            self.covers("stopped", world(), flush_units=1)
        finished = len(read_index(self.root / "stopped/covers"))
        self.assertGreater(finished, 0)
        resumed = self.covers("stopped", world(), flush_units=1)
        self.assertEqual(resumed["units_reused"], finished)
        self.assertEqual(resumed["units_hash"], clean["units_hash"])

    def test_a_source_that_changed_after_ingest_is_refused(self):
        ingest(Inputs(world()), self.root / "a")
        with self.assertRaises(ValueError):
            build_covers(world(shift=0.01), self.root / "a/rows.parquet", self.root / "covers", self.profile, "prefix")

    def test_the_matrix_is_the_union_of_covers_with_route_bits(self):
        self.covers("a", world())
        counts = assemble_matrix(self.root / "a/covers", None, self.root / "matrix")
        expected: dict[tuple[int, int], int] = {}
        for source in world():
            for species, _, geometry in source.rows:
                if source.kind == "polygon":
                    cells = exact_intersecting_cells_native(geometry, self.profile).cells.tolist()
                else:
                    index = {entry.unit_id: entry for entry in read_index(self.root / "a/covers")}
                    unit_cells, codes = read_unit(self.root / "a/covers", index[f"iucn_sis:{species}"])
                    cells = unit_cells[code_routes(codes) == POINT].tolist()
                bit = POLYGON if source.kind == "polygon" else POINT
                for cell in cells:
                    expected[(cell, species)] = expected.get((cell, species), 0) | bit
        self.assertEqual(entries(self.root / "matrix"), {(cell, species, bits) for (cell, species), bits in expected.items()})
        self.assertEqual(counts["nonzeros"], len(expected))
        self.assertGreaterEqual(counts["partitions"], 2)
        for workers in (1, 2):
            again = assemble_matrix(self.root / "a/covers", None, self.root / f"matrix{workers}", workers=workers)
            self.assertEqual(again["units_hash"], counts["units_hash"])

    def test_gates_compare_with_the_list_built_matrix_and_with_pairs(self):
        import pyarrow as pa

        from ark_pipeline.graph.gate import compare_matrices, compare_pairs
        from ark_pipeline.matrix.build import build_matrix
        from tests.test_matrix import write_generation

        self.covers("a", world())
        assemble_matrix(self.root / "a/covers", None, self.root / "matrix")
        memberships: dict[int, dict[int, int]] = {}
        for cell, species, bits in entries(self.root / "matrix"):
            memberships.setdefault(cell, {})[species] = bits
        build_matrix(write_generation(self.root / "lists", memberships), self.root / "from-lists")
        self.assertTrue(compare_matrices(self.root / "from-lists", self.root / "matrix")["passed"])
        pairs = sorted((cell, species) for cell, members in memberships.items() for species in members)
        table = pa.table({"h3_index": pa.array([cell for cell, _ in pairs] * 2, pa.uint64()),
                          "iucn_sis_id": pa.array([species for _, species in pairs] * 2, pa.int64())})
        pq.write_table(table, self.root / "pairs.parquet")
        self.assertTrue(compare_pairs(self.root / "pairs.parquet", self.root / "matrix")["passed"])
        cell = next(iter(memberships))
        memberships[cell][12345] = 1
        build_matrix(write_generation(self.root / "lists2", memberships), self.root / "changed")
        result = compare_matrices(self.root / "changed", self.root / "matrix")
        self.assertFalse(result["passed"])
        self.assertIn("species", result["different"])
        pq.write_table(table.slice(0, len(pairs) - 1), self.root / "fewer.parquet")
        self.assertEqual(compare_pairs(self.root / "fewer.parquet", self.root / "matrix")["only_in_matrix"], 1)

    def test_fixture_stages_build_once_and_reuse_units_when_the_stage_reruns(self):
        import json

        import pyarrow as pa

        from ark_pipeline.graph.executor import Build, ExternalInput
        from ark_pipeline.graph.records import LocalStore

        output = self.root / "run"
        output.mkdir()
        polygons = [(index + 1, species, geometry) for index, (species, _, geometry) in enumerate(world()[1].rows)]
        sample = self.root / "sample.parquet"
        pq.write_table(pa.table({
            "sample_id": [row[0] for row in polygons], "logical_name": ["a.zip"] * len(polygons),
            "source_layer": ["layer"] * len(polygons), "source_row": list(range(len(polygons))),
            "iucn_sis_id": [row[1] for row in polygons], "presence": [1] * len(polygons),
            "origin": [1] * len(polygons), "seasonal": [1] * len(polygons),
            "geometry_wkb": [shapely.to_wkb(row[2]) for row in polygons]}), sample)
        selection = {"path": str(sample), "rows": [{"sample_id": row[0]} for row in polygons[:-1]]}
        (output / "selection.json").write_text(json.dumps(selection))
        settings = {"profile": spatial_payload(FAST_PROFILE)}

        def build(sample_hash: str = "a" * 64, **changed):
            tree = {"profile": {**settings["profile"], **changed}}
            return Build(cover_stages(output), root=output, store=LocalStore(self.root / "store"),
                         name="fixture", settings=tree,
                         external={"source_scan": ExternalInput("s" * 64), "sample": ExternalInput(sample_hash)})

        manifest = build().run()
        self.assertEqual(manifest["status"], "complete")
        records = {record["stage"]: record for record in manifest["records"]}
        self.assertEqual(records["cover_rows"]["counts"]["rows"], 4)
        self.assertEqual(records["covers"]["counts"]["units_computed"], 3)
        self.assertNotIn("units_hash", records["covers"]["counts"])   # it is the record's content hash
        self.assertEqual(records["matrix"]["counts"]["species"], 3)
        self.assertEqual({item["state"] for item in build().status()}, {"current"})
        # The row policy is not a cover setting; a kernel setting is.
        # Every fixture row has presence 1: the rows rerun to the same content and the covers are kept.
        policy = {record["stage"]: record for record in
                  build(row_policy={**settings["profile"]["row_policy"], "presence": [1]}).run()["records"]}
        self.assertNotEqual(policy["cover_rows"]["key"], records["cover_rows"]["key"])
        self.assertEqual(policy["cover_rows"]["content_hash"], records["cover_rows"]["content_hash"])
        self.assertEqual(policy["covers"]["key"], records["covers"]["key"])
        kernel = build(algorithm={**settings["profile"]["algorithm"], "decision_simplification_degrees": 0.02})
        self.assertNotEqual({item["stage"]: item["state"] for item in kernel.status()}["covers"], "current")
        # A stage rerun over unchanged rows computes no unit: its own index is the cache.
        again = {record["stage"]: record for record in build("b" * 64).run()["records"]}
        self.assertEqual(again["covers"]["counts"]["units_computed"], 0)
        self.assertEqual(again["covers"]["content_hash"], records["covers"]["content_hash"])
        self.assertEqual(again["matrix"]["content_hash"], records["matrix"]["content_hash"])

    def test_a_new_build_root_reuses_units_of_the_retained_build(self):
        """An update on another machine fetches the retained covers and computes only changed units."""
        import json

        import pyarrow as pa

        from ark_pipeline.graph.executor import Build, ExternalInput
        from ark_pipeline.graph.records import LocalStore

        polygons = [(index + 1, species, geometry) for index, (species, _, geometry) in enumerate(world()[1].rows)]
        sample = self.root / "sample.parquet"
        pq.write_table(pa.table({
            "sample_id": [row[0] for row in polygons], "logical_name": ["a.zip"] * len(polygons),
            "source_layer": ["layer"] * len(polygons), "source_row": list(range(len(polygons))),
            "iucn_sis_id": [row[1] for row in polygons], "presence": [1] * len(polygons),
            "origin": [1] * len(polygons), "seasonal": [1] * len(polygons),
            "geometry_wkb": [shapely.to_wkb(row[2]) for row in polygons]}), sample)
        settings = {"profile": spatial_payload(FAST_PROFILE)}

        def build(name: str, store: str, selected: list, sample_hash: str) -> dict:
            output = self.root / name
            output.mkdir()
            (output / "selection.json").write_text(json.dumps(
                {"path": str(sample), "rows": [{"sample_id": row[0]} for row in selected]}))
            manifest = Build(cover_stages(output), root=output, store=LocalStore(self.root / store),
                             name="fixture", settings=settings,
                             external={"source_scan": ExternalInput("s" * 64), "sample": ExternalInput(sample_hash)}).run()
            self.assertFalse((output / "priors").exists())
            return {record["stage"]: record for record in manifest["records"]}["covers"]

        build("first", "store", polygons[:-1], "a" * 64)
        # Species 8 gains its second range; 7 and 9 are unchanged.
        update = build("second", "store", polygons, "b" * 64)
        self.assertEqual((update["counts"]["units_computed"], update["counts"]["units_reused"]), (1, 2))
        span = update["profile"]["children"][0]["children"][0]
        self.assertEqual((span["name"], span["linked"], span["missing"]), ("materialize priors", 0, 0))
        self.assertGreater(span["fetched"], 0)
        clean = build("clean", "clean-store", polygons, "b" * 64)
        self.assertEqual(clean["counts"]["units_computed"], 3)
        self.assertEqual(update["content_hash"], clean["content_hash"])

    def test_assembly_reuses_finished_partitions(self):
        self.covers("a", world())
        first = assemble_matrix(self.root / "a/covers", None, self.root / "matrix", prefix="p")
        with patch("ark_pipeline.covers.assemble._spill_pack") as spill:
            again = assemble_matrix(self.root / "a/covers", None, self.root / "matrix", prefix="p")
            spill.assert_not_called()
        self.assertEqual(again["units_hash"], first["units_hash"])
        victim = next((self.root / "matrix/res7").glob("base_*.parquet"))
        victim.unlink()
        repaired = assemble_matrix(self.root / "a/covers", None, self.root / "matrix", prefix="p")
        self.assertEqual(repaired["units_hash"], first["units_hash"])
        self.assertTrue(victim.is_file())


class SortedUnique(unittest.TestCase):
    def test_packed_order_equals_cell_then_code_order(self):
        import h3

        rng = np.random.default_rng(3)
        for resolution in (0, 3, 7, 10, 11):
            cells = np.array([int(h3.latlng_to_cell(lat, lng, resolution), 16) for lat, lng in
                              zip(rng.uniform(-89, 89, 400), rng.uniform(-180, 180, 400))], dtype=np.uint64)
            for codes in (np.full(len(cells), 7, np.uint32),
                          rng.choice(np.array([1 << 24 | 0xFFFFFF, 3, 0x01020304], np.uint32), len(cells))):
                pick = rng.integers(0, len(cells), 900)  # duplicates and shuffled order
                c, k = cells[pick], codes[pick]
                order = np.lexsort((k, c))
                pairs = sorted(set(zip(c[order].tolist(), k[order].tolist())))
                got = _sorted_unique(c, k, resolution)
                self.assertEqual(list(zip(got[0].tolist(), got[1].tolist())), pairs, resolution)
                self.assertEqual((got[0].dtype, got[1].dtype), (np.uint64, np.uint32))
            ascending = np.unique(cells)
            same = _sorted_unique(ascending, np.full(len(ascending), 5, np.uint32), resolution)
            self.assertIs(same[0], ascending)  # one sorted piece is passed through
        empty = _sorted_unique(np.empty(0, np.uint64), np.empty(0, np.uint32), 7)
        self.assertEqual([len(part) for part in empty], [0, 0])


class RegisteredSources(CoverCase):
    """Registered archives through the production readers, against the kernel on each winning geometry."""

    def test_mixed_sources_give_kernel_memberships_and_routes(self):
        from tests.spatial_fixtures import mixed_source_pack, native_generation

        mixed_source_pack(self.root)
        result = native_generation(self.root, self.root / "out", self.profile)
        point = h3.str_to_int(h3.latlng_to_cell(55.6761, 12.5683, 7))
        kernel = {
            101: exact_intersecting_cells_native(box(12.5680, 55.6760, 12.5682, 55.6762), self.profile).cells,
            204: exact_intersecting_cells_native(box(12.56, 55.67, 12.57, 55.68), self.profile).cells}
        expected = {(int(cell), 101, POLYGON) for cell in kernel[101]}
        expected |= {(point, 201, POINT)}
        expected |= {(int(cell), 204, SOURCE_BITS["hydrobasin"]) for cell in kernel[204]}
        self.assertEqual(entries(result["matrix_root"]), expected)
        # A second build over the same sources computes nothing.
        again = build_covers(production_inputs(self.root, self.profile).sources,
                             self.root / "out/cover-rows/rows.parquet", self.root / "out/covers", self.profile,
                             "fixture")
        self.assertEqual(again["units_computed"], 0)

    def test_basins_resolve_lakes_islands_and_missing_geometry(self):
        import geopandas as gpd
        import pyarrow as pa
        import pyogrio

        from ark_pipeline.covers.rows import RELATION_SCHEMA, BasinGeometries, missing_relationships
        from ark_pipeline.runtime.provenance import sha256

        root, records = self.root, []
        basin, elsewhere = box(12.56, 55.67, 12.57, 55.68), box(0, 0, .01, .01)
        # A shared ID with different geometry: the lake layer must win.
        fixtures = [
            ("hybas_af_lev01-12_v1c.zip", "hybas_af_lev08_v1c", "HYBAS_ID",
             [1080000010, 1080000020], [elsewhere, basin], "hydrobasins"),
            ("hybas_lake_af_lev01-12_v1c.zip", "hybas_lake_af_lev08_v1c", "HYBAS_ID",
             [1080000010, 1089000011], [basin] * 2, "hydrobasins"),
            ("HydroBASINS_level08_w_attributes_2023_08.zip", "HydroBASINS_level08_w_attributes_2023_08", "hybas_id",
             [100000000], [basin], "hydrobasins-iucn-islands"),
        ]
        for name, layer, column, ids, geometries, source in fixtures:
            folder = root / layer
            folder.mkdir()
            pyogrio.write_dataframe(gpd.GeoDataFrame({column: ids, "geometry": geometries}, crs="EPSG:4326"),
                                    folder / f"{layer}.shp")
            with zipfile.ZipFile(root / name, "w") as archive:
                for member in folder.iterdir():
                    archive.write(member, member.name)
            records.append({"logical_name": name, "resolved_path": root / name, "release": "v1c",
                            "source_id": source, "bytes": (root / name).stat().st_size, "sha256": sha256(root / name)})
        ids = [1080000010, 1080000020, 1089000011, 100000000, 100000099]
        species = [1, 1, 1, 1, 99]
        ones = pa.array([1] * len(ids), pa.int16())
        relations = pa.table({"source_archive": ["fixture"] * len(ids), "hybas_id": ids, "iucn_sis_id": species,
                              "presence": ones, "origin": ones, "seasonal": ones}, schema=RELATION_SCHEMA)
        with self.assertRaisesRegex(ValueError, "100000099.*Reconcile inputs"):
            BasinGeometries(records, ids, self.profile)

        partial = load_spatial_profile(REPOSITORY_ROOT / "config/profiles/richness-v3-fast-partial-basins.toml")
        basins = BasinGeometries(records, ids, partial)
        self.assertEqual(basins.missing, [100000099])
        missing = missing_relationships(relations, basins.missing)
        self.assertEqual(missing.to_pylist(), [{"source_archive": "fixture", "hybas_id": 100000099,
                                                "iucn_sis_id": 99, "reason": "missing_geometry"}])
        inputs = Inputs([basins], relations, missing)
        ingest(inputs, root / "rows")
        build_covers(inputs.sources, root / "rows/rows.parquet", root / "covers", partial, "prefix")
        # Every resolved basin, the lake-won 1080000010 included, covers the shared box.
        cells = set(exact_intersecting_cells_native(basin, partial).cells.tolist())
        found = {int(entry.unit_id.split(":")[1]): set(read_unit(root / "covers", entry)[0].tolist())
                 for entry in read_index(root / "covers")}
        self.assertEqual(found, {hybas_id: cells for hybas_id in ids[:-1]})
        assemble_matrix(root / "covers", root / "rows/basin_species.parquet", root / "matrix")
        self.assertEqual(entries(root / "matrix"), {(cell, 1, SOURCE_BITS["hydrobasin"]) for cell in cells})

    def test_null_attributes_have_their_own_code(self):
        absent = np.array([NULL], dtype=np.int16)
        self.assertEqual(int(attribute_codes(4, absent, absent, absent)[0]), (4 << 24) | 0xFFFFFF)


if __name__ == "__main__":
    unittest.main()
