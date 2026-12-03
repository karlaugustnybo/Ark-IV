"""Robustness grid: every score specification as one `A·S` (redesign, research stages).

A research output that changes no default. Each specification is a species
weight vector; stacked, they form `S` (species × specifications) and the cell
scores of all of them are one product with the resolution-3 matrix.

Bucket scores are linear in the 30 exclusive threat × DNA joint flags that
serving already evaluates (`aggregation.metrics.JOINT_METRICS`, system `all`),
so a specification is a 30-vector of joint weights `w` and `S = F·W`. Range
rarity divides each species' weight by its resolution-7 cell count, which is
the one non-linear factor. The factors follow the first pass in
`notebooks/hotspot_robustness.py`; its taxonomy, assessment-window and gap
factors need columns outside the joint flags and are not in this grid yet.

`robustness(c)` is the share of rarity-off specifications under which cell `c`
is in the top share; rarity answers a different question and is reported per
specification only. Ties at the cut follow the notebook: descending score, then
descending cell.
"""

from __future__ import annotations

import itertools
import math
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from scipy import sparse
from scipy.stats import rankdata

from ark_pipeline.aggregation.metrics import JOINT_METRICS, METRIC_INDEX
from ark_pipeline.builders.coarse_cache import (
    DEFAULT_WEIGHTS,
    DNA_SCORE_PREDICATES,
    THREAT_SCORE_PREDICATES,
)
from ark_pipeline.matrix import ops
from ark_pipeline.matrix.incidence import iter_blocks, read_block, read_dimension, unit_tasks

LADDERS = {
    "default": {dna: DEFAULT_WEIGHTS[dna] for dna in DNA_SCORE_PREDICATES},
    "flat": {"gdd": 4.0, "fam": 4.0, "gen": 4.0, "sp": 4.0, "samp": 0.0},
    "exact-species": {"gdd": 4.0, "fam": 1.0, "gen": 2.0, "sp": 4.0, "samp": 0.0},
}
# The first level of every factor is today's default, so specification 0 is the baseline.
FACTORS = {"dd_weight": (DEFAULT_WEIGHTS["dd"], 0.0, 1.0, 4.0), "dna_ladder": tuple(LADDERS), "rarity": ("off", "on")}
TOP_SHARES = (0.01, 0.05, 0.10)
ROBUST_SHARE = 0.05


def specifications() -> list[dict]:
    return [dict(zip(FACTORS, levels, strict=True)) for levels in itertools.product(*FACTORS.values())]


def joint_weights(spec: dict) -> np.ndarray:
    """The 30 joint weights of one specification, in `JOINT_METRICS` order."""
    threat = {name: DEFAULT_WEIGHTS[name] for name in THREAT_SCORE_PREDICATES} | {"dd": float(spec["dd_weight"])}
    ladder = LADDERS[spec["dna_ladder"]]
    return np.array([threat[t] * ladder[d] for t in THREAT_SCORE_PREDICATES for d in DNA_SCORE_PREDICATES])


def species_weights(joints: sparse.csr_array, range_cells: np.ndarray, specs: list[dict]) -> np.ndarray:
    """`S`, species × specifications, from species × 30 joint flags."""
    weights = np.asarray(joints @ np.column_stack([joint_weights(spec) for spec in specs]))
    rarity = np.array([spec["rarity"] == "on" for spec in specs])
    weights[:, rarity] /= np.maximum(range_cells, 1)[:, None]
    return weights


def cell_scores(res3: Path, weights: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(cells, cells × specifications) over a resolution-3 matrix file, in cell order."""
    cells, scores, previous = [], [], None
    for block in iter_blocks(res3):
        if not len(block.cells):
            continue
        if previous is not None and block.cells[0] <= previous:
            raise ValueError("Resolution-3 row groups overlap: a cell was split across work units")
        previous = block.cells[-1]
        cells.append(block.cells)
        scores.append(np.asarray(ops.cell_scores(block, weights)))
    if not cells:
        return np.zeros(0, np.uint64), np.zeros((0, weights.shape[1]))
    return np.concatenate(cells), np.vstack(scores)


def top_mask(cells: np.ndarray, column: np.ndarray, share: float) -> np.ndarray:
    count = max(1, math.ceil(share * len(cells)))
    mask = np.zeros(len(cells), dtype=bool)
    mask[np.lexsort((cells, column))[::-1][:count]] = True
    return mask


def summarize(cells: np.ndarray, scores: np.ndarray, specs: list[dict]) -> tuple[pa.Table, pa.Table, dict]:
    """(per-cell table, per-specification table, headline counts) against specification 0."""
    ranks = np.column_stack([rankdata(-scores[:, j]) for j in range(scores.shape[1])])
    tops = {share: np.column_stack([top_mask(cells, scores[:, j], share) for j in range(scores.shape[1])])
            for share in TOP_SHARES}
    rarity_off = np.array([spec["rarity"] == "off" for spec in specs])
    robust = tops[ROBUST_SHARE][:, rarity_off].mean(axis=1)

    def jaccard(a: np.ndarray, b: np.ndarray) -> float:
        union = (a | b).sum()
        return float((a & b).sum() / union) if union else 1.0

    def spearman(j: int) -> float:
        if np.ptp(ranks[:, 0]) == 0 or np.ptp(ranks[:, j]) == 0:
            return float("nan")
        return float(np.corrcoef(ranks[:, 0], ranks[:, j])[0, 1])

    per_spec = pa.table({
        "specification": pa.array(range(len(specs)), pa.int32()),
        **{name: pa.array([spec[name] for spec in specs]) for name in FACTORS},
        "spearman": pa.array([spearman(j) for j in range(len(specs))]),
        **{f"jaccard_top{round(share * 100)}": pa.array([jaccard(tops[share][:, 0], tops[share][:, j])
                                                        for j in range(len(specs))]) for share in TOP_SHARES},
        "zero_score_in_top5": pa.array([int((tops[0.05][:, j] & (scores[:, j] == 0)).sum()) for j in range(len(specs))],
                                       pa.int32()),
    })
    baseline_top = tops[ROBUST_SHARE][:, 0]
    per_cell = pa.table({"h3_cell": pa.array(cells, pa.uint64()), "baseline_score": pa.array(scores[:, 0]),
                         "baseline_top5": pa.array(baseline_top), "robustness": pa.array(robust)})
    headline = {"cells": len(cells), "specifications": len(specs), "rarity_off_specifications": int(rarity_off.sum()),
                "baseline_top5_cells": int(baseline_top.sum()),
                "core_cells": int((baseline_top & (robust >= 0.95)).sum()),
                "fragile_cells": int((baseline_top & (robust < 0.5)).sum()),
                "entrant_cells": int((~baseline_top & (robust >= 0.5)).sum()),
                "ever_top5_cells": int(tops[ROBUST_SHARE][:, rarity_off].any(axis=1).sum())}
    return per_cell, per_spec, headline


def joint_flags(dimension: np.ndarray, species: Path, systems: Path) -> sparse.csr_array:
    """Species × 30 joint flags (system `all`) aligned to the dimension, by the serving SQL predicates."""
    from ark_pipeline.matrix.metrics import metric_flags

    flags, _ = metric_flags(dimension, species, systems)
    return flags[:, [METRIC_INDEX[f"{name}__all"] for name in JOINT_METRICS]]


def build(matrix_root: Path, res3: Path, species: Path, systems: Path, output: Path) -> dict:
    """Write `output/cells.parquet` and `output/specifications.parquet`; return the headline counts."""
    dimension = read_dimension(matrix_root / "species.parquet")
    range_cells = np.zeros(len(dimension), dtype=np.int64)
    for task in unit_tasks(matrix_root):
        range_cells += ops.species_counts(read_block(*task), len(dimension))
    specs = specifications()
    cells, scores = cell_scores(res3, species_weights(joint_flags(dimension, species, systems), range_cells, specs))
    per_cell, per_spec, headline = summarize(cells, scores, specs)
    output.mkdir(parents=True, exist_ok=True)
    pq.write_table(per_cell, output / "cells.parquet", compression="zstd")
    pq.write_table(per_spec, output / "specifications.parquet", compression="zstd")
    return headline
