"""Aggregations as operations on blocks of `A` (redesign §6, §7, §9).

Every function takes one work unit and returns a partial result that the caller
combines across units in unit order. Float sums therefore have one fixed
order, and results cannot depend on how many workers ran the units.

With `A` cells × species, `s` a species vector and `Z` zones × cells:
species totals are `Aᵀ·v`, cell scores `A·s`, zone totals `Z·A`.
"""

from __future__ import annotations

import numpy as np
from scipy import sparse

from ark_pipeline.matrix import cells as h3
from ark_pipeline.matrix.incidence import Block


def species_counts(block: Block, species_count: int) -> np.ndarray:
    """Aᵀ·1: cells per species."""
    return np.bincount(block.species, minlength=species_count).astype(np.int64)


def species_totals(block: Block, species_count: int, cell_values: np.ndarray) -> np.ndarray:
    """Aᵀ·v for a per-cell value such as area, accumulated in cell order."""
    return np.bincount(block.species, weights=np.repeat(cell_values, block.row_lengths), minlength=species_count)


def species_support(block: Block, species_count: int) -> np.ndarray:
    """Bitwise OR of entry support per species."""
    # One pass: mark each (species, support value) seen, then OR the values per species.
    # Five route bits: `species_lists.SOURCE_BITS`.
    if len(block.support) and int(block.support.max()) >= 32:
        raise ValueError("Support uses more route bits than SOURCE_BITS defines")
    seen = np.zeros(species_count * 32, dtype=bool)
    seen[block.species.astype(np.intp) * 32 + block.support] = True
    return np.bitwise_or.reduce(np.where(seen.reshape(species_count, 32), np.arange(32, dtype=np.uint8), 0), axis=1)


def cell_scores(block: Block, scores: np.ndarray) -> np.ndarray:
    """A·S for one score vector or a species × columns matrix (dense or sparse)."""
    return block.matrix(scores.shape[0]) @ scores


def parent_slices(block: Block, resolution: int) -> list[Block]:
    """The block split at its parent cells: one view per parent, in cell order.

    Row-wise results (`cell_scores`) and parent unions (`coarsen`) of the
    slices, concatenated, equal those of the whole block; a slice's
    temporaries scale with one parent instead of the whole unit.
    """
    if not len(block.cells):
        return [block]
    cell_parents = h3.parent(block.cells, resolution)
    bounds = np.append(np.flatnonzero(np.concatenate(([True], cell_parents[1:] != cell_parents[:-1]))),
                       len(block.cells))
    return [Block(block.cells[a:b], block.indptr[a:b + 1] - block.indptr[a],
                  block.species[block.indptr[a]:block.indptr[b]], block.support[block.indptr[a]:block.indptr[b]])
            for a, b in zip(bounds[:-1], bounds[1:], strict=True)]


def coarsen(block: Block, resolution: int, dense_limit: int = 1 << 28) -> Block:
    """Membership at a coarser resolution: the species *union* over child cells.

    A species in several children of one parent counts once, and its support
    is the OR of the children's. Never a sum.

    With few parents (a work unit holds seven resolution-3 cells) the union is
    one scatter into a parents × species × support-value table; `dense_limit`
    bounds that table's size, beyond which entries are sorted instead. Both
    routes return the same block.
    """
    if not len(block.cells):
        return block
    cell_parents = h3.parent(block.cells, resolution)
    starts = np.flatnonzero(np.concatenate(([True], cell_parents[1:] != cell_parents[:-1])))
    parents = cell_parents[starts]
    if np.any(parents[1:] <= parents[:-1]):
        raise ValueError("Parent cells are not increasing in cell order")
    parent_row = np.repeat(np.arange(len(parents)), np.diff(np.append(starts, len(cell_parents))))
    species_count = int(block.species.max()) + 1
    keys = np.repeat(parent_row, block.row_lengths).astype(np.int64) * species_count + block.species
    if len(parents) * species_count * 16 <= dense_limit and int(block.support.max()) < 16:
        seen = np.zeros((len(parents), species_count, 16), dtype=bool)
        seen.reshape(-1)[keys * 16 + block.support] = True
        rows, species = np.nonzero(seen.any(axis=2))
        support = np.bitwise_or.reduce(np.where(seen, np.arange(16, dtype=np.uint8), 0), axis=2)[rows, species]
    else:
        order = np.argsort(keys, kind="stable")
        ordered = keys[order]
        first = np.flatnonzero(np.concatenate(([True], ordered[1:] != ordered[:-1])))
        rows, species = ordered[first] // species_count, ordered[first] % species_count
        support = np.bitwise_or.reduceat(block.support[order], first)
    indptr = np.searchsorted(rows, np.arange(len(parents) + 1)).astype(np.int64)
    return Block(parents, indptr, species.astype(np.uint32), support)


def zone_matrix(block: Block, zone_cells: np.ndarray, zone_ids: np.ndarray, zone_count: int) -> sparse.csr_array:
    """Zᵀ for this block: block cells × zones, from (cell, zone) memberships.

    Memberships of cells outside the block are ignored; a cell may lie in
    several zones. Duplicate memberships count once.
    """
    rows = np.searchsorted(block.cells, zone_cells)
    inside = rows < len(block.cells)
    inside[inside] = block.cells[rows[inside]] == zone_cells[inside]
    pairs = np.unique(np.stack([rows[inside], zone_ids[inside]]), axis=1)
    return sparse.csr_array((np.ones(pairs.shape[1]), (pairs[0], pairs[1])), shape=(len(block.cells), zone_count))


def zone_species(block: Block, cells_by_zone: sparse.csr_array, species_count: int,
                 cell_values: np.ndarray | None = None) -> sparse.csr_array:
    """Z·A (cells per zone and species), or Z·diag(v)·A for a per-cell value.

    Returned as species × zones with sorted indices. These partial results are
    additive across blocks because each cell belongs to exactly one block; the
    species *union* over a zone is the pattern of the summed matrix.
    """
    incidence = block.matrix(species_count)
    if cell_values is not None:
        incidence = sparse.csr_array((np.repeat(cell_values, block.row_lengths), block.species, block.indptr),
                                     shape=incidence.shape)
    product = (incidence.T @ cells_by_zone).tocsr()
    product.sort_indices()
    return product
