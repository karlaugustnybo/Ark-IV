"""Offline coverage for download repair and provider release checks."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ark_pipeline.cli import sources_acquire as acquire
from ark_pipeline.sources import manual
from ark_pipeline.sources.automatic import RELEASE_CHECKS


class DownloadTests(unittest.TestCase):
    def test_truncated_http_download_resumes_only_a_validated_range(self):
        class Response(io.BytesIO):
            def __init__(self, body, status=200, **headers):
                super().__init__(body)
                self.status = status
                self.headers = headers

            def geturl(self):
                return "https://fixture.invalid/archive"

        for mode in ("resume", "changed", "bad-range"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temporary:
                output = Path(temporary) / "archive.zip"
                source = acquire.Source(
                    {"id": "fixture", "download_url": "https://fixture.invalid/archive"}
                )
                with (
                    patch.object(
                        acquire.urllib.request,
                        "urlopen",
                        return_value=Response(b"abc", **{"Content-Length": "6", "ETag": '"v1"'}),
                    ),
                    self.assertRaisesRegex(ValueError, "Incomplete download"),
                ):
                    acquire.download(source, None, output)
                self.assertEqual(output.read_bytes(), b"abc")
                if mode == "changed":
                    response = Response(b"newnew", **{"Content-Length": "6", "ETag": '"v2"'})
                else:
                    response = Response(
                        b"def",
                        status=206,
                        **{
                            "Content-Length": "3",
                            "ETag": '"v1"',
                            "Content-Range": "bytes 0-2/6"
                            if mode == "bad-range"
                            else "bytes 3-5/6",
                        },
                    )
                with patch.object(
                    acquire.urllib.request, "urlopen", return_value=response
                ) as request:
                    if mode == "bad-range":
                        with self.assertRaisesRegex(ValueError, "Invalid or changed HTTP range"):
                            acquire.download(source, None, output)
                        self.assertEqual(output.read_bytes(), b"abc")
                    else:
                        acquire.download(source, None, output)
                        self.assertEqual(
                            output.read_bytes(), b"newnew" if mode == "changed" else b"abcdef"
                        )
                    self.assertEqual(request.call_args.args[0].get_header("Range"), "bytes=3-")
                    self.assertEqual(request.call_args.args[0].get_header("If-range"), '"v1"')


class ReleaseCheckTests(unittest.TestCase):
    def test_col_takes_only_a_col_extended_release(self):
        row = {"origin": "xrelease", "sourceKey": 3, "issued": "2026-11-13", "version": "2026-11-13 XR"}
        check = RELEASE_CHECKS["col-xr"]
        self.assertEqual(check(json.dumps({"result": [row]}).encode(), None, None), "2026-11-13-XR")
        for broken in ({**row, "origin": "release"}, {**row, "sourceKey": 9}, {**row, "version": "2026-11-13"}):
            with self.subTest(broken=broken), self.assertRaises(ValueError):
                check(json.dumps({"result": [broken]}).encode(), None, None)
        with self.assertRaises(ValueError):
            check(json.dumps({"result": [row, row]}).encode(), None, None)

    def test_ott_orders_versions_numerically_and_ignores_drafts(self):
        listing = '<a href="ott3.7/">base</a><a href="ott3.7.3/">patch</a><a href="ott3.8draft1/">draft</a>'
        check = RELEASE_CHECKS["ott-taxonomy"]
        self.assertEqual(check(listing.encode(), None, None), "OTT-3.7.3")
        self.assertEqual(check((listing + '<a href="ott3.10/">new</a>').encode(), None, None), "OTT-3.10")
        with self.assertRaises(ValueError):
            check(b"<html>maintenance</html>", None, None)

    def test_listing_checks_keep_the_label_until_the_provider_changes(self):
        geo, hydro = RELEASE_CHECKS["geoboundaries-adm2"], RELEASE_CHECKS["hydrobasins"]
        countries = {"countries": [{"iso": "AAA", "boundary_id": "AAA-1"}]}
        listed = [{"boundaryISO": "AAA", "boundaryID": "AAA-1"}]
        self.assertEqual(geo(json.dumps(listed).encode(), countries, "gb-1"), "gb-1")
        moved = geo(json.dumps([{**listed[0], "boundaryID": "AAA-2"}]).encode(), countries, "gb-1")
        self.assertRegex(moved, r"^changed-[0-9a-f]{12}$")
        with self.assertRaises(ValueError):
            geo(json.dumps(listed + listed).encode(), countries, "gb-1")

        url = "https://data.hydrosheds.org/file/hydrobasins/standard/hybas_aa_lev01-12_v1c.zip"
        files = {"files": [{"download_url": url}]}
        page = ("<a href='https://data.hydrosheds.org/file/hydrobasins/standard/hybas_aa_lev01-12_v1c.zip'>aa</a>"
                '<a href="/hydrobasins/pour_point/hybas_pour_lev01-12_v1_shp.zip">another product</a>')
        self.assertEqual(hydro(page.encode(), files, "v1c"), "v1c")
        self.assertRegex(hydro(page.replace("v1c", "v2").encode(), files, "v1c"), r"^changed-")
        with self.assertRaises(ValueError):
            hydro(b"<html>maintenance</html>", files, "v1c")

    def test_red_list_sources_ask_the_api_for_its_release(self):
        source = acquire.Source({"id": "iucn-spatial", "release": "2026-1"})

        def answer(body):
            return patch.object(manual.urllib.request, "urlopen", return_value=io.BytesIO(body))

        token = patch("ark_pipeline.cli.sources_download_iucn.read_iucn_token", return_value="fixture")
        with token, answer(b'{"red_list_version": "2026-2"}') as request:
            self.assertEqual(manual.ManualAdapter(source).detect().label, "2026-2")
            self.assertTrue(request.call_args.args[0].full_url.endswith("/information/red_list_version"))
        with token, answer(b'{"red_list_version": "2026-1"}'):
            self.assertEqual(manual.ManualAdapter(source).detect().label, "2026-1")
        with patch("ark_pipeline.cli.sources_download_iucn.read_iucn_token", return_value=None):
            self.assertEqual(manual.ManualAdapter(source).detect().label, "2026-1")
        with token, patch.object(manual.urllib.request, "urlopen", side_effect=OSError("unavailable")):
            with self.assertRaisesRegex(ValueError, "Red List release check failed"):
                manual.ManualAdapter(source).detect()


if __name__ == "__main__":
    unittest.main()
