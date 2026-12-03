"""The occurrence presence matrix `G`, stored like `A` (redesign §17).

`G` has the layout of `matrix.incidence`: one Parquet file per H3 base cell,
entries `(cell, species, support)` sorted by cell then species, one row group
per resolution-2 unit, and `species` an index into `A`'s species dimension, so
`A` and `G` compare unit by unit. `support` is a bit set of evidence kinds:

- `RECORD`: at least one record that passed the occurrence filters;
- `PRECISE`: at least one of them that itself passes the positional screen
  (`precise_records > 0` in the wide table: stated uncertainty above 0 and at
  most 1 km, not suspected coarse, no suspect-coordinate flag). Coarse or
  suspect records beside it neither set nor clear the bit. This is screened
  support, not verified location, and says nothing about a record's footprint;
- `INTRODUCED`: at least one record GBIF marks introduced, invasive,
  naturalised or managed. Such cells stay in `G`; consumers decide.

GBIF taxa that the mapping does not resolve to exactly one species of the
dimension are never dropped silently: they are written to `unresolved.parquet`
with their record and cell counts and a reason, `unmapped` (no single IUCN
species) or `no-range` (an IUCN species without cells in `A`).
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from ark_pipeline.matrix import cells as h3
from ark_pipeline.matrix.incidence import ENTRY_SCHEMA, MAX_UNIT_ENTRIES, UnitHash, write_dimension

RECORD, PRECISE, INTRODUCED = 1, 2, 4


def _sql_path(path: Path) -> str:
    return str(path).replace("'", "''")


def build_presence(wide: Path, mapping: Path, dimension: np.ndarray, output: Path, *,
                   memory_limit: str = "2GB", threads: int = 4) -> dict:
    """Write `output/res7/base_<n>.parquet`, `output/species.parquet` and `output/unresolved.parquet`.

    `wide` is the GBIF wide table, one file or a glob of per-class files (`taxon_key`, `cell`, `records`,
    `precise_records`, `introduced`, ...). `mapping` has `taxon_key` and
    `iucn_sis_id`; a taxon key listed with two species is unresolved, and two
    taxon keys of one species are merged. `dimension` is `A`'s sorted species
    dimension; mapped species outside it are unresolved too.
    """
    output.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    con.execute(f"SET memory_limit='{memory_limit}'; SET threads={threads}; SET preserve_insertion_order=false")
    con.register("dimension", pa.table({"iucn_sis_id": pa.array(dimension, pa.int64()),
                                        "species": pa.array(np.arange(len(dimension)), pa.uint32())}))
    con.execute(f"""CREATE TEMP TABLE resolved AS
        SELECT taxon_key, any_value(iucn_sis_id) AS iucn_sis_id FROM (
            SELECT DISTINCT CAST(taxon_key AS VARCHAR) AS taxon_key, CAST(iucn_sis_id AS BIGINT) AS iucn_sis_id
            FROM '{_sql_path(mapping)}' WHERE iucn_sis_id IS NOT NULL)
        GROUP BY taxon_key HAVING count(*) = 1""")
    con.execute(f"""CREATE TEMP VIEW keyed AS
        SELECT w.*, r.iucn_sis_id, d.species FROM '{_sql_path(wide)}' w
        LEFT JOIN resolved r USING (taxon_key) LEFT JOIN dimension d USING (iucn_sis_id)""")
    con.execute(f"""COPY (SELECT taxon_key, CASE WHEN any_value(iucn_sis_id) IS NULL THEN 'unmapped' ELSE 'no-range' END AS reason,
                                 CAST(sum(records) AS BIGINT) AS records, CAST(count(*) AS BIGINT) AS cells
                          FROM keyed WHERE species IS NULL GROUP BY taxon_key ORDER BY taxon_key)
                    TO '{_sql_path(output / "unresolved.parquet")}' (FORMAT parquet, COMPRESSION zstd)""")
    write_dimension(output / "species.parquet", dimension)
    reader = con.sql(f"""
        SELECT cell, species, CAST(bit_or({RECORD}
                   | CASE WHEN precise_records > 0 THEN {PRECISE} ELSE 0 END
                   | CASE WHEN introduced > 0 THEN {INTRODUCED} ELSE 0 END) AS UTINYINT) AS support
        FROM keyed WHERE species IS NOT NULL GROUP BY cell, species ORDER BY cell, species""").to_arrow_reader(1 << 20)
    counts = _write_partitions(reader, output / "res7")
    unresolved = {reason: {"taxa": taxa, "records": int(records)} for reason, taxa, records in con.execute(
        f"SELECT reason, count(*), sum(records) FROM '{_sql_path(output / 'unresolved.parquet')}' GROUP BY 1 ORDER BY 1").fetchall()}
    return {**counts, "unresolved": unresolved}


def _write_partitions(reader: pa.RecordBatchReader, root: Path) -> dict:
    """Split one (cell, species)-sorted stream into base-cell files of resolution-2 row groups."""
    root.mkdir(parents=True, exist_ok=True)
    totals = {"bases": 0, "units": 0, "nonzeros": 0}
    hashes: dict[str, str] = {}
    writer: pq.ParquetWriter | None = None
    hasher: UnitHash | None = None
    base, unit, pending = -1, None, []

    def flush() -> None:
        if pending:
            arrays = [np.concatenate(column) for column in zip(*pending, strict=True)]
            if len(arrays[0]) > MAX_UNIT_ENTRIES:
                raise ValueError("A presence work unit exceeds one Parquet row group")
            assert writer is not None and hasher is not None
            writer.write_table(pa.table(arrays, schema=ENTRY_SCHEMA), row_group_size=len(arrays[0]))
            hasher.update(*arrays)
            totals["units"] += 1
            totals["nonzeros"] += len(arrays[0])
            pending.clear()

    def close() -> None:
        if writer is not None:
            flush()
            writer.close()
            temporary = root / f"base_{base}.parquet.tmp"
            temporary.replace(root / f"base_{base}.parquet")
            assert hasher is not None
            hashes[f"base_{base}"] = hasher.hexdigest()

    for batch in reader:
        cells = batch.column("cell").to_numpy().astype(np.uint64)
        species = batch.column("species").to_numpy().astype(np.uint32)
        support = batch.column("support").to_numpy().astype(np.uint8)
        if np.any(h3.resolution(cells) != 7):
            raise ValueError("Presence cells must be resolution 7")
        units = h3.parent(cells, h3.UNIT_RESOLUTION)
        edges = np.flatnonzero(units[1:] != units[:-1]) + 1
        for start, stop in zip(np.concatenate(([0], edges)), np.append(edges, len(units))):
            if units[start] != unit:
                flush()
                unit = units[start]
            cell_base = int(h3.base_cell(cells[start:start + 1])[0])
            if cell_base != base:
                close()
                base = cell_base
                writer = pq.ParquetWriter(root / f"base_{base}.parquet.tmp", ENTRY_SCHEMA, compression="zstd")
                hasher = UnitHash(ENTRY_SCHEMA)
                totals["bases"] += 1
            pending.append((cells[start:stop], species[start:stop], support[start:stop]))
    close()
    return {**totals, "unit_hashes": hashes}
