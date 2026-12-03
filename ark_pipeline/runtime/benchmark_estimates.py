"""Shared benchmark helpers: polygon size bands, duration text and a verified stage calibration."""

from __future__ import annotations

import math
from pathlib import Path

from ark_pipeline.runtime.provenance import code_fingerprint

SIZE_BREAKS = (1e-10, 1e-9, 1e-8, 1e-7, 1e-6, 1e-5, 1e-4, 3e-4,
               1e-3, 3e-3, 1e-2, 3e-2, 1e-1, 3e-1, 1., 3., 10., 30.,
               100., 300., 1000., 3000., 10000.)


def spatial_calibration(baseline: dict, mode: str | None) -> dict | None:
    """Use a full-input stage measurement only for its mode and producer code."""
    prior = baseline.get('spatial_calibration')
    if mode not in {'fast', 'precise'} or not isinstance(prior, dict) or prior.get('mode') != mode or baseline.get('mode') != mode:
        return None
    seconds = prior.get('estimated_seconds')
    if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:
        return None
    if not all(isinstance(prior.get(key), str) for key in ('source', 'limitations')):
        return None
    root = Path(__file__).resolve().parents[1]
    paths = [root / name for name in ('builders/spatial_analytics.py',
        'aggregation/membership_contract.py', 'tile_spatial.py', 'tiles.py',
        'spatial/boundaries.py', 'builders/coarse_cache.py')]
    if prior.get('code_sha256') != code_fingerprint(paths):
        return None
    return prior


def duration(seconds: float | None) -> str:
    if seconds is None:
        return "unavailable"
    return f"{seconds / 3600:.2f} h" if seconds >= 3600 else f"{seconds / 60:.2f} min" if seconds >= 60 else f"{seconds:.2f} s"
