"""Build, inspect and compare stage-graph builds.

    ark build fixture --output-root DIR [fixture options]
    ark status fixture --output-root DIR [fixture options]
    ark build production [--output-root DIR] [--tiles] [production options]
    ark status production [production options]
    ark diff BEFORE.json AFTER.json
    ark gate fixture BASELINE_DIR CANDIDATE_DIR [--rtol R] [--stage NAME ...] [--ignore-column C ...]
                     [--allow-added-columns]
    ark gate matrices MATRIX_DIR MATRIX_DIR
    ark gate pairs PAIRS.parquet MATRIX_DIR
    ark concepts update --registry DIR --release R [--crosswalk CROSSWALK.parquet] [--species species.parquet]
                        [--edges OUT.parquet]
    ark sources checklist|register|acquire|update|status|pull|adopt ...   (see `ark sources --help`)
    ark publish-check MANIFEST.json --target T [--commercial] [--stage NAME ...]

`production` builds from registered sources through covers and `A` to serving;
`fixture` runs the same stages on the stratified polygon sample and is the
benchmark. `gate fixture` compares a fixture build with the legacy baseline run.
Starting a build reads registered sources; it never acquires or uploads data.
`publish-check` exits 1 when any checked output's licence class forbids the
target and no permission decision covers it; it copies nothing.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

from ark_pipeline.graph.diff import diff_manifests, render
from ark_pipeline.graph.executor import Build
from ark_pipeline.graph.fingerprint import REPOSITORY_ROOT
from ark_pipeline.graph.records import LocalStore, Store


def open_store(local: Path, cloud: str | None, kept: list[str]) -> Store:
    """A directory store, the private ERDA store (`sftp://host/root`), or the private
    cloud store (`entity/project`) with `local` as its state."""
    if not cloud:
        return LocalStore(local)
    # Optional SDK tooling lives outside the package; sandboxes install it.
    if cloud.startswith("sftp://"):
        sys.path.insert(0, str(REPOSITORY_ROOT / "sandbox/erda/scripts"))
        from erda_store import ErdaStore

        return ErdaStore.from_url(cloud, kept)
    sys.path.insert(0, str(REPOSITORY_ROOT / "sandbox/coreweave/scripts"))
    from graph_store import WandbStore

    entity, _, project = cloud.partition("/")
    return WandbStore(entity, project, local / "cloud-state", kept)


def _graph_build(kind: str, argv: list[str], *, prepare_sample: bool) -> Build:
    if kind == "fixture":
        from ark_pipeline.graph.fixture import fixture_graph, parser

        arguments = parser().parse_args(argv)
        stages, settings, external, output = fixture_graph(arguments, prepare_sample=prepare_sample)
    else:
        from ark_pipeline.graph.production import parser, production_graph

        arguments = parser().parse_args(argv)
        stages, settings, external, output = production_graph(arguments)
    cloud = arguments.cloud_store
    if arguments.upload_workers and cloud and not cloud.startswith("sftp://"):
        raise SystemExit("--upload-workers needs a thread-safe store: a directory or sftp:// (ERDA), not W&B")
    local = (arguments.store or arguments.root / "store").expanduser().resolve()
    store = open_store(local, cloud, [arguments.build, *arguments.keep_manifest])
    deadline = time.time() + 60 * arguments.deadline_minutes if arguments.deadline_minutes else None
    return Build(stages, root=output, store=store, name=arguments.build, settings=settings,
                 external=external, verify=arguments.verify, deadline=deadline,
                 persist_all=arguments.persist_all, upload_workers=arguments.upload_workers or 0)


def _print_status(report: list[dict]) -> None:
    for item in report:
        seconds = item.get("seconds")
        cost = f"  {seconds:.1f}s when built" if seconds is not None else ""
        print(f"{item['stage']:<20}{item['state']:<10}{cost}")
        for reason in item["reasons"]:
            print(f"{'':<20}{reason}")


def _concepts_update(argv: list[str]) -> int:
    import pyarrow.parquet as pq

    from ark_pipeline.concepts import (
        crosswalk_edges,
        read_registry,
        update_registry,
        write_registry,
    )
    from ark_pipeline.decisions import DECISIONS_DIR, active, load_decisions

    options = argparse.ArgumentParser(prog="ark concepts update")
    options.add_argument("--registry", type=Path, required=True, help="Registry directory, created if absent.")
    options.add_argument("--release", required=True, help="IUCN release label, such as 2025-2.")
    options.add_argument("--crosswalk", type=Path,
                         help="iucn_goat_crosswalk.parquet for this release; its SIS IDs belong to the release.")
    options.add_argument("--species", type=Path,
                         help="Serving species.parquet; adds its SIS IDs, including spatial-only species.")
    options.add_argument("--decisions", type=Path, default=DECISIONS_DIR)
    options.add_argument("--edges", type=Path, help="Write the crosswalk edges here (Parquet).")
    arguments = options.parse_args(argv)
    if not (arguments.crosswalk or arguments.species):
        options.error("name the release's SIS IDs with --crosswalk, --species or both")
    if arguments.edges and not arguments.crosswalk:
        options.error("--edges needs --crosswalk")
    decisions = load_decisions(arguments.decisions)
    crosswalk = pq.read_table(arguments.crosswalk) if arguments.crosswalk else None
    sis_ids = set(crosswalk.column("iucn_sis_id").to_pylist()) if crosswalk is not None else set()
    if arguments.species:
        sis_ids |= set(pq.read_table(arguments.species, columns=["iucn_sis_id"]).column("iucn_sis_id").to_pylist())
    sis_ids.discard(None)
    try:
        registry, report = update_registry(read_registry(arguments.registry), arguments.release, sis_ids, decisions)
        if arguments.edges and crosswalk is not None:
            # The screened crosswalk is one artifact, so at most one decision adopts it.
            crosswalk_decisions = active(decisions, "crosswalk")
            if len(crosswalk_decisions) > 1:
                raise ValueError(f"{len(crosswalk_decisions)} active crosswalk decisions; supersede all but one")
            edges = crosswalk_edges(registry, crosswalk, arguments.release,
                                    crosswalk_decisions[0].id if crosswalk_decisions else None)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    write_registry(registry, arguments.registry)
    if arguments.edges:
        arguments.edges.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(edges, arguments.edges)
        report["edges"] = {relation: edges.column("relation").to_pylist().count(relation)
                           for relation in sorted(set(edges.column("relation").to_pylist()))}
        report["transfer_edges"] = sum(edges.column("transfer").to_pylist())
    print(json.dumps(report, indent=2))
    return 0


def _publish_check(argv: list[str]) -> int:
    from ark_pipeline.decisions import DECISIONS_DIR, active, load_decisions
    from ark_pipeline.licences import check_publication

    options = argparse.ArgumentParser(prog="ark publish-check",
                                      description="Refuse outputs whose licence class does not allow the target.")
    options.add_argument("manifest", type=Path)
    options.add_argument("--target", required=True, help="Where the outputs would go, as named in permissions.")
    options.add_argument("--commercial", action="store_true", help="The target is commercial.")
    options.add_argument("--stage", action="append", help="Check only these stages (default: every record).")
    options.add_argument("--decisions", type=Path, default=DECISIONS_DIR)
    arguments = options.parse_args(argv)
    permissions = [item.identity() for item in active(load_decisions(arguments.decisions), "permission")]
    records = json.loads(arguments.manifest.read_text())["records"]
    results = [check_publication(record, arguments.target, commercial=arguments.commercial, permissions=permissions)
               for record in records if not arguments.stage or record["stage"] in arguments.stage]
    print(json.dumps({"target": arguments.target, "commercial": arguments.commercial,
                      "allowed": all(item["allowed"] for item in results), "records": results}, indent=2))
    return 0 if results and all(item["allowed"] for item in results) else 1


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) >= 2 and argv[0] in ("build", "status") and argv[1] in ("fixture", "production"):
        try:
            build = _graph_build(argv[1], argv[2:], prepare_sample=argv[0] == "build")
        except (ValueError, subprocess.CalledProcessError) as error:
            print(error, file=sys.stderr)
            return 1
        if argv[0] == "status":
            _print_status(build.status())
            return 0
        try:
            manifest = build.run()
        finally:
            if hasattr(build.store, "close"):
                build.store.close()
        for record in manifest["records"]:
            print(f"{record['stage']:<20}{record['content_hash'][:16]}  {record['key'][:16]}")
        print(f"{manifest['status']}: manifest {build.name}")
        return 0 if manifest["status"] == "complete" else 3
    if len(argv) >= 1 and argv[0] == "diff":
        options = argparse.ArgumentParser(prog="ark diff")
        options.add_argument("before", type=Path)
        options.add_argument("after", type=Path)
        options.add_argument("--json", action="store_true")
        arguments = options.parse_args(argv[1:])
        diff = diff_manifests(json.loads(arguments.before.read_text()), json.loads(arguments.after.read_text()))
        print(json.dumps(diff, indent=2) if arguments.json else render(diff))
        return 0 if diff["equal"] else 1
    if len(argv) >= 2 and argv[0] == "gate" and argv[1] == "fixture":
        from ark_pipeline.graph.fixture import GATED
        from ark_pipeline.graph.gate import compare_outputs

        options = argparse.ArgumentParser(prog="ark gate fixture")
        options.add_argument("baseline", type=Path)
        options.add_argument("candidate", type=Path)
        options.add_argument("--rtol", type=float, default=0.0,
                             help="Relative tolerance for float columns; reported per file.")
        options.add_argument("--stage", action="append", choices=sorted(GATED))
        options.add_argument("--ignore-column", action="append", default=[],
                             help="Parquet or DuckDB column excluded from row comparison; listed in the result.")
        options.add_argument("--allow-added-columns", action="store_true",
                             help="Candidate Parquet files and DuckDB tables may add columns; existing columns must still match.")
        arguments = options.parse_args(argv[2:])
        declared = {name: item for name, item in GATED.items() if not arguments.stage or name in arguments.stage}
        result = compare_outputs(arguments.baseline, arguments.candidate, declared, rtol=arguments.rtol,
                                 ignore=tuple(arguments.ignore_column), allow_added=arguments.allow_added_columns)
        print(json.dumps(result, indent=2))
        return 0 if result["passed"] else 1
    if len(argv) >= 2 and argv[0] == "concepts" and argv[1] == "update":
        return _concepts_update(argv[2:])
    if len(argv) >= 1 and argv[0] == "sources":
        from ark_pipeline.cli.sources import main as sources_main

        return sources_main(argv[1:])
    if len(argv) >= 1 and argv[0] == "publish-check":
        return _publish_check(argv[1:])
    if len(argv) == 4 and argv[0] == "gate" and argv[1] in ("matrices", "pairs"):
        from ark_pipeline.graph.gate import compare_matrices, compare_pairs

        compare = compare_matrices if argv[1] == "matrices" else compare_pairs
        result = compare(Path(argv[2]), Path(argv[3]))
        print(json.dumps(result, indent=2))
        return 0 if result["passed"] else 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
