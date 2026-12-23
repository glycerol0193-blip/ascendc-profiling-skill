"""Long-form observations and explicitly scoped descriptive comparisons."""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

from .raw import pointer_part, reference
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
from .visual_views import matching_tags, visual_values


def unit(name: str, raw=None, simulation: bool = False) -> str:
    if name in {"Block Dim", "Block Num", "Mix Block Dim", "Mix Block Num"} or name.endswith(
        ("ai_core_active", "instructions_executed")
    ):
        return "count"
    if name == "top_level_diagnosis.dominant_pipeline_util" or re.fullmatch(
        r"ai[cv]_icache_miss_rate", name
    ):
        return "fraction"
    if name in ("Current Freq", "Rated Freq"):
        return "MHz"
    if name.endswith(("_instructions", "_fops", "_count", "_number")):
        return "count"
    if name.endswith(("_ticks", "_tick")):
        return "ticks"
    match = re.search(r"\((us|ns|ms|ps|KB|MB|GB|Bytes|GB/s|MB/s|%|MHz|GHz)\)", name, re.IGNORECASE)
    if match:
        return match[1]
    if str(raw).endswith("%"):
        return "%"
    if name == "cycles" or name.endswith(("clocks", "_cycles")):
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


def _leaves(value, key="", pointer=""):
    """Keep a display name and a lossless JSON Pointer even for punctuation in keys."""
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _leaves(v, f"{key}.{k}" if key else k, pointer + "/" + pointer_part(k))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from _leaves(v, f"{key}[{i}]", pointer + "/" + str(i))
    else:
        yield key, value, pointer


def core_fields(core, block=None, sub=None):
    if not core:
        return {}
    if sub is None:
        m = re.fullmatch(r"(?:core)?(\d+)[./](.+)", core, re.IGNORECASE)
        if m:
            block, sub = m.groups()
    part = str(sub or core).lower()
    if part.startswith(("cube", "aic", "matrix")):
        role = "AIC"
    elif part.startswith(("vec", "aiv")):
        role = "AIV"
    else:
        role = "unknown"
    fields = {"role": role, "core": core}
    if block is not None:
        fields["block_id"] = str(block)
    if sub:
        fields["sub_block_id"] = sub
    return fields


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
            yield task, path, data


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
        sql = """SELECT p.globalTaskId, s.value, p.value, p.name FROM TASK_PMU_INFO p
                 JOIN STRING_IDS s ON p.name=s.id ORDER BY p.globalTaskId, s.value"""
        for gid, name, value, metric_id in db.execute(sql):
            if gid in tasks:
                yield tasks[gid], name, (value, metric_id)


def _counters(report):
    if report.root.is_file() and report.get("OpBasicInfo"):
        return sorted(p for p in report.root.parent.glob("*.csv*") if classify(p) == "counters")
    return report.get("counters")


def field_names(
    report, query=ANY_TASK, *, source="auto", table=None, core=None, select=None, role=None
):
    """Read just CSV headers for an unfiltered query, including tables with no rows."""
    if not isinstance(report, Report):
        report = discover(report)
    fields = {}
    simple = (
        query == ANY_TASK
        and not core
        and not role
        and source != "visual"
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
        if source == "auto" and report.get("visual"):
            fields.update(
                {
                    r["table"]: dict.fromkeys(r["fields"])
                    for r in field_names(report, source="visual", table=table, select=select)
                }
            )
    else:
        for row in read_metrics(
            report, query, source=source, table=table or ".*", core=core, select=select
        ):
            if role and role != row.get("role"):
                continue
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
    if source == "visual" or (
        source == "auto"
        and report.get("visual")
        and (report.root.is_file() or table or not (report.runtime() or report.get("counters")))
    ):
        tags = matching_tags(table_re)
        if not table:
            tags = tags - {8, 14}
        for path in report.get("visual") if tags else ():
            for scope, section, tab, name, raw, ptr, lane, native_unit in visual_values(path, tags):
                if not field_re.search(name) or (core and not core_matches(lane or "", core)):
                    continue
                if query.kernel and not re.search(query.kernel, scope["kernel"], re.IGNORECASE):
                    continue
                if any(
                    getattr(query, k) is not None and getattr(query, k) != scope.get(k)
                    for k in ("device", "launch", "task", "stream")
                ):
                    continue
                value = numeric(raw)
                state = (
                    "number" if value is not None else ("missing" if clean(raw) is None else "text")
                )
                yield (
                    scope
                    | core_fields(lane)
                    | {
                        "name": name,
                        "table": tab,
                        "value": value,
                        "raw": raw,
                        "state": state,
                        "file": str(path),
                        "row": None,
                        "raw_ref": reference(section, pointer=ptr),
                        "unit": native_unit or unit(name, raw),
                        "block_index": section.ordinal,
                    }
                )
        if source == "visual":
            return

    def emit(t, tab, path, row, data, core_id=None, block=None, sub=None):
        if not table_re.search(tab) or (core and not core_matches(core_id or "", core)):
            return
        base = (
            _scope(t)
            | {"file": str(path), "row": row, "table": tab}
            | core_fields(core_id, block, sub)
        )
        for key in ("task", "launch", "stream"):
            if getattr(t, key) is not None:
                base[key] = getattr(t, key)
        for name, raw, *pos in data:
            if not field_re.search(name):
                continue
            if pos:
                ref = reference(path, pointer=pos[0])
            elif tab == "TASK_PMU_INFO":
                ref = reference(
                    path, table=tab, key={"globalTaskId": row, "name": raw[1]}, column="value"
                )
                raw = raw[0]
            elif tab == t.source and tab in ("db", "hardware"):
                ref = t.locator()
            else:
                ref = reference(path, row=row, column=name)
            if isinstance(raw, float) and not math.isfinite(raw):
                raw = str(raw)
            value = numeric(raw)
            state = "number" if value is not None else ("missing" if clean(raw) is None else "text")
            yield dict(
                base,
                name=name,
                value=value,
                raw=raw,
                state=state,
                raw_ref=ref,
                unit=unit(name, raw, t.source == "summary"),
            )

    if source in ("auto", "summary") and not core and table_re.search("summary"):
        for t, path, data in summaries(report, query):
            yield from emit(t, "summary", path, None, _leaves(data))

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
                    loc = f"/traceEvents/{i}/"
                    data = [
                        ("start_us", event["ts"], loc + "ts"),
                        ("span_us", event["dur"], loc + "dur"),
                    ]
                    if "utilization" in (event.get("args") or {}):
                        data.append(
                            ("utilization", event["args"]["utilization"], loc + "args/utilization")
                        )
                    yield from emit(t, tab, path, i, data, label)
            elif tab in ("bubbles", "bubble_detail"):
                if not isinstance(contents, list):
                    raise ValueError(f"{path}: expected a list of per-core summaries")
                for i, record in enumerate(contents):
                    label = f"core{record['core_id']}.{record['core_type']}"
                    yield from emit(t, tab, path, i, _leaves(record, pointer=f"/{i}"), label)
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
        if not any(table_re.search(table_name(f)) for f in paths):
            continue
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
                yield from emit(t, tab, p, line, fields.items(), label, block, sub)


IDENTITY = ("domain", "kernel", "device", "kind", "shape", "dtype", "layout", "blocks", "mix_blocks")


def metric_summary(rows, per_core=False, *, group="role", by_launch=False):
    """Pool comparable observations. Mixing sub-core roles requires explicit opt-in."""
    if group not in ("role", "sub-block", "all"):
        raise ValueError("Choose group role, sub-block or all")
    keys = (*IDENTITY, "capture", "table", "name", "unit", "block_index")
    if group != "all" or per_core:
        keys += ("role",)
    if group == "sub-block" or per_core:
        keys += ("sub_block_id",)
    if per_core:
        keys += ("block_id", "core")
    if by_launch:
        keys += ("launch",)
    groups = {}
    for row in rows:
        key = tuple(row.get(k) for k in keys)
        if key not in groups:
            groups[key] = ([], set(), set(), {})
        values, labels, files, extrema = groups[key]
        files.add(row["file"])
        if row["state"] == "text":
            labels.add(str(row["raw"]))
            if "text" not in extrema:
                extrema["text"] = row
            else:
                extrema["text"] = None
        else:
            x = row["value"]
            values.append(x)
            if x is not None:
                for label in ("min", "max"):
                    if label not in extrema or (
                        x < extrema[label]["value"] if label == "min" else x > extrema[label]["value"]
                    ):
                        extrema[label] = row
    result = []
    for key, (values, labels, files, extrema) in groups.items():
        info = {k: v for k, v in zip(keys, key, strict=True) if v is not None}
        info.update(stats=stats(values), files=sorted(files))
        if len(values) == 1 and not labels and "max" in extrema:
            info["raw_ref"] = extrema["max"].get("raw_ref")
        elif len(labels) == 1 and not values and extrema.get("text"):
            info["raw_ref"] = extrema["text"].get("raw_ref")
        for label, r in extrema.items():
            if not r:
                continue
            if "core" in r:
                info[label + "_core"] = r["core"]
            if "raw_ref" in r and not info.get("raw_ref"):
                info[label + "_ref"] = r["raw_ref"]
        if labels:
            info.update(labels=sorted(labels)[:5], label_count=len(labels))
        result.append(info)
    return result


def _evidence(report, rec):
    marker = report.manifest(rec["capture"])
    cmd = marker.get("command") or []
    if not isinstance(cmd, list):
        cmd = []
    # Only present differences as clues. An opaque executable's positional
    # arguments need not describe a shape or even an input.
    return marker.get("workload"), [x for x in cmd if not str(x).startswith("--output=")]


def _numeric_tail(cmd):
    """Give a compact clue for positional shape differences without copying full commands."""
    args = []
    for value in reversed(cmd):
        if not re.fullmatch(r"[0-9.,+-]{1,40}", str(value)):
            break
        args.append(str(value))
        if len(args) == 8:
            break
    return " ".join(reversed(args))


def _comparability(left, right, x, y, workload):
    a, cmd_a = _evidence(left, x)
    b, cmd_b = _evidence(right, y)
    result = {"comparison": "unverified"}
    if cmd_a and cmd_b and cmd_a != cmd_b:
        result["different_args"] = [
            i for i in range(max(len(cmd_a), len(cmd_b))) if cmd_a[i : i + 1] != cmd_b[i : i + 1]
        ]
        tails = (_numeric_tail(cmd_a), _numeric_tail(cmd_b))
        if all(tails) and tails[0] != tails[1]:
            result["argument_hint"] = f"{tails[0]} -> {tails[1]}"
    if a or b:
        result["workloads"] = [a, b]
    if len({v for v in (a, b, workload) if v}) > 1:
        return result | {"comparison": "conflict", "reason": "Different workload identifiers"}
    if workload or (a and a == b):
        return result | {
            "comparison": "verified",
            "reason": "Declared common workload",
            "workload": workload or a,
        }
    if (
        all(x.get(k) and x[k] == y.get(k) for k in ("shape", "dtype", "layout"))
        and "different_args" not in result
    ):
        return result | {
            "comparison": "verified",
            "reason": "Matching recorded shape, dtype and layout",
        }
    result["reason"] = (
        "Commands differ. Check inputs"
        if "different_args" in result
        else "Incomplete workload identity"
    )
    if "argument_hint" in result:
        result["reason"] += " (" + result["argument_hint"] + ")"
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
    group="role",
    role=None,
    per_core=False,
    by_launch=False,
    workload=None,
) -> list[dict]:
    """Keep field correspondence independent of workload comparability."""
    if stat not in ("min", "median", "mean", "p90", "max", "sum"):
        raise ValueError("Unknown statistic")
    if not select and (table or core or per_core or role or group != "role"):
        raise ValueError("Use --select to compare metrics by table or core")
    if workload is not None and not workload.strip():
        raise ValueError("Empty workload label")
    left = left if isinstance(left, Report) else discover(left)
    right = right if isinstance(right, Report) else discover(right)
    by_launch = by_launch or per_core

    def collect(path, q):
        report = path if isinstance(path, Report) else discover(path)
        if report.incomplete:
            raise ValueError(f"{report.root}: cannot compare failed/incomplete collections")
        if select:
            measurements = read_metrics(
                report, q, source=source, select=select, table=table, core=core
            )
            if role:
                measurements = (m for m in measurements if m.get("role") == role)
            values = metric_summary(measurements, per_core=per_core, group=group, by_launch=by_launch)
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
                for s in summarize(read_tasks(report, q, source), by_launch=by_launch)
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
                for k in (
                    "domain",
                    "table",
                    "name",
                    "unit",
                    "device",
                    "shape",
                    "dtype",
                    "layout",
                    "role",
                    "block_id",
                    "sub_block_id",
                    "core",
                    "launch",
                    "block_index",
                )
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
        item.update(
            {k: base[k] for k in ("role", "core", "block_id", "sub_block_id", "launch") if k in base}
        )
        item["comparison"] = "not_paired"
        if x is None or y is None:
            item["status"] = "left_only" if x else "right_only"
        elif old is None or new is None:
            item["status"] = "unavailable"
        else:
            item["status"] = "matched"
            item.update(_comparability(left, right, x, y, workload))
            if per_core and any(x.get(k) != y.get(k) for k in ("blocks", "mix_blocks", "kind")):
                item["mapping_changed"] = True
                if item["comparison"] != "conflict":
                    item.update(
                        comparison="unverified",
                        reason="Dispatch changed. Compare role distributions first",
                    )
            if item["comparison"] != "conflict":
                item["delta"] = new - old
                if item["comparison"] == "verified":
                    item["delta_pct"] = (new - old) / old * 100 if old else None
                    if not select and new > 0 and old > 0:
                        item["duration_ratio"] = old / new
                else:
                    item["delta_pct"] = None
        result.append(item)
    return result
