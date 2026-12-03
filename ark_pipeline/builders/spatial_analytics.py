"""Range denominators and stewardship from retained global memberships.

Outputs are analytical Parquet, never extra base-map metrics. Counts describe
mapped any-touch cells. Jurisdictions may overlap and their fractions need not
sum to one; boundary-touch cell membership is not an exact polygon intersection.
"""

from __future__ import annotations

import multiprocessing
from collections import deque
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import duckdb
import h3ronpy
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import shapely
from h3.api import basic_int as h3_int

from ark_pipeline.aggregation.membership_contract import canonical_memberships
from ark_pipeline.aggregation.pairs import RES3_PARENT_SQL
from ark_pipeline.aggregation.species_lists import SOURCE_BITS, sql_path
from ark_pipeline.builders.coarse_cache import (
    DNA_SCORE_PREDICATES,
    SYSTEM_PREDICATES,
    THREAT_SCORE_PREDICATES,
)
from ark_pipeline.runtime.progress import emit
from ark_pipeline.spatial.boundaries import cell_geometry
from ark_pipeline.tile_spatial import BoundaryBatchIndex

_jurisdiction_indexes: dict[str, BoundaryBatchIndex] = {}


def _initialize_jurisdiction_worker(boundaries: dict[str, Path]) -> None:
    global _jurisdiction_indexes
    _jurisdiction_indexes = {name: BoundaryBatchIndex.from_path(path) for name, path in boundaries.items()}


def _jurisdiction_batch(ids: list[int], indexes: dict[str, BoundaryBatchIndex]) -> pa.Table:
    geometries = mapped_cell_geometries(ids)
    rows = []
    for framework, index in indexes.items():
        hits = index.codes_for_geometries(geometries)
        rows.extend({'h3_index': cell, 'framework': framework, 'code': code}
                    for cell, codes in zip(ids, hits, strict=True) for code in codes)
    return pa.Table.from_pylist(rows, schema=pa.schema([
        ('h3_index', pa.uint64()), ('framework', pa.string()), ('code', pa.string())]))


def _jurisdiction_worker(ids: list[int]) -> pa.Table:
    if not _jurisdiction_indexes:
        raise RuntimeError('Jurisdiction worker was not initialized')
    return _jurisdiction_batch(ids, _jurisdiction_indexes)


def mapped_cell_geometries(cells: list[int]) -> np.ndarray:
    """Batch ordinary H3 polygons without a GeoJSON round trip.

    Use the same H3 C boundary coordinates as the tile path. Rings crossing the
    dateline or winding around a pole retain the shared clipping contract.
    """
    geometries = np.empty(len(cells), dtype=object)
    groups = {}
    for index, cell in enumerate(cells):
        ring = [(longitude, latitude) for latitude, longitude in h3_int.cell_to_boundary(cell)]
        longitudes = [point[0] for point in ring]
        if max(longitudes) - min(longitudes) > 180:
            geometries[index] = cell_geometry(format(cell, 'x'))
        else:
            groups.setdefault(len(ring), []).append((index, ring))
    for group in groups.values():
        indices, rings = zip(*group, strict=True)
        geometries[list(indices)] = shapely.polygons(rings)
    return geometries


def execute_cell_reduction(connection: duckdb.DuckDBPyConnection, query: str, canonical: bool) -> None:
    """Keep narrow cell dimensions on the hash-build side of canonical joins.

    Row-count estimates miss the size of the species-list column. Building a
    hash table of those lists can exhaust memory even when dimension joins fit.
    Scope the documented join-order controls to this reduction and restore the
    caller's settings on both success and failure.
    """
    if not canonical:
        connection.execute(query)
        return
    previous = connection.execute("SELECT current_setting('disabled_optimizers')").fetchall()[0][0]
    disabled = ','.join(dict.fromkeys([*[v for v in previous.split(',') if v],
                                      'join_order', 'build_side_probe_side']))
    connection.execute('SET disabled_optimizers=?', [disabled])
    try:
        connection.execute(query)
    finally:
        connection.execute('SET disabled_optimizers=?', [previous])


def build_jurisdictions(connection: duckdb.DuckDBPyConnection, list_paths: list[Path],
                        boundaries: dict[str, Path], output: Path, *, batch_cells: int = 4096,
                        workers: int = 1) -> dict:
    """Intersect mapped cells with pinned catalogues using the tile boundary policy.

    Scan cell IDs without expanding species lists. Overlapping jurisdictions are
    retained independently; this measures cell membership, not land-area shares.
    """
    if not boundaries or not list_paths or batch_cells < 1 or workers < 1:
        raise ValueError('Require boundary catalogues, memberships and a positive batch size')
    indexes = {name: BoundaryBatchIndex.from_path(path) for name, path in boundaries.items()}
    if any(not name or not index.codes or any(not code for code in index.codes) or len(set(index.codes)) != len(index.codes) for name, index in indexes.items()):
        raise ValueError('Boundary frameworks and codes must be nonempty and unique')
    schema = pa.schema([('h3_index', pa.uint64()), ('framework', pa.string()), ('code', pa.string())])
    source = '[' + ','.join(sql_path(p) for p in list_paths) + ']'
    query = f'SELECT DISTINCT h3_cell FROM read_parquet({source}, hive_partitioning=false) WHERE len(species_ids)>0 ORDER BY h3_cell'
    temporary = output.with_suffix('.tmp')
    cells = relationships = 0
    def publish(table: pa.Table, count: int, writer: pq.ParquetWriter) -> None:
        nonlocal cells, relationships
        writer.write_table(table)
        cells += count
        relationships += len(table)
        emit(phase='Mapped-cell jurisdiction intersections', completed=cells,
             unit='mapped cells', jurisdiction_memberships=relationships)

    with connection.sql(query).to_arrow_reader(batch_cells) as reader, pq.ParquetWriter(temporary, schema, compression='zstd') as writer:
        pool = ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context('spawn'),
                                   initializer=_initialize_jurisdiction_worker, initargs=(boundaries,)) if workers > 1 else None
        pending = deque()
        try:
            for batch in reader:
                ids = batch.column(0).to_pylist()
                if any(v is None or ((v >> 52) & 15) != 7 for v in ids):
                    raise ValueError('Jurisdictions require nonnull resolution-7 cells')
                if pool:
                    pending.append((pool.submit(_jurisdiction_worker, ids), len(ids)))
                    # Ordered, bounded batches keep output deterministic and
                    # memory independent of the complete cell population.
                    if len(pending) >= 2 * workers:
                        future, count = pending.popleft()
                        publish(future.result(), count, writer)
                else:
                    publish(_jurisdiction_batch(ids, indexes), len(ids), writer)
            for future, count in pending:
                publish(future.result(), count, writer)
        finally:
            if pool:
                for future, _ in pending:
                    future.cancel()
                pool.shutdown(wait=True, cancel_futures=True)
    temporary.replace(output)
    return {'cells': cells, 'jurisdiction_memberships': relationships,
            'boundary_policy': 'tile-any-intersection-antimeridian-safe-v1'}


def build_spatial_analytics(connection: duckdb.DuckDBPyConnection, list_paths: list[Path],
                            output: Path, *, profile: str, membership_generation: str,
                            coverage_status: str, jurisdictions: Path | None = None,
                            weights: Path | None = None,
                            omissions: Path | None = None,
                            support_paths: list[Path] | None = None,
                            species: tuple[Path, Path] | None = None) -> dict:
    """Caller pins complete inputs; DuckDB sort/group work can spill to scratch.

    coverage_status is explicit (complete/partial/unknown). It must describe the
    supplied global generation, never the currently selected viewport.
    support_paths are the generation's resolution-7 source-support partitions;
    without them `point_only` stays unknown. species is the serving
    (species.parquet, species_systems.parquet) pair used for map rarity sums.
    """
    if coverage_status not in ('complete', 'partial', 'unknown') or not profile or not membership_generation:
        raise ValueError('Require explicit profile, generation and coverage status')
    if not list_paths:
        raise ValueError('No global membership inputs')
    output.mkdir(parents=True, exist_ok=False)
    source = '[' + ','.join(sql_path(p) for p in list_paths) + ']'
    emit('phase', phase='Prove canonical membership uniqueness', force=True)
    canonical = canonical_memberships(list_paths, 7)
    connection.execute(f"""CREATE OR REPLACE TEMP VIEW analytical_pairs AS
        SELECT {'' if canonical else 'DISTINCT'} h3_cell::UBIGINT AS h3_index, unnest(species_ids)::BIGINT AS iucn_sis_id
        FROM read_parquet({source}, hive_partitioning=false)""")
    invalid = 0 if canonical else connection.execute('SELECT count(*) FROM analytical_pairs WHERE ((h3_index >> 52) & 15) != 7 OR h3_index IS NULL OR iucn_sis_id IS NULL').fetchall()[0][0]
    if invalid:
        raise ValueError('Global denominators require nonnull resolution-7 memberships')
    areas_path = output / 'cell_areas.parquet'
    emit('phase', phase='Mapped-cell areas', force=True)
    area_query = (f'SELECT h3_cell AS h3_index FROM read_parquet({source}, hive_partitioning=false) WHERE len(species_ids)>0 ORDER BY h3_cell'
                  if canonical else 'SELECT DISTINCT h3_index FROM analytical_pairs ORDER BY h3_index')
    reader = connection.sql(area_query).to_arrow_reader(65536)
    schema = pa.schema([('h3_index', pa.uint64()), ('cell_area_km2', pa.float64())])
    with reader, pq.ParquetWriter(areas_path, schema, compression='zstd') as writer:
        for batch in reader:
            areas = np.asarray(h3ronpy.cells_area_km2(batch['h3_index']))
            writer.write_table(pa.Table.from_arrays([batch['h3_index'], pa.array(areas)], schema=schema))
    connection.execute(f"CREATE OR REPLACE TEMP VIEW analytical_areas AS SELECT * FROM read_parquet({sql_path(areas_path)})")
    metadata = ', '.join(f"'{v.replace(chr(39), chr(39)*2)}'::VARCHAR AS {k}" for k, v in {
        'spatial_profile': profile, 'membership_generation': membership_generation,
        'coverage_status': coverage_status, 'denominator': 'global-res7-distinct-mapped-cells-v1'}.items())
    omission_columns = 'NULL::BIGINT AS missing_basin_relationships, NULL::BOOLEAN AS affected_by_missing_basins'
    omission_join = ''
    if omissions:
        # Preserve affected species even when none of their basins were mapped.
        omitted = output / 'omitted_species.parquet'
        connection.execute(f"""COPY (SELECT iucn_sis_id::BIGINT AS iucn_sis_id,
            count(DISTINCT hybas_id)::BIGINT AS missing_basin_relationships
            FROM read_parquet({sql_path(omissions)})
            WHERE reason='missing_geometry' GROUP BY 1 ORDER BY 1)
            TO {sql_path(omitted)} (FORMAT PARQUET, COMPRESSION ZSTD)""")
        omission_join = f'LEFT JOIN read_parquet({sql_path(omitted)}) o USING(iucn_sis_id)'
        omission_columns = '''coalesce(o.missing_basin_relationships, 0)::BIGINT AS missing_basin_relationships,
            (o.missing_basin_relationships IS NOT NULL) AS affected_by_missing_basins'''
    point_column, point_join = 'NULL::BOOLEAN AS point_only', ''
    if support_paths:
        support = '[' + ','.join(sql_path(p) for p in support_paths) + ']'
        # Point-only: no polygon or basin supplied any mapped cell. An unknown
        # route leaves the flag unknown rather than false.
        connection.execute(f"""CREATE OR REPLACE TEMP VIEW analytical_support AS
            SELECT iucn_sis_id::BIGINT AS iucn_sis_id, bit_or(source_support) AS mask
            FROM read_parquet({support}) GROUP BY 1""")
        point_join = 'LEFT JOIN analytical_support s USING(iucn_sis_id)'
        point_column = (f"CASE WHEN s.mask IS NULL OR s.mask & {SOURCE_BITS['unknown']} != 0 THEN NULL "
                        f"ELSE s.mask = {SOURCE_BITS['point']} END AS point_only")
    ranges = output / 'species_ranges.parquet'
    emit('phase', phase='Global species range denominators', force=True)
    # Attach cell-level values before expanding the species lists. Range
    # metadata is joined only after the jurisdiction memberships are reduced.
    range_memberships = (f'''SELECT unnest(species_ids)::BIGINT AS iucn_sis_id,
        cell_area_km2 FROM read_parquet({source}, hive_partitioning=false)
        JOIN analytical_areas ON h3_cell=h3_index''' if canonical else
        'SELECT iucn_sis_id, cell_area_km2 FROM analytical_pairs JOIN analytical_areas USING(h3_index)')
    execute_cell_reduction(connection, f"""COPY (WITH mapped AS (SELECT iucn_sis_id, count(*)::BIGINT AS global_cell_count,
        sum(cell_area_km2)::DOUBLE AS global_mapped_area_km2, {metadata}
        FROM ({range_memberships})
        GROUP BY iucn_sis_id)
        SELECT mapped.*, {omission_columns}, {point_column}
        FROM mapped {omission_join} {point_join} ORDER BY iucn_sis_id)
        TO {sql_path(ranges)} (FORMAT PARQUET, COMPRESSION ZSTD)""", canonical)
    result = {'species': pq.read_metadata(ranges).num_rows, 'range_bytes': ranges.stat().st_size,
              'membership_strategy': 'validated-canonical' if canonical else 'distinct',
              'coverage_status': coverage_status, 'spatial_profile': profile,
              'membership_generation': membership_generation}
    if jurisdictions:
        emit('phase', phase='Jurisdiction stewardship aggregation', force=True)
        # Input: distinct-cell jurisdiction catalogue, not range geometry.
        if connection.execute(f'''SELECT count(*) FROM read_parquet({sql_path(jurisdictions)})
            WHERE h3_index IS NULL OR ((h3_index::UBIGINT >> 52) & 15) != 7
                OR framework IS NULL OR framework='' OR code IS NULL OR code='' ''').fetchall()[0][0]:
            raise ValueError('Jurisdictions require nonnull resolution-7 cells, frameworks and codes')
        stewardship_memberships = (f'''SELECT unnest(species_ids)::BIGINT AS iucn_sis_id,
            b.framework, b.code, a.cell_area_km2
            FROM read_parquet({source}, hive_partitioning=false) cells
            JOIN boundaries b ON cells.h3_cell=b.h3_index
            JOIN analytical_areas a ON cells.h3_cell=a.h3_index''' if canonical else
            '''SELECT p.iucn_sis_id, b.framework, b.code, a.cell_area_km2
            FROM analytical_pairs p JOIN boundaries b USING(h3_index)
            JOIN analytical_areas a USING(h3_index)''')
        execute_cell_reduction(connection, f"""COPY (WITH boundaries AS (
            SELECT DISTINCT h3_index::UBIGINT AS h3_index, framework, code
            FROM read_parquet({sql_path(jurisdictions)})),
            local_ranges AS (
                SELECT iucn_sis_id, framework, code,
                    count(*)::BIGINT AS jurisdiction_cells,
                    sum(cell_area_km2)::DOUBLE AS jurisdiction_area_km2
                FROM ({stewardship_memberships})
                GROUP BY iucn_sis_id, framework, code)
            SELECT local.iucn_sis_id, local.framework, local.code,
                local.jurisdiction_cells,
                local.jurisdiction_cells::DOUBLE / r.global_cell_count AS mapped_cell_fraction,
                local.jurisdiction_area_km2 / r.global_mapped_area_km2 AS mapped_area_fraction,
                r.global_cell_count, r.coverage_status, r.spatial_profile, r.membership_generation
            FROM local_ranges local
            JOIN read_parquet({sql_path(ranges)}) r USING(iucn_sis_id)
            ORDER BY local.iucn_sis_id, local.framework, local.code)
            TO {sql_path(output / 'stewardship.parquet')} (FORMAT PARQUET, COMPRESSION ZSTD)""", canonical)
    if weights:
        connection.execute(f"CREATE OR REPLACE TEMP VIEW analytical_weights AS SELECT * FROM read_parquet({sql_path(weights)})")
        if connection.execute('SELECT count(*) FROM (SELECT iucn_sis_id FROM analytical_weights GROUP BY 1 HAVING count(*)>1)').fetchall()[0][0]:
            raise ValueError('Duplicate species weights')
        if connection.execute('SELECT count(*) FROM analytical_weights WHERE weight < 0 OR NOT isfinite(weight)').fetchall()[0][0]:
            raise ValueError('Weights must be finite and nonnegative')
        fine = output / 'range_rarity_res7.parquet'
        connection.execute(f"""COPY (SELECT p.h3_index,
            sum(w.weight / r.global_cell_count)::DOUBLE AS range_rarity,
            count(w.weight)::BIGINT AS scored_species,
            count(*) - count(w.weight) AS unscored_species, {metadata}
            FROM analytical_pairs p JOIN read_parquet({sql_path(ranges)}) r USING(iucn_sis_id)
            LEFT JOIN analytical_weights w USING(iucn_sis_id)
            GROUP BY p.h3_index ORDER BY p.h3_index)
            TO {sql_path(fine)} (FORMAT PARQUET, COMPRESSION ZSTD)""")
        # Deliberately sum fine contributions: one global unit budget per species.
        # This differs from coarse distinct-species DNA-gap aggregation.
        connection.execute(f"""COPY (SELECT {RES3_PARENT_SQL} AS h3_index,
            sum(range_rarity)::DOUBLE AS range_rarity,
            sum(scored_species)::BIGINT AS scored_memberships,
            sum(unscored_species)::BIGINT AS unscored_memberships, {metadata}
            FROM read_parquet({sql_path(fine)}) GROUP BY 1 ORDER BY 1)
            TO {sql_path(output / 'range_rarity_res3.parquet')} (FORMAT PARQUET, COMPRESSION ZSTD)""")
    if species:
        emit('phase', phase='Range-rarity map sums', force=True)
        result['rarity_species'] = build_rarity_sums(connection, ranges, *species, output, metadata)
    areas_path.unlink()
    return result


def classify_rarity_species(connection: duckdb.DuckDBPyConnection, ranges: Path, species: Path,
                            systems: Path) -> None:
    """Create temp table `rarity_species`: one row per scored species and system.

    Columns: iucn_sis_id, system, threat, dna, share (1/N_s), point_only.
    Shared by the SQL builder and the matrix port so both use one classification.
    """
    threat = ' '.join(f"WHEN {sql} THEN '{key}'" for key, sql in THREAT_SCORE_PREDICATES.items())
    dna = ' '.join(f"WHEN {sql} THEN '{key}'" for key, sql in DNA_SCORE_PREDICATES.items())
    by_system = ' UNION ALL '.join(
        f"SELECT iucn_sis_id, '{name}' AS system, threat, dna, share, point_only FROM classified WHERE {sql}"
        for name, sql in SYSTEM_PREDICATES.items())
    connection.execute(f"""CREATE OR REPLACE TEMP TABLE rarity_species AS
        WITH info AS (
            SELECT try_cast(gbif_accepted_id AS BIGINT) AS iucn_sis_id, *
            FROM read_parquet({sql_path(species)})
            WHERE cast(try_cast(gbif_accepted_id AS BIGINT) AS VARCHAR) = gbif_accepted_id),
        flags AS (
            SELECT gbif_accepted_id,
                bool_or(system = 'Terrestrial') AS is_terrestrial,
                bool_or(system = 'Freshwater') AS is_freshwater,
                bool_or(system = 'Marine') AS is_marine
            FROM read_parquet({sql_path(systems)}) GROUP BY 1),
        classified AS (
            SELECT r.iucn_sis_id, 1.0 / r.global_cell_count AS share,
                coalesce(r.point_only, false) AS point_only,
                CASE {threat} END AS threat, CASE {dna} END AS dna,
                coalesce(f.is_terrestrial, false) AS is_terrestrial,
                coalesce(f.is_freshwater, false) AS is_freshwater,
                coalesce(f.is_marine, false) AS is_marine
            FROM read_parquet({sql_path(ranges)}) r
            JOIN info USING(iucn_sis_id)
            LEFT JOIN flags f USING(gbif_accepted_id))
        SELECT * FROM ({by_system}) WHERE threat IS NOT NULL AND dna IS NOT NULL""")


def build_rarity_sums(connection: duckdb.DuckDBPyConnection, ranges: Path, species: Path,
                      systems: Path, output: Path, metadata: str) -> int:
    """Write per-cell sums of 1/N_s by system and threat/DNA bucket.

    These are the sufficient statistics for a range-rarity map with editable
    weights: score(c) = sum(w_threat * w_dna * rarity) over the 30 buckets, and
    adding `point_only_rarity` includes point-only species (unknown support
    counts as not point-only). Bucket predicates are the base map's, so species
    outside them contribute nothing. Only nonzero buckets get rows. Coarse cells
    sum their fine rows, so each scored species totals one unit per resolution.
    """
    classify_rarity_species(connection, ranges, species, systems)
    fine = output / 'rarity_sums_res7.parquet'
    connection.execute(f"""COPY (SELECT p.h3_index, s.system, s.threat, s.dna,
            coalesce(sum(s.share) FILTER (WHERE NOT s.point_only), 0)::DOUBLE AS rarity,
            coalesce(sum(s.share) FILTER (WHERE s.point_only), 0)::DOUBLE AS point_only_rarity,
            {metadata}
        FROM analytical_pairs p JOIN rarity_species s USING(iucn_sis_id)
        GROUP BY ALL ORDER BY 1, 2, 3, 4)
        TO {sql_path(fine)} (FORMAT PARQUET, COMPRESSION ZSTD)""")
    connection.execute(f"""COPY (SELECT {RES3_PARENT_SQL} AS h3_index, system, threat, dna,
            sum(rarity)::DOUBLE AS rarity, sum(point_only_rarity)::DOUBLE AS point_only_rarity,
            {metadata}
        FROM read_parquet({sql_path(fine)}) GROUP BY ALL ORDER BY 1, 2, 3, 4)
        TO {sql_path(output / 'rarity_sums_res3.parquet')} (FORMAT PARQUET, COMPRESSION ZSTD)""")
    return connection.execute('SELECT count(DISTINCT iucn_sis_id) FROM rarity_species').fetchall()[0][0]


def support_summary(connection, support_paths: list[Path], h3_index: int) -> dict:
    """Overlapping source-route fractions over distinct selected-cell species."""
    source = '[' + ','.join(sql_path(p) for p in support_paths) + ']'
    rows = connection.execute(f"""WITH species AS (
        SELECT iucn_sis_id, bit_or(source_support) AS mask
        FROM read_parquet({source}) WHERE h3_index=? GROUP BY 1)
        SELECT count(*), count(*) FILTER(WHERE mask & 1 != 0),
        count(*) FILTER(WHERE mask & 2 != 0), count(*) FILTER(WHERE mask & 4 != 0),
        count(*) FILTER(WHERE bit_count(mask & 7)>1), count(*) FILTER(WHERE mask=0 OR mask & 8 != 0)
        FROM species""", [h3_index]).fetchall()[0]
    counts = dict(zip(('species', 'polygon', 'point', 'hydrobasin', 'multiple', 'unknown'), rows))
    return {**counts, 'fractions': {k: v / rows[0] if rows[0] else None for k, v in counts.items() if k != 'species'},
            'interpretation': 'source support; overlapping fractions, not biological confidence'}
