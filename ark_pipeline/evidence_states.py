"""Four-state evidence fields (redesign step 4, identity note §4).

Every served evidence boolean gets two companion columns: `<field>_state`, one
of `STATES`, and `<field>_reason`, which says why a field is not `true`. The
boolean keeps its served meaning: it equals `<field>_state = 'true'`. The state
separates what the boolean collapses into `false`: evidence of absence
(`false`), missing evidence (`unknown`) and evidence that exists but is not
transferred (`withheld`).

Each reason belongs to exactly one state, so a reason alone determines the
state; `true` carries no reason.
"""

from __future__ import annotations

import duckdb

STATES = ("true", "false", "unknown", "withheld")

REASONS = {
    # false: the source was consulted and records no qualifying evidence.
    "no_qualifying_record": "false",
    "no_qualifying_relative": "false",
    # unknown: the evidence is missing, so absence cannot be concluded.
    "not_assessed": "unknown",
    "no_source_record": "unknown",
    "ambiguous_match": "unknown",
    "unresolved_identity": "unknown",
    "unresolved_lineage": "unknown",
    "no_tree_tip": "unknown",
    "missing_geometry": "unknown",
    # withheld: evidence exists but a rule stops it from being used or shown.
    "unsafe_identity": "withheld",
    "source_conflict": "withheld",
    "licence_restricted": "withheld",
}

# Species-dimension booleans that carry states today.
SPECIES_FIELDS = ("has_dna_species_level", "genus_has_dna", "family_has_dna", "has_ebp_criteria_evidence")


def _literal(values) -> str:
    return ", ".join(f"'{value}'" for value in values)


def check_states(connection: duckdb.DuckDBPyConnection, table: str, fields=SPECIES_FIELDS) -> dict:
    """Validate the state columns of `table` and count them per field.

    Raises ValueError when a state or reason is outside the vocabulary, a reason
    does not belong to its state, or a served boolean disagrees with its state.
    Returns {field: {state: {reason: count}}}, with reason "" for `true`.
    """
    pairs = ", ".join(f"('{reason}', '{state}')" for reason, state in REASONS.items())
    found = {}
    for field in fields:
        state, reason = f'"{field}_state"', f'"{field}_reason"'
        invalid = connection.execute(f"""
            WITH vocabulary(reason, state) AS (VALUES {pairs})
            SELECT count(*) FROM {table} t
            LEFT JOIN vocabulary v ON v.reason = t.{reason}
            WHERE t.{state} IS NULL OR t.{state} NOT IN ({_literal(STATES)})
               OR (t.{state} = 'true') <> (t.{reason} IS NULL)
               OR (t.{reason} IS NOT NULL AND v.state IS DISTINCT FROM t.{state})
               OR t."{field}" IS DISTINCT FROM (t.{state} = 'true')
        """).fetchall()[0][0]
        if invalid:
            raise ValueError(f"{invalid} rows have an invalid or inconsistent {field} state")
        counts: dict[str, dict[str, int]] = {}
        for value, why, count in connection.execute(
                f"SELECT {state}, coalesce({reason}, ''), count(*) FROM {table} GROUP BY 1, 2 ORDER BY 1, 2").fetchall():
            counts.setdefault(value, {})[why] = int(count)
        found[field] = counts
    return found
