"""H3 index arithmetic on arrays. Pure bit operations: no geometry, so no
antimeridian or pentagon cases.

An H3 index stores its resolution in bits 52–55, its base cell in bits 45–51
and one 3-bit digit per resolution below that. A parent keeps the leading
digits and sets the rest to 7, so parents preserve the sort order of children.
"""

from __future__ import annotations

import numpy as np

# Partition resolution P (identity note §2.3): one stored partition per base cell.
PARTITION_RESOLUTION = 0
# Work units inside a partition: one Parquet row group per resolution-2 parent.
# Base cell 52 alone holds ~0.8 billion memberships; units keep any single task
# small. This is stage code, never a runtime setting, so outputs cannot depend
# on worker count or batch size.
UNIT_RESOLUTION = 2
_ONE = np.uint64(1)


def resolution(cells: np.ndarray) -> np.ndarray:
    return ((cells >> np.uint64(52)) & np.uint64(15)).astype(np.uint8)


def base_cell(cells: np.ndarray) -> np.ndarray:
    return ((cells >> np.uint64(45)) & np.uint64(127)).astype(np.uint8)


def parent(cells: np.ndarray, target: int) -> np.ndarray:
    """Parent index at `target`; cells must be at `target` or finer."""
    if not 0 <= target <= 15:
        raise ValueError("H3 resolutions are 0–15")
    unused = (_ONE << np.uint64(3 * (15 - target))) - _ONE
    return (cells & ~(np.uint64(15) << np.uint64(52))) | (np.uint64(target) << np.uint64(52)) | unused
