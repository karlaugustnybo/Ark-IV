from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from litestar.exceptions import HTTPException

from backend.app import (
    EXTINCTION_PROBABILITY,
    MAX_SEARCH_LENGTH,
    _cell_boundary_memberships,
    _clean_search,
    cell_species,
    resolution7_tile,
    species_cells,
    species_page,
    species_suggestions,
)


class RecordingPool:
    def __init__(
        self, *, best_rank: int = 1, total: int = 1, literal_total: int | None = None
    ) -> None:
        self.best_rank = best_rank
        self.total = total
        self.literal_total = literal_total
        self.calls: list[tuple[str, str, tuple[object, ...]]] = []

    async def fetchrow(self, sql: str, *values: object) -> dict[str, object]:
        self.calls.append(("fetchrow", sql, values))
        if "species_ranges" in sql:
            return {"loaded": True}
        if self.literal_total is not None and len(self.calls) == 1:
            return {"total": self.literal_total, "best_rank": None}
        return {"total": self.total, "best_rank": self.best_rank}

    async def fetch(self, sql: str, *values: object) -> list[dict[str, object]]:
        self.calls.append(("fetch", sql, values))
        return [{
            "gbif_accepted_id": "15955",
            "iucn_sis_id": "15955",
            "iucn_assessment_id": "140552175",
            "gbif_taxon_id": "5219404",
            "goat_taxon_id": "9689",
            "species_name": "Panthera leo",
            "family": "Felidae",
            "redlist_category": "Vulnerable",
            "threat_score": 2.0,
            "dna_level": "Missing Species (2.0)",
            "priority": 4.0,
        }]


class SuggestionPool:
    def __init__(self, *responses: list[dict[str, object]]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    async def fetch(self, sql: str, *values: object) -> list[dict[str, object]]:
        self.calls.append((sql, values))
        return self.responses.pop(0) if self.responses else []


SUGGESTION_ROW = {
    "gbif_accepted_id": "15955",
    "species_name": "Panthera leo",
    "family": "Felidae",
}


async def run_search(pool: RecordingPool, search: str):
    with patch("backend.app.get_pool", return_value=pool):
        return await species_page.fn(
            state=object(), search=search, page=1, per_page=10
        )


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


class SpeciesApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_keeps_global_filters_and_ranks_fuzzy_matches_last(self) -> None:
        pool = RecordingPool(best_rank=4, literal_total=0)
        result = await run_search(pool, "Pantera")
        summary_sql = pool.calls[0][1]
        fuzzy_summary_sql = pool.calls[1][1]
        result_sql = pool.calls[2][1]

        self.assertIn("boundary_species AS", summary_sql)
        self.assertIn("escape_species_like(value)", summary_sql)
        self.assertNotIn("length(search_query.value) >= 3", summary_sql)
        self.assertIn("length(search_query.value) >= 3", fuzzy_summary_sql)
        self.assertIn("ORDER BY match_rank ASC", result_sql)
        self.assertIn("similarity(normalize_species_search(species_name)", result_sql)
        self.assertTrue(result.suggested)

    async def test_species_page_exposes_exact_source_identifiers(self) -> None:
        result = await run_search(RecordingPool(), "Panthera")
        row = result.rows[0]
        self.assertEqual(row.iucn_sis_id, "15955")
        self.assertEqual(row.gbif_taxon_id, "5219404")
        self.assertEqual(row.goat_taxon_id, "9689")

    async def test_equal_dna_scores_rank_missing_family_before_goat_data_deficient(self) -> None:
        pool = RecordingPool()
        with patch("backend.app.get_pool", return_value=pool):
            await species_page.fn(
                state=object(), search="", sort="dna_level", order="desc",
                page=1, per_page=10,
            )

        result_sql = pool.calls[-1][1]
        self.assertIn("dna_level_score DESC NULLS LAST, dna_level_rank ASC", result_sql)
        self.assertIn("WHEN goat_data_deficient = true THEN 2", result_sql)
        self.assertIn("WHEN family_has_dna = false THEN 1", result_sql)

    async def test_equal_priorities_rank_missing_family_before_goat_data_deficient(self) -> None:
        pool = RecordingPool()
        with patch("backend.app.get_pool", return_value=pool):
            await species_page.fn(
                state=object(), search="", sort="priority", order="desc",
                page=1, per_page=10,
            )

        result_sql = pool.calls[-1][1]
        self.assertIn("priority DESC NULLS LAST, dna_level_rank ASC", result_sql)

    async def test_branch_length_modes_drop_bucket_weights_from_labels(self) -> None:
        for score, labelled in (
            ("buckets", True),
            ("expected-loss", False),
            ("expected-loss-upper", False),
        ):
            pool = RecordingPool()
            with patch("backend.app.get_pool", return_value=pool):
                await species_page.fn(
                    state=object(), search="", page=1, per_page=10, score=score
                )
            sql, values = pool.calls[-1][1], pool.calls[-1][2]
            self.assertEqual(values[-3], score)
            self.assertEqual("'Missing Family (' || $7" in sql, labelled)
            self.assertIn("WHEN gap_myr IS NULL OR phylogenetic_status IS NOT NULL THEN NULL", sql)
            self.assertIn(
                "WHEN $23::text = 'expected-loss-upper' THEN extinction_probability * gap_upper_myr",
                sql,
            )
            # Rows loaded before the bounds existed fall back to the scored gap.
            self.assertIn("COALESCE(phylo.gap_upper_myr, CASE WHEN phylo.phylogenetic_status IS NULL", sql)

    async def test_range_rarity_divides_every_score_mode_by_mapped_cells(self) -> None:
        for enabled, point_only in ((False, False), (True, False), (True, True)):
            pool = RecordingPool()
            with patch("backend.app.get_pool", return_value=pool):
                await species_page.fn(state=object(), search="", page=1, per_page=10,
                                      score="expected-loss-upper", range_rarity=enabled,
                                      include_point_only=point_only)
            sql, values = pool.calls[-1][1], pool.calls[-1][2]
            self.assertEqual(tuple(values[-2:]), (enabled, point_only))
            # One divisor wraps the whole score CASE; a missing range stays null,
            # and point-only species stay null unless explicitly included.
            self.assertIn("/ CASE WHEN NOT $24::boolean THEN 1", sql)
            self.assertIn("WHEN range_point_only AND NOT $25::boolean THEN NULL", sql)
            self.assertIn("ranges ON ranges.range_sis_id = filtered_species.iucn_sis_id", sql)
            self.assertEqual(
                any("FROM species_ranges) AS loaded" in call[1] for call in pool.calls), enabled
            )

    async def test_range_rarity_without_loaded_ranges_is_unavailable(self) -> None:
        class EmptyRangesPool(RecordingPool):
            async def fetchrow(self, sql: str, *values: object) -> dict[str, object]:
                if "species_ranges" in sql:
                    return {"loaded": False}
                return await super().fetchrow(sql, *values)

        pool = EmptyRangesPool()
        with patch("backend.app.get_pool", return_value=pool), self.assertRaises(HTTPException) as caught:
            await species_page.fn(state=object(), search="", page=1, per_page=10, range_rarity=True)
        self.assertEqual(caught.exception.status_code, 503)
        self.assertEqual(len(pool.calls), 0)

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

    async def test_species_cells_returns_available_compact_resolution(self) -> None:
        class CoveragePool:
            async def fetchrow(self, _sql: str, *values: object) -> dict[str, object]:
                self.values = values
                return {
                    "species_name": "Panthera leo",
                    "resolution": 3,
                    "cells": ["831f8dfffffffff", "831f8cfffffffff"],
                }

        pool = CoveragePool()
        with patch("backend.app.get_pool", return_value=pool):
            result = await species_cells.fn(
                state=object(), gbif_accepted_id="15955", resolution=7
            )

        self.assertEqual(result.resolution, 3)
        self.assertEqual(result.cells, ["831f8dfffffffff", "831f8cfffffffff"])
        self.assertEqual(pool.values, ("15955", 7, False))

    async def test_empty_cell_details_keep_resolution_and_boundary_context(self) -> None:
        class EmptyCellPool:
            async def fetchval(self, _sql: str, *_values: object) -> None:
                return None

        memberships = [SimpleNamespace(
            framework="admin0", framework_name="Countries & territories",
            code="ITA", name="Italy",
        )]
        with (
            patch("backend.app.get_pool", return_value=EmptyCellPool()),
            patch("backend.app._cell_boundary_memberships", return_value=memberships),
            # Pin the partition lookup so a local data root cannot leak in.
            patch("backend.app._res7_partition_path", return_value=None),
            patch("backend.app._external_res7_species_ids", return_value=[]),
        ):
            result = await cell_species.fn(
                state=object(), h3_index="871ea6d65ffffff", resolution=7
            )

        self.assertEqual(result.resolution, 7)
        self.assertEqual(result.boundaries, memberships)
        self.assertTrue(result.species_data_unavailable)
        self.assertIsNone(result.stats)

    async def test_suggestions_use_one_compact_prefix_query(self) -> None:
        pool = SuggestionPool([SUGGESTION_ROW])
        with patch("backend.app.get_pool", return_value=pool):
            result = await species_suggestions.fn(
                state=object(), search="  Panthera  ", limit=8
            )

        self.assertEqual(result.rows[0].species_name, "Panthera leo")
        self.assertFalse(result.suggested)
        self.assertEqual(len(pool.calls), 1)
        sql, values = pool.calls[0]
        self.assertIn("LIKE search_query.pattern || '%'", sql)
        self.assertIn("LIKE '%' || search_query.pattern || '%'", sql)
        self.assertNotIn("COUNT(", sql)
        self.assertNotIn("threat_score", sql)
        self.assertEqual(values, ("Panthera", 8))

    async def test_suggestions_only_try_fuzzy_search_after_prefix_misses(self) -> None:
        pool = SuggestionPool([], [SUGGESTION_ROW])
        with patch("backend.app.get_pool", return_value=pool):
            result = await species_suggestions.fn(
                state=object(), search="Pantera", limit=5
            )

        self.assertEqual(len(pool.calls), 2)
        self.assertIn(" % search_query.value", pool.calls[1][0])
        self.assertEqual(pool.calls[1][1], ("Pantera", 5))
        self.assertTrue(result.suggested)

    async def test_suggestions_skip_database_for_single_character_query(self) -> None:
        pool = SuggestionPool([SUGGESTION_ROW])
        with patch("backend.app.get_pool", return_value=pool):
            result = await species_suggestions.fn(
                state=object(), search="P", limit=8
            )

        self.assertEqual(result.rows, [])
        self.assertEqual(pool.calls, [])


class Resolution7TileTests(unittest.IsolatedAsyncioTestCase):
    def settings(self) -> SimpleNamespace:
        return SimpleNamespace(
            res7_aggregate_parts_dir=Path("/tmp/res7-aggregates"),
            jurisdictions_path=Path("/boundaries/admin0.geojson"),
            admin1_boundaries_path=Path("/boundaries/admin1.geojson"),
            municipality_boundaries_path=Path("/boundaries/municipality.geojson"),
            eez_boundaries_path=Path("/boundaries/eez.geojson"),
            conservation_boundaries_path=Path("/boundaries/conservation.geojson"),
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
