from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ark_pipeline.cli.serving_prepare import main, parser, preparation_plan
from ark_pipeline.cli.spatial_sources import DEFAULT_PROFILE
from ark_pipeline.runtime.dashboard import Dashboard
from tests.test_pipeline_dashboard import prior


def monitored_runner(callback):
    """Adapt harmless stage stand-ins to the monitored runner boundary."""
    def run(stage, output, environment, dashboard, cwd):
        callback(stage['command'], cwd=cwd, env=environment, check=True)
        return {'exit_code': 0}
    return run


class PrepareServingTests(unittest.TestCase):
    def test_registered_tree_and_weight_inputs_reach_their_stages(self):
        args = parser().parse_args(['--root', str(Path('/tmp/source').resolve()),
            '--spatial-weights', str(Path('/tmp/weights.parquet').resolve()), '--phylogenetic',
            '--phylogenetic-links-dir', str(Path('/tmp/links').resolve()), '--phylogenetic-ott-index', str(Path('/tmp/index.parquet').resolve()),
            '--phylogenetic-tree-tips', str(Path('/tmp/tips.parquet').resolve()), '--phylogenetic-aggregates',
            '--phylogenetic-scope', 'global', '--iucn-metadata-mode', 'off'])
        with patch.dict('os.environ', {'DUCKDB_MEMORY_LIMIT': '256MB'}):
            commands, _ = preparation_plan(args)
        graph, tree, aggregates = commands
        self.assertEqual(graph[graph.index('--spatial-weights') + 1], str(Path('/tmp/weights.parquet').resolve()))
        self.assertEqual(graph[graph.index('--iucn-metadata-mode') + 1], 'off')
        self.assertNotIn('--input-dir', tree)
        self.assertEqual(tree[tree.index('--ott-index') + 1], str(Path('/tmp/index.parquet').resolve()))
        self.assertEqual(tree[tree.index('--tree-tips') + 1], str(Path('/tmp/tips.parquet').resolve()))
        self.assertEqual(tree[tree.index('--scope') + 1], 'global')
        self.assertEqual(aggregates[2], 'ark_pipeline.cli.analytical_prepare')
        self.assertEqual(aggregates[aggregates.index('--memory-limit') + 1], '256MB')
        for flags in (['--phylogenetic'], ['--phylogenetic-aggregates'], ['--phylogenetic-scope', 'global']):
            with self.subTest(flags=flags), self.assertRaises(ValueError):
                preparation_plan(parser().parse_args(flags))

    def test_later_analyses_keep_the_pinned_crosswalk_and_the_generation_the_build_exported(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            root = Path(tmp).resolve()
            preview = root / 'out'
            lists = preview / 'spatial/serving'
            for name in ('first', 'second'):
                (lists / name).mkdir(parents=True)
                (root / name).mkdir()
                (root / name / 'crosswalk.parquet').touch()
            current = root / 'current'
            current.symlink_to('first')
            received = []

            def run(command, **kwargs):
                received.append(command)
                if command[2] == 'ark_pipeline.cli.ark':
                    (lists / 'current').symlink_to('first')
                    current.unlink()
                    current.symlink_to('second')
                elif command[2] == 'ark_pipeline.cli.dna_prepare':
                    (lists / 'current').unlink()
                    (lists / 'current').symlink_to('second')
            with patch('ark_pipeline.cli.serving_prepare.load_manifest', return_value={}), \
                 patch('ark_pipeline.cli.serving_prepare.run_command', side_effect=monitored_runner(run)):
                self.assertEqual(main(['--root', str(root), '--crosswalk', str(current / 'crosswalk.parquet'),
                    '--preview-root', str(preview), '--dna-evidence', '--phylogenetic',
                    '--phylogenetic-links-dir', str(root), '--phylogenetic-ott-index', str(root / 'index.parquet'),
                    '--phylogenetic-aggregates', '--ui', 'plain']), 0)
            dna, aggregates = received[1], received[3]
            self.assertEqual(dna[dna.index('--crosswalk')+1], str(root / 'first/crosswalk.parquet'))
            self.assertEqual(aggregates[aggregates.index('--h3-root')+1], str(lists / 'first'))

    def test_rich_build_tracks_stages_and_drops_stale_prior_after_acquisition(self):
        with tempfile.TemporaryDirectory() as temporary, contextlib.redirect_stdout(io.StringIO()):
            root = Path(temporary).resolve()
            crosswalk = root / "crosswalk.parquet"
            crosswalk.touch()
            displays, calls = [], []

            def make_display(*args, **kwargs):
                display = Dashboard(*args, **kwargs)
                displays.append(display)
                return display

            def run_stage(stage, output, environment, dashboard, cwd):
                calls.append(stage["name"])
                self.assertEqual(environment["SPATIAL_WORKERS"], "2")
                dashboard.accept({"kind": "stage_start", "stage": stage["name"], "time": 1})
                dashboard.accept({"kind": "stage_end", "stage": stage["name"], "time": 2, "elapsed": 1, "status": "passed"})
                if stage["name"] == "production":
                    (root / "preview/spatial/serving/current").mkdir(parents=True)
                return {"exit_code": 0}

            with patch("ark_pipeline.cli.serving_prepare.Dashboard", side_effect=make_display), \
                 patch("ark_pipeline.cli.serving_prepare.load_prior", side_effect=[({**prior(), "path": "old"}, "Old benchmark"), (None, "Sources changed")]), \
                 patch("ark_pipeline.cli.serving_prepare.load_manifest", return_value={}), \
                 patch("ark_pipeline.cli.serving_prepare.run_command", side_effect=run_stage):
                result = main(["--root", str(root), "--crosswalk", str(crosswalk),
                               "--preview-root", str(root / "preview"), "--workers", "2", "--ui", "rich", "--acquire", "--tiles"])
            self.assertEqual(result, 0)
            self.assertEqual(calls, ["acquisition", "production"])
            display = displays[0]
            self.assertTrue(all(state["status"] == "passed" for state in display.states.values()))
            self.assertIsNone(display.forecast.prior)
            self.assertIn("acquisition", display.forecast.finished)

    def test_automatic_refresh_precedes_the_graph_and_pins_matches(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, contextlib.redirect_stdout(io.StringIO()):
            root = Path(temporary).resolve()
            crosswalk_root = root / "derived/iucn-goat-crosswalk"
            first, second = crosswalk_root / "generations/first", crosswalk_root / "generations/second"
            received = []

            def run(command, *, cwd, env, check):
                received.append((command, dict(env)))
                if command[1:3] == ["-m", "ark_pipeline.cli.crosswalk_refresh"]:
                    first.mkdir(parents=True)
                    second.mkdir()
                    (first / "iucn_goat_crosswalk.parquet").touch()
                    (second / "iucn_goat_crosswalk.parquet").touch()
                    (crosswalk_root / "current").symlink_to("generations/first")
                elif command[1:3] == ["-m", "ark_pipeline.cli.ark"]:
                    (crosswalk_root / "current").unlink()
                    (crosswalk_root / "current").symlink_to("generations/second")

            args = ["--root", str(root), "--preview-root", str(root / "preview"),
                    "--crosswalk", str(root / "old-missing.parquet"),
                    "--acquire", "--crosswalk-mode", "refresh", "--tiles", "--dna-evidence"]
            with patch("ark_pipeline.cli.serving_prepare.run_command", side_effect=monitored_runner(run)), \
                 patch("ark_pipeline.cli.serving_prepare.load_manifest", return_value={}):
                self.assertEqual(main(args), 0)
            self.assertEqual([command[2] for command, _ in received],
                             ["ark_pipeline.cli.sources", "ark_pipeline.cli.crosswalk_refresh", "ark_pipeline.cli.ark",
                              "ark_pipeline.cli.dna_prepare"])
            pinned = str((first / "iucn_goat_crosswalk.parquet").resolve())
            graph, dna = received[2][0], received[3][0]
            self.assertEqual(graph[3:5], ["build", "production"])
            self.assertIn("--tiles", graph)
            self.assertEqual(graph[graph.index("--crosswalk") + 1], pinned)
            self.assertEqual(graph[graph.index("--output-root") + 1], str(root / "preview"))
            self.assertEqual(dna[dna.index("--crosswalk") + 1], pinned)
            self.assertTrue(all(env["GLOBAL_CROSSWALK_PATH"] == pinned for _, env in received[2:]))

            received.clear()

            def fail_refresh(command, **kwargs):
                received.append(command)
                if command[1:3] == ["-m", "ark_pipeline.cli.crosswalk_refresh"]:
                    raise subprocess.CalledProcessError(1, command)

            with patch("ark_pipeline.cli.serving_prepare.run_command", side_effect=monitored_runner(fail_refresh)):
                self.assertEqual(main(args), 1)
            self.assertEqual(len(received), 2)

    def test_complete_build_checks_updated_crosswalk_before_the_graph_and_can_resume(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, contextlib.redirect_stdout(io.StringIO()):
            root = Path(temporary).resolve()
            crosswalk = root / "crosswalk.parquet"
            crosswalk.touch()
            summary = root / "match_summary.json"
            summary.write_text(json.dumps({"sources": {"goat_species": {"sha256": "old"}}}))
            received = []

            def run(command, *, cwd, env, check):
                received.append((command, dict(env)))
                if command[1:3] == ["-m", "ark_pipeline.cli.sources"]:
                    manifest = root / "acquisition/current.json"
                    manifest.parent.mkdir(exist_ok=True)
                    manifest.write_text(json.dumps({"schema_version": 1, "sources": {
                        "goat-species": {"files": [{
                            "logical_name": "tol_species_all_ranks.tsv", "sha256": "new",
                        }]},
                    }}))

            args = ["--root", str(root), "--crosswalk", str(crosswalk), "--preview-root", str(root / "preview"),
                    "--acquire", "--tiles"]
            with patch("ark_pipeline.cli.serving_prepare.run_command", side_effect=monitored_runner(run)):
                self.assertEqual(main(args), 1)
                self.assertEqual(len(received), 1)
                report = json.loads((root / "preview/prepare-report.json").read_text())
                self.assertIn("crosswalk is stale for goat_species", report["error"])
                summary.write_text(json.dumps({"sources": {"goat_species": {"sha256": "new"}}}))
                received.clear()
                self.assertEqual(main(args), 0)
            self.assertEqual([command[2] for command, _ in received], ["ark_pipeline.cli.sources", "ark_pipeline.cli.ark"])
            report = json.loads((root / "preview/prepare-report.json").read_text())
            self.assertEqual(report["status"], "passed")
            self.assertEqual(len(report["completed_commands"]), 2)

    def test_complete_build_preserves_acquisition_action_required_and_dry_run_is_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, contextlib.redirect_stdout(io.StringIO()):
            root = Path(temporary).resolve()
            preview = root / "preview"
            args = ["--root", str(root), "--preview-root", str(preview),
                    "--acquire", "--crosswalk-mode", "refresh", "--tiles"]
            with patch("ark_pipeline.cli.serving_prepare.run_command") as run:
                self.assertEqual(main([*args, "--dry-run"]), 0)
                run.assert_not_called()
                self.assertFalse(preview.exists())
                run.side_effect = subprocess.CalledProcessError(2, ["source-acquisition"])
                self.assertEqual(main(args), 2)
                self.assertEqual(run.call_count, 1)
            report = json.loads((preview / "prepare-report.json").read_text())
            self.assertEqual(report["status"], "action-required")
            self.assertEqual(report["completed_commands"], [])

    def test_sources_build_through_the_graph_even_when_environment_points_at_a_legacy_pack(self) -> None:
        with patch.dict("os.environ", {"GLOBAL_H3_ROOT": "/previous/pack"}):
            args = parser().parse_args(["--root", str(Path('/tmp/new release').resolve()), "--profile", str(DEFAULT_PROFILE),
                                        "--preview-root", "/tmp/preview", "--spatial-weights", "/tmp/weights.parquet"])
            commands, environment = preparation_plan(args)
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0][2:5], ["ark_pipeline.cli.ark", "build", "production"])
        self.assertEqual(commands[0][commands[0].index("--root") + 1], str(Path('/tmp/new release').resolve()))
        self.assertIn("--spatial-weights", commands[0])
        self.assertNotIn("--tiles", commands[0])
        self.assertEqual(environment["GLOBAL_H3_ROOT"], str(Path("/tmp/preview").resolve() / "spatial/serving/current"))

    def test_graph_run_is_recorded_by_the_dashboard(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            crosswalk = root / "crosswalk.parquet"
            crosswalk.touch()
            received = []
            with patch("ark_pipeline.cli.serving_prepare.run_command",
                       side_effect=monitored_runner(lambda command, **kwargs: received.append(command))), \
                 patch("ark_pipeline.cli.serving_prepare.load_manifest", return_value={}), \
                 contextlib.redirect_stdout(io.StringIO()):
                status = main(["--root", str(root), "--crosswalk", str(crosswalk), "--preview-root", str(root / "preview")])
            self.assertEqual(status, 0)
            self.assertEqual(len(received), 1)
            report = json.loads((root / 'preview/prepare-report.json').read_text())
            self.assertTrue((Path(report['progress_directory']) / 'dashboard-state.json').is_file())
            self.assertEqual(len(report['stage_measurements']), 1)

    def test_missing_crosswalk_stops_before_export_and_dry_run_does_not_build(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, \
             patch("ark_pipeline.cli.serving_prepare.run_command") as run, \
             contextlib.redirect_stdout(io.StringIO()):
            args = ["--root", temporary, "--crosswalk", str(Path(temporary) / "absent"),
                    "--preview-root", str(Path(temporary) / "preview")]
            self.assertEqual(main(args), 1)
            self.assertEqual(main([*args, "--dry-run"]), 0)
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
