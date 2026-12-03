"""The occurrence matrix `G` and its concordance with `A`, against a plain-h3 reference."""

from __future__ import annotations

import math
import random
import tempfile
import unittest
from pathlib import Path

import duckdb
import h3
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from ark_pipeline.matrix.incidence import iter_blocks, read_dimension, write_dimension
from ark_pipeline.occurrences import footprint, gbif
from ark_pipeline.occurrences.concordance import SPECIES_COLUMNS, build_concordance
from ark_pipeline.occurrences.mapping import map_by_name
from ark_pipeline.occurrences.membership import OCCURRENCE, build_membership
from ark_pipeline.occurrences.presence import (
    INTRODUCED,
    PRECISE,
    RECORD,
    _write_partitions,
    build_presence,
)


def write_matrix(root: Path, entries: set[tuple[int, int]], dimension: np.ndarray,
                 support: dict[tuple[int, int], int] | None = None) -> None:
    rows = sorted(entries)
    write_dimension(root / "species.parquet", dimension)
    table = pa.table({"cell": pa.array([cell for cell, _ in rows], pa.uint64()),
                      "species": pa.array([species for _, species in rows], pa.uint32()),
                      "support": pa.array([(support or {}).get(row, RECORD) for row in rows], pa.uint8())})
    _write_partitions(pa.RecordBatchReader.from_batches(table.schema, table.to_batches(max_chunksize=7)), root / "res7")


def world(seed: int) -> tuple[set[tuple[int, int]], set[tuple[int, int]]]:
    """Ranges as disks around random centres; occurrences near, inside and far from them."""
    generator = random.Random(seed)
    a, g = set(), set()
    for species in range(6):
        centre = h3.latlng_to_cell(generator.uniform(-60, 70), generator.uniform(-179, 179), 7)
        disk = h3.grid_disk(centre, generator.randint(0, 4))
        a |= {(h3.str_to_int(cell), species) for cell in disk}
        nearby = sorted(h3.grid_disk(centre, 30))
        for _ in range(25):
            draw = generator.random()
            cell = (generator.choice(sorted(disk)) if draw < 0.3 else generator.choice(nearby) if draw < 0.85
                    else h3.latlng_to_cell(generator.uniform(-60, 70), generator.uniform(-179, 179), 7))
            g.add((h3.str_to_int(cell), species))
    return a, g


class ConcordanceTests(unittest.TestCase):
    def test_counts_match_a_plain_h3_reference(self):
        for seed in range(3):
            a, g = world(seed)
            dimension = np.arange(100, 106, dtype=np.int64)
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                write_matrix(root / "a", a, dimension)
                bits = {entry: RECORD | random.Random(entry[0]).choice([0, PRECISE, INTRODUCED, PRECISE | INTRODUCED])
                        for entry in g}
                write_matrix(root / "g", g, dimension, bits)
                totals = build_concordance(root / "a", root / "g", root / "out")
                species = pq.read_table(root / "out" / "species.parquet").to_pydict()
                res3 = pq.read_table(root / "out" / "res3.parquet").to_pydict()
                if seed == 0:  # worker processes sum the same units into the same files
                    self.assertEqual(build_concordance(root / "a", root / "g", root / "par", workers=2), totals)
                    for name in ("species.parquet", "res3.parquet"):
                        self.assertTrue(pq.read_table(root / "par" / name).equals(pq.read_table(root / "out" / name)))

            expected = {name: [0] * 6 for name in SPECIES_COLUMNS}
            layer: dict[int, list[set]] = {}
            for cell, s in a:
                expected["range_cells"][s] += 1
            ranges = {(h3.cell_to_parent(h3.int_to_str(cell), r), s) for cell, s in a for r in (3, 5)}
            for cell, s in g:
                text = h3.int_to_str(cell)
                expected["occurrence_cells"][s] += 1
                parent3 = h3.str_to_int(h3.cell_to_parent(text, 3))
                kinds = layer.setdefault(parent3, [set(), set(), set()])
                kinds[0].add(s)
                if (cell, s) in a:
                    expected["concordant_cells"][s] += 1
                    kinds[1].add(s)
                    continue
                kinds[2].add(s)
                kind = ("outside_same_res5" if (h3.cell_to_parent(text, 5), s) in ranges
                        else "outside_same_res3" if (h3.cell_to_parent(text, 3), s) in ranges else "outside_farther")
                expected[kind][s] += 1
                if bits[(cell, s)] & PRECISE:
                    expected["precise_" + kind][s] += 1
                if bits[(cell, s)] & INTRODUCED:
                    expected["outside_with_introduced_record"][s] += 1
            for name in SPECIES_COLUMNS:
                self.assertEqual(species[name], expected[name], (seed, name))
                self.assertGreater(sum(expected[name]), 0, name)
            self.assertEqual(res3["h3_cell"], sorted(layer))
            self.assertEqual(res3["occurrence_species"], [len(layer[c][0]) for c in sorted(layer)])
            self.assertEqual(res3["concordant_species"], [len(layer[c][1]) for c in sorted(layer)])
            self.assertEqual(res3["outside_species"], [len(layer[c][2]) for c in sorted(layer)])
            self.assertEqual(totals["occurrence_cells"], len(g))

    def test_a_differing_dimension_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_matrix(root / "a", set(), np.array([1, 2]))
            write_matrix(root / "g", set(), np.array([1, 3]))
            with self.assertRaisesRegex(ValueError, "one species dimension"):
                build_concordance(root / "a", root / "g", root / "out")


class PresenceTests(unittest.TestCase):
    def test_wide_table_becomes_g_in_the_range_dimension_and_unresolved_taxa_are_reported(self):
        copenhagen, lund = (h3.str_to_int(h3.latlng_to_cell(*point, 7)) for point in ((55.68, 12.57), (55.70, 13.19)))
        wide = pa.table({"taxon_key": ["K10", "K10", "K11", "K12", "K13", "K14", "K15"],
                         "cell": pa.array([copenhagen, lund, copenhagen, lund, lund, copenhagen, lund], pa.uint64()),
                         "records": pa.array([3, 1, 2, 5, 7, 1, 4], pa.uint32()),
                         "best_uncertainty_m": pa.array([30.0, None, 200.0, 10.0, 1.0, 1.0, 10.0], pa.float32()),
                         "precise_records": pa.array([0, 0, 1, 1, 1, 1, 0], pa.uint32()),
                         "introduced": pa.array([0, 1, 0, 0, 0, 0, 0], pa.uint32())})
        # GBIF species keys are alphanumeric strings.
        # K10 and K11 are two GBIF keys of one species; K12 is split between two species;
        # K13 is unmapped; K14 maps to a species outside the dimension. PRECISE needs a record
        # that itself passes the screen: K11's sets it beside K10's suspect 30 m record, while
        # K15's 10 m best record failed the screen, so its cell has no PRECISE.
        mapping = pa.table({"taxon_key": ["K10", "K11", "K12", "K12", "K14", "K15"],
                            "iucn_sis_id": [500, 500, 600, 700, 999, 700]})
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pq.write_table(wide, root / "wide.parquet")
            pq.write_table(mapping, root / "mapping.parquet")
            summary = build_presence(root / "wide.parquet", root / "mapping.parquet", np.array([500, 600, 700]),
                                     root / "g", memory_limit="256MB", threads=1)
            entries = [(int(c), int(s), int(b)) for block in iter_blocks(next((root / "g" / "res7").glob("*.parquet")))
                       for c, s, b in zip(np.repeat(block.cells, block.row_lengths), block.species, block.support)]
            unresolved = pq.read_table(root / "g" / "unresolved.parquet").to_pydict()
            dimension = read_dimension(root / "g" / "species.parquet").tolist()
        self.assertEqual(dimension, [500, 600, 700])
        self.assertEqual(entries, sorted([(copenhagen, 0, RECORD | PRECISE), (lund, 0, RECORD | INTRODUCED),
                                          (lund, 2, RECORD)]))
        self.assertEqual(unresolved, {"taxon_key": ["K12", "K13", "K14"], "reason": ["unmapped", "unmapped", "no-range"],
                                      "records": [5, 7, 1], "cells": [1, 1, 1]})
        self.assertEqual(summary["nonzeros"], 3)
        self.assertEqual(summary["unresolved"], {"no-range": {"taxa": 1, "records": 1}, "unmapped": {"taxa": 2, "records": 12}})


class GbifTests(unittest.TestCase):
    def test_filters_drop_only_unlocatable_records_and_classes_are_kept_apart(self):
        rows = [  # class, species key, lat, lng, status, issues, basis, means, licence, year, month
            ("Amphibia", "6WR99", 55.68, 12.57, "PRESENT", [], "HUMAN_OBSERVATION", None, "CC0_1_0", 2020, 5),
            ("Amphibia", "6WR99", 55.68, 12.57, "PRESENT", ["COORDINATE_ROUNDED"], "PRESERVED_SPECIMEN", "introduced",
             "CC_BY_NC_4_0", 1950, 6),
            ("Amphibia", "6WR99", 55.68, 12.57, "ABSENT", [], "HUMAN_OBSERVATION", None, "CC0_1_0", 2020, 5),
            ("Amphibia", "6WR99", 0.0, 0.0, "PRESENT", ["ZERO_COORDINATE"], "HUMAN_OBSERVATION", None, "CC0_1_0", 2020, 5),
            ("Amphibia", "6WR99", 55.68, 12.57, "PRESENT", [], "LIVING_SPECIMEN", None, "CC0_1_0", 2020, 5),
            ("Amphibia", None, 55.68, 12.57, "PRESENT", [], "HUMAN_OBSERVATION", None, "CC0_1_0", 2020, 5),
            ("Mammalia", "4QHKG", -33.9, 18.4, "PRESENT", None, "MACHINE_OBSERVATION", "native", "CC_BY_4_0", None, None),
            ("Aves", "6S4G", -33.9, 18.4, "PRESENT", [], "HUMAN_OBSERVATION", None, "CC0_1_0", 2020, 5),
        ]
        names = ["class", "specieskey", "decimallatitude", "decimallongitude", "occurrencestatus", "issue",
                 "basisofrecord", "establishmentmeans", "license", "year", "month"]
        table = pa.table({name: [row[index] for row in rows] for index, name in enumerate(names)})
        table = table.append_column("species", pa.array(["Rana temporaria"] * 6 + ["Panthera leo", "Parus major"]))
        table = table.append_column("coordinateuncertaintyinmeters", pa.array([30.0, None, None, None, None, None, 5.0, 1.0]))
        table = table.append_column("kingdom", pa.array(["Animalia"] * 8))
        table = table.append_column("datasetkey", pa.array(["a", "b", "a", "a", "a", "a", "c", "a"]))
        table = table.append_column("gbifid", pa.array([str(n) for n in range(8)]))
        table = table.append_column("coordinateprecision", pa.array([None] * 8, pa.float64()))
        table = table.append_column("mediatype", pa.array([["StillImage"], None, [], [], [], [], [], []],
                                                          pa.list_(pa.string())))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            # Two snapshot files, one per chunk, so classes gather parts from both.
            files = [str(root / "part-0.parquet"), str(root / "part-1.parquet")]
            pq.write_table(table.slice(0, 1), files[0])
            pq.write_table(table.slice(1), files[1])
            connection = {"spill": root / "spill", "memory_limit": "256MB", "threads": 1}
            rows_by_class = gbif.extract(files, root / "points", ("Aves",), connection, chunk_files=1, batch_rows=3,
                                          parallel=2)
            parts = {path: path.stat().st_mtime_ns for path in (root / "points").rglob("*.parquet")}
            # A rerun over the same files resumes: every chunk is done, nothing is rewritten.
            again = gbif.extract(files, root / "points", ("Aves",), connection, chunk_files=1, batch_rows=3)
            self.assertEqual({path: path.stat().st_mtime_ns for path in (root / "points").rglob("*.parquet")}, parts)
            points = gbif.class_points(root / "points")
            con = duckdb.connect()
            shape = gbif.aggregate(con, points["Amphibia"], root / "wide" / "Amphibia.parquet")
            wide = pq.read_table(root / "wide" / "Amphibia.parquet").to_pylist()
            names_table = gbif.taxon_names(con, points["Mammalia"]).to_pylist()
        self.assertEqual(rows_by_class, {"Amphibia": 2, "Mammalia": 1})
        self.assertEqual(again, rows_by_class)
        self.assertEqual(sorted(points), ["Amphibia", "Mammalia"])
        self.assertEqual(sorted(path.name for path in parts if path.parent.name == "Amphibia"),
                         ["00000.parquet", "00001.parquet"])
        self.assertEqual(shape["rows"], 1)
        cell = h3.str_to_int(h3.latlng_to_cell(55.68, 12.57, 7))
        self.assertEqual({key: wide[0][key] for key in ("taxon_key", "cell", "records", "first_year", "last_year",
                                                       "human_observation", "specimen", "introduced", "datasets",
                                                       "licence_class", "best_uncertainty_m", "records_without_uncertainty")},
                         {"taxon_key": "6WR99", "cell": cell, "records": 2, "first_year": 1950, "last_year": 2020,
                          "human_observation": 1, "specimen": 1, "introduced": 1, "datasets": 2, "licence_class": 2,
                          "best_uncertainty_m": 30.0, "records_without_uncertainty": 1})
        # The kept Amphibia records: 30 m at an off-grid point with a photo, and an unstated uncertainty
        # with GBIF's own 5-decimal rounding flag, which is not a precision signal.
        self.assertEqual({key: wide[0][key] for key in ("uncertainty_1km", "uncertainty_10km", "uncertainty_100km",
                                                       "uncertainty_over_100km", "records_zero_uncertainty",
                                                       "worst_uncertainty_m", "suspected_coarse", "suspect_coordinate",
                                                       "fuzzy_taxon_match", "precise_records", "with_media",
                                                       "dataset_keys")},
                         {"uncertainty_1km": 1, "uncertainty_10km": 0, "uncertainty_100km": 0,
                          "uncertainty_over_100km": 0, "records_zero_uncertainty": 0, "worst_uncertainty_m": 30.0,
                          "suspected_coarse": 0, "suspect_coordinate": 0, "fuzzy_taxon_match": 0,
                          "precise_records": 1, "with_media": 1, "dataset_keys": ["a", "b"]})
        self.assertEqual(wide[0]["month_records"], [0, 0, 0, 0, 1, 1, 0, 0, 0, 0, 0, 0])
        self.assertEqual(names_table, [{"taxon_key": "4QHKG", "species": "Panthera leo", "kingdom": "Animalia", "records": 1}])

    def test_quality_columns_band_uncertainty_and_keep_doubt_out_of_precise_records(self):
        cell = h3.str_to_int(h3.latlng_to_cell(55.68, 12.57, 7))
        # uncertainty, precision, latitude, longitude, issues: one record per case, all in one row.
        cases = [(500.0, None, 55.6801, 12.5701, []),  # precise
                 (800.0, None, 55.68, 12.57, ["CONTINENT_COORDINATE_MISMATCH"]),  # suspect flag
                 (900.0, 0.1, 55.6802, 12.5702, None),  # declared coarse precision
                 (0.0, None, 55.6803, 12.5703, ["TAXON_MATCH_FUZZY"]),  # zero is not a band
                 (5_000.0, None, 55.6804, 12.5704, []), (50_000.0, None, 55.6805, 12.5705, []),
                 (200_000.0, None, 55.6806, 12.5706, []), (None, None, 55.7, 12.6, [])]  # on the 0.1° grid
        points = pa.table({
            "specieskey": ["6WR99"] * 8, "cell": pa.array([cell] * 8, pa.uint64()),
            "coordinateuncertaintyinmeters": [c[0] for c in cases],
            "coordinateprecision": pa.array([c[1] for c in cases], pa.float64()),
            "decimallatitude": [c[2] for c in cases], "decimallongitude": [c[3] for c in cases],
            "issue": pa.array([c[4] for c in cases], pa.list_(pa.string())),
            "year": [2020] * 8, "month": [5] * 8, "basisofrecord": ["HUMAN_OBSERVATION"] * 8,
            "establishmentmeans": [None] * 8, "license": ["CC0_1_0"] * 8, "datasetkey": ["b", "a"] * 4,
            "has_media": [False] * 8})
        with tempfile.TemporaryDirectory() as temporary:
            pq.write_table(points, Path(temporary) / "points.parquet")
            gbif.aggregate(duckdb.connect(), str(Path(temporary) / "points.parquet"), Path(temporary) / "wide.parquet")
            row = pq.read_table(Path(temporary) / "wide.parquet").to_pylist()[0]
        self.assertEqual({key: row[key] for key in ("uncertainty_1km", "uncertainty_10km", "uncertainty_100km",
                                                   "uncertainty_over_100km", "records_zero_uncertainty",
                                                   "records_without_uncertainty", "suspected_coarse",
                                                   "suspect_coordinate", "fuzzy_taxon_match", "precise_records",
                                                   "worst_uncertainty_m", "dataset_keys")},
                         {"uncertainty_1km": 3, "uncertainty_10km": 1, "uncertainty_100km": 1,
                          "uncertainty_over_100km": 1, "records_zero_uncertainty": 1,
                          "records_without_uncertainty": 1, "suspected_coarse": 2, "suspect_coordinate": 1,
                          "fuzzy_taxon_match": 1, "precise_records": 1, "worst_uncertainty_m": 200_000.0,
                          "dataset_keys": ["a", "b"]})

    def test_bucketed_aggregation_equals_one_pass(self):
        cells = [h3.str_to_int(h3.latlng_to_cell(55.68 + i, 12.57, 7)) for i in range(2)]
        n = 24
        points = pa.table({
            "specieskey": [f"K{i % 6}" for i in range(n)], "cell": pa.array([cells[i // 6 % 2] for i in range(n)], pa.uint64()),
            "coordinateuncertaintyinmeters": [float(10 * i) for i in range(n)],
            "coordinateprecision": pa.array([None] * n, pa.float64()),
            "decimallatitude": [55.6801] * n, "decimallongitude": [12.5701] * n,
            "issue": pa.array([[]] * n, pa.list_(pa.string())), "year": [2000 + i for i in range(n)], "month": [5] * n,
            "basisofrecord": ["HUMAN_OBSERVATION"] * n, "establishmentmeans": [None] * n, "license": ["CC0_1_0"] * n,
            "datasetkey": [f"d{i % 5}" for i in range(n)], "has_media": [i % 3 == 0 for i in range(n)]})
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pq.write_table(points, root / "points.parquet")
            gbif.aggregate(duckdb.connect(), str(root / "points.parquet"), root / "one.parquet")
            gbif.aggregate(duckdb.connect(), str(root / "points.parquet"), root / "bucketed.parquet", bucket_bytes=1)
            one, bucketed = (pq.read_table(root / name).to_pylist() for name in ("one.parquet", "bucketed.parquet"))
            self.assertFalse((root / "bucketed.parts").exists())
        self.assertEqual(len(one), 12)
        self.assertEqual(bucketed, one)

    def test_settings_default_off_and_need_a_snapshot(self):
        self.assertEqual(gbif.Settings.of({}).source, "off")
        self.assertEqual(gbif.Settings.of({"occurrences": {"source": "gbif", "snapshot": "2026-11-01"}}).url,
                         "s3://gbif-open-data-us-east-1/occurrence/2026-11-01/occurrence.parquet")
        with self.assertRaisesRegex(ValueError, "snapshot"):
            gbif.Settings.of({"occurrences": {"source": "gbif"}})
        with self.assertRaisesRegex(ValueError, "precise_uncertainty_m"):
            gbif.Settings.of({"occurrences": {"precise_uncertainty_m": 500}})


class MappingTests(unittest.TestCase):
    def test_exact_names_map_within_a_kingdom_and_ambiguity_maps_nothing(self):
        names = pa.table({"taxon_key": ["6WR99", "NP2D", "M1", "N1"], "species": ["Rana temporaria", "Bufo bufo", "Morus alba", "Nova nova"],
                          "kingdom": ["Animalia", "Animalia", "Animalia", "Animalia"], "records": [10, 5, 3, 2]})
        with tempfile.TemporaryDirectory() as temporary:
            taxonomy = Path(temporary) / "taxonomy.csv"
            taxonomy.write_text("internalTaxonId,kingdomName,genusName,speciesName,infraType\n"
                                "100,ANIMALIA,Rana,temporaria,\n"
                                "101,ANIMALIA,Rana,temporaria,subspecies\n"   # infraspecific: not a target
                                "200,ANIMALIA,Bufo,bufo,\n201,ANIMALIA,Bufo,bufo,\n"  # two species of one name
                                "300,PLANTAE,Morus,alba,\n")                  # another kingdom
            mapping, report = map_by_name(duckdb.connect(), names, taxonomy)
        self.assertEqual(mapping.to_pydict(), {"taxon_key": ["6WR99"], "iucn_sis_id": [100], "rule": ["exact-binomial"]})
        self.assertEqual(report, {"gbif_taxa": 4, "gbif_records": 20, "mapped_taxa": 1, "mapped_records": 10,
                                  "ambiguous_taxa": 1, "iucn_species_reached": 1, "synonym_taxa": 0,
                                  "synonym_records": 0, "ambiguous_synonym_taxa": 0})

    def test_col_synonyms_map_only_unresolved_keys_one_to_one(self):
        # K-EX: exact match, also reached by a synonym (exact wins).
        # K-SYN: accepted "Pelophylax lessonae"; IUCN lists the synonym "Rana lessonae".
        # K-LUMP: two IUCN species are both synonyms of it.  K-SPLIT-1/2: one IUCN name reaches both.
        # K-KING: the synonym belongs to another kingdom.  K-MISAP: misapplied and ambiguous names.
        # K-HET: a heterotypic synonym counts.
        # K-AMB: its own name reaches two IUCN species, so a synonym cannot settle it.
        names = pa.table({
            "taxon_key": ["K-EX", "K-SYN", "K-LUMP", "K-SPLIT-1", "K-SPLIT-2", "K-KING", "K-MISAP", "K-AMB", "K-HET"],
            "species": ["Rana temporaria", "Pelophylax lessonae", "Lumpus major", "Splitus a", "Splitus b",
                        "Kingus animalis", "Misus applied", "Bufo bufo", "Hetero typicus"],
            "kingdom": ["Animalia"] * 9, "records": [10, 7, 5, 3, 2, 4, 6, 9, 8]})
        with tempfile.TemporaryDirectory() as temporary:
            taxonomy = Path(temporary) / "taxonomy.csv"
            taxonomy.write_text("internalTaxonId,kingdomName,genusName,speciesName,infraType\n"
                                "100,ANIMALIA,Rana,temporaria,\n101,ANIMALIA,Rana,arvalis,\n"
                                "110,ANIMALIA,Rana,lessonae,\n"
                                "120,ANIMALIA,Lumpus,minor,\n121,ANIMALIA,Lumpus,medius,\n"
                                "130,ANIMALIA,Splitus,ab,\n140,PLANTAE,Kingus,planta,\n"
                                "150,ANIMALIA,Misus,taken,\n151,ANIMALIA,Misus,partly,\n"
                                "160,ANIMALIA,Hetero,olim,\n"
                                "200,ANIMALIA,Bufo,bufo,\n201,ANIMALIA,Bufo,bufo,\n202,ANIMALIA,Bufo,spinosus,\n")
            synonyms = Path(temporary) / "Taxon.tsv"
            header = ["dwc:taxonID", "dwc:acceptedNameUsageID", "dwc:taxonomicStatus", "dwc:taxonRank",
                      "dwc:genericName", "dwc:specificEpithet", "dwc:infraspecificEpithet", "dwc:kingdom"]
            rows = [["S1", "K-EX", "synonym", "species", "Rana", "arvalis", "", "Animalia"],
                    ["S2", "K-SYN", "synonym", "species", "Rana", "lessonae", "", "Animalia"],
                    ["S3", "K-SYN", "synonym", "subspecies", "Rana", "temporaria", "x", "Animalia"],
                    ["S4", "K-LUMP", "synonym", "species", "Lumpus", "minor", "", "Animalia"],
                    ["S5", "K-LUMP", "synonym", "species", "Lumpus", "medius", "", "Animalia"],
                    ["S6", "K-SPLIT-1", "synonym", "species", "Splitus", "ab", "", "Animalia"],
                    ["S7", "K-SPLIT-2", "synonym", "species", "Splitus", "ab", "", "Animalia"],
                    ["S8", "K-KING", "synonym", "species", "Kingus", "planta", "", "Plantae"],
                    ["S9", "K-MISAP", "misapplied", "species", "Misus", "taken", "", "Animalia"],
                    ["S10", "K-AMB", "synonym", "species", "Bufo", "spinosus", "", "Animalia"],
                    ["S11", "K-MISAP", "ambiguous synonym", "species", "Misus", "partly", "", "Animalia"],
                    ["S12", "K-HET", "heterotypic synonym", "species", "Hetero", "olim", "", "Animalia"]]
            synonyms.write_text("\n".join("\t".join(row) for row in [header, *rows]) + "\n")
            mapping, report = map_by_name(duckdb.connect(), names, taxonomy, synonyms)
        self.assertEqual(mapping.to_pydict(), {"taxon_key": ["K-EX", "K-HET", "K-SYN"], "iucn_sis_id": [100, 160, 110],
                                               "rule": ["exact-binomial", "col-synonym", "col-synonym"]})
        self.assertEqual(report, {"gbif_taxa": 9, "gbif_records": 54, "mapped_taxa": 3, "mapped_records": 25,
                                  "ambiguous_taxa": 1, "iucn_species_reached": 3, "synonym_taxa": 2,
                                  "synonym_records": 15, "ambiguous_synonym_taxa": 3})


class MembershipViewTests(unittest.TestCase):
    def test_gbif_and_combined_views_against_a_plain_set_reference(self):
        dimension = np.array([10, 20, 30, 40, 50, 60])
        for seed in range(4):
            a, g = world(seed)
            generator = random.Random(seed)
            g_support = {entry: generator.choice([RECORD, RECORD | PRECISE, RECORD | INTRODUCED, PRECISE])
                         for entry in g}
            a_support = {entry: generator.choice([1, 2, 4, 3]) for entry in a}
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                write_matrix(root / "a", a, dimension, a_support)
                write_matrix(root / "g", g, dimension, g_support)
                kept = {entry for entry, bits in g_support.items() if bits & RECORD and not bits & INTRODUCED}
                expected = {
                    "gbif": {entry: OCCURRENCE for entry in kept},
                    "combined": {entry: a_support.get(entry, 0) | (OCCURRENCE if entry in kept else 0)
                                 for entry in a | kept},
                }
                for source, reference in expected.items():
                    counts = build_membership(root / "a", root / "g", root / source, source)
                    got, parents = {}, []
                    for path in sorted((root / source / "res7").glob("*.parquet")):
                        for block in iter_blocks(path):
                            cells = np.repeat(block.cells, block.row_lengths)
                            got.update({(int(cell), int(species)): int(bits) for cell, species, bits
                                        in zip(cells, block.species, block.support, strict=True)})
                            parents.append({h3.cell_to_parent(h3.int_to_str(int(cell)), 2) for cell in block.cells})
                    self.assertEqual(got, reference, (seed, source))
                    # One row group per resolution-2 unit, as in `A`.
                    self.assertTrue(all(len(unit) == 1 for unit in parents))
                    self.assertEqual(len({next(iter(unit)) for unit in parents}), len(parents))
                    self.assertEqual(counts["nonzeros"], len(reference))
                    np.testing.assert_array_equal(read_dimension(root / source / "species.parquet"), dimension)


def _km(a: tuple[float, float], b: tuple[float, float]) -> float:
    (la1, lo1), (la2, lo2) = (map(math.radians, point) for point in (a, b))
    return 2 * footprint.EARTH_RADIUS_KM * math.asin(math.sqrt(
        math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2))


class FootprintTests(unittest.TestCase):
    def test_unit_cell_range_bounds_exactly_the_units_resolution_7_cells(self):
        for unit in ("822d57fffffffff", h3.get_pentagons(2)[3]):
            children = [h3.str_to_int(cell) for cell in h3.cell_to_children(unit, 7)]
            self.assertEqual(footprint.unit_cell_range(h3.str_to_int(unit)), (min(children), max(children)))

    def test_classes_match_a_brute_force_reference_across_unit_edges(self):
        for seed in range(3):
            generator = random.Random(seed)
            dimension = np.array([100, 101, 102, 103])
            a: set[tuple[int, int]] = set()
            records = []  # species, lat, lng, radius, issues, means
            for species in range(4):
                # Range centres on a resolution-2 vertex, so ranges and footprints cross unit edges.
                unit = h3.latlng_to_cell(generator.uniform(-60, 70), generator.uniform(-179, 179), 2)
                centre = generator.choice(h3.cell_to_boundary(unit))
                disk = h3.grid_disk(h3.latlng_to_cell(*centre, 7), generator.randint(0, 6))
                a |= {(h3.str_to_int(cell), species) for cell in disk}
                for _ in range(120):
                    distance = generator.choice([0.0, 0.03, 0.1, 0.3, 0.6])
                    point = (centre[0] + generator.uniform(-distance, distance),
                             centre[1] + generator.uniform(-distance, distance) * 1.7)
                    radius = generator.choice([None, 0.0, 30.0, 500.0, 2_000.0, 10_000.0, 40_000.0, 80_000.0])
                    issues = ["PRESUMED_SWAPPED_COORDINATE"] if generator.random() < 0.05 else []
                    means = "introduced" if generator.random() < 0.05 else None
                    if generator.random() < 0.05:
                        point = (round(point[0], 1), round(point[1], 1))  # suspected coarse
                    records.append((species, *point, radius, issues, means))
            records.append((0, 10.0123, 20.0456, 1_000.0, [], None))  # far from every range
            reference = np.zeros((len(footprint.SPECIES_COLUMNS), len(dimension)), np.int64)
            beyond_cells = set()
            centres = {}
            for species, lat, lng, radius, issues, means in records:
                cell = h3.str_to_int(h3.latlng_to_cell(lat, lng, 7))
                coarse = abs(lat * 10 - round(lat * 10)) < 1e-6 and abs(lng * 10 - round(lng * 10)) < 1e-6
                if (cell, species) in a:
                    reference[0, species] += means is None
                elif means is not None:
                    reference[5, species] += 1
                elif radius is None or not 0 < radius <= footprint.MAX_RADIUS_M or issues or coarse:
                    reference[4, species] += 1
                else:
                    nearest = min(_km((lat, lng), centres.setdefault(c, h3.cell_to_latlng(h3.int_to_str(c))))
                                  for c, owner in a if owner == species)
                    if nearest > radius / 1000 + footprint.CELL_RADIUS_KM:
                        reference[1, species] += 1
                        reference[2, species] += radius <= footprint.PRECISE_RADIUS_M
                        beyond_cells.add((cell, species))
                        # Conservative: the footprint misses every range cell's densified boundary.
                        for c, owner in a:
                            if owner == species:
                                ring = h3.cell_to_boundary(h3.int_to_str(c))
                                for (la1, lo1), (la2, lo2) in zip(ring, ring[1:] + ring[:1]):
                                    for t in np.linspace(0, 1, 9):
                                        edge = (la1 + t * (la2 - la1), lo1 + t * (lo2 - lo1))
                                        self.assertGreater(_km((lat, lng), edge), radius / 1000)
                    else:
                        reference[3, species] += 1
            for species in range(4):
                reference[6, species] = sum(owner == species for _, owner in beyond_cells)
            names = ["specieskey", "decimallatitude", "decimallongitude", "coordinateuncertaintyinmeters", "issue",
                     "establishmentmeans"]
            columns = list(zip(*[(f"K{species}", lat, lng, radius, issues, means)
                                 for species, lat, lng, radius, issues, means in records]))
            points = pa.table({name: list(values) for name, values in zip(names, columns)})
            points = points.append_column("cell", pa.array(
                [h3.str_to_int(h3.latlng_to_cell(lat, lng, 7)) for _, lat, lng, *_ in records], pa.uint64()))
            points = points.append_column("coordinateprecision", pa.array([None] * len(records), pa.float64()))
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                write_matrix(root / "a", a, dimension)
                pq.write_table(points, root / "points.parquet")
                pq.write_table(pa.table({"taxon_key": [f"K{n}" for n in range(4)], "iucn_sis_id": dimension.tolist()}),
                               root / "mapping.parquet")
                footprint.record_tuples(duckdb.connect(), str(root / "points.parquet"), root / "mapping.parquet",
                                        dimension, root / "tuples.parquet")
                for workers in (1, 2):
                    totals = footprint.build_footprint(root / "a", root / "tuples.parquet", root / f"out{workers}",
                                                       workers=workers)
                    got = pq.read_table(root / f"out{workers}" / "species.parquet")
                    for row, name in enumerate(footprint.SPECIES_COLUMNS):
                        self.assertEqual(got.column(name).to_pylist(), reference[row].tolist(), (seed, name))
                    self.assertEqual(totals["beyond_records"], int(reference[1].sum()))
                self.assertGreater(reference[1].sum(), 0)
                self.assertGreater(reference[3].sum(), 0)


if __name__ == "__main__":
    unittest.main()
