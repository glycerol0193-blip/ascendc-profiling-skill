"""Read a recorded value by its native locator. No extraction or sidecar files."""

from __future__ import annotations

import csv
import json
import re
from contextlib import closing
from pathlib import Path

from .event_reader import stream_events
from .packed import Member, members
from .reports import open_text
from .runtime import database
from .visual import Block, select_block


def reference(file, **location):
    ref = file.reference() if isinstance(file, (Block, Member)) else {"path": str(file)}
    return ref | {k: v for k, v in location.items() if v is not None}


def pointer_part(key):
    return str(key).replace("~", "~0").replace("/", "~1")


def pointer_value(root, pointer):
    if pointer == "":
        return root
    if not isinstance(pointer, str) or not pointer.startswith("/"):
        raise ValueError("A JSON pointer starts with /")
    item = root
    for token in pointer[1:].split("/"):
        if re.search(r"~(?![01])", token):
            raise ValueError(f"Invalid escape in {pointer}")
        key = token.replace("~1", "/").replace("~0", "~")
        if isinstance(item, dict) and key in item:
            item = item[key]
        elif isinstance(item, list) and re.fullmatch(r"0|[1-9][0-9]*", key) and int(key) < len(item):
            item = item[int(key)]
        else:
            raise ValueError(f"No such JSON pointer: {pointer}")
    return item


def _quote(identifier):
    return '"' + identifier.replace('"', '""') + '"'


def _table_columns(db, table):
    exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if not exists:
        raise ValueError(f"No such SQLite table: {table}")
    return [r[1] for r in db.execute(f"PRAGMA table_info({_quote(table)})")]


def sqlite_index(path):
    with closing(database(path)) as db:
        return {
            name: _table_columns(db, name)
            for (name,) in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            )
        }


def _sql_row(path, table, key):
    if not key:
        raise ValueError("Select a unique record with --key COLUMN=VALUE")
    with closing(database(path)) as db:
        columns = _table_columns(db, table)
        if not set(key) <= set(columns):
            raise ValueError(f"Unknown column in {table}. Available: {', '.join(columns)}")
        where = " AND ".join(f"{_quote(k)} IS ?" for k in key)
        rows = db.execute(
            f"SELECT * FROM {_quote(table)} WHERE {where} LIMIT 2", tuple(key.values())
        ).fetchall()
        if len(rows) != 1:
            raise ValueError("Expected one SQLite record. Check or narrow the key.")
        return dict(rows[0])


def _csv_row(stream, number, key):
    reader = csv.reader(stream, strict=True)
    header = [s.strip() for s in next(reader, [])]
    if key and not set(key) <= set(header):
        raise ValueError("Unknown CSV key column")
    line = reader.line_num + 1
    found = None
    for values in reader:
        start, line = line, reader.line_num + 1
        if not values or (number is not None and start != number):
            continue
        row = {k: v for k, v in zip(header, values, strict=False) if k}
        if number is not None:
            return row
        if key and all(row.get(k) == str(v) for k, v in key.items()):
            if found is not None:
                raise ValueError("Ambiguous CSV record. Narrow the key.")
            found = row
    if found is None:
        raise ValueError("CSV record not found. Supply a physical row or a unique key.")
    return found


def resolve(ref):
    """Re-read the directory/header before accessing a byte range."""
    path = Path(ref["path"]).expanduser()
    if not path.is_file():
        raise FileNotFoundError(path)
    if ref.get("block") is not None and ref.get("member") is not None:
        raise ValueError("Choose a block or a member")
    if ref.get("block") is not None:
        file = select_block(path, ref["block"], ref.get("block_index"))
    elif ref.get("member") is not None:
        file = next((m for m in members(path) if m.name == ref["member"]), None)
        if file is None:
            raise ValueError(f"{path}: missing member {ref['member']}")
    else:
        if any(
            ref.get(k) is not None
            for k in ("block_index", "payload_offset", "payload_bytes", "header_offset")
        ):
            raise ValueError("Byte offsets require an identified container section")
        return path
    current = file.reference()
    for k in ("payload_offset", "payload_bytes", "header_offset", "version"):
        if ref.get(k) is not None and ref[k] != current.get(k):
            raise ValueError(f"Stale locator: {k} has changed")
    return file


def open_binary(ref):
    """Open a bounded container section, or the original file as a binary stream."""
    file = resolve(ref if isinstance(ref, dict) else {"path": ref})
    return file.open("rb") if isinstance(file, Path) else file.open_binary()


def read_raw(path_or_ref, **selectors):
    """Read one native value. Accept a raw_ref dict, or a path plus named selectors."""
    ref = (path_or_ref if isinstance(path_or_ref, dict) else {"path": path_or_ref}) | selectors
    file = resolve(ref)
    pointer = ref.get("pointer")
    event, row = ref.get("event"), ref.get("row")
    key, table = ref.get("key"), ref.get("table")
    if sum((row is not None, event is not None, bool(key))) > 1:
        raise ValueError("Choose one of row, event or key")
    if table:
        if not isinstance(file, Path) or file.suffix != ".db":
            raise ValueError("--table requires a SQLite database")
        value = _sql_row(file, table, key)
    elif event is not None:
        value = next((e for i, e in enumerate(stream_events(file, {})) if i == event), None)
        if value is None:
            raise ValueError(f"Event {event} not found")
    elif row is not None or key:
        if row is not None and row < 1:
            raise ValueError("Physical row numbers start at 1")
        with open_text(file) as f:
            if file.name.removesuffix(".gz").endswith(".csv"):
                value = _csv_row(f, row, key)
            elif key:
                raise ValueError("A key requires CSV or a database table")
            else:
                value = next((s.rstrip("\r\n") for i, s in enumerate(f, 1) if i == row), None)
                if value is None:
                    raise ValueError(f"Line {row} not found")
    elif isinstance(file, Block):
        value = file.decode()
    elif file.name.removesuffix(".gz").endswith(".json"):
        with open_text(file) as stream:
            value = json.load(stream)
    elif isinstance(file, Member) and file.name.endswith((".csv", ".txt", ".jsonl")):
        with open_text(file) as stream:
            value = stream.read()
    else:
        raise ValueError("Select a member, block, row, table key or JSON pointer")
    if ref.get("column") is not None:
        if not isinstance(value, dict):
            raise ValueError("A column requires a record")
        value = value[ref["column"]]
    return pointer_value(value, pointer) if pointer is not None else value
