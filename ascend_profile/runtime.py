"""Runtime task records from msprof text/SQLite, PyTorch and msopprof."""

from __future__ import annotations

import math
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from statistics import fmean, median

from .event_reader import event_source
from .reports import Report, csv_rows, discover

MISSING = {"", "NA", "N/A", "-", "NULL", "NONE", "NAN", "INF", "-INF", "+INF"}


def clean(value) -> str | None:
    if value is None:
        return None
    item = str(value).strip()
    return None if item.upper() in MISSING else item


def numeric(value) -> float | int | None:
    text = clean(value)
    if text is None:
        return None
    try:
        if text.isdecimal():
            return int(text)
        x = float(text.removesuffix("%"))
        return x if math.isfinite(x) else None
    except ValueError:
        return None


def timestamp_ns(raw) -> int | None:
    """Avoid rounding 16-digit epoch microseconds before subtracting timestamps."""
    if clean(raw) is None:
        return None
    try:
        return int(Decimal(str(raw)) * 1000)
    except (InvalidOperation, ValueError, OverflowError) as exc:
        raise ValueError(f"Invalid microsecond timestamp: {raw}") from exc


def stats(values: Iterable[float | None]) -> dict:
    samples = list(values)
    xs = sorted(x for x in samples if x is not None)
    out = {"n": len(xs), "missing": len(samples) - len(xs)}
    if xs:
        out.update(
            min=xs[0],
            median=median(xs),
            mean=fmean(xs),
            p90=xs[math.ceil(0.9 * len(xs)) - 1],
            max=xs[-1],
            sum=math.fsum(xs),
        )
    return out


@dataclass(frozen=True)
class Query:
    kernel: str | None = None
    device: str | None = None
    stream: str | None = None
    task: str | None = None
    launch: str | None = None

    def matches(self, task: Task) -> bool:
        if self.kernel is not None and re.search(self.kernel, task.kernel, re.IGNORECASE) is None:
            return False
        return all(
            getattr(self, field) is None or str(getattr(self, field)) == getattr(task, field)
            for field in ("device", "stream", "task", "launch")
        )


ANY_TASK = Query()


@dataclass
class Task:
    kernel: str
    duration_us: float | None
    source: str
    file: str
    row: int
    device: str | None = None
    stream: str | None = None
    task: str | None = None
    launch: str | None = None
    start_ns: int | None = None
    kind: str | None = None
    blocks: str | None = None
    mix_blocks: str | None = None
    shape: str | None = None
    dtype: str | None = None
    layout: str | None = None
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def capture(self) -> str:
        if self.source == "OpBasicInfo" and self.launch is not None:
            return str(Path(self.file).parent.parent)
        return self.file

    def fields(self) -> dict:
        return {k: v for k, v in vars(self).items() if k != "raw" and v is not None} | {
            "duration_us": self.duration_us,
            "raw_ref": self.locator(),
        }

    def locator(self, column=None):
        if self.source == "db":
            return {"path": self.file, "table": "TASK", "key": {"globalTaskId": self.row}}
        if self.source == "hardware":
            return {"path": self.file, "event": self.row}
        ref = {"path": self.file, "row": self.row}
        if column is not None:
            ref["column"] = column
        return ref


def _text_task(kind: str, path: Path, row: int, data: dict) -> Task:
    def get(*keys):
        return next((clean(data[k]) for k in keys if k in data), None)

    duration = ("Task Duration(us)", "Duration(us)", "task_time(us)")
    if not set(data).intersection(duration):
        raise ValueError(f"{path}:{row}: missing duration column (expected us)")
    launch = path.parent.name if kind == "OpBasicInfo" and path.parent.name.isdecimal() else None
    kernel = get("Op Name", "Name", "OP Name", "kernel_name")
    t = Task(
        kernel=kernel or get("kernel_type", "Task Type") or "<unnamed>",
        duration_us=numeric(get(*duration)),
        source=kind,
        file=str(path),
        row=row,
        device=get("Device_id", "Device Id", "Device ID", "device_id"),
        stream=get("Stream ID", "Stream Id", "stream_id"),
        task=get("Task ID", "Task Id", "task_id"),
        launch=launch,
        start_ns=timestamp_ns(get("Task Start Time(us)", "Start Time(us)", "task_start(us)")),
        kind=get("Task Type", "Accelerator Core", "kernel_type", "Op Type"),
        blocks=get("Block Num", "Block Dim"),
        mix_blocks=get("Mix Block Num", "Mix Block Dim"),
        shape=get("Input Shapes"),
        dtype=get("Input Data Types"),
        layout=get("Input Formats"),
        raw=data,
    )
    if t.duration_us is not None and t.duration_us < 0:
        raise ValueError(f"{path}:{row}: negative task duration")
    return t


def database(path: Path) -> sqlite3.Connection:
    # Only finalized offline exports. Never create -wal/-shm siblings in the report.
    if Path(str(path) + "-wal").exists():
        raise ValueError(f"{path}: copy a closed, checkpointed profiling DB before reading")
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA trusted_schema=OFF")
    db.row_factory = sqlite3.Row
    return db


def _db_tasks(path: Path) -> Iterator[Task]:
    with closing(database(path)) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"TASK", "COMPUTE_TASK_INFO", "STRING_IDS"} <= tables:
            raise ValueError(f"{path}: not an msprof compute task database")
        info = {r[1] for r in db.execute("PRAGMA table_info(COMPUTE_TASK_INFO)")}
        lookups = {
            "name": "Op Name",
            "taskType": "Task Type",
            "inputShapes": "Input Shapes",
            "inputFormats": "Input Formats",
            "inputDataTypes": "Input Data Types",
        }
        select = [
            "t.globalTaskId AS gid",
            "t.startNs",
            "t.endNs",
            "t.deviceId",
            "t.streamId",
            "t.taskId",
        ]
        joins = []
        for key, label in lookups.items():
            if key in info:
                select.append(f's_{key}.value AS "{label}"')
                joins.append(f"LEFT JOIN STRING_IDS s_{key} ON s_{key}.id=c.{key}")
        for key, label in [("blockNum", "Block Num"), ("mixBlockNum", "Mix Block Num")]:
            if key in info:
                select.append(f'c.{key} AS "{label}"')
        sql = (
            "SELECT "
            + ", ".join(select)
            + " FROM TASK t JOIN COMPUTE_TASK_INFO c ON c.globalTaskId=t.globalTaskId "
            + " ".join(joins)
            + " ORDER BY t.startNs, t.globalTaskId"
        )
        for row in db.execute(sql):
            data = {
                v: row[v]
                for v in (*lookups.values(), "Block Num", "Mix Block Num")
                if v in row.keys()  # noqa: SIM118 - sqlite3.Row membership checks values
            }
            start, end = row["startNs"], row["endNs"]
            data["Task Duration(us)"] = (
                (end - start) / 1000 if start is not None and end is not None else None
            )
            data.update(
                {"Device_id": row["deviceId"], "Stream ID": row["streamId"], "Task ID": row["taskId"]}
            )
            task = _text_task("db", path, row["gid"], data)
            task.start_ns = start
            yield task


def _hardware_tasks(path):
    """Use only device lanes, excluding simultaneous host and derived overlap events."""
    labels = {}
    _, processes, _, events = event_source(path, labels=labels)
    hardware = {p for p, name in processes.items() if name.startswith("Ascend Hardware")}
    if not hardware:
        raise ValueError(f"{path}: no Ascend Hardware process metadata")
    for i, e in enumerate(events):
        pid = str(e.get("pid"))
        if pid not in hardware or e.get("ph") != "X":
            continue
        args = e.get("args") or {}
        if not isinstance(args, dict):
            raise TypeError(f"{path} event {i}: expected task arguments")
        device = re.search(r"\bNPU\s*(\d+)", labels.get(pid, ""), re.IGNORECASE)
        fields = {
            **args,
            "Op Name": e.get("name"),
            "Device_id": device[1] if device else f"pid={pid}",
            "Stream Id": args.get("Physic Stream Id", e.get("tid")),
            "Task Duration(us)": e.get("dur"),
            "Task Start Time(us)": e.get("ts"),
        }
        yield _text_task("hardware", path, i, fields)


def read_tasks(
    report: Report | str | Path, query: Query = ANY_TASK, source: str = "auto"
) -> Iterator[Task]:
    """Yield each matching task once. DB row is globalTaskId, CSV row is the source line."""
    if not isinstance(report, Report):
        report = discover(report)
    for kind, path in report.runtime(source):
        if kind == "db":
            rows = _db_tasks(path)
        elif kind == "hardware":
            rows = _hardware_tasks(path)
        else:
            rows = (_text_task(kind, path, line, data) for line, data in csv_rows(path))
        for task in rows:
            if query.matches(task):
                yield task


def coalesce(intervals):
    result = []
    for start, end in sorted(intervals):
        if end <= start:
            continue
        if result and start <= result[-1][1]:
            result[-1][1] = max(result[-1][1], end)
        else:
            result.append([start, end])
    return result


def summarize(tasks: Iterable[Task], *, by_capture=False, by_launch=False) -> list[dict]:
    """Keep exports, devices, shapes and dispatches separate, even for identical names."""
    groups = defaultdict(list)
    for t in tasks:
        identity = (
            t.capture,
            t.kernel,
            t.device,
            t.kind,
            t.shape,
            t.dtype,
            t.layout,
            t.blocks,
            t.mix_blocks,
        )
        identity = (t.capture, t.device) if by_capture else identity
        if by_launch:
            identity += (t.launch,)
        groups[identity].append(t)
    result = []
    for group in groups.values():
        t = group[0]
        item = {
            k: getattr(t, k)
            for k in ("kernel", "device", "kind", "shape", "dtype", "layout", "blocks", "mix_blocks")
            if getattr(t, k) is not None
        }
        if by_capture:
            item = {
                "kernel": "<selected tasks>",
                "kernel_count": len({x.kernel for x in group}),
                "device": t.device,
            }
        item.update(
            capture=t.capture, source=t.source, duration_us=stats(t.duration_us for t in group)
        )
        if by_launch and t.launch is not None:
            item["launch"] = t.launch
        measured = [task for task in group if task.duration_us is not None]
        if measured:
            item["max_ref"] = max(measured, key=lambda x: x.duration_us).locator()
            item["min_ref"] = min(measured, key=lambda x: x.duration_us).locator()
        streams = sorted({r.stream for r in group if r.stream is not None})
        if streams:
            item["streams"] = streams
        if all(r.start_ns is not None and r.duration_us is not None for r in group):
            # Subtract the integer epoch first so sub-microsecond gaps survive.
            origin = min(r.start_ns for r in group)
            intervals = [
                ((r.start_ns - origin) / 1000, (r.start_ns - origin) / 1000 + r.duration_us)
                for r in group
            ]
            item["span_us"] = max(b for _, b in intervals)
            item["union_us"] = math.fsum(b - a for a, b in coalesce(intervals))
        result.append(item)
    return sorted(result, key=lambda x: x["duration_us"].get("sum", -1), reverse=True)
