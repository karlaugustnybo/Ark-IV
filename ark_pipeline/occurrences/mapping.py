"""GBIF taxon keys to IUCN species (redesign §4, §17).

Two rules, each recorded per row:

- `exact-binomial`: GBIF's accepted species name equals an IUCN species'
  genus and epithet in the same kingdom.
- `col-synonym`: an IUCN species name is a species-rank synonym in the
  Catalogue of Life eXtended Release (plain, homotypic or heterotypic; never
  ambiguous, pro parte or misapplied) whose accepted usage is the GBIF taxon
  key, in the same kingdom. GBIF has interpreted records against COL XR since
  2025, so the snapshot's taxon keys are COL XR taxon IDs (`6WR99` is *Rana
  temporaria* in both); the legacy 2023 GBIF backbone's integer IDs are a
  different namespace and are never joined to them. The rule applies only to
  keys the exact rule left unmapped, and only when the key reaches one IUCN
  species and that species' name reaches one key, so a lump or split is never
  resolved by guessing.

IUCN infraspecific rows are not targets. Ambiguous and unmatched names stay
unmapped; `presence.build_presence` reports them with their record counts, so
evidence is never transferred on a guess.
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import pyarrow as pa

REPORT_KEYS = ("gbif_taxa", "gbif_records", "mapped_taxa", "mapped_records", "ambiguous_taxa",
               "iucn_species_reached", "synonym_taxa", "synonym_records", "ambiguous_synonym_taxa")


def _columns(con: duckdb.DuckDBPyConnection, source: str) -> set[str]:
    return {row[0] for row in con.execute(f"DESCRIBE SELECT * FROM {source}").fetchall()}


# Statuses that state the name and the accepted usage are the same species
# concept; `ambiguous synonym`, `proparte synonym` (splits) and `misapplied` do not.
SYNONYM_STATUSES = ("synonym", "homotypic synonym", "heterotypic synonym")


def _synonym_names(con: duckdb.DuckDBPyConnection, synonyms: Path) -> None:
    """`synonym_names(accepted_key, species, kingdom)` from a COL XR DwC-A Taxon.tsv.

    Columns are found by their Darwin Core term, with or without the archive's
    `dwc:` prefix.
    """
    source = f"read_csv('{synonyms}', delim='\t', quote='', escape='', header=true, all_varchar=true)"
    term = {name.rsplit(":", 1)[-1]: f'"{name}"' for name in _columns(con, source)}
    statuses = ", ".join(f"'{status}'" for status in SYNONYM_STATUSES)
    accepted, genus, epithet = term["acceptedNameUsageID"], term["genericName"], term["specificEpithet"]
    con.execute(f"""CREATE OR REPLACE TEMP TABLE synonym_names AS
        SELECT DISTINCT {accepted} AS accepted_key, {genus} || ' ' || {epithet} AS species,
               upper({term["kingdom"]}) AS kingdom
        FROM {source}
        WHERE lower({term["taxonomicStatus"]}) IN ({statuses}) AND lower({term["taxonRank"]}) = 'species'
          AND nullif({term["infraspecificEpithet"]}, '') IS NULL AND nullif({accepted}, '') IS NOT NULL
          AND nullif({genus}, '') IS NOT NULL AND nullif({epithet}, '') IS NOT NULL""")


def map_by_name(con: duckdb.DuckDBPyConnection, names: pa.Table, taxonomy: Path,
                synonyms: Path | None = None) -> tuple[pa.Table, dict[str, int]]:
    """(mapping table, report). `names` has `taxon_key`, `species`, `kingdom`, `records`.

    `synonyms` is a COL XR DwC-A Taxon.tsv, enabling `col-synonym`.
    """
    source = f"read_csv('{taxonomy}', all_varchar=true)"
    infraspecific = "AND infraType IS NULL" if "infraType" in _columns(con, source) else ""
    con.register("gbif_names", names)
    con.execute(f"""CREATE OR REPLACE TEMP TABLE iucn_names AS
        SELECT DISTINCT CAST(internalTaxonId AS BIGINT) AS iucn_sis_id, upper(kingdomName) AS kingdom,
               genusName || ' ' || speciesName AS species
        FROM {source}
        WHERE speciesName IS NOT NULL AND genusName IS NOT NULL {infraspecific}""")
    con.execute("""CREATE OR REPLACE TEMP TABLE candidates AS
        SELECT g.taxon_key, g.records, i.iucn_sis_id FROM gbif_names g
        JOIN iucn_names i ON i.species = g.species AND i.kingdom = upper(g.kingdom)""")
    con.execute("""CREATE OR REPLACE TEMP TABLE exact AS
        SELECT taxon_key, any_value(iucn_sis_id) AS iucn_sis_id, 'exact-binomial' AS rule
        FROM candidates GROUP BY taxon_key HAVING count(DISTINCT iucn_sis_id) = 1""")
    con.execute("""CREATE OR REPLACE TEMP TABLE synonym_pairs
        (taxon_key VARCHAR, iucn_sis_id BIGINT)""")
    if synonyms is not None:
        _synonym_names(con, synonyms)
        # Keys the exact rule did not resolve, including exact-ambiguous ones:
        # a synonym cannot settle a name that already reaches two species.
        con.execute("""INSERT INTO synonym_pairs
            SELECT DISTINCT g.taxon_key, i.iucn_sis_id FROM gbif_names g
            JOIN synonym_names s ON s.accepted_key = g.taxon_key AND s.kingdom = upper(g.kingdom)
            JOIN iucn_names i ON i.species = s.species AND i.kingdom = s.kingdom
            WHERE g.taxon_key NOT IN (SELECT taxon_key FROM candidates)""")
    con.execute("""CREATE OR REPLACE TEMP TABLE synonym AS
        SELECT taxon_key, any_value(iucn_sis_id) AS iucn_sis_id, 'col-synonym' AS rule
        FROM synonym_pairs GROUP BY taxon_key
        HAVING count(DISTINCT iucn_sis_id) = 1 AND any_value(iucn_sis_id) NOT IN (
            SELECT iucn_sis_id FROM synonym_pairs GROUP BY 1 HAVING count(DISTINCT taxon_key) > 1)""")
    mapping = con.sql("""SELECT * FROM exact UNION ALL SELECT * FROM synonym
        ORDER BY taxon_key""").to_arrow_table()
    con.register("mapped", mapping)
    report = con.execute("""SELECT
            (SELECT count(*) FROM gbif_names), (SELECT coalesce(sum(records), 0) FROM gbif_names),
            (SELECT count(*) FROM mapped), (SELECT coalesce(sum(records), 0) FROM gbif_names JOIN mapped USING (taxon_key)),
            (SELECT count(*) FROM (SELECT taxon_key FROM candidates GROUP BY 1 HAVING count(DISTINCT iucn_sis_id) > 1)),
            (SELECT count(DISTINCT iucn_sis_id) FROM mapped),
            (SELECT count(*) FROM synonym),
            (SELECT coalesce(sum(records), 0) FROM gbif_names JOIN synonym USING (taxon_key)),
            (SELECT count(DISTINCT taxon_key) FROM synonym_pairs) - (SELECT count(*) FROM synonym)""").fetchall()[0]
    return mapping, dict(zip(REPORT_KEYS, map(int, report), strict=True))
