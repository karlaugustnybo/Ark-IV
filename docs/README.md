# Documentation

Start with the [scientific and implementation methodology](../methodology.md)
for the complete pipeline, decision rationale, formulas, evidence and limitations.
The [roadmap assumption audit](reference/roadmap_assumption_audit.md) distinguishes
verified behavior from open scientific decisions.

## Pipeline — read in order

The [pipeline code map](../ark_pipeline/README.md) explains the package layout,
stage-based CLI names and artifact-based builders.

1. [Workflow and commands](pipeline/01_data_pipeline.md)
2. [Source acquisition](pipeline/02_data_acquisition.md)
3. [Authorized IUCN browser downloads](pipeline/03_iucn_browser_download.md)
4. [Spatial processing and rebuilds](pipeline/04_spatial_rebuild.md)
5. [Spatial row policy](pipeline/05_spatial_row_policy.md)
6. [IUCN–GoaT crosswalk](pipeline/06_iucn_goat_global_crosswalk.md)
7. [Global serving pipeline](pipeline/07_global_serving_pipeline.md)
8. [Coverage profiles and serving bundles](pipeline/coverage_profiles.md)
9. [End-to-end benchmark](pipeline/08_pipeline_benchmark.md)

- [Map and table interaction](frontend.md)

## Reference

- [Source inventory](reference/global_source_data.md)
- [Serving schema](reference/schema.md)
- [Boundary filtering](reference/boundary_filtering.md)
- [Pipeline change requirements](reference/data_pipeline_change_requirements.md)
- [Roadmap](roadmap.md)
- [Publication checklist and history blocker](publication_checklist.md)

## Performance evidence

- [Map rendering retrospective](performance/map-performance-retrospective.md)
- [Species search](performance/species_search_benchmark.md)
- [Exact H3 cover/tree pilot and research limits](performance/h3_tree.md)
- [Pair aggregation](performance/pair_aggregation_performance.md)
- [Serving metrics](performance/serving_metrics_performance.md)
- [Tile export](performance/tile_export_performance.md)
- [Spatial hierarchy and simplification](performance/spatial_hierarchy_and_simplification_benchmark.md)
- [25 October FAST continuation event analysis](performance/2026-10-25_fast_run_events.md)
- [Spatial analytics optimization and stage-only cloud benchmarks](performance/spatial_analytics_optimization.md)
- [Read-only cluster resource probe](performance/modi_access_probe_2026-09-23.md)

Historical profiling harnesses and raw reports mentioned in these documents are
kept under local-only `archive/research/`, not in the GitHub code release. Current
validation lives in `tests/`; use `just data-benchmark OUTPUT` for new end-to-end timings.

Optional research: [dated-tree, EDGE and phylogenetic gaps](pipeline/09_edge_prototype.md).
Optional headless enrichment: [scoring/evidence implementation](pipeline/11_scoring_implementation.md)
and [progress/acceptance gates](pipeline/10_implementation_progress.md).
Measured cloud sizing: [resource evidence](pipeline/13_resource_evidence.md).
Completed FAST execution, monitoring and local serving selection:
[25 October run report](pipeline/14_fast_run_report_2026_10_25.md).

## Exploratory notebooks

[Serving export investigations](../notebooks/README.md) cover data completeness,
coarse mapped range and DNA representation, and score-surface sensitivity.
Use invented fixtures for code verification; real derived outputs remain local.

## Research plans and evaluation

These documents propose investigations; they are not implementation specifications
or evidence of a validated global dataset. Optional unmerged work is identified in
the roadmap and serving guide.

- [Mentor-facing roadmap](roadmap-mini.md)
- [Scoring, evidence and compact map output plan](pipeline/10_phylogenetic_scoring_plan.md)
- [GBIF–IUCN concordance proposal](GBIF%E2%80%93IUCN%20Concordance%20Extension%20Idea.md)
- [Pipeline redesign proposal](pipeline/redesign.md)
- [Pipeline redesign progress](pipeline/redesign_progress.md)
- [Remaining performance hypotheses](performance/next_large_gains.md)
- [Optimization evaluation method](performance/pipeline_optimization.md)
