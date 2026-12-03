from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ark_pipeline.profiles import profile_path, resolve_profile, spatial_payload
from ark_pipeline.spatial.coverage import load_spatial_profile

# Digests of the six spatial semantics files these profiles replaced (step 6).
# Equal digests mean equal stage keys and outputs for every build that used them.
LEGACY_DIGESTS = {
    "any-touch-v2": "6bb9c422001f22667c1ef6ff39d0615db379aa171b067072fdd5879111299e95",
    "richness-v3": "9adef299ff2c8bb1ad8c9025598ad6c55da03a12ecda6aa0be7eed67994262f6",
    "richness-v3-fast": "020a14a21dfad600b09dd9c77e4d687659389cf5c5790fa8f237ae74f6128040",
    "richness-v3-fast-partial-basins": "be7e5f468e2b52f5a0b33dfd1d432132792ca4b301251cb25f768495542892ca",
    "richness-v3-partial-basins": "d511f1e9caea24ace6d1008362fd7b74c7b3d6ef81dfe1d0622bbfc5638ebed3",
    "richness-v3-passage-partial-basins": "0f5fe3c1d8e33f77cd579921a14f6f266558f5218e847fb5a4d69f65cd018283",
}


class ProfileTests(unittest.TestCase):
    def test_profiles_keep_the_digests_of_the_files_they_replaced(self):
        for name, digest in LEGACY_DIGESTS.items():
            with self.subTest(profile=name):
                self.assertEqual(load_spatial_profile(profile_path(name)).digest, digest)

    def test_children_merge_tables_replace_values_and_unset_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "base.toml").write_text(
                'description = "base"\n[spatial]\nid = "base"\n[spatial.policy]\nseasons = [1, 2]\nmode = "correct"\n'
                "[spatial.extra]\nkept = true\n")
            (root / "child.toml").write_text(
                'extends = "base"\nunset = ["spatial.policy.mode"]\n[spatial]\nid = "child"\n'
                "[spatial.policy]\nseasons = [1, 2, 4]\n")
            self.assertEqual(resolve_profile(root / "child.toml"),
                             {"spatial": {"id": "child", "policy": {"seasons": [1, 2, 4]}, "extra": {"kept": True}}})
            self.assertEqual(spatial_payload(root / "base.toml")["policy"]["mode"], "correct")

    def test_bad_inheritance_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "a.toml").write_text('extends = "b"\n[spatial]\n')
            (root / "b.toml").write_text('extends = "a"\n[spatial]\n')
            with self.assertRaisesRegex(ValueError, "cycle"):
                resolve_profile(root / "a.toml")
            (root / "c.toml").write_text('extends = "b"\nunset = ["spatial.missing"]\n')
            (root / "b.toml").write_text("[spatial]\n")
            with self.assertRaisesRegex(ValueError, "not set"):
                resolve_profile(root / "c.toml")


if __name__ == "__main__":
    unittest.main()
