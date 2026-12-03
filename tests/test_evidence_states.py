import unittest

import duckdb

from ark_pipeline.evidence_states import REASONS, STATES, check_states


def table(rows):
    connection = duckdb.connect()
    connection.execute("CREATE TABLE t (flag BOOLEAN, flag_state VARCHAR, flag_reason VARCHAR)")
    connection.executemany("INSERT INTO t VALUES (?, ?, ?)", rows)
    return connection


class EvidenceStateTests(unittest.TestCase):
    def test_every_reason_names_one_non_true_state(self):
        self.assertTrue(set(REASONS.values()) <= set(STATES) - {"true"})

    def test_counts_states_and_reasons(self):
        connection = table([(True, "true", None), (False, "false", "no_qualifying_record"),
                            (False, "withheld", "unsafe_identity"), (False, "unknown", "no_source_record"),
                            (False, "unknown", "no_source_record")])
        self.assertEqual(check_states(connection, "t", ("flag",)), {"flag": {
            "false": {"no_qualifying_record": 1}, "true": {"": 1},
            "unknown": {"no_source_record": 2}, "withheld": {"unsafe_identity": 1}}})

    def test_rejects_inconsistent_rows(self):
        for row in [(False, "true", None),                    # boolean disagrees with state
                    (True, "true", "no_source_record"),       # true carries a reason
                    (False, "unknown", "no_qualifying_record"),  # reason of another state
                    (False, "false", None),                   # missing reason
                    (False, "maybe", "no_source_record"),     # outside the vocabulary
                    (None, "false", "no_qualifying_record")]:  # served value missing
            with self.subTest(row=row), self.assertRaises(ValueError):
                check_states(table([row]), "t", ("flag",))


if __name__ == "__main__":
    unittest.main()
