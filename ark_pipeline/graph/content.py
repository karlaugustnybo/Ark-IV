"""Content comparison for the non-Parquet artifacts the gate meets (redesign step 5).

Tile archives, DuckDB files and Arrow snapshots are not byte-stable: tippecanoe
records its command line (with output paths) in the archive metadata, and a
DuckDB file's block layout depends on write history. These functions compare
what a consumer reads instead.

- PMTiles: every addressed tile ID, each tile decoded from Mapbox Vector Tile
  into per-layer feature multisets of (id, type, properties, geometry
  commands). Feature order inside a layer, tile compression and directory
  layout do not matter. The archive's zoom range and the declared vector layers
  must agree; the generator's options are not compared.
- DuckDB: the same tables with the same column names and types, and equal row
  multisets per table.
- Arrow IPC files: equal schemas and equal row multisets.

Only gzip and uncompressed PMTiles are read; tippecanoe writes gzip.
"""

from __future__ import annotations

import gzip
import json
import struct
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.ipc as ipc

HEADER = struct.Struct("<7sB8Q3Q4B")  # magic, version, 8 offsets/lengths, 3 counts, clustered + 3 compressions/types
MISSING_TILE = object()


def _varint(data: bytes, position: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        byte = data[position]
        position += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, position
        shift += 7


def _decompress(data: bytes, compression: int) -> bytes:
    if compression in (0, 1):  # unknown (treated as none), none
        return data
    if compression == 2:
        return gzip.decompress(data)
    raise ValueError(f"Unsupported PMTiles compression {compression}; only none and gzip are read")


class PMTiles:
    """A minimal PMTiles v3 reader: header, metadata and (tile ID, bytes) in ID order."""

    def __init__(self, path: Path):
        self.data = Path(path).read_bytes()
        fields = HEADER.unpack_from(self.data, 0)
        if fields[0] != b"PMTiles" or fields[1] != 3:
            raise ValueError(f"Not a PMTiles v3 archive: {path}")
        (self.root_offset, self.root_length, self.metadata_offset, self.metadata_length,
         self.leaf_offset, self.leaf_length, self.tile_offset, self.tile_length) = fields[2:10]
        self.addressed_tiles, self.tile_entries, self.tile_contents = fields[10:13]
        self.internal_compression, self.tile_compression, self.tile_type = fields[14:17]
        self.min_zoom, self.max_zoom = self.data[100], self.data[101]

    def metadata(self) -> dict[str, Any]:
        raw = self.data[self.metadata_offset:self.metadata_offset + self.metadata_length]
        return json.loads(_decompress(raw, self.internal_compression) or b"{}")

    def _directory(self, offset: int, length: int) -> list[tuple[int, int, int, int]]:
        data = _decompress(self.data[offset:offset + length], self.internal_compression)
        count, position = _varint(data, 0)
        columns: list[list[int]] = []
        for _ in range(4):  # tile IDs (delta), run lengths, lengths, offsets
            values = []
            for _ in range(count):
                value, position = _varint(data, position)
                values.append(value)
            columns.append(values)
        entries, tile_id = [], 0
        for index in range(count):
            tile_id += columns[0][index]
            offset_value = columns[3][index]
            if offset_value == 0 and index > 0:  # contiguous with the previous entry
                previous = entries[-1]
                tile_offset = previous[3] + previous[2]
            else:
                tile_offset = offset_value - 1
            entries.append((tile_id, columns[1][index], columns[2][index], tile_offset))
        return entries

    def tiles(self) -> Iterator[tuple[int, bytes]]:
        """Every addressed tile in ID order, decompressed (runs expand to each ID)."""
        def walk(offset: int, length: int) -> Iterator[tuple[int, bytes]]:
            for tile_id, run, size, start in self._directory(offset, length):
                if run == 0:
                    yield from walk(self.leaf_offset + start, size)
                    continue
                raw = self.data[self.tile_offset + start:self.tile_offset + start + size]
                tile = _decompress(raw, self.tile_compression)
                for step in range(run):
                    yield tile_id + step, tile
        yield from walk(self.root_offset, self.root_length)


def tile_zoom(tile_id: int) -> int:
    zoom, first = 0, 0
    while tile_id >= first + 4**zoom:
        first += 4**zoom
        zoom += 1
    return zoom


def _fields(data: bytes) -> Iterator[tuple[int, int, Any]]:
    """Protobuf (field number, wire type, value): varints as int, length-delimited as bytes."""
    position = 0
    while position < len(data):
        key, position = _varint(data, position)
        number, wire = key >> 3, key & 7
        if wire == 0:
            value, position = _varint(data, position)
        elif wire == 1:
            value, position = data[position:position + 8], position + 8
        elif wire == 2:
            length, position = _varint(data, position)
            value, position = data[position:position + length], position + length
        elif wire == 5:
            value, position = data[position:position + 4], position + 4
        else:
            raise ValueError(f"Unsupported protobuf wire type {wire}")
        yield number, wire, value


def _packed(data: bytes) -> tuple[int, ...]:
    values, position = [], 0
    while position < len(data):
        value, position = _varint(data, position)
        values.append(value)
    return tuple(values)


def _value(data: bytes) -> tuple[str, Any]:
    for number, _, raw in _fields(data):
        if number == 1:
            return "string", raw.decode("utf-8")
        if number == 2:
            return "float", struct.unpack("<f", raw)[0]
        if number == 3:
            return "double", struct.unpack("<d", raw)[0]
        if number in (4, 5):
            return "int", raw if number == 5 else (raw - (1 << 64) if raw >= 1 << 63 else raw)
        if number == 6:
            return "int", (raw >> 1) ^ -(raw & 1)
        if number == 7:
            return "bool", bool(raw)
    return "null", None


def decode_mvt(tile: bytes) -> dict[str, tuple[int, Counter]]:
    """layer name: (extent, multiset of features). A feature is (id, type, properties, geometry)."""
    layers: dict[str, tuple[int, Counter]] = {}
    for number, _, layer_bytes in _fields(tile):
        if number != 3:
            continue
        name, extent, keys, values, features = "", 4096, [], [], []
        for field, _, raw in _fields(layer_bytes):
            if field == 1:
                name = raw.decode("utf-8")
            elif field == 2:
                features.append(raw)
            elif field == 3:
                keys.append(raw.decode("utf-8"))
            elif field == 4:
                values.append(_value(raw))
            elif field == 5:
                extent = raw
        found: Counter = Counter()
        for feature in features:
            identifier, kind, tags, geometry = None, 0, (), ()
            for field, _, raw in _fields(feature):
                if field == 1:
                    identifier = raw
                elif field == 2:
                    tags = _packed(raw)
                elif field == 3:
                    kind = raw
                elif field == 4:
                    geometry = _packed(raw)
            properties = tuple(sorted((keys[tags[i]], values[tags[i + 1]]) for i in range(0, len(tags), 2)))
            found[(identifier, kind, properties, geometry)] += 1
        if name in layers:  # one layer name twice in a tile: merge, extents must agree
            if layers[name][0] != extent:
                raise ValueError(f"Layer {name} repeated with different extents")
            layers[name][1].update(found)
        else:
            layers[name] = (extent, found)
    return layers


def compare_pmtiles(before: Path, after: Path, *, examples: int = 5) -> dict[str, Any]:
    """identical-tiles or different, with counts and the first differing tile IDs."""
    a, b = PMTiles(before), PMTiles(after)
    result: dict[str, Any] = {"result": "identical-tiles"}
    layers = [json.dumps(archive.metadata().get("vector_layers"), sort_keys=True) for archive in (a, b)]
    header = [(archive.min_zoom, archive.max_zoom, archive.tile_type) for archive in (a, b)]
    if header[0] != header[1]:
        result["header"] = header
    if layers[0] != layers[1]:
        result["vector_layers"] = "different"
    left, right = a.tiles(), b.tiles()
    x, y = next(left, None), next(right, None)
    tiles = byte_identical = 0
    differing: list[dict[str, Any]] = []
    while x is not None or y is not None:
        tiles += 1
        if y is None or (x is not None and x[0] < y[0]):
            differing.append({"tile_id": x[0], "zoom": tile_zoom(x[0]), "problem": "only-before"})
            x = next(left, None)
            continue
        if x is None or y[0] < x[0]:
            differing.append({"tile_id": y[0], "zoom": tile_zoom(y[0]), "problem": "only-after"})
            y = next(right, None)
            continue
        if x[1] == y[1]:
            byte_identical += 1
        elif decode_mvt(x[1]) != decode_mvt(y[1]):
            differing.append({"tile_id": x[0], "zoom": tile_zoom(x[0]), "problem": "content"})
        x, y = next(left, None), next(right, None)
    result.update(tiles=tiles, byte_identical_tiles=byte_identical, differing_tiles=len(differing),
                  examples=differing[:examples])
    if differing or "header" in result or "vector_layers" in result:
        result["result"] = "different"
    return result


def _rows_unmatched(connection: duckdb.DuckDBPyConnection, a: str, b: str) -> int:
    return connection.execute(
        f"SELECT count(*) FROM ((SELECT * FROM {a} EXCEPT ALL SELECT * FROM {b}) "
        f"UNION ALL (SELECT * FROM {b} EXCEPT ALL SELECT * FROM {a}))").fetchall()[0][0]


def differing_columns(connection: duckdb.DuckDBPyConnection, a: str, b: str, columns: list[str]) -> list[str]:
    """The columns whose value multisets differ between relations `a` and `b`.

    A diagnostic for a `different` result, not a proof of where it lies: a
    column can also differ only in how its values pair with other columns.
    """
    def only(relation: str, column: str) -> str:
        return f'(SELECT "{column}" FROM {relation})'
    return [column for column in columns if _rows_unmatched(connection, only(a, column), only(b, column))]


def _literal(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def _bounded(connection: duckdb.DuckDBPyConnection, scratch: Path | None) -> None:
    connection.execute("SET memory_limit='2GB'")
    connection.execute("SET threads=4")
    connection.execute("SET preserve_insertion_order=false")
    if scratch is not None:
        scratch.mkdir(parents=True, exist_ok=True)
        connection.execute(f"SET temp_directory={_literal(scratch)}")


def compare_duckdb(before: Path, after: Path, *, scratch: Path | None = None, ignore: tuple[str, ...] = (),
                   allow_added: bool = False) -> dict[str, Any]:
    """identical-tables, schema-differs or different (per-table unmatched row counts).

    `ignore` and `allow_added` mean what they mean for Parquet in `graph.gate`:
    ignored columns are left out of the row comparison, and with `allow_added`
    a table may gain columns, listed under `added_columns`, while rows are
    compared over the columns of `before`.
    """
    with duckdb.connect() as connection:
        _bounded(connection, scratch)
        connection.execute(f"ATTACH {_literal(before)} AS a (READ_ONLY)")
        connection.execute(f"ATTACH {_literal(after)} AS b (READ_ONLY)")
        schemas = {}
        for alias in ("a", "b"):
            rows = connection.execute(
                "SELECT schema_name, table_name, column_name, data_type FROM duckdb_columns() "
                "WHERE database_name = ? ORDER BY schema_name, table_name, column_index", [alias]).fetchall()
            tables: dict[tuple[str, str], list[tuple[str, str]]] = {}
            for schema, table, column, kind in rows:
                tables.setdefault((schema, table), []).append((column, kind))
            schemas[alias] = tables
        def compatible(table: tuple[str, str]) -> bool:
            old, new = schemas["a"][table], schemas["b"][table]
            return set(old) <= set(new) if allow_added else old == new
        common = schemas["a"].keys() & schemas["b"].keys()
        if schemas["a"].keys() != schemas["b"].keys() or not all(map(compatible, common)):
            only = sorted({".".join(t) for t in schemas["a"].keys() ^ schemas["b"].keys()})
            changed = sorted(".".join(t) for t in common if not compatible(t))
            return {"result": "schema-differs", "tables_only_in_one": only, "tables_with_changed_columns": changed}
        different, columns, added = {}, {}, {}
        for schema, table in sorted(schemas["a"]):
            name, label = f'"{schema}"."{table}"', f"{schema}.{table}"
            old = [column for column, _ in schemas["a"][(schema, table)]]
            if extra := [column for column, _ in schemas["b"][(schema, table)] if column not in old]:
                added[label] = extra
            kept = [column for column in old if column not in ignore]
            selected = ", ".join(f'"{column}"' for column in kept)
            a, b = f"(SELECT {selected} FROM a.{name})", f"(SELECT {selected} FROM b.{name})"
            if kept and (unmatched := _rows_unmatched(connection, a, b)):
                different[label] = unmatched
                columns[label] = differing_columns(connection, a, b, kept)
    result = {"result": "different" if different else "identical-tables", "tables": len(schemas["a"]),
              "unmatched_rows": different}
    if columns:
        result["differing_columns"] = columns
    if added:
        result["added_columns"] = added
    return result


def compare_arrow(before: Path, after: Path) -> dict[str, Any]:
    """identical-rows, schema-differs or different, for Arrow IPC files."""
    tables = []
    for path in (before, after):
        with pa.memory_map(str(path)) as source:
            tables.append(ipc.open_file(source).read_all())
    if tables[0].schema.remove_metadata() != tables[1].schema.remove_metadata():
        return {"result": "schema-differs"}
    with duckdb.connect() as connection:
        _bounded(connection, None)
        connection.register("arrow_a", tables[0])
        connection.register("arrow_b", tables[1])
        unmatched = _rows_unmatched(connection, "arrow_a", "arrow_b")
    return {"result": "different" if unmatched else "identical-rows", "rows": [len(t) for t in tables],
            "unmatched_rows": unmatched}


COMPARERS = {".pmtiles": compare_pmtiles, ".duckdb": compare_duckdb, ".arrow": compare_arrow}
PASSING = frozenset({"identical-rows", "within-tolerance", "identical-tiles", "identical-tables"})
