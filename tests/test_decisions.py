import hashlib
import tempfile
import unittest
from pathlib import Path

from ark_pipeline.decisions import (
    DECISIONS_DIR,
    active,
    decision_input,
    load_decisions,
    verify_artifacts,
)

HEADER = "schema_version = 1\n"


def decision(identifier, kind="score_adoption", scope="{ score = \"ark\" }", date="2027-01-01", extra=""):
    return (f'[[decisions]]\nid = "{identifier}"\nkind = "{kind}"\nscope = {scope}\ndecision = "d"\n'
            f'reviewer = "r"\ndate = {date}\nrationale = "why"\n{extra}\n')


class DecisionTests(unittest.TestCase):
    def load(self, *bodies):
        with tempfile.TemporaryDirectory() as directory:
            for number, body in enumerate(bodies):
                (Path(directory) / f"{number}.toml").write_text(HEADER + body)
            return load_decisions(Path(directory))

    def test_repository_decisions_load(self):
        self.assertTrue(load_decisions(DECISIONS_DIR))

    def test_supersession_selects_the_active_set_and_changes_the_input_hash(self):
        first = self.load(decision("a"))
        both = self.load(decision("a"), decision("b", date="2027-02-01", extra='supersedes = ["a"]'))
        self.assertEqual([item.id for item in active(both)], ["b"])
        self.assertNotEqual(decision_input(first, "score_adoption").content_hash,
                            decision_input(both, "score_adoption").content_hash)
        # Another kind's input is unaffected.
        self.assertEqual(decision_input(first, "permission").content_hash,
                         decision_input(both, "permission").content_hash)

    def test_rejects_invalid_decisions(self):
        cases = {
            "duplicate id": (decision("a"), decision("a")),
            "unknown kind": (decision("a", kind="vibes"),),
            "unknown field": (decision("a", extra='colour = "red"'),),
            "datetime": (decision("a", date="2027-01-01T10:00:00"),),
            "later supersedes earlier": (decision("a", date="2027-03-01", extra='supersedes = ["b"]'),
                                         decision("b", date="2027-04-01")),
            "cycle on one date": (decision("a", extra='supersedes = ["b"]'), decision("b", extra='supersedes = ["a"]')),
            "unknown supersedes": (decision("a", extra='supersedes = ["zzz"]'),),
            "split with one daughter": (decision("a", kind="taxonomy_change",
                                                 scope='{ relation = "split", from = ["1"], to = ["2"] }'),),
            "lump with one parent": (decision("a", kind="taxonomy_change",
                                              scope='{ relation = "lump", from = ["1"], to = ["2"] }'),),
            "permission without hash": (decision("a", kind="permission",
                                                 scope='{ stage = "tiles", targets = ["web"] }'),),
            "short artifact hash": (decision("a", extra='artifact = { path = "x", sha256 = "abc" }'),),
        }
        for name, bodies in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                self.load(*bodies)

    def test_a_split_may_keep_the_parent_sis_id_for_one_daughter(self):
        loaded = self.load(decision("a", kind="taxonomy_change",
                                    scope='{ relation = "split", from = ["123"], to = ["123", "456"] }'))
        self.assertEqual(loaded[0].scope["to"], ["123", "456"])

    def test_artifacts_are_verified_by_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "set.json").write_text("[1]")
            sha = hashlib.sha256(b"[1]").hexdigest()
            loaded = self.load(
                decision("repo", extra=f'artifact = {{ path = "set.json", sha256 = "{sha}" }}'),
                decision("data", extra=f'artifact = {{ path = "set.json", sha256 = "{sha}", root = "data" }}'),
                decision("gone", extra=f'artifact = {{ path = "missing.json", sha256 = "{sha}" }}'))
            self.assertEqual(verify_artifacts(loaded, repository_root=root),
                             {"repo": "verified", "data": "data root absent", "gone": "missing"})
            (root / "set.json").write_text("[2]")
            self.assertEqual(verify_artifacts(loaded, repository_root=root, data_root=root)["data"], "changed")


if __name__ == "__main__":
    unittest.main()
