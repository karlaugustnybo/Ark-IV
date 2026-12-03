# Species search benchmark

Species search runs in the API's in-process serving store (`backend/store.py`).
Search keys reproduce PostgreSQL's `lower(unaccent())`, and fuzzy matches use a
trigram index with `pg_trgm` similarity and its 0.3 threshold, so results match
the PostgreSQL backend it replaced. Table results are ranked as exact, prefix,
substring, then fuzzy matches, while all Red List, DNA, ecosystem, and
geographic filters remain in the same query. Map autocomplete uses a compact
suggestions endpoint: it returns only the identifier, scientific name, and
family, skips table counts and scoring, and only runs the fuzzy search when
exact, prefix, and substring search find nothing.

Run the benchmark against the serving generation the API uses (`EXPORT_DIR`
and the optional phylogenetic and spatial-analysis generations):

```bash
uv run python -m scripts.benchmark_species_search
```

The output reports table and map-suggestion timings separately. The default
mix covers an exact scientific name, a prefix, a typo, a family, SQL/regex
metacharacters treated literally, and an absent species. Record the output
alongside the dataset build report when publishing a release; timings are
intentionally not checked into this document because they depend on the
serving generation and host.

The redesign's step-5 sandbox benchmark compared both backends on the full
25 October candidate (docs/pipeline/redesign.md §10). Fuzzy and contains
search were the only cases where PostgreSQL was faster, by 2 to 16 ms at the
median. Run this benchmark before and after a search change with the same
dataset and host. The unit tests in `tests/test_api.py` cover ordering, filter
composition, literal metacharacters, input limits, and the returned source
identifiers.
