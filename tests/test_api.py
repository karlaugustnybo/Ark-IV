from __future__ import annotations

import asyncio
import tempfile
import unittest
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq
from litestar.exceptions import HTTPException, NotFoundException

from backend.app import (
    MAX_SEARCH_LENGTH,
    _cell_boundary_memberships,
    _clean_search,
    cell_species,
    resolution7_tile,
    species_cells,
    species_page,
    species_suggestions,
    tiles,
)
from backend.store import (
    EXTINCTION_PROBABILITY,
    SIMILARITY_THRESHOLD,
    ServingStore,
    TrigramIndex,
    float_text,
    normalize,
    trigrams,
    wait_for_stores,
)
from tests.serving_fixture import (
    ARK,
    CELL_A,
    CELL_B,
    CELL_C,
    open_fixture,
    write_concepts,
    write_generation,
)

# ARK ID -> fixture source ID, so assertions read in fixture terms.
SOURCE = {ark_id: source_id for source_id, ark_id in ARK.items()}


class SearchInputTests(unittest.TestCase):
    def test_whitespace_is_normalized(self) -> None:
        self.assertEqual(_clean_search("  Panthera\t  leo  "), "Panthera leo")

    def test_regex_and_sql_metacharacters_are_ordinary_text(self) -> None:
        self.assertEqual(_clean_search(r"^[A-Z] 100%_\\$"), r"^[A-Z] 100%_\\$")

    def test_overlong_input_has_a_clear_client_error(self) -> None:
        with self.assertRaises(HTTPException) as raised:
            _clean_search("x" * (MAX_SEARCH_LENGTH + 1))
        self.assertEqual(raised.exception.status_code, 400)

    def test_control_characters_are_rejected(self) -> None:
        with self.assertRaises(HTTPException):
            _clean_search("Panthera\x00leo")


class StoreLoadingGateTests(unittest.IsolatedAsyncioTestCase):
    """Map files must not wait for the seconds-long store load at startup."""

    def request(self, loading: asyncio.Future[None], *, store_free: bool) -> SimpleNamespace:
        return SimpleNamespace(
            route_handler=SimpleNamespace(opt={"store_free": True} if store_free else {}),
            app=SimpleNamespace(state=SimpleNamespace(stores_loading=loading)),
        )

    async def test_store_free_routes_answer_while_stores_load(self) -> None:
        loading = asyncio.get_running_loop().create_future()
        await asyncio.wait_for(wait_for_stores(self.request(loading, store_free=True)), 1)

    async def test_store_routes_wait_and_disconnects_keep_the_load(self) -> None:
        loading = asyncio.get_running_loop().create_future()
        waiting = asyncio.create_task(wait_for_stores(self.request(loading, store_free=False)))
        dropped = asyncio.create_task(wait_for_stores(self.request(loading, store_free=False)))
        await asyncio.sleep(0)
        self.assertFalse(waiting.done())
        dropped.cancel()
        await asyncio.sleep(0)
        self.assertFalse(loading.cancelled())
        loading.set_result(None)
        await asyncio.wait_for(waiting, 1)


class SpeciesApiTests(unittest.IsolatedAsyncioTestCase):
    """Handlers over a real five-species serving store (tests/serving_fixture.py)."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = open_fixture(Path(directory.name))
        self.addCleanup(self.store.close)
        serving = patch("backend.app.get_store", return_value=self.store)
        serving.start()
        self.addCleanup(serving.stop)

    async def page(self, **params):
        return await species_page.fn(state=object(), **{"search": "", "page": 1, "per_page": 10, **params})

    async def ids(self, **params) -> list[str]:
        return [SOURCE[row.ark_id] for row in (await self.page(**params)).rows]

    async def test_bucket_priority_and_dna_labels(self) -> None:
        result = await self.page(score="buckets")
        self.assertEqual([(SOURCE[r.ark_id], r.priority) for r in result.rows],
                         [("3", 8.0), ("1", 4.0), ("4", 0.4), ("5", 0.0), ("2", 0.0)])
        # Bucket weights print as PostgreSQL float8 text.
        self.assertEqual([r.dna_level for r in result.rows][:3],
                         ["Missing Family (4)", "Missing Species (2)", "GoaT Data Deficient (4)"])
        leo = result.rows[1]
        self.assertEqual((leo.iucn_sis_id, leo.gbif_taxon_id, leo.goat_taxon_id), ("15955", "5219404", "9689"))
        self.assertEqual(result.rows[3].redlist_category, "Not Assessed")

    async def test_equal_scores_rank_missing_family_before_goat_data_deficient(self) -> None:
        # All DNA weights equal: rank 1 (missing family) precedes rank 2 (GoaT DD).
        weights = dict(cr=1, en=1, vu=1, nt=1, dd=1, lc=1, sp=1, gen=1, fam=1, gdd=1, samp=1)
        for sort in ("dna_level", "priority"):
            ids = await self.ids(sort=sort, **weights)
            self.assertLess(ids.index("3"), ids.index("4"))

    async def test_search_ranks_literal_matches_and_falls_back_to_fuzzy(self) -> None:
        literal = await self.page(search="felid")
        self.assertEqual((literal.total, literal.suggested), (2, False))
        fuzzy = await self.page(search="Pantera")
        self.assertTrue(fuzzy.suggested)
        self.assertEqual({SOURCE[r.ark_id] for r in fuzzy.rows}, {"1", "2"})
        # Search keys are lower(unaccent()): Æ → ae, ñ → n.
        self.assertEqual(await self.ids(search="AETHIOPS nandu"), ["4"])
        # Exact matches rank before prefix matches before substring matches.
        self.assertEqual(await self.ids(search="panthera leo"), ["1"])
        self.assertEqual((await self.page(search="zzzz")).total, 0)

    def test_health_ping_leaves_the_thread_cursor_usable(self) -> None:
        # DuckDB 2 refuses register() while an execute() result is unfinished;
        # the health check shares this thread's cursor with boundary filters.
        self.store.ping()
        self.assertEqual(self.store.species_page(admin0=["KEN"]).total, 2)

    async def test_filters_combine_and_boundaries_hold_in_one_cell(self) -> None:
        # Bucket scores give the fixture a total order to assert filters against.
        ids = partial(self.ids, score="buckets")
        self.assertEqual(await ids(redlist="Vulnerable"), ["3", "1"])
        self.assertEqual(await ids(redlist="Other"), ["5"])
        self.assertEqual(await ids(dna="missing_family,goat_data_deficient"), ["3", "4"])
        self.assertEqual(await ids(systems="Marine,Freshwater"), ["3", "4"])
        # Cell list IDs absent from species are dropped.
        self.assertEqual(await ids(admin0="KEN"), ["1", "2"])
        self.assertEqual(await ids(eez="nor"), ["3"])
        self.assertEqual(await ids(admin0="KEN", eez="NOR"), [])
        self.assertEqual(await ids(admin0="XXX"), [])
        # ISO3 codes match case-insensitively, as on resolution-7 tiles.
        self.assertEqual(await ids(admin0="ken"), ["1", "2"])
        with self.assertRaises(HTTPException):
            await self.page(score="buckets", dna="sequenced")
        with self.assertRaises(HTTPException):
            await self.page(score="buckets", admin0=",".join(f"C{i}" for i in range(31)))

    async def test_pages_clamp_and_names_sort_by_code_point(self) -> None:
        result = await self.page(per_page=2, page=9)
        self.assertEqual((result.page, result.total_pages, result.total), (3, 3, 5))
        names = [r.species_name for r in (await self.page(sort="species_name", order="asc")).rows]
        self.assertEqual(names, ["", "Gadus morhua", "Panthera leo", "Panthera tigris", "Æthiops ñandu"])

    async def test_families_share_one_spelling(self) -> None:
        # The fixture spells Gadidae in IUCN capitals.
        families = {r.family for r in (await self.page()).rows}
        self.assertEqual(families, {"", "Aethiopidae", "Felidae", "Gadidae"})

    async def test_branch_length_modes(self) -> None:
        loss = (await self.page(score="expected-loss")).rows
        self.assertEqual(SOURCE[loss[0].ark_id], "1")
        self.assertAlmostEqual(loss[0].priority, EXTINCTION_PROBABILITY["Vulnerable"] * 10)
        self.assertEqual(loss[0].dna_level, "Missing Species")
        # A withheld gap scores only in the upper mode.
        tiger = next(r for r in loss if SOURCE[r.ark_id] == "2")
        self.assertEqual((tiger.priority, tiger.phylogenetic_status), (None, "baseline_incomplete"))
        upper = (await self.page(score="expected-loss-upper")).rows
        self.assertEqual(SOURCE[upper[0].ark_id], "2")
        self.assertAlmostEqual(upper[0].priority, EXTINCTION_PROBABILITY["Endangered"] * 5)
        self.assertEqual(next(r for r in upper if SOURCE[r.ark_id] == "3").phylogenetic_status, "not_loaded")

    async def test_fair_share_is_the_default_and_matches_the_cell_term(self) -> None:
        rows = (await self.page()).rows
        # p(category) × fair share: Vulnerable leo (2 Myr), Endangered tiger (1 Myr).
        self.assertEqual([(SOURCE[r.ark_id], r.gap_share_upper_myr) for r in rows][:2], [("2", 1.0), ("1", 2.0)])
        self.assertAlmostEqual(rows[0].priority, EXTINCTION_PROBABILITY["Endangered"] * 1.0)
        self.assertEqual(rows, (await self.page(score="expected-loss-share")).rows)

    def test_unsafe_identity_without_an_ncbi_taxon_is_reported_separately(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            exports = write_generation(root)
            phylo = root / "phylo.parquet"
            pq.write_table(pa.table({
                "iucn_sis_id": ["15955", "15956"], "gap_myr": [None, None], "gap_upper_myr": [10.0, 5.0],
                "gap_share_upper_myr": [2.0, 1.0], "edge2_myr_median": [3.0, 2.0], "edge2_myr_p025": [1.0, 1.0],
                "edge2_myr_p975": [4.0, 3.0], "availability_reason": ["unsafe_genomic_identity"] * 2,
            }), phylo)
            inputs = root / "species_input.parquet"
            pq.write_table(pa.table({"iucn_sis_id": pa.array([15955, 15956], pa.int64()),
                                     "taxon_id": pa.array([9689, None], pa.int64())}), inputs)
            store = ServingStore(exports, concepts=write_concepts(root), phylogenetic=phylo,
                                 phylogenetic_species=inputs, threads=1, memory_limit="256MB")
            status = {SOURCE[r.ark_id]: r.phylogenetic_status for r in store.species_page().rows}
            store.close()
        self.assertEqual((status["1"], status["2"]), ("unsafe_genomic_identity", "no_ncbi_taxon"))

    async def test_range_rarity_divides_by_mapped_cells_and_withholds_point_only(self) -> None:
        rows = (await self.page(score="buckets", range_rarity=True)).rows
        self.assertEqual([(SOURCE[r.ark_id], r.priority) for r in rows][:2], [("1", 1.0), ("3", None)])
        self.assertIsNone(next(r for r in rows if SOURCE[r.ark_id] == "2").priority)
        included = (await self.page(score="buckets", range_rarity=True, include_point_only=True)).rows
        self.assertEqual(next(r for r in included if SOURCE[r.ark_id] == "2").priority, 0.0)
        self.assertEqual((rows[0].range_cells, rows[0].range_incomplete), (4, False))

    async def test_range_rarity_without_loaded_ranges_is_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = open_fixture(Path(directory), ranges=False)
            with patch("backend.app.get_store", return_value=store), self.assertRaises(HTTPException) as caught:
                await self.page(range_rarity=True)
            store.close()
        self.assertEqual(caught.exception.status_code, 503)

    def test_expected_loss_uses_pinned_edge2_point_probabilities(self) -> None:
        try:
            from dated_complete_tree.tree_fixing_utils import open_config_csv
        except ImportError:
            self.skipTest("dated-complete-tree is not installed")
        import csv
        from statistics import median

        with open_config_csv(None, "p_extinction.csv") as handle:
            rows = list(csv.reader(handle))[1:]
        codes = {"CR": "Critically Endangered", "EN": "Endangered", "VU": "Vulnerable",
                 "NT": "Near Threatened", "LC": "Least Concern"}
        for code, name in codes.items():
            expected = median(float(row[1]) for row in rows if row[0] == code)
            self.assertAlmostEqual(EXTINCTION_PROBABILITY[name], expected, places=5)
        pooled = median(float(row[1]) for row in rows)
        self.assertAlmostEqual(EXTINCTION_PROBABILITY["Data Deficient"], pooled, places=5)

    async def test_species_cells_serve_the_finest_stored_resolution(self) -> None:
        async def cells(gid: str, **params):
            return await species_cells.fn(state=object(), ark_id=ARK.get(gid, 999), **params)

        fine = await cells("1", resolution=7)
        self.assertEqual((fine.resolution, fine.cells), (7, [CELL_C]))
        coarse = await cells("1", resolution=3)
        self.assertEqual((coarse.resolution, coarse.cells), (3, [CELL_A]))
        # Passage cells are resolution 3, merged, deduplicated and sorted.
        passage = await cells("1", resolution=7, include_passage=True)
        self.assertEqual((passage.resolution, passage.cells, passage.passage_available),
                         (3, sorted({CELL_A, CELL_B}), True))
        empty = await cells("2", resolution=7)
        self.assertEqual((empty.resolution, empty.cells, empty.species_name), (3, [], "Panthera tigris"))
        with self.assertRaises(NotFoundException):
            await cells("missing")

    async def test_cell_details_order_count_and_filter_by_system(self) -> None:
        with patch("backend.app._cell_boundary_memberships", return_value=[]):
            result = await cell_species.fn(state=object(), h3_index=CELL_A, resolution=3)
            self.assertEqual([r.species_name for r in result.species], ["Panthera tigris", "Panthera leo"])
            self.assertEqual((result.stats.total, result.stats.EN, result.stats.VU, result.stats.missing_species_dna),
                             (2, 1, 1, 1))
            self.assertEqual([r.dna_level for r in result.species], ["Sampled", "Missing Species"])
            # p(EN) × 1.0 and p(VU) × 2.0: each row's term in the map's gap layer.
            self.assertEqual([r.gap_contribution_myr for r in result.species], [0.487548, 2 * 0.237338])
            marine = await cell_species.fn(state=object(), h3_index=CELL_A, resolution=3, system="Marine")
            self.assertEqual((marine.species, marine.stats.total), ([], 0))
            fine = await cell_species.fn(state=object(), h3_index=CELL_C, resolution=7)
            self.assertEqual([SOURCE[r.ark_id] for r in fine.species], ["1"])

    async def test_empty_cell_details_keep_resolution_and_boundary_context(self) -> None:
        memberships = [SimpleNamespace(
            framework="admin0", framework_name="Countries & territories",
            code="ITA", name="Italy",
        )]
        with (
            patch("backend.app._cell_boundary_memberships", return_value=memberships),
            # Pin the partition lookup so a local data root cannot leak in.
            patch("backend.app._res7_partition_path", return_value=None),
        ):
            result = await cell_species.fn(
                state=object(), h3_index="871ea6d65ffffff", resolution=7
            )

        self.assertEqual(result.resolution, 7)
        self.assertEqual(result.boundaries, memberships)
        self.assertTrue(result.species_data_unavailable)
        self.assertIsNone(result.stats)

    async def test_suggestions_prefer_literal_matches_and_latest_assessments(self) -> None:
        result = await species_suggestions.fn(state=object(), search="  Panth  ", limit=8)
        self.assertEqual([r.species_name for r in result.rows], ["Panthera leo", "Panthera tigris"])
        self.assertFalse(result.suggested)
        self.assertEqual([SOURCE[r.ark_id] for r in (await species_suggestions.fn(
            state=object(), search="felidae", limit=1)).rows], ["1"])

    async def test_suggestions_only_try_fuzzy_search_after_literal_misses(self) -> None:
        result = await species_suggestions.fn(state=object(), search="Pantera", limit=5)
        self.assertTrue(result.suggested)
        self.assertEqual({SOURCE[r.ark_id] for r in result.rows}, {"1", "2"})
        self.assertEqual((await species_suggestions.fn(state=object(), search="P", limit=8)).rows, [])


class ConceptRegistryTests(unittest.TestCase):
    def test_store_refuses_species_without_an_active_concept(self) -> None:
        from backend.store import ServingStore

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            exports = write_generation(root)
            options = dict(threads=1, memory_limit="256MB")
            with self.assertRaisesRegex(ValueError, "No concept registry"):
                ServingStore(exports, concepts=root / "absent", **options)
            # SIS 5 and 8784 are missing from this registry.
            with self.assertRaisesRegex(ValueError, "2 served species have no active ARK concept"):
                ServingStore(exports, concepts=write_concepts(root, ["4", "15955", "15956"]), **options)


class StoreTextTests(unittest.TestCase):
    def test_float_text_matches_postgres_float8_output(self) -> None:
        for value, text in ((2.0, "2"), (0.1, "0.1"), (1e-05, "1e-05"), (1e15, "1e+15"),
                            (123456789012345.0, "123456789012345"), (-0.0, "-0")):
            self.assertEqual(float_text(value), text)

    def test_normalize_and_trigrams_follow_unaccent_and_pg_trgm(self) -> None:
        self.assertEqual(normalize("Æthiops ñandu Straße"), "aethiops nandu strasse")
        self.assertEqual(trigrams("ab"), {"  a", " ab", "ab "})
        index = TrigramIndex(["panthera leo", "gadus morhua"])
        similarity = index.similarity("pantera")
        self.assertGreaterEqual(similarity[0], SIMILARITY_THRESHOLD)
        self.assertEqual(similarity[1], 0)


class Resolution7TileTests(unittest.IsolatedAsyncioTestCase):
    def settings(self) -> SimpleNamespace:
        return SimpleNamespace(
            res7_aggregate_parts_dir=Path("/tmp/res7-aggregates"),
            jurisdictions_path=Path("/boundaries/admin0.geojson"),
            admin1_boundaries_path=Path("/boundaries/admin1.geojson"),
            municipality_boundaries_path=Path("/boundaries/municipality.geojson"),
            eez_boundaries_path=Path("/boundaries/eez.geojson"),
            conservation_boundaries_path=Path("/boundaries/conservation.geojson"),
            gap_metrics_generation_path=None,
        )

    async def test_unfiltered_tile_does_not_load_any_boundary_index(self) -> None:
        with (
            patch("backend.app.settings", self.settings()),
            patch("backend.app._aggregate_coverage", return_value=((1,), 123)),
            patch("backend.app.load_jurisdiction_index") as load_index,
            patch(
                "backend.app.render_tile",
                return_value=b'{"cells":[]}',
            ) as render,
        ):
            await resolution7_tile.fn(z=8, x=128, y=128)

        load_index.assert_not_called()
        self.assertEqual(
            render.call_args.args[6:],
            ("", (), "", (), "", (), "", (), "", ()),
        )

    async def test_only_active_boundary_index_is_validated_and_rendered(self) -> None:
        settings = self.settings()
        index = SimpleNamespace(codes=("ITA-5361",))
        with (
            patch("backend.app.settings", settings),
            patch("backend.app._aggregate_coverage", return_value=((1,), 123)),
            patch("backend.app.load_jurisdiction_index", return_value=index) as load_index,
            patch(
                "backend.app.render_tile",
                return_value=b'{"cells":[]}',
            ) as render,
        ):
            await resolution7_tile.fn(
                z=8, x=128, y=128, admin1="ITA-5361"
            )

        load_index.assert_called_once_with(str(settings.admin1_boundaries_path))
        self.assertEqual(
            render.call_args.args[6:],
            (
                "", (),
                str(settings.admin1_boundaries_path), ("ITA-5361",),
                "", (),
                "", (),
                "", (),
            ),
        )


class GapLayerRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_metadata_carries_the_gap_layer_and_serves_its_hashed_snapshot(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "map-metadata.json").write_text(json.dumps({"score_domains": {}}))
            gap = root / "gap"
            gap.mkdir()
            (gap / "res3.arrow").write_bytes(b"arrow")
            domain = {"all": {"min": 0.0, "max": 2.0}}
            (gap / "gap.json").write_text(json.dumps({
                "measures": ["gap"], "systems": ["all"], "score_domains": {"gap": domain},
                "species_normalized_score_domains": {"gap": domain},
                "res3": {"file": "res3.arrow", "cells": 3, "sha256": "ab" * 32}}))
            settings = SimpleNamespace(map_metadata_path=root / "map-metadata.json", pmtiles_path=root / "none",
                                       res7_aggregate_parts_dir=None, gap_metrics_generation_path=gap,
                                       tile_dir=root)
            with patch("backend.app.settings", settings), \
                 patch("backend.app._aggregate_coverage", return_value=((), 0)):
                plain = SimpleNamespace(headers={})
                response = await tiles.fn(plain, "map-metadata.json")
                metadata = json.loads(response.content)
                etag = response.headers["ETag"]
                revalidated = await tiles.fn(SimpleNamespace(headers={"if-none-match": etag}), "map-metadata.json")
                self.assertEqual((revalidated.status_code, revalidated.content), (304, b""))
                url = metadata["gap"]["res3"]["url"]
                self.assertEqual(url, "/tiles/res3-gap-abababababababab.arrow")
                self.assertEqual(metadata["gap"]["score_domains"], {"gap": domain})
                served = await tiles.fn(None, url.removeprefix("/tiles/"))
                self.assertEqual(Path(served.file_path), gap / "res3.arrow")
                with self.assertRaises(NotFoundException):
                    await tiles.fn(None, "res3-gap-0000000000000000.arrow")
                settings.gap_metrics_generation_path = None
                response = await tiles.fn(plain, "map-metadata.json")
                self.assertNotIn("gap", json.loads(response.content))
                self.assertNotEqual(response.headers["ETag"], etag)


class CellBoundaryMembershipTests(unittest.TestCase):
    def test_memberships_include_every_ready_framework_and_deduplicate_codes(self) -> None:
        test_settings = SimpleNamespace(
            jurisdictions_path=Path("/boundaries/admin0.geojson"),
            admin1_boundaries_path=Path("/boundaries/admin1.geojson"),
            municipality_boundaries_path=Path("/boundaries/municipality.geojson"),
            eez_boundaries_path=Path("/boundaries/eez.geojson"),
            conservation_boundaries_path=Path("/boundaries/conservation.geojson"),
        )
        indexes = {
            str(test_settings.jurisdictions_path): SimpleNamespace(
                names={"ITA": "Italy"}, codes_for_cell=lambda _h3: ("ITA", "ITA")
            ),
            str(test_settings.admin1_boundaries_path): SimpleNamespace(
                names={"ITA-5362": "Lombardia"},
                codes_for_cell=lambda _h3: ("ITA-5362",),
            ),
            str(test_settings.municipality_boundaries_path): SimpleNamespace(
                names={}, codes_for_cell=lambda _h3: ()
            ),
            str(test_settings.eez_boundaries_path): SimpleNamespace(
                names={}, codes_for_cell=lambda _h3: ()
            ),
            str(test_settings.conservation_boundaries_path): SimpleNamespace(
                names={"ECO-675": "Po Basin mixed forests"},
                codes_for_cell=lambda _h3: ("ECO-675",),
            ),
        }
        with (
            patch("backend.app.settings", test_settings),
            patch("backend.app.Path.is_file", return_value=True),
            patch(
                "backend.app.load_jurisdiction_index",
                side_effect=lambda path: indexes[path],
            ),
        ):
            memberships = _cell_boundary_memberships("871ea6d65ffffff")

        self.assertEqual(
            [(item.framework, item.code, item.name) for item in memberships],
            [
                ("admin0", "ITA", "Italy"),
                ("admin1", "ITA-5362", "Lombardia"),
                ("conservation_framework", "ECO-675", "Po Basin mixed forests"),
            ],
        )

if __name__ == "__main__":
    unittest.main()
