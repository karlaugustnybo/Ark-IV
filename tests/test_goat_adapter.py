"""The GoaT adapter against a fake GoaT: resumable crawl, projection text and table types."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pyarrow.parquet as pq

from ark_pipeline.cli.sources_acquire import load_catalogue
from ark_pipeline.sources import goat
from ark_pipeline.sources.goat import GoatAdapter, _js_number, goat_tables

TAXA = [
    {"taxon_id": "1", "taxon_rank": "species", "scientific_name": "Alpha one", "parent": "9",
     "lineage": [{"taxon_rank": "species", "scientific_name": "Alpha one"},
                 {"taxon_rank": "genus", "scientific_name": "Alpha"}],
     "fields": {"genome_size": {"value": 1200.0, "aggregation_source": "direct", "count": 1},
                "bioproject": {"value": ["PRJ1", "PRJ2"], "aggregation_source": ["direct", "descendant"]}}},
    {"taxon_id": "2", "taxon_rank": "species", "scientific_name": 'Alpha "two"', "parent": "9",
     "lineage": [], "fields": {"genome_size": {"value": 1500.5, "aggregation_source": "ancestor",
                                               "aggregation_taxon_id": "9", "median": 1500.5}}},
    {"taxon_id": "bAlpThr", "taxon_rank": "species", "scientific_name": "Alpha three", "parent": "9",
     "lineage": [], "fields": {"assembly_date": {"value": "2025-04-15T00:00:00.000Z"}}},
]
FIELDS = {"status": {"success": True}, "release": "2026.11.11", "fields": {
    "genome_size": {"processed_type": "integer", "summary": ["median"]},
    "bioproject": {"processed_type": "keyword", "summary": ["list"], "separator": [";"]},
    "assembly_date": {"processed_type": "date"}}}


class FakeGoat:
    def __init__(self, fail_on_attribute_call: int | None = None):
        self.attribute_calls, self.fail_on = 0, fail_on_attribute_call

    def request(self, url, body=None):
        return json.dumps(FIELDS).encode()

    def search(self, query, params):
        ids = [taxon["taxon_id"] for taxon in sorted(TAXA, key=lambda t: t["taxon_id"])]
        if "id_set" in params:
            self.attribute_calls += 1
            if self.attribute_calls == self.fail_on:
                raise OSError("connection reset")
            results = [t for i in params["id_set"] for t in TAXA if t["taxon_id"] == i]
            data = {"status": {"success": True, "hits": len(results)}, "results": [{"result": r} for r in results]}
        else:
            start = ids.index(params["search_after"][0]) + 1 if "search_after" in params else 0
            page = ids[start:start + params["size"]]
            data = {"status": {"success": True, "hits": len(ids)},
                    "results": [{"result": {"taxon_id": i}} for i in page], "search_after": [page[-1]]}
        return json.dumps(data).encode(), data


class GoatAdapterTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.source = load_catalogue(Path("config/data_sources.toml")).sources["goat-species"]

    def crawl(self, fake: FakeGoat):
        adapter = GoatAdapter(self.source, root="9", page_size=2)
        with mock.patch.object(goat, "_request", fake.request), mock.patch.object(goat, "_search", fake.search):
            return adapter, adapter.fetch(adapter.detect(), self.base / "staging")

    def test_an_interrupted_crawl_resumes_from_its_last_page(self):
        with self.assertRaises(OSError):
            self.crawl(FakeGoat(fail_on_attribute_call=2))
        self.assertEqual(json.loads((self.base / "staging/checkpoint.json").read_text())["pages"], 1)
        fake = FakeGoat()
        adapter, fetched = self.crawl(fake)
        self.assertEqual(fake.attribute_calls, 1, "only the missing page is requested again")
        self.assertEqual(sorted(name for name in fetched.files if name.startswith("pages/")),
                         ["pages/00000.json.gz", "pages/00001.json.gz"])
        validation = adapter.validate(fetched.files)
        self.assertTrue(validation.passed, validation.errors)
        self.assertEqual((validation.counts["taxa"], validation.counts["fields"]), (3, 3))
        self.assertFalse((self.base / "staging/checkpoint.json").exists())

    def test_projection_matches_the_bun_downloaders_text(self):
        _, fetched = self.crawl(FakeGoat())
        lines = fetched.files["tol_species_all_ranks.tsv"].read_text().splitlines()
        header = lines[0].split("\t")
        self.assertEqual(header[0], '"taxon_id"')
        first = dict(zip(header, lines[1].split("\t"), strict=True))
        self.assertEqual(first['"genome_size"'], "1200")  # JavaScript prints 1200.0 as 1200
        self.assertEqual(first['"bioproject"'], '"PRJ1;PRJ2"')
        self.assertEqual(first['"genus"'], '"Alpha"')
        cell = first['"field_provenance_json"']
        self.assertEqual(json.loads(cell[1:-1].replace('""', '"')),
                         {"genome_size": {"aggregation_source": "direct", "count": 1},
                          "bioproject": {"aggregation_source": ["direct", "descendant"]}})
        self.assertIn('"Alpha ""two"""', lines[2])

    def test_tables_widen_types_instead_of_truncating(self):
        _, fetched = self.crawl(FakeGoat())
        tables = goat_tables(fetched.files, self.base / "tables")
        taxa = pq.read_table(tables["taxa"])
        # A fractional ancestor median turns the integer field into float64.
        self.assertEqual(str(taxa.schema.field("genome_size").type), "double")
        self.assertEqual(taxa.column("genome_size").to_pylist(), [1200.0, 1500.5, None])
        self.assertEqual(str(taxa.schema.field("bioproject").type), "list<element: string>")
        self.assertEqual(str(taxa.column("assembly_date")[2]), "2025-04-15")
        provenance = pq.read_table(tables["provenance"]).to_pylist()
        self.assertEqual(len(provenance), 4)
        self.assertIn({"taxon_id": "2", "field": "genome_size", "source": ["ancestor"], "from_taxon_id": "9",
                       "median": 1500.5},
                      [{k: v for k, v in row.items() if v is not None} for row in provenance])

    def test_numbers_print_as_javascript_does(self):
        cases = {12.0: "12", 3.5703125: "3.5703125", 1e-07: "1e-7", 0.00001: "0.00001", 1e21: "1e+21",
                 123456789012.0: "123456789012", -0.5: "-0.5", 7: "7"}
        self.assertEqual({value: _js_number(value) for value in cases}, cases)


if __name__ == "__main__":
    unittest.main()
