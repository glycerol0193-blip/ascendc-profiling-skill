"""Long-form observations and explicitly scoped descriptive comparisons."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

from .reports import (
    EXTRAS,
    Report,
    classify,
    core_matches,
    csv_fields,
    csv_rows,
    discover,
    open_text,
    read_json,
    table_name,
)
from .runtime import ANY_TASK, Query, Task, clean, database, numeric, read_tasks, stats, summarize


def unit(name: str, raw=None, simulation: bool = False) -> str:
    if name in {"Block Dim", "Block Num", "Mix Block Dim", "Mix Block Num"} or name.endswith(
        ("ai_core_active", "instructions_executed")
    ):
        return "count"
    if name == "top_level_diagnosis.dominant_pipeline_util":
        return "fraction"
    match = re.search(r"\((us|ns|ms|ps|KB|MB|GB|Bytes|GB/s|MB/s|%|MHz|GHz)\)", name, re.IGNORECASE)
    if match:
        return match[1]
    if str(raw).endswith("%"):
        return "%"
    if name.endswith(("clocks", "_cycles")):
        return "cycles"
    if name.endswith("_ghz"):
        return "GHz"
    if name.endswith("_us"):
        return "us"
    if name.endswith("imbalance_ratio"):
        return "max/min"
    if re.fullmatch("ai[cv]_.+_ratio", name):
        return "fraction"
    if simulation and name.startswith(
        ("pipe_utilization.pipeline_util_summary.", "pipeline_overlap.")
    ):
        return "fraction"
    return "raw"


def _leaves(value, key=""):
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _leaves(v, f"{key}.{k}" if key else k)
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from _leaves(v, f"{key}[{i}]")
    else:
        yield key, value


def _model_task(path, info):
    kernel = info.get("kernel_name") or re.sub(r"^\d+_|_reports$", "", path.parent.name)
    launch = re.match(r"(\d+)_", path.parent.name)
    return Task(
        str(kernel),
        None,
        "summary",
        str(path),
        0,
        launch=launch[1] if launch else None,
        device=clean(info.get("device_id")),
    )


def summaries(report: Report, query: Query = ANY_TASK):
    for path in report.get("summary"):
        data = read_json(path)
        info = data.get("kernel_info")
        if not isinstance(info, dict):
            raise TypeError(f"{path}: no kernel_info in summary")
        task = _model_task(path, info)
        if query.matches(task):
            yield task, data


def _scope(t: Task) -> dict:
    scope = {
        k: getattr(t, k)
        for k in ("kernel", "device", "kind", "shape", "dtype", "layout", "blocks", "mix_blocks")
        if getattr(t, k) is not None
    }
    return dict(scope, capture=t.capture, domain="simulation" if t.source == "summary" else "runtime")


def _db_pmu(path: Path, tasks: dict):
    with closing(database(path)) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='TASK_PMU_INFO'"
        ).fetchone():
            return
        sql = """SELECT p.globalTaskId, s.value, p.value FROM TASK_PMU_INFO p
                 JOIN STRING_IDS s ON p.name=s.id ORDER BY p.globalTaskId, s.value"""
        for gid, name, value in db.execute(sql):
            if gid in tasks:
                yield tasks[gid], name, value


def _counters(report):
    if report.root.is_file() and report.get("OpBasicInfo"):
        return sorted(p for p in report.root.parent.glob("*.csv*") if classify(p) == "counters")
    return report.get("counters")


def field_names(report, query=ANY_TASK, *, source="auto", table=None, core=None, select=None):
    """Read just CSV headers for an unfiltered query, including tables with no rows."""
    if not isinstance(report, Report):
        report = discover(report)
    fields = {}
    simple = (
        query == ANY_TASK
        and not core
        and source != "summary"
        and source not in EXTRAS.values()
        and not any(report.get(k) for k in ("summary", *EXTRAS.values()))
    )
    files = report.runtime(source) if simple and source != "counters" else []
    if simple and not any(k in ("db", "hardware") for k, _ in files):
        if source in ("auto", "counters", "OpBasicInfo"):
            files.extend((table_name(f), f) for f in _counters(report))
        for tab, path in files:
            if re.search(table or "", tab, re.IGNORECASE):
                for key in csv_fields(path):
                    if re.search(select or "", key, re.IGNORECASE):
                        fields.setdefault(tab, {})[key] = None
    else:
        for row in read_metrics(
            report, query, source=source, table=table or ".*", core=core, select=select
        ):
            fields.setdefault(row["table"], {})[row["name"]] = None
    return [{"table": tab, "fields": list(names)} for tab, names in fields.items()]


def read_metrics(
    report: Report | str | Path,
    query: Query = ANY_TASK,
    *,
    source="auto",
    select: str | None = None,
    table: str | None = None,
    core: str | None = None,
) -> Iterator[dict]:
    """Yield individual measurements with raw values and locations. Regexes use search."""
    if not isinstance(report, Report):
        report = discover(report)
    field_re = re.compile(select or "", re.IGNORECASE)
    table_re = re.compile(table or "", re.IGNORECASE)

    def emit(t, tab, path, row, data, core_id=None):
        if not table_re.search(tab) or (core and not core_matches(core_id or "", core)):
            return
        base = _scope(t) | {"file": str(path), "row": row, "table": tab}
        for key in ("task", "launch", "stream"):
            if getattr(t, key) is not None:
                base[key] = getattr(t, key)
        if core_id is not None:
            base["core"] = core_id
        for name, raw in data:
            if not field_re.search(name):
                continue
            value = numeric(raw)
            state = "number" if value is not None else ("missing" if clean(raw) is None else "text")
            yield dict(
                base,
                name=name,
                value=value,
                raw=raw,
                state=state,
                unit=unit(name, raw, t.source == "summary"),
            )

    if source in ("auto", "summary") and not core and table_re.search("summary"):
        for t, data in summaries(report, query):
            yield from emit(t, "summary", t.file, None, _leaves(data))

    if source == "summary":
        return
    # Optional NPUSim views have different denominators from pipeline statistics.
    for tab in EXTRAS.values():
        if source not in ("auto", tab) or not table_re.search(tab):
            continue
        if source == "auto" and not table and not core and report.get("summary"):
            continue
        for path in report.get(tab):
            t = _model_task(path, {})
            if not query.matches(t):
                continue
            with open_text(path) as f:
                contents = json.load(f)
            if tab == "roofline":
                if not isinstance(contents, dict):
                    raise TypeError(f"{path}: expected a roofline object")
                yield from emit(t, tab, path, None, _leaves(contents))
            elif tab == "utilization":
                if not isinstance(contents, dict) or not isinstance(
                    contents.get("traceEvents"), list
                ):
                    raise ValueError(f"{path}: expected utilization traceEvents")
                for i, event in enumerate(contents["traceEvents"]):
                    if not isinstance(event, dict):
                        raise TypeError(f"{path}: invalid utilization event")
                    if event.get("ph") != "X":
                        continue
                    label = f"core{event['pid']}.{event['name']}"
                    data = {
                        "start_us": event["ts"],
                        "span_us": event["dur"],
                        "utilization": (event.get("args") or {}).get("utilization"),
                    }
                    yield from emit(t, tab, path, i, data.items(), label)
            elif tab == "bubbles":
                if not isinstance(contents, list):
                    raise ValueError(f"{path}: expected a list of per-core summaries")
                for i, record in enumerate(contents):
                    label = f"core{record['core_id']}.{record['core_type']}"
                    yield from emit(t, tab, path, i, _leaves(record), label)
    if source in EXTRAS.values():
        return
    by_folder = defaultdict(list)
    for p in _counters(report):
        by_folder[p.parent].append(p)
    db_tasks = defaultdict(dict)
    attachments = defaultdict(list)
    task_source = "OpBasicInfo" if source == "counters" else source
    for t in read_tasks(report, Query(), task_source):
        if t.source == "OpBasicInfo":
            attachments[Path(t.file).parent].append(t)
        if not query.matches(t):
            continue
        if source != "counters":
            yield from emit(t, t.source, t.file, t.row, t.raw.items())
        if t.source == "db" and table_re.search("TASK_PMU_INFO") and not core:
            db_tasks[t.file][t.row] = t
    for file, records in db_tasks.items():
        for t, name, value in _db_pmu(Path(file), records):
            yield from emit(t, "TASK_PMU_INFO", file, t.row, [(name, value)])

    if source not in ("auto", "OpBasicInfo", "counters"):
        return
    for folder, paths in sorted(by_folder.items()):
        candidates = attachments.get(folder, [])
        if len(candidates) > 1:
            raise ValueError(
                f"{folder}: ambiguous OpBasicInfo rows. Select a counter CSV explicitly."
            )
        if candidates:
            t = candidates[0]
        else:
            t = Task("<unassigned>", None, "counters", str(folder), 0)
        if not query.matches(t):
            continue
        for p in paths:
            tab = table_name(p)
            if not table_re.search(tab):
                continue
            for line, fields in csv_rows(p):
                block = next(
                    (
                        fields[k]
                        for k in ("block_id", "Block Id", "Core Id", "core_id", "aic_id", "aiv_id")
                        if k in fields
                    ),
                    None,
                )
                sub = fields.get("sub_block_id")
                label = "/".join(x for x in (block, sub) if x) or None
                yield from emit(t, tab, p, line, fields.items(), label)


IDENTITY = ("domain", "kernel", "device", "kind", "shape", "dtype", "layout", "blocks", "mix_blocks")


def metric_summary(rows, per_core=False) -> list[dict]:
    """Reduce numeric observations only within a single scope, table and field."""
    keys = (*IDENTITY, "capture", "table", "name", "unit")
    if per_core:
        keys += ("core",)
    groups = {}
    for row in rows:
        key = tuple(row.get(k) for k in keys)
        if key not in groups:
            groups[key] = ([], set(), set())
        values, labels, files = groups[key]
        files.add(row["file"])
        if row["state"] == "text":
            labels.add(str(row["raw"]))
        else:
            values.append(row["value"])
    result = []
    for key, (values, labels, files) in groups.items():
        info = {k: v for k, v in zip(keys, key, strict=True) if v is not None}
        info["stats"] = stats(values)
        info["files"] = sorted(files)
        if labels:
            info["labels"] = sorted(labels)[:5]
            info["label_count"] = len(labels)
        result.append(info)
    return result


def compare(
    left,
    right,
    *,
    query=ANY_TASK,
    source="auto",
    select=None,
    table=None,
    core=None,
    stat="median",
    pair=False,
    right_query=None,
) -> list[dict]:
    """Align observations by name and workload. Never infer operator boundaries."""
    if stat not in ("min", "median", "mean", "p90", "max", "sum"):
        raise ValueError("Unknown statistic")
    if not select and (table or core):
        raise ValueError("Use --select to compare metrics by table or core")

    def collect(path, q):
        report = path if isinstance(path, Report) else discover(path)
        if report.incomplete:
            raise ValueError(f"{report.root}: cannot compare failed/incomplete collections")
        if select:
            values = metric_summary(
                read_metrics(report, q, source=source, select=select, table=table, core=core)
            )
        else:
            values = [
                dict(
                    s,
                    domain="runtime",
                    table=s["source"],
                    name="Task duration",
                    unit="us",
                    stats=s["duration_us"],
                )
                for s in summarize(read_tasks(report, q, source))
            ]
        if not values:
            raise ValueError(f"{report.root}: no matching data. For summary.json select a metric.")
        if pair and len({(v.get("kernel"), v["capture"]) for v in values}) != 1:
            raise ValueError("--pair needs a single kernel and capture on each side")
        indexed = {}
        for v in values:
            # Tiling and task type may be the changes under test. Expose, don't match on them.
            key = tuple(
                v.get(k)
                for k in ("domain", "table", "name", "unit", "device", "shape", "dtype", "layout")
            )
            if not pair:
                key += (v["kernel"],)
            if key in indexed:
                raise ValueError(
                    f"{report.root}: multiple captures or dispatches match {v['kernel']}. Narrow the path or filters."
                )
            indexed[key] = v
        return indexed

    a, b = collect(left, query), collect(right, right_query or query)
    result = []
    for key in dict.fromkeys([*a, *b]):
        x, y = a.get(key), b.get(key)
        base = x or y
        old, new = [v["stats"].get(stat) if v else None for v in (x, y)]
        item = {
            "name": base["name"],
            "table": base["table"],
            "domain": base["domain"],
            "kernel": base["kernel"],
            "unit": base["unit"],
            "statistic": stat,
            "before": old,
            "after": new,
            "left": x,
            "right": y,
        }
        if x is None or y is None:
            item["status"] = "left_only" if x else "right_only"
        elif old is None or new is None:
            item["status"] = "unavailable"
        else:
            item.update(
                status="matched", delta=new - old, delta_pct=(new - old) / old * 100 if old else None
            )
            if not select and new > 0 and old > 0:
                item["duration_ratio"] = old / new
        result.append(item)
    return result
