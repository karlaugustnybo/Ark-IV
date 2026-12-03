"""Equality gates between two builds of the same graph (redesign "Correctness").

Bytes are compared first. Parquet files that differ in bytes are then compared
as row multisets, because encodings and row order are not always stable in the
wrapped stages. PMTiles, DuckDB and Arrow files are compared by content
(`graph/content.py`); any other format that differs in bytes fails. A float tolerance is opt-in and reported per file, never
silently applied: any difference is a bug until proven otherwise.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from ark_pipeline.graph.content import COMPARERS, PASSING, compare_duckdb, differing_columns
from ark_pipeline.graph.identity import file_listing


def _quoted(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def added_columns(before: Path, after: Path) -> list[str] | None:
    """Columns only `after` has, when every `before` column is in it with the same type.

    None when a column was removed or changed type. Order is not compared: an
    added column may sit anywhere.
    """
    old = {f.name: f.type for f in pq.read_schema(before)}
    new = {f.name: f.type for f in pq.read_schema(after)}
    if any(name not in new or new[name] != kind for name, kind in old.items()):
        return None
    return [name for name in new if name not in old]


def compare_parquet(before: Path, after: Path, *, rtol: float = 0.0, ignore: tuple[str, ...] = (),
                    allow_added: bool = False) -> str:
    """identical-rows, within-tolerance, schema-differs or different.

    `ignore` names columns left out of the row comparison (they must still
    exist with the same type), for labels known to differ between two runs.
    With `allow_added`, `after` may have extra columns (redesign step 4: new
    fields alongside served values); the rows are compared over the columns
    of `before`, and `added_columns` lists the rest.
    """
    schema_before, schema_after = pq.read_schema(before), pq.read_schema(after)
    if allow_added:
        if added_columns(before, after) is None:
            return "schema-differs"
    elif [(f.name, f.type) for f in schema_before] != [(f.name, f.type) for f in schema_after]:
        return "schema-differs"
    kept = ", ".join(f'"{f.name}"' for f in schema_before if f.name not in ignore)
    if not kept:
        return "different"
    schema_before = pa.schema([f for f in schema_before if f.name not in ignore])
    a = f"(SELECT {kept} FROM read_parquet({_quoted(before)}))"
    b = f"(SELECT {kept} FROM read_parquet({_quoted(after)}))"
    with duckdb.connect() as connection:
        unmatched = connection.execute(
            f"SELECT count(*) FROM ((SELECT * FROM {a} EXCEPT ALL SELECT * FROM {b}) "
            f"UNION ALL (SELECT * FROM {b} EXCEPT ALL SELECT * FROM {a}))").fetchall()[0][0]
        if unmatched == 0:
            return "identical-rows"
        floats = [f.name for f in schema_before if pa.types.is_floating(f.type)]
        keys = [f'"{f.name}"' for f in schema_before if not pa.types.is_floating(f.type)]
        if not rtol or not floats or not keys:
            return "different"
        order = ", ".join(keys)
        left = connection.sql(f"SELECT * FROM {a} ORDER BY {order}").to_arrow_table()
        right = connection.sql(f"SELECT * FROM {b} ORDER BY {order}").to_arrow_table()
    if len(left) != len(right) or not left.drop_columns(floats).equals(right.drop_columns(floats)):
        return "different"
    for name in floats:
        x = left[name].to_numpy(zero_copy_only=False).astype(float)
        y = right[name].to_numpy(zero_copy_only=False).astype(float)
        if not np.allclose(x, y, rtol=rtol, atol=0.0, equal_nan=True):
            return "different"
    return "within-tolerance"


def parquet_differing_columns(before: Path, after: Path, ignore: tuple[str, ...] = ()) -> list[str]:
    """The columns of `before` whose value multisets differ in `after` (see `content.differing_columns`)."""
    kept = [f.name for f in pq.read_schema(before) if f.name not in ignore]
    with duckdb.connect() as connection:
        return differing_columns(connection, f"read_parquet({_quoted(before)})", f"read_parquet({_quoted(after)})", kept)


def compare_matrices(before: Path, after: Path) -> dict[str, Any]:
    """Two stored matrices by content: the species dimension and every partition's entries.

    Hashes are recomputed from the files, so the result does not rely on either
    build's records. Parquet encoding and row-group layout do not matter.
    """
    from ark_pipeline.matrix.incidence import ENTRY_SCHEMA, UnitHash

    def units(root: Path) -> dict[str, str]:
        dimension = UnitHash(pa.schema([("source_id", pa.int64())]))
        dimension.update(pq.read_table(root / "species.parquet").column("source_id").to_numpy())
        found = {"species": dimension.hexdigest()}
        for path in sorted((root / "res7").glob("base_*.parquet")):
            hasher, file = UnitHash(ENTRY_SCHEMA), pq.ParquetFile(path)
            for group in range(file.num_row_groups):
                table = file.read_row_group(group)
                hasher.update(*(table.column(name).to_numpy() for name in ENTRY_SCHEMA.names))
            found[path.stem] = hasher.hexdigest()
        return found

    old, new = units(before), units(after)
    different = sorted(name for name in set(old) | set(new) if old.get(name) != new.get(name))
    return {"passed": bool(old) and not different, "units": len(set(old) | set(new)), "different": different}


def compare_pairs(pairs: Path, matrix: Path) -> dict[str, Any]:
    """A pair file's distinct (cell, species) set against a matrix's entries.

    Covers hold each cell once per attribute code, so the comparison is of
    sets: how many polygons of one species cover a cell is not kept.
    """
    with duckdb.connect() as connection:
        connection.execute(f"""CREATE TEMP TABLE old AS SELECT DISTINCT h3_index, iucn_sis_id
            FROM read_parquet('{pairs}')""")
        connection.execute(f"""CREATE TEMP TABLE new AS SELECT entry.cell AS h3_index, species.source_id AS iucn_sis_id
            FROM read_parquet('{matrix}/res7/base_*.parquet') entry
            JOIN (SELECT source_id, row_number() OVER () - 1 AS position
                  FROM read_parquet('{matrix}/species.parquet')) species ON species.position = entry.species""")
        counts = {name: connection.execute(f"SELECT count(*), count(DISTINCT iucn_sis_id) FROM {name}").fetchall()[0]
                  for name in ("old", "new")}
        only_old = connection.execute("SELECT count(*) FROM (SELECT * FROM old EXCEPT SELECT * FROM new)").fetchall()[0][0]
        only_new = connection.execute("SELECT count(*) FROM (SELECT * FROM new EXCEPT SELECT * FROM old)").fetchall()[0][0]
    return {"passed": only_old == 0 and only_new == 0 and counts["old"][0] > 0,
            "pairs": {name: found[0] for name, found in counts.items()},
            "species": {name: found[1] for name, found in counts.items()},
            "only_in_pairs": only_old, "only_in_matrix": only_new}


def compare_outputs(before: Path, after: Path, declarations: dict[str, tuple], *, rtol: float = 0.0,
                    ignore: tuple[str, ...] = (), allow_added: bool = False) -> dict[str, Any]:
    """Compare two build roots stage by stage over each stage's declared data files.

    `declarations` maps stage name to (output globs, exclude globs) or, for a
    ported stage whose files moved, (output globs, exclude globs, {new prefix:
    baseline prefix}). A file whose bytes differ and that is not Parquet is
    reported as `bytes-differ` and fails the gate until a content comparison
    for that format exists; PMTiles, DuckDB and Arrow files are compared by
    content and their details listed under `content`. With `allow_added`,
    Parquet files and DuckDB tables may gain columns; each stage lists a
    Parquet file's under `added_columns`. A `different` Parquet file names the
    columns whose values differ under `differing_columns`.
    """
    stages, passed = {}, True
    for name, (outputs, exclude, *moved) in declarations.items():
        prefixes = moved[0] if moved else {}

        def baseline(path: str) -> str:
            for new_prefix, old_prefix in prefixes.items():
                if (path + "/").startswith(new_prefix):
                    return (old_prefix + (path + "/")[len(new_prefix):]).rstrip("/")
            return path

        old = {path: sha for path, sha, _ in file_listing(before, map(baseline, outputs), map(baseline, exclude))}
        new = {baseline(path): (path, sha) for path, sha, _ in file_listing(after, outputs, exclude)}
        files, added, content, differing = {}, {}, {}, {}
        for path in sorted(set(old) | set(new)):
            if path not in old or path not in new:
                files[path] = "only-after" if path in new else "only-before"
            elif old[path] == new[path][1]:
                continue
            elif path.endswith(".parquet"):
                files[path] = compare_parquet(before / path, after / new[path][0], rtol=rtol, ignore=ignore,
                                              allow_added=allow_added)
                if allow_added and files[path] != "schema-differs":
                    added[path] = added_columns(before / path, after / new[path][0]) or []
                if files[path] == "different":
                    differing[path] = parquet_differing_columns(before / path, after / new[path][0], ignore)
            elif path.endswith(".duckdb"):
                content[path] = compare_duckdb(before / path, after / new[path][0], ignore=ignore,
                                               allow_added=allow_added)
                files[path] = content[path]["result"]
            elif Path(path).suffix in COMPARERS:
                content[path] = COMPARERS[Path(path).suffix](before / path, after / new[path][0])
                files[path] = content[path]["result"]
            else:
                files[path] = "bytes-differ"
        ok = bool(old or new) and all(result in PASSING for result in files.values())
        passed = passed and ok
        stages[name] = {"passed": ok, "files": len(set(old) | set(new)),
                        "byte_identical": len(set(old) & set(new)) - sum(1 for p in files if p in old and p in new),
                        "not_byte_identical": files}
        if content:
            stages[name]["content"] = content
        if differing:
            stages[name]["differing_columns"] = differing
        if any(added.values()):
            stages[name]["added_columns"] = {path: columns for path, columns in added.items() if columns}
    return {"passed": passed, "rtol": rtol, "ignored_columns": list(ignore), "allow_added_columns": allow_added,
            "stages": stages}
