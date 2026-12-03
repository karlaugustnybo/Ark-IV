"""Membership generation contracts: a checked, pinned publication and serving-list uniqueness."""

from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from ark_pipeline.runtime.provenance import sha256


def canonical_memberships(paths: list[Path], resolution: int) -> bool:
    """Validate disjoint, sorted base-cell parts; otherwise request SQL DISTINCT.

    Conventional serving parts must satisfy their contract, including sorted
    unique species within each cell. Arbitrary/overlapping inputs retain the
    generic DISTINCT path. Bounded Arrow batches keep memory independent of the
    number of relationships in the complete generation.
    """
    matches = [re.fullmatch(r'base_(\d+)\.parquet', p.name) for p in paths]
    if resolution != 7 or not paths or not all(matches):
        return False
    bases = [int(m.group(1)) for m in matches if m]
    if len(set(bases)) != len(bases):
        return False
    for path, base in zip(paths, bases):
        if not 0 <= base <= 121:
            raise ValueError('Invalid canonical membership base cell')
        previous = None
        for batch in pq.ParquetFile(path).iter_batches(batch_size=1024, columns=['h3_cell', 'species_ids']):
            cells, lists = batch.column(0), batch.column(1)
            if (cells.null_count or lists.null_count or
                    not pa.types.is_uint64(cells.type) or
                    not (pa.types.is_list(lists.type) or pa.types.is_large_list(lists.type)) or
                    not pa.types.is_integer(lists.type.value_type)):
                raise ValueError('Invalid canonical membership schema/nulls')
            indices = cells.to_numpy(zero_copy_only=False)
            if len(indices):
                if (np.any(((indices >> 52) & 15) != resolution) or
                        np.any(((indices >> 45) & 127) != base) or
                        np.any(indices[1:] <= indices[:-1]) or
                        (previous is not None and int(indices[0]) <= previous)):
                    raise ValueError('Canonical membership cells must be sorted, unique and in their resolution/base')
                previous = int(indices[-1])
            offsets = lists.offsets.to_numpy(zero_copy_only=False)
            start = int(offsets[0])
            values = lists.values.slice(start, int(offsets[-1]) - start)
            if values.null_count:
                raise ValueError('Null canonical membership species')
            species = values.to_numpy(zero_copy_only=False)
            if pa.types.is_unsigned_integer(values.type) and np.any(species > np.iinfo(np.int64).max):
                raise ValueError('Canonical species ID exceeds signed BIGINT')
            if len(species) > 1:
                ordered = species[1:] > species[:-1]
                # Adjacent rows need not be ordered relative to one another.
                boundaries = offsets[1:-1] - start - 1
                boundaries = boundaries[(boundaries >= 0) & (boundaries < len(ordered))]
                ordered[boundaries] = True
                if not ordered.all():
                    raise ValueError('Canonical species lists must be sorted and unique')
    return True


def checked_memberships(path: Path, profile: str | None = None) -> tuple[Path, str, list[Path]]:
    """Pin a complete publication and reject unreceipted fine partitions."""
    source = path.resolve(strict=True)
    source_receipt = source / 'receipt.json'
    receipt_hash = sha256(source_receipt)
    saved = json.loads(source_receipt.read_text())
    relation = saved.get('identity', {}).get('relations', {})
    stages = relation.get('archive_stages', {})
    profile_ids = {stage.get('semantic_profile', {}).get('id') for stage in stages.values()}
    if relation.get('semantic_profile', {}).get('id'):
        profile_ids.add(relation['semantic_profile']['id'])
    profile_ids.discard(None)
    if profile is not None and profile_ids and profile_ids != {profile}:
        raise ValueError('Selected profile differs from the pinned memberships')
    inputs = {name: source / entry['filename'] for name, entry in saved['outputs'].items()}
    # Verify the complete membership publication, including retained support.
    for name, path in inputs.items():
        if not path.resolve().is_relative_to(source) or not path.is_file() or sha256(path) != saved['outputs'][name]['sha256']:
            raise ValueError('Membership generation is incomplete or corrupt')
    if saved.get('status') != 'passed':
        raise ValueError('Membership generation has not passed validation')
    fine = sorted((source / 'res7_merged_parts').glob('*.parquet'))
    recorded_fine = {p.resolve() for p in inputs.values() if p.parent == source / 'res7_merged_parts'}
    if not fine or {p.resolve() for p in fine} != recorded_fine:
        raise ValueError('Membership generation contains missing or unreceipted fine partitions')
    if sha256(source_receipt) != receipt_hash:
        raise ValueError('Membership receipt changed during validation')
    return source, receipt_hash, fine
