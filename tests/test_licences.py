import contextlib
import io
import json
import tempfile
import tomllib
import unittest
from pathlib import Path

from ark_pipeline.cli.ark import main
from ark_pipeline.licences import check_publication, validate_source_licence

REPOSITORY = Path(__file__).resolve().parents[1]


class LicenceTests(unittest.TestCase):
    def test_every_registered_source_declares_a_class_and_licence(self):
        catalogue = tomllib.loads((REPOSITORY / "config/data_sources.toml").read_text())
        for source in catalogue["sources"]:
            with self.subTest(source["id"]):
                validate_source_licence(source)
        with self.assertRaises(ValueError):
            validate_source_licence({"id": "x", "licence_class": "open", "licence": " "})

    def test_publication_rules(self):
        permission = {"id": "p1", "scope": {"stage": "tiles", "content_hash": "abc", "targets": ["web"]}}

        def allowed(licence, target="web", commercial=False, content="abc"):
            record = {"stage": "tiles", "content_hash": content, "licence_class": licence}
            return check_publication(record, target, commercial=commercial, permissions=[permission])["allowed"]

        self.assertTrue(allowed("open", commercial=True))
        self.assertTrue(allowed("noncommercial"))
        self.assertFalse(allowed("noncommercial", target="shop", commercial=True))
        self.assertTrue(allowed("restricted"))  # covered by p1
        self.assertFalse(allowed("restricted", content="def"))  # a rebuilt output needs a new permission
        self.assertFalse(allowed("restricted", target="mirror"))
        self.assertFalse(allowed(None, target="mirror"))  # unknown is never open

    def test_publish_check_command_exits_nonzero_when_blocked(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "decisions").mkdir()
            manifest = root / "manifest.json"
            manifest.write_text(json.dumps({"records": [
                {"stage": "boundaries", "content_hash": "a", "licence_class": "open"},
                {"stage": "tiles", "content_hash": "b", "licence_class": "restricted"}]}))
            arguments = [str(manifest), "--target", "web", "--decisions", str(root / "decisions")]
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["publish-check", *arguments, "--stage", "boundaries"]), 0)
                self.assertEqual(main(["publish-check", *arguments]), 1)


if __name__ == "__main__":
    unittest.main()
