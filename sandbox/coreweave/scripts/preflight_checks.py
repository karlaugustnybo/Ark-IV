"""Offline preflight of an explicit acquisition manifest and selected Linux tests."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from cloud_storage import LOOKUP_PINS, digest, input_plan


def check(root):
    plan = input_plan(root)
    for item in plan:
        if not item.get("expected_sha256") and item["path"] not in {
            "acquisition/current.json",
            LOOKUP_PINS,
        }:
            raise ValueError("Preflight requires checksum-pinned acquisition inputs")
        if item.get("expected_sha256") and digest(root / item["path"]) != item["expected_sha256"]:
            raise ValueError("Acquisition checksum mismatch")
    return {
        "status": "passed",
        "files": len(plan),
        "bytes": sum(p["bytes"] for p in plan),
        "scope": "Manifest size/checksum validation only; no geometry, omission or global coverage claim",
    }


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--test", action="append", default=[])
    args = p.parse_args(argv)
    report = check(args.root)
    for name in args.test:
        if Path(name).name != name or not name.startswith("test_") or not name.endswith(".py"):
            p.error("Tests must be explicit unittest filenames")
        subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", name], check=True
        )
    report["tests"] = args.test
    args.output.mkdir(parents=True, exist_ok=False)
    (args.output / "preflight-report.json").write_text(json.dumps(report, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
