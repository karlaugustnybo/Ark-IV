from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import duckdb
import h3
import pyarrow as pa
import pyarrow.ipc as ipc
import pyarrow.parquet as pq

from ark_pipeline.graph.content import (
    PMTiles,
    compare_arrow,
    compare_duckdb,
    compare_pmtiles,
    decode_mvt,
    tile_zoom,
)
from ark_pipeline.graph.gate import compare_outputs

CELLS = sorted(h3.grid_disk(h3.latlng_to_cell(55.7, 12.6, 3), 2))


def features(order: list[int], richness: dict[str, int] | None = None) -> list[dict]:
    """Coarse-layer-like H3 features (the tippecanoe JSON our tile stream writes)."""
    found = []
    for index in order:
        cell = CELLS[index]
        ring = [[lon, lat] for lat, lon in h3.cell_to_boundary(cell)]
        found.append({"type": "Feature", "tippecanoe": {"layer": "res3", "minzoom": 0, "maxzoom": 4},
                      "properties": {"h3_index": cell, "resolution": 3, "admin0": "DNK|SWE",
                                     "all_richness": (richness or {}).get(cell, index + 1)},
                      "geometry": {"type": "Polygon", "coordinates": [ring + ring[:1]]}})
    return found


@unittest.skipUnless(shutil.which("tippecanoe"), "tippecanoe is required to build fixture archives")
class PMTilesContentTests(unittest.TestCase):
    def build(self, root: Path, name: str, items: list[dict]) -> Path:
        source, target = root / f"{name}.geojsonl", root / name / "priorities.pmtiles"
        target.parent.mkdir()
        source.write_text("".join(json.dumps(item) + "\n" for item in items))
        subprocess.run(["tippecanoe", "--force", "--quiet", "--output", str(target), "--minimum-zoom", "0",
                        "--maximum-zoom", "4", "--no-feature-limit", "--no-tile-size-limit",
                        "--preserve-input-order", str(source)], check=True, capture_output=True)
        return target

    def test_feature_order_and_paths_do_not_matter_but_values_and_features_do(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            forward = self.build(root, "forward", features(list(range(len(CELLS)))))
            backward = self.build(root, "backward", features(list(reversed(range(len(CELLS))))))
            self.assertNotEqual(forward.read_bytes(), backward.read_bytes())
            same = compare_pmtiles(forward, backward)
            self.assertEqual(same["result"], "identical-tiles", same)
            self.assertGreater(same["tiles"], 4)
            self.assertLess(same["byte_identical_tiles"], same["tiles"])  # the decoder did the work

            changed = self.build(root, "changed", features(list(range(len(CELLS))), {CELLS[0]: 999}))
            result = compare_pmtiles(forward, changed)
            self.assertEqual(result["result"], "different")
            self.assertTrue(all(item["problem"] == "content" for item in result["examples"]))
            self.assertEqual({item["zoom"] for item in result["examples"]} & set(range(5)),
                             {item["zoom"] for item in result["examples"]})

            dropped = self.build(root, "dropped", features(list(range(1, len(CELLS)))))
            self.assertEqual(compare_pmtiles(forward, dropped)["result"], "different")

    def test_decoder_reads_layer_properties_and_ids_in_order(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = PMTiles(self.build(Path(directory), "a", features(list(range(len(CELLS))))))
            tile_ids = [tile_id for tile_id, _ in archive.tiles()]
            self.assertEqual(tile_ids, sorted(tile_ids))
            self.assertEqual(tile_zoom(tile_ids[0]), 0)
            self.assertEqual(tile_zoom(tile_ids[-1]), 4)
            layers = decode_mvt(dict(archive.tiles())[0])
            self.assertEqual(set(layers), {"res3"})
            properties = [dict(feature[2]) for feature in layers["res3"][1].elements()]
            self.assertEqual({p["h3_index"] for p in properties}, {("string", cell) for cell in CELLS})
            self.assertEqual({p["all_richness"][0] for p in properties}, {"int"})


class TableContentTests(unittest.TestCase):
    def database(self, path: Path, rows: list[tuple], extra_table: bool = False) -> Path:
        with duckdb.connect(str(path)) as connection:
            connection.execute("CREATE TABLE cells (h3_index VARCHAR, richness INTEGER)")
            connection.executemany("INSERT INTO cells VALUES (?, ?)", rows)
            if extra_table:
                connection.execute("CREATE TABLE notes (text VARCHAR)")
        return path

    def test_duckdb_rows_compare_as_multisets_per_table(self):
        rows = [("a", 1), ("b", 2), ("b", 2), ("c", 3)]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = self.database(root / "first.duckdb", rows)
            reordered = self.database(root / "reordered.duckdb", list(reversed(rows)))
            self.assertEqual(compare_duckdb(first, reordered)["result"], "identical-tables")
            fewer = self.database(root / "fewer.duckdb", rows[:-2] + rows[-1:])  # one duplicate dropped
            self.assertEqual(compare_duckdb(first, fewer), {"result": "different", "tables": 1,
                                                            "unmatched_rows": {"main.cells": 1},
                                                            "differing_columns": {"main.cells": ["h3_index", "richness"]}})
            extra = self.database(root / "extra.duckdb", rows, extra_table=True)
            self.assertEqual(compare_duckdb(first, extra)["result"], "schema-differs")

    def test_arrow_rows_compare_as_multisets(self):
        table = pa.table({"h3_index": ["a", "b", "c"], "richness": [1, 2, 3]})
        with tempfile.TemporaryDirectory() as directory:
            paths = []
            for name, data in (("a", table), ("b", table.take([2, 0, 1])),
                               ("c", table.set_column(1, "richness", pa.array([1, 2, 4])))):
                path = Path(directory) / f"{name}.arrow"
                with ipc.new_file(str(path), data.schema) as writer:
                    writer.write_table(data)
                paths.append(path)
            self.assertEqual(compare_arrow(paths[0], paths[1])["result"], "identical-rows")
            self.assertEqual(compare_arrow(paths[0], paths[2])["result"], "different")

    def test_gate_passes_content_equal_database_and_lists_its_details(self):
        with tempfile.TemporaryDirectory() as directory:
            before, after = Path(directory) / "before", Path(directory) / "after"
            before.mkdir(), after.mkdir()
            self.database(before / "build.duckdb", [("a", 1), ("b", 2)])
            self.database(after / "build.duckdb", [("b", 2), ("a", 1)])
            with duckdb.connect(str(after / "build.duckdb")) as connection:
                connection.execute("CREATE TABLE scratch AS SELECT 1 AS x")
                connection.execute("DROP TABLE scratch")  # same content, different file history
            self.assertNotEqual((before / "build.duckdb").read_bytes(), (after / "build.duckdb").read_bytes())
            result = compare_outputs(before, after, {"coarse_cache": (("build.duckdb",), ())})
            self.assertTrue(result["passed"], result)
            stage = result["stages"]["coarse_cache"]
            self.assertEqual(stage["not_byte_identical"], {"build.duckdb": "identical-tables"})
            self.assertEqual(stage["content"]["build.duckdb"]["tables"], 1)

    def test_gate_allows_added_columns_and_names_differing_ones(self):
        with tempfile.TemporaryDirectory() as directory:
            before, after = Path(directory) / "before", Path(directory) / "after"
            before.mkdir(), after.mkdir()
            for root, path in ((before, "/a/config.json"), (after, "/b/config.json")):
                self.database(root / "build.duckdb", [("a", 1), ("b", 2)])
                with duckdb.connect(str(root / "build.duckdb")) as connection:
                    connection.execute(f"ALTER TABLE cells ADD COLUMN provenance VARCHAR DEFAULT '{path}'")
                    if root is after:
                        connection.execute("ALTER TABLE cells ADD COLUMN state VARCHAR DEFAULT 'true'")
                        connection.execute("UPDATE cells SET richness = 3 WHERE h3_index = 'b'")
            declarations = {"coarse_cache": (("build.duckdb",), ())}
            self.assertEqual(compare_outputs(before, after, declarations)["stages"]["coarse_cache"]
                             ["not_byte_identical"], {"build.duckdb": "schema-differs"})
            details = compare_outputs(before, after, declarations, allow_added=True,
                                      ignore=("provenance",))["stages"]["coarse_cache"]["content"]["build.duckdb"]
            self.assertEqual(details["added_columns"], {"main.cells": ["state"]})
            self.assertEqual(details["differing_columns"], {"main.cells": ["richness"]})

            table = pa.table({"h3_index": ["a", "b"], "richness": [1, 2], "provenance": ["/a", "/a"]})
            pq.write_table(table, before / "species.parquet")
            pq.write_table(table.set_column(2, "provenance", pa.array(["/b", "/b"])), after / "species.parquet")
            stage = compare_outputs(before, after, {"metadata": (("species.parquet",), ())})["stages"]["metadata"]
            self.assertEqual(stage["differing_columns"], {"species.parquet": ["provenance"]})
            self.assertTrue(compare_outputs(before, after, {"metadata": (("species.parquet",), ())},
                                            ignore=("provenance",))["passed"])


if __name__ == "__main__":
    unittest.main()
