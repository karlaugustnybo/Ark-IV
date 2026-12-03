"""The incidence matrix against a plain-Python reference and today's SQL builder."""

from __future__ import annotations

import json
import random
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path

import duckdb
import h3
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from shapely.geometry import box, mapping

from ark_pipeline.aggregation.pairs import LIST_SCHEMA
from ark_pipeline.aggregation.species_lists import SUPPORT_SCHEMA
from ark_pipeline.builders.spatial_analytics import build_jurisdictions, build_spatial_analytics
from ark_pipeline.graph.gate import compare_parquet
from ark_pipeline.graph.identity import file_listing
from ark_pipeline.matrix import analytics, ops
from ark_pipeline.matrix import cells as h3bits
from ark_pipeline.matrix.build import build_matrix, derive_res3
from ark_pipeline.matrix.incidence import (
    block_from_entries,
    iter_blocks,
    partition_base,
    read_dimension,
)
from ark_pipeline.matrix.zones import build_zones

Memberships = dict[int, dict[int, int]]  # cell -> species -> support bits


def write_generation(root: Path, memberships: Memberships, *, support: bool = True) -> Path:
    """A serving-list generation: lists and source support per base cell."""
    by_base: dict[int, list[int]] = defaultdict(list)
    for cell in sorted(memberships):
        by_base[(cell >> 45) & 127].append(cell)
    for base, cells in by_base.items():
        lists = root / "res7_merged_parts" / f"base_{base}.parquet"
        lists.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.table([pa.array(cells, pa.uint64()),
                                 pa.array([sorted(memberships[cell]) for cell in cells], LIST_SCHEMA.field(1).type)],
                                schema=LIST_SCHEMA), lists, row_group_size=3)
        if support:
            rows = [(cell, species, bits) for cell in cells for species, bits in sorted(memberships[cell].items())]
            target = root / "source_support" / f"base_{base}.parquet"
            target.parent.mkdir(parents=True, exist_ok=True)
            pq.write_table(pa.table([pa.array(column, field.type) for column, field in
                                     zip(zip(*rows, strict=True), SUPPORT_SCHEMA, strict=True)],
                                    schema=SUPPORT_SCHEMA), target, row_group_size=5)
    return root


def random_world(seed: int) -> Memberships:
    generator = random.Random(seed)
    # Several base cells, the antimeridian and a pole, so partitions and units vary.
    centres = [(55, 12), (0, 179.99), (-34, 18), (89.9, 0), (10, -70)]
    world: Memberships = {}
    for latitude, longitude in centres[: generator.randint(2, len(centres))]:
        for cell in h3.grid_disk(h3.latlng_to_cell(latitude, longitude, 7), generator.randint(1, 9)):
            if generator.random() < 0.8:
                species = generator.sample(range(1, 40), generator.randint(0, 6))
                world[int(cell, 16)] = {item * 7: generator.choice([1, 2, 4, 3, 6]) for item in species}
    return world


def boundaries(root: Path) -> dict[str, Path]:
    shapes = {"admin0": [("dk", box(8, 53, 14, 58)), ("se", box(11, 54, 20, 60)), ("za", box(15, -36, 22, -30))],
              "eez": [("east", box(179, -3, 180, 3)), ("west", box(-180, -3, -179, 3)), ("ve", box(-75, 5, -65, 15))]}
    paths = {}
    for framework, features in shapes.items():
        paths[framework] = root / f"{framework}.geojson"
        paths[framework].write_text(json.dumps({"type": "FeatureCollection", "features": [
            {"type": "Feature", "properties": {"code": code, "name": code}, "geometry": mapping(geometry)}
            for code, geometry in features]}))
    return paths


def species_tables(root: Path, world: Memberships, seed: int) -> tuple[Path, Path]:
    generator = random.Random(seed)
    ids = sorted({species for members in world.values() for species in members})
    categories = ["Critically Endangered", "Endangered", "Vulnerable", "Near Threatened", "Data Deficient",
                  "Least Concern", "Extinct", None]
    rows = [{"gbif_accepted_id": str(species), "redlist_category": generator.choice(categories),
             "goat_data_deficient": generator.choice([True, False, False]),
             "family_has_dna": generator.choice([True, False, None]),
             "genus_has_dna": generator.choice([True, False, None]),
             "has_dna_species_level": generator.choice([True, False, None])} for species in ids[:-2]]
    rows.append({**rows[0], "gbif_accepted_id": "not-an-id"})
    systems = [{"gbif_accepted_id": row["gbif_accepted_id"], "system": system}
               for row in rows for system in generator.sample(["Terrestrial", "Freshwater", "Marine"],
                                                              generator.randint(0, 3))]
    pq.write_table(pa.Table.from_pylist(rows), root / "species.parquet")
    pq.write_table(pa.Table.from_pylist(systems, schema=pa.schema([("gbif_accepted_id", pa.string()),
                                                                    ("system", pa.string())])),
                   root / "species_systems.parquet")
    return root / "species.parquet", root / "species_systems.parquet"


class Reference:
    """Obviously correct, slow definitions over the raw memberships."""

    def __init__(self, world: Memberships):
        self.world = {cell: members for cell, members in world.items() if members}

    def species_cells(self) -> dict[int, set[int]]:
        result: dict[int, set[int]] = defaultdict(set)
        for cell, members in self.world.items():
            for species in members:
                result[species].add(cell)
        return result

    def coarse(self) -> dict[int, dict[int, int]]:
        result: dict[int, dict[int, int]] = defaultdict(dict)
        for cell, members in self.world.items():
            parent = int(h3.cell_to_parent(format(cell, "x"), 3), 16)
            for species, bits in members.items():
                result[parent][species] = result[parent].get(species, 0) | bits
        return result

    def scores(self, score: dict[int, float]) -> dict[int, float]:
        return {cell: sum(score.get(species, 0.0) for species in sorted(members))
                for cell, members in self.world.items()}


class MatrixCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def matrix(self, world: Memberships, name: str = "matrix", **options) -> tuple[Path, dict]:
        generation = write_generation(self.root / f"{name}-lists", world, support=options.pop("support", True))
        counts = build_matrix(generation, self.root / name, **options)
        return self.root / name, counts

    def loaded(self, matrix: Path) -> tuple[np.ndarray, list]:
        blocks = [block for path in sorted((matrix / "res7").glob("*.parquet")) for block in iter_blocks(path)]
        return read_dimension(matrix / "species.parquet"), blocks


class HandComputedWorld(MatrixCase):
    """Expected values below are written by hand, not produced by the code."""

    def test_two_coarse_cells_three_species(self):
        first = h3.latlng_to_cell(55, 12, 3)
        second = next(cell for cell in h3.grid_ring(first, 1) if h3.get_base_cell_number(cell) == h3.get_base_cell_number(first))
        a1, a2 = sorted(int(cell, 16) for cell in list(h3.cell_to_children(first, 7))[:2])
        b1 = int(next(iter(h3.cell_to_children(second, 7))), 16)
        # Species 10: polygon in a1 and a2. Species 20: point in a2 and b1. Species 30: basin in b1.
        world = {a1: {10: 1}, a2: {10: 1, 20: 2}, b1: {20: 2, 30: 4}}
        matrix, counts = self.matrix(world)
        self.assertEqual({key: counts[key] for key in ("species", "cells", "nonzeros")},
                         {"species": 3, "cells": 3, "nonzeros": 5})
        derived = derive_res3(matrix, self.root / "res3")
        # Species 10 is in two children of `first` and still counts once there.
        self.assertEqual(derived["nonzeros"], 4)
        lists = {row["h3_cell"]: row["species_ids"] for row in
                 pq.read_table(self.root / "res3/h3_res3_species_global_merged.parquet").to_pylist()}
        self.assertEqual(lists, {int(first, 16): [10, 20], int(second, 16): [20, 30]})
        weights = self.root / "weights.parquet"
        pq.write_table(pa.table({"iucn_sis_id": [10, 20], "weight": [1.0, 3.0]}), weights)
        analytics.build(matrix, self.root / "out", profile="p", membership_generation="m",
                        coverage_status="partial", weights=weights)
        ranges = {row["iucn_sis_id"]: row for row in pq.read_table(self.root / "out/species_ranges.parquet").to_pylist()}
        self.assertEqual({key: row["global_cell_count"] for key, row in ranges.items()}, {10: 2, 20: 2, 30: 1})
        self.assertEqual({key: row["point_only"] for key, row in ranges.items()}, {10: False, 20: True, 30: False})
        fine = {row["h3_index"]: row for row in pq.read_table(self.root / "out/range_rarity_res7.parquet").to_pylist()}
        # a1: 1/2. a2: 1/2 + 3/2. b1: 3/2, with species 30 unscored.
        self.assertEqual({cell: row["range_rarity"] for cell, row in fine.items()}, {a1: 0.5, a2: 2.0, b1: 1.5})
        self.assertEqual({cell: (row["scored_species"], row["unscored_species"]) for cell, row in fine.items()},
                         {a1: (1, 0), a2: (2, 0), b1: (1, 1)})
        coarse = {row["h3_index"]: row["range_rarity"] for row in
                  pq.read_table(self.root / "out/range_rarity_res3.parquet").to_pylist()}
        # Each scored species totals its weight: 1 + 3 = 2.5 + 1.5.
        self.assertEqual(coarse, {int(first, 16): 2.5, int(second, 16): 1.5})

    def test_unknown_support_leaves_point_only_unknown(self):
        cell = int(h3.latlng_to_cell(0, 0, 7), 16)
        matrix, _ = self.matrix({cell: {5: 2}}, support=False)
        analytics.build(matrix, self.root / "out", profile="p", membership_generation="m", coverage_status="unknown")
        self.assertIsNone(pq.read_table(self.root / "out/species_ranges.parquet").to_pylist()[0]["point_only"])


class BitArithmetic(unittest.TestCase):
    def test_parents_match_h3_including_pentagons_poles_and_the_antimeridian(self):
        cells = {h3.latlng_to_cell(latitude, longitude, 7) for latitude in (-90, -55, 0, 55, 90)
                 for longitude in (-180, -179.999, 0, 12, 179.999)} | set(h3.get_pentagons(7))
        values = np.array(sorted(int(cell, 16) for cell in cells), dtype=np.uint64)
        for target in (0, 2, 3, 7):
            expected = [int(h3.cell_to_parent(format(int(cell), "x"), target), 16) for cell in values]
            self.assertEqual(h3bits.parent(values, target).tolist(), expected)
            self.assertTrue(np.all(np.diff(h3bits.parent(values, target).astype(np.int64)) >= 0))
        self.assertEqual(h3bits.base_cell(values).tolist(),
                         [h3.get_base_cell_number(format(int(cell), "x")) for cell in values])
        self.assertTrue(np.all(h3bits.resolution(values) == 7))


class RandomizedAgainstReference(MatrixCase):
    def test_counts_unions_and_scores(self):
        for seed in range(12):
            world = random_world(seed)
            reference = Reference(world)
            matrix, counts = self.matrix(world, name=f"m{seed}")
            dimension, blocks = self.loaded(matrix)
            ranges = reference.species_cells()
            self.assertEqual(dimension.tolist(), sorted(ranges))
            self.assertEqual(counts["nonzeros"], sum(len(cells) for cells in ranges.values()))
            total = sum(ops.species_counts(block, len(dimension)) for block in blocks)
            self.assertEqual(dict(zip(dimension.tolist(), total.tolist(), strict=True)),
                             {species: len(cells) for species, cells in ranges.items()})
            # Resolution 3 is a union: never more than one entry per species and coarse cell.
            coarse = {}
            for block in blocks:
                reduced = ops.coarsen(block, 3)
                for row, cell in enumerate(reduced.cells.tolist()):
                    entries = slice(reduced.indptr[row], reduced.indptr[row + 1])
                    coarse[cell] = dict(zip(dimension[reduced.species[entries]].tolist(),
                                            reduced.support[entries].tolist(), strict=True))
            self.assertEqual(coarse, {cell: dict(sorted(members.items())) for cell, members in reference.coarse().items()})
            score = {species: 1 / (index + 1) for index, species in enumerate(dimension.tolist())}
            vector = np.array([score[species] for species in dimension.tolist()])
            actual = {cell: value for block in blocks
                      for cell, value in zip(block.cells.tolist(), ops.cell_scores(block, vector).tolist(), strict=True)}
            expected = reference.scores(score)
            self.assertEqual(set(actual), set(expected))
            for cell, value in expected.items():
                self.assertAlmostEqual(actual[cell], value, places=12)

    def test_union_routes_agree(self):
        world = random_world(7)
        matrix, _ = self.matrix(world)
        for path in sorted((matrix / "res7").glob("base_*.parquet")):
            for block in iter_blocks(path):
                for resolution in (3, 5):
                    dense, ordered = ops.coarsen(block, resolution), ops.coarsen(block, resolution, dense_limit=0)
                    for name in ("cells", "indptr", "species", "support"):
                        self.assertTrue(np.array_equal(getattr(dense, name), getattr(ordered, name)), name)

    def test_parent_slices_recompose_the_block(self):
        world = random_world(7)
        matrix, _ = self.matrix(world)
        weights = np.random.default_rng(7).random((len(read_dimension(matrix / "species.parquet")), 3))
        split = 0
        for path in sorted((matrix / "res7").glob("base_*.parquet")):
            for block in iter_blocks(path):
                slices = ops.parent_slices(block, 3)
                split += len(slices) > 1
                whole = ops.coarsen(block, 3)
                parts = [ops.coarsen(piece, 3) for piece in slices]
                self.assertTrue(np.array_equal(np.concatenate([part.cells for part in parts]), whole.cells))
                self.assertTrue(np.array_equal(np.concatenate([part.species for part in parts]), whole.species))
                self.assertTrue(np.array_equal(np.concatenate([part.support for part in parts]), whole.support))
                self.assertTrue(np.array_equal(np.concatenate([ops.cell_scores(piece, weights) for piece in slices]),
                                               ops.cell_scores(block, weights)))
        self.assertGreater(split, 0)

    def test_unsorted_or_duplicate_entries_are_rejected(self):
        cells = np.array([5, 5, 4], dtype=np.uint64)
        with self.assertRaises(ValueError):
            block_from_entries(cells, np.array([1, 2, 3], dtype=np.uint32), np.zeros(3, dtype=np.uint8))
        with self.assertRaises(ValueError):
            block_from_entries(np.array([5, 5], dtype=np.uint64), np.array([2, 2], dtype=np.uint32),
                               np.zeros(2, dtype=np.uint8))

    def test_support_must_match_the_lists(self):
        world = random_world(3)
        generation = write_generation(self.root / "lists", world)
        support = next((generation / "source_support").glob("*.parquet"))
        table = pq.read_table(support)
        pq.write_table(table.slice(0, len(table) - 1), support)
        with self.assertRaises(ValueError):
            build_matrix(generation, self.root / "matrix")


class AgainstTheSqlBuilder(MatrixCase):
    """Every file the SQL builder writes, compared row for row."""

    def test_all_outputs_equal(self):
        for seed in range(6):
            world = random_world(100 + seed)
            root = self.root / f"case{seed}"
            root.mkdir()
            generation = write_generation(root / "lists", world)
            catalogues = boundaries(root)
            species = species_tables(root, world, seed)
            ids = sorted({item for members in world.values() for item in members})
            weights, omissions = root / "weights.parquet", root / "omissions.parquet"
            pq.write_table(pa.table({"iucn_sis_id": ids[::2] + [999999],
                                     "weight": [float(index % 3) for index in range(len(ids[::2]))] + [1.0]}), weights)
            pq.write_table(pa.table({"iucn_sis_id": [ids[0], ids[0], ids[1], 424242],
                                     "hybas_id": [1, 2, 1, 7],
                                     "reason": ["missing_geometry", "missing_geometry", "other", "missing_geometry"]}),
                           omissions)
            fine = sorted((generation / "res7_merged_parts").glob("*.parquet"))
            support = sorted((generation / "source_support").glob("*.parquet"))
            with duckdb.connect() as connection:
                build_jurisdictions(connection, fine, catalogues, root / "jurisdictions.parquet")
                build_spatial_analytics(connection, fine, root / "sql", profile="p", membership_generation="m",
                                        coverage_status="partial", jurisdictions=root / "jurisdictions.parquet",
                                        weights=weights, omissions=omissions, support_paths=support, species=species)
            matrix = root / "matrix"
            build_matrix(generation, matrix)
            zones = build_zones(matrix, catalogues, root / "zones")
            analytics.build(matrix, root / "new", profile="p", membership_generation="m", coverage_status="partial",
                            zone_roots={name: root / "zones" / name for name in catalogues}, weights=weights,
                            omissions=omissions, species=species)
            # Resolution-7 rarity sums are written per partition; joined in base-cell
            # order they must be the SQL builder's file, row for row.
            partitions = sorted((root / "new/rarity_sums_res7").glob("base_*.parquet"), key=partition_base)
            pq.write_table(pa.concat_tables([pq.read_table(path) for path in partitions]),
                           root / "new/rarity_sums_res7.parquet")
            produced = sorted(path.name for path in (root / "sql").glob("*.parquet"))
            self.assertEqual(sorted(path.name for path in (root / "new").glob("*.parquet")), produced)
            self.assertEqual(len(produced), 7)
            for name in produced:
                self.assertIn(compare_parquet(root / "sql" / name, root / "new" / name, rtol=1e-12),
                              ("identical-rows", "within-tolerance"), f"seed {seed}: {name}")
                if name != "omitted_species.parquet":
                    self.assertEqual(self.exact_columns(root / "sql" / name), self.exact_columns(root / "new" / name),
                                     f"seed {seed}: {name} row order or exact columns")
            expected = {(row["h3_index"], row["framework"], row["code"])
                        for row in pq.read_table(root / "jurisdictions.parquet").to_pylist()}
            actual = set()
            for name in catalogues:
                codes = pq.read_table(root / "zones" / name / "zones.parquet").column("code").to_pylist()
                for path in (root / "zones" / name).glob("base_*.parquet"):
                    actual |= {(row["cell"], name, codes[row["zone"]]) for row in pq.read_table(path).to_pylist()}
            self.assertEqual(actual, expected)
            self.assertEqual(zones["memberships"], len(expected))
            derive_res3(matrix, root / "res3")
            with duckdb.connect() as connection:
                listed = connection.execute(f"""SELECT h3_index, list(DISTINCT iucn_sis_id ORDER BY iucn_sis_id) FROM (
                    SELECT {self.parent_sql()} AS h3_index, unnest(species_ids) AS iucn_sis_id
                    FROM read_parquet('{generation}/res7_merged_parts/*.parquet')) GROUP BY 1 ORDER BY 1""").fetchall()
            derived = pq.read_table(root / "res3/h3_res3_species_global_merged.parquet")
            self.assertEqual(list(zip(*derived.to_pydict().values(), strict=True)), listed)

    @staticmethod
    def floats(path: Path) -> list[str]:
        return [field.name for field in pq.read_schema(path) if pa.types.is_floating(field.type)]

    @classmethod
    def exact_columns(cls, path: Path) -> pa.Table:
        # DuckDB marks constant columns NOT NULL when it writes Parquet; the
        # Arrow writer does not. Nullability is a writer detail, not output.
        table = pq.read_table(path).drop_columns(cls.floats(path))
        return table.cast(pa.schema([field.with_nullable(True) for field in table.schema]))

    @staticmethod
    def parent_sql() -> str:
        from ark_pipeline.aggregation.pairs import RES3_PARENT_SQL

        return RES3_PARENT_SQL.replace("h3_index", "h3_cell")


class MetricsAgainstTheListReduction(MatrixCase):
    def test_metric_counts_are_exactly_equal(self):
        from ark_pipeline.aggregation.metrics import aggregate_species_lists
        from ark_pipeline.builders.fine_metrics import prepare_species
        from ark_pipeline.matrix.metrics import build_metrics

        for seed in range(4):
            world = {cell: members for cell, members in random_world(200 + seed).items() if members}
            root = self.root / f"metrics{seed}"
            root.mkdir()
            generation = write_generation(root / "lists", world)
            species = species_tables(root, world, seed)
            build_matrix(generation, root / "matrix")
            counts = build_metrics(root / "matrix", *species, root / "new", workers=1 + seed % 2)
            self.assertEqual(counts["cells"], len(world))
            self.assertEqual(counts["species_without_metadata"], 2)
            for part in sorted((generation / "res7_merged_parts").glob("*.parquet")):
                with duckdb.connect() as connection:
                    prepare_species(connection, *species)
                    aggregate_species_lists(connection, part, root / f"old-{part.name}")
                old, new = pq.read_table(root / f"old-{part.name}"), pq.read_table(root / "new" / part.name)
                self.assertEqual(old.schema, new.schema)
                self.assertTrue(old.equals(new), f"seed {seed}: {part.name}")
                self.assertGreater(sum(old.column("total_species__all").to_pylist()), 0)


class ListsFromTheMatrix(MatrixCase):
    """`A` -> serving lists -> `A` is the identity, and the lists are today's files."""

    def test_round_trip_and_consumer_contract(self):
        from ark_pipeline.aggregation.membership_contract import checked_memberships
        from ark_pipeline.matrix.lists import export_lists

        for seed in range(6):
            world = random_world(200 + seed)
            matrix, counts = self.matrix(world, name=f"m{seed}")
            generation = self.root / f"g{seed}"
            totals = export_lists(matrix, generation, profile_id="p", workers=1 + seed % 2)
            self.assertEqual(totals["res7_relationships"], counts["nonzeros"])
            # Cells without species exist only in the hand-written input, never in `A`.
            kept = {cell: members for cell, members in world.items() if members}
            fine = {}
            for path in (generation / "res7_merged_parts").glob("*.parquet"):
                table = pq.read_table(path)
                self.assertEqual(table.schema, LIST_SCHEMA)
                fine.update(zip(table.column(0).to_pylist(), table.column(1).to_pylist(), strict=True))
            self.assertEqual(fine, {cell: sorted(members) for cell, members in kept.items()})
            support = {(row["h3_index"], row["iucn_sis_id"]): row["source_support"]
                       for path in (generation / "source_support").glob("base_*.parquet")
                       for row in pq.read_table(path).to_pylist()}
            self.assertEqual(support, {(cell, species): bits for cell, members in kept.items()
                                       for species, bits in members.items()})
            derive_res3(matrix, self.root / f"r{seed}")
            self.assertEqual(compare_parquet(self.root / f"r{seed}" / "h3_res3_species_global_merged.parquet",
                                             generation / "h3_res3_species_global_merged.parquet"), "identical-rows")
            rebuilt = build_matrix(generation, self.root / f"again{seed}")
            self.assertEqual(rebuilt["units_hash"], counts["units_hash"])
            source, _, parts = checked_memberships(generation, "p")
            self.assertEqual(len(parts), len(list((matrix / "res7").glob("*.parquet"))))
            with self.assertRaises(ValueError):
                checked_memberships(generation, "other")


class Determinism(MatrixCase):
    def test_bytes_do_not_depend_on_workers_or_batch_size(self):
        world = random_world(42)
        catalogues = boundaries(self.root)
        species = species_tables(self.root, world, 1)
        generation = write_generation(self.root / "lists", world)
        listings = []
        # A one-byte budget runs every partition alone: the order of results must not change.
        for name, workers, memory in (("one", 1, None), ("two", 2, None), ("budgeted", 2, 1)):
            root = self.root / name
            counts = build_matrix(generation, root / "matrix", workers=workers, memory=memory)
            build_zones(root / "matrix", catalogues, root / "zones", workers=workers)
            derive_res3(root / "matrix", root / "res3", workers=workers)
            analytics.build(root / "matrix", root / "out", profile="p", membership_generation="m",
                            coverage_status="partial", species=species, workers=workers,
                            zone_roots={key: root / "zones" / key for key in catalogues})
            listings.append((counts["units_hash"], [item[1:] for item in file_listing(root, ["matrix", "zones", "res3", "out"])]))
        self.assertEqual(listings[0], listings[1])
        self.assertEqual(listings[0], listings[2])

    def test_killed_matrix_build_resumes_per_partition_to_the_same_hash(self):
        from unittest import mock

        from ark_pipeline.matrix import build as build_module

        world = random_world(0)
        generation = write_generation(self.root / "lists", world)
        clean = build_matrix(generation, self.root / "clean")
        self.assertGreater(clean["partitions"], 2)
        real, calls = build_module.build_partition, []

        def crashing(*arguments, **options):
            if len(calls) == 2:
                raise KeyboardInterrupt
            calls.append(arguments[4])
            return real(*arguments, **options)

        with mock.patch.object(build_module, "build_partition", crashing), self.assertRaises(KeyboardInterrupt):
            build_matrix(generation, self.root / "resumed", prefix="p")
        with mock.patch.object(build_module, "build_partition", side_effect=real) as counted:
            resumed = build_matrix(generation, self.root / "resumed", prefix="p")
        self.assertEqual(resumed["partitions_reused"], 2)
        self.assertEqual(counted.call_count, clean["partitions"] - 2)
        self.assertEqual(resumed["units_hash"], clean["units_hash"])
        self.assertEqual(build_matrix(generation, self.root / "resumed", prefix="p")["partitions_reused"],
                         clean["partitions"])
        # A different stage prefix (code, environment or settings) reuses nothing,
        # and a damaged partition is rebuilt.
        self.assertEqual(build_matrix(generation, self.root / "resumed", prefix="q")["partitions_reused"], 0)
        victim = next((self.root / "resumed/res7").glob("*.parquet"))
        victim.write_bytes(victim.read_bytes()[:-1] + b"x")
        repaired = build_matrix(generation, self.root / "resumed", prefix="q")
        self.assertEqual(repaired["partitions_reused"], clean["partitions"] - 1)
        self.assertEqual(repaired["units_hash"], clean["units_hash"])

    def test_unit_hash_ignores_batching_and_notices_content(self):
        from ark_pipeline.matrix.incidence import build_partition

        world = random_world(8)
        generation = write_generation(self.root / "lists", world)
        _, counts = self.root, build_matrix(generation, self.root / "matrix")
        dimension = read_dimension(self.root / "matrix/species.parquet")
        lists = sorted((generation / "res7_merged_parts").glob("*.parquet"))[0]
        base = int(lists.stem.removeprefix("base_"))
        support = generation / "source_support" / lists.name
        hashes = {build_partition(lists, support, dimension, self.root / f"p{size}.parquet", base, size)["unit_hash"]
                  for size in (1, 2, 1000)}
        self.assertEqual(hashes, {counts["unit_hashes"][f"base:{base}"]})
        without = build_partition(lists, None, dimension, self.root / "plain.parquet", base)["unit_hash"]
        self.assertNotIn(without, hashes)


if __name__ == "__main__":
    unittest.main()
