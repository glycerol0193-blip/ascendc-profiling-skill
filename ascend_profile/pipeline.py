"""Interval coverage and evidence for drill-down. All values here are simulated."""

from __future__ import annotations

import itertools
import math
import re
from bisect import bisect_right
from collections import defaultdict
from pathlib import Path

from .reports import Report, core_matches, csv_rows, discover
from .runtime import coalesce, numeric
from .trace import Trace, physical_core


def _length(intervals):
    return math.fsum(b - a for a, b in intervals)


def _overlap(first, second):
    i = j = 0
    length = 0.0
    while i < len(first) and j < len(second):
        a, b = first[i]
        c, d = second[j]
        length += max(0, min(b, d) - max(a, c))
        if b < d:
            i += 1
        else:
            j += 1
    return length


def _matches(pipe, pattern):
    if pattern:
        return bool(re.search(pattern, pipe, re.IGNORECASE))
    # Do not rank aggregate, cache and empty-interval annotation tracks as instructions.
    return pipe not in {
        "ALL",
        "CACHEMISS",
        "ICACHE",
        "DCACHE",
        "USERMARK",
        "MARKER",
    } and not pipe.endswith(("BUBBLES", "_DISPATCH"))


def _cores(trace, pipe=None):
    groups = defaultdict(list)
    for event in trace.events:
        # Zero-duration tick markers can precede the first actual instruction.
        if event.end_us <= event.start_us:
            continue
        groups[event.core].append(event)
    for core, events in sorted(groups.items()):
        pipes = defaultdict(list)
        for e in events:
            pipes[e.pipe].append((e.start_us, e.end_us))
        active = [e for e in events if _matches(e.pipe, None) or _matches(e.pipe, pipe)] or events
        left, right = trace.window or (min(e.start_us for e in active), max(e.end_us for e in active))
        yield core, left, right, events, {p: coalesce(iv) for p, iv in pipes.items()}


def timeline(trace: Trace, *, pipe=None, width=0, align="core") -> list[dict]:
    """Align the chart independently of the window used for coverage statistics."""
    if not 0 <= width <= 300:
        raise ValueError("Width must be from 0 to 300")
    if align not in ("lane", "core", "global"):
        raise ValueError("Choose lane, core or global alignment")
    cores = list(_cores(trace, pipe))
    sources = {tuple(re.findall(r"(?:CHIP|KERNEL)\d+", key, re.IGNORECASE)) for key, *_ in cores}
    if align == "global" and len(sources) > 1:
        raise ValueError("Choose one chip and launch before global alignment")
    bounds = {}
    siblings = defaultdict(dict)
    for key, left, right, _events, lanes in cores:
        physical = physical_core(key)
        scope = {"core": physical, "lane": key, "global": "*"}[align]
        a, b = bounds.get(scope, (left, right))
        bounds[scope] = (min(left, a), max(right, b))
        siblings[physical][key] = lanes
    result = []
    for core, start, end, _events, lanes in cores:
        physical = physical_core(core)
        scope = {"core": physical, "lane": core, "global": "*"}[align]
        left, right = bounds[scope]
        span = end - start
        for name, iv in sorted(lanes.items(), key=lambda kv: _length(kv[1]), reverse=True):
            if not _matches(name, pipe):
                continue
            length = _length(iv)
            row = {
                "core": core,
                "pipe": name,
                "start_us": start,
                "end_us": end,
                "span_us": span,
                "axis_start_us": left,
                "axis_end_us": right,
                "union_us": length,
                "fraction": length / span if span > 0 else None,
            }
            if pipe:
                row["overlap_us"] = {
                    p: _overlap(iv, other)
                    for p, other in sorted(lanes.items())
                    if p != name and _matches(p, None)
                }
                if len(siblings[physical]) > 1:
                    row["sibling_overlap_us"] = {
                        f"{lane}.{p}": _overlap(iv, v)
                        for lane, peer in siblings[physical].items()
                        if lane != core
                        for p, v in peer.items()
                        if _matches(p, pipe)
                    }
            if width and right > left:
                step = (right - left) / width
                chart = []
                i = 0
                for k in range(width):
                    a, b = left + k * step, left + (k + 1) * step
                    while i < len(iv) and iv[i][1] <= a:
                        i += 1
                    j, elapsed = i, 0.0
                    while j < len(iv) and iv[j][0] < b:
                        elapsed += min(iv[j][1], b) - max(iv[j][0], a)
                        j += 1
                    chart.append(
                        "#"
                        if elapsed >= 0.75 * step
                        else "+"
                        if elapsed >= 0.25 * step
                        else "."
                        if elapsed > 0
                        else " "
                    )
                row["chart"] = "".join(chart)
            result.append(row)
    return result


def _locate(ordered, starts, ts):
    i = bisect_right(starts, ts) - 1
    if i >= 0 and ts < ordered[i]["end_us"]:
        return ordered[i]
    return None


def _evidence(trace, by_core, lanes):
    """Index sync points by lane, independently of busy-time intervals."""
    points = defaultdict(list)
    markers = defaultdict(list)
    for e in trace.instants:
        if e.is_sync and e.kind != "dispatch":
            points[e.core].append(e)
    for m in trace.flows:
        markers[m["core"]].append(m)
    siblings = defaultdict(list)
    for core in by_core:
        siblings[physical_core(core)].append(core)
    for (core, _name), selected in lanes.items():
        ordered = sorted(selected, key=lambda r: r["start_us"])
        starts = [r["start_us"] for r in ordered]
        for r in ordered:
            r.update(sync_count=0, sync_points=[], flow_count=0, flow_markers=[], sibling_us={})
        for e in points[core]:
            r = _locate(ordered, starts, e.start_us)
            if r is not None:
                r["sync_count"] += 1
                if len(r["sync_points"]) < 3:
                    r["sync_points"].append(e.record())
                if "WAIT" in e.name.upper():
                    r["instant_wait_count"] += 1
                    if len(r["waits"]) < 3:
                        r["waits"].append(e.record())
        for m in markers[core]:
            r = _locate(ordered, starts, m["time_us"])
            if r is not None:
                r["flow_count"] += 1
                if len(r["flow_markers"]) < 3:
                    r["flow_markers"].append(m)
        for r in ordered:
            r["interval_wait_count"] = r["wait_count"]
            r["wait_count"] += r["instant_wait_count"]
        for peer in siblings[physical_core(core)]:
            if peer == core:
                continue
            intervals = defaultdict(list)
            for e in by_core[peer]:
                if _matches(e.pipe, None):
                    intervals[e.pipe].append((e.start_us, e.end_us))
            for pipe, items in intervals.items():
                i = 0
                for a, b in coalesce(items):
                    while i < len(ordered) and ordered[i]["end_us"] <= a:
                        i += 1
                    j = i
                    while j < len(ordered) and ordered[j]["start_us"] < b:
                        g = ordered[j]
                        delta = min(b, g["end_us"]) - max(a, g["start_us"])
                        if delta > 0:
                            label = f"{peer}.{pipe}"
                            g["sibling_us"][label] = g["sibling_us"].get(label, 0.0) + delta
                        j += 1


def gaps(trace: Trace, *, pipe: str, limit: int | None = 10, phase=None) -> list[dict]:
    """Find gaps, then classify coincident evidence without assigning causes."""
    if phase not in (None, "internal", "leading", "trailing"):
        raise ValueError("Unknown gap phase")
    candidates, by_core = [], {}
    for core, start, end, events, lanes in _cores(trace, pipe):
        by_core[core] = events
        for name, iv in lanes.items():
            if not iv or not _matches(name, pipe):
                continue
            bounds = [("leading", start, iv[0][0])]
            bounds.extend(("internal", a[1], b[0]) for a, b in itertools.pairwise(iv))
            bounds.append(("trailing", iv[-1][1], end))
            for position, a, b in bounds:
                if b > a and (not phase or position == phase):
                    candidates.append(
                        {
                            "core": core,
                            "pipe": name,
                            "phase": position,
                            "start_us": a,
                            "end_us": b,
                            "duration_us": b - a,
                        }
                    )
    candidates.sort(key=lambda x: -x["duration_us"])
    selected = candidates[:limit]
    # Only enrich the requested gaps. Sweep the events once per target lane.
    lanes = defaultdict(list)
    for item in selected:
        lanes[item["core"], item["pipe"]].append(item)
    for (core, name), rows in lanes.items():
        ordered = sorted(rows, key=lambda r: r["start_us"])
        intervals = [defaultdict(list) for _ in ordered]
        longest = [{} for _ in ordered]
        for r in ordered:
            r["instant_wait_count"] = 0
            r["wait_count"] = 0
            r["waits"] = []
        i = 0
        for event in sorted(by_core[core], key=lambda e: e.start_us):
            if event.pipe == name or not _matches(event.pipe, None):
                continue
            while i < len(ordered) and ordered[i]["end_us"] <= event.start_us:
                i += 1
            j = i
            while j < len(ordered) and ordered[j]["start_us"] < event.end_us:
                r = ordered[j]
                a, b = max(r["start_us"], event.start_us), min(r["end_us"], event.end_us)
                if b > a:
                    intervals[j][event.pipe].append((a, b))
                    if event.pipe not in longest[j] or longest[j][event.pipe][0] < b - a:
                        longest[j][event.pipe] = (b - a, event)
                    if "WAIT" in event.name.upper():
                        r["wait_count"] += 1
                        if len(r["waits"]) < 3:
                            r["waits"].append(event.record())
                j += 1
        for r, iv, representatives in zip(ordered, intervals, longest, strict=True):
            r["concurrent_us"] = {p: _length(coalesce(v)) for p, v in iv.items()}
            r["examples"] = [
                {"pipe": e.pipe, "instruction": e.name, "pc": e.pc, "index": e.index, "file": e.file}
                for _, e in sorted(representatives.values(), key=lambda x: -x[0])[:3]
            ]
    _evidence(trace, by_core, lanes)
    return selected


def _frame(source, pattern):
    if not source:
        return None
    return next((s for s in source.splitlines() if re.search(pattern, s, re.IGNORECASE)), None)


def _source_label(value, pattern, expand):
    if not value:
        return None
    frames = [s for s in value.splitlines() if not pattern or re.search(pattern, s, re.IGNORECASE)]
    if not frames:
        return None
    if expand:
        return "\n".join(frames)
    return next(
        (
            s
            for s in frames
            if not re.search(r":(?:0|\?)(?::\d+)?$", s.strip()) and s.strip() not in ("??", "?", "NA")
        ),
        None,
    )


def hotspots(
    trace: Trace,
    *,
    by="instruction",
    pipe=None,
    source_filter=None,
    sort=None,
    expand_unresolved=False,
):
    """Rank positions within lanes. Source rows use interval union by default."""
    if by not in ("pc", "instruction", "source"):
        raise ValueError("Choose pc, instruction or source")
    order = sort or ("union" if by == "source" else "sum")
    key_name = {"union": "union_us", "sum": "elapsed_sum_us", "count": "count"}.get(order)
    if key_name is None:
        raise ValueError("Choose union, sum or count")
    groups = defaultdict(list)
    for event in trace.events:
        if event.end_us <= event.start_us or not _matches(event.pipe, pipe):
            continue
        if source_filter and not _frame(event.source, source_filter):
            continue
        if by == "source":
            label = _source_label(event.source, source_filter, expand_unresolved)
        else:
            label = event.pc if by == "pc" else event.name
        groups[event.core, event.pipe, label or "<unresolved>"].append(event)
    rows = []
    for (core, lane, label), events in groups.items():
        iv = [(e.start_us, e.end_us) for e in events]
        longest = max(events, key=lambda e: e.end_us - e.start_us)
        rows.append(
            dict(
                core=core,
                pipe=lane,
                **{by: label},
                count=len(events),
                elapsed_sum_us=_length(iv),
                union_us=_length(coalesce(iv)),
                example=longest.record(),
            )
        )
    return sorted(rows, key=lambda r: (r[by] == "<unresolved>", -r[key_name]))


def selected_events(
    trace, *, pipe=None, name=None, source_filter=None, min_dur=None, include_all=False
):
    """Show complete timed events and sync points by default. Preserve raw event types."""
    if min_dur is not None and (not math.isfinite(min_dur) or min_dur < 0):
        raise ValueError("--min-dur must be a nonnegative number of microseconds")
    for e in sorted(itertools.chain(trace.events, trace.instants), key=lambda e: e.start_us):
        if pipe and not re.search(pipe, e.pipe, re.IGNORECASE):
            continue
        if name and not re.search(name, e.name, re.IGNORECASE):
            continue
        if min_dur is not None and e.end_us - e.start_us < min_dur:
            continue
        if not (include_all or name or source_filter or e.is_sync) and (
            e.end_us == e.start_us or not _matches(e.pipe, pipe)
        ):
            continue
        frame = _frame(e.source, source_filter) if source_filter else None
        if source_filter and not frame:
            continue
        item = e.record()
        if frame:
            item["source"] = frame
        yield item


def sync_summary(trace, *, pipe=None, name=None, source_filter=None):
    groups = {}
    for e in itertools.chain(trace.events, trace.instants):
        if not e.is_sync or (pipe and not re.search(pipe, e.pipe, re.IGNORECASE)):
            continue
        if name and not re.search(name, e.name, re.IGNORECASE):
            continue
        if source_filter and not _frame(e.source, source_filter):
            continue
        key = (physical_core(e.core), e.name)
        if key not in groups:
            groups[key] = {
                "core": key[0],
                "name": e.name,
                "intervals": 0,
                "instructions": 0,
                "dispatch": 0,
                "other_points": 0,
                "wait_known": 0,
                "wait_positive": 0,
                "examples": {},
            }
        item = groups[key]
        kind = {"interval": "intervals", "instruction": "instructions", "dispatch": "dispatch"}.get(
            e.kind, "other_points"
        )
        item[kind] += 1
        if kind == "instructions" and e.wait_time is not None:
            item["wait_known"] += 1
            if float(e.wait_time) > 0:
                item["wait_positive"] += 1
        if kind not in item["examples"]:
            item["examples"][kind] = e.raw_ref
    return list(groups.values())


def csv_hotspots(
    report: Report | str | Path, *, by="instruction", core=None, pipe=None, source_filter=None
):
    """Read simulator code_exe or instr_exe aggregates without mixing in trace observations."""
    if not isinstance(report, Report):
        report = discover(report)
    if by == "source" and pipe:
        raise ValueError("Source aggregates have no lane. Use the trace to filter by --pipe.")
    if source_filter and by != "source":
        raise ValueError("CSV --source-filter requires --by source")
    result = []
    for path in report.get("code" if by == "source" else "instr"):
        lane = re.split(r"_(?:code|instr)_exe", path.name)[0]
        if not core_matches(lane, core):
            continue
        groups = {}
        for line, fields in csv_rows(path):
            if pipe and not re.search(pipe, fields.get("pipe", ""), re.IGNORECASE):
                continue
            label = fields.get({"source": "code", "pc": "addr", "instruction": "instr"}[by])
            if source_filter:
                label = _frame(label, source_filter)
                if not label:
                    continue
            if by == "pc" and label and label.isdecimal():
                label = hex(int(label))
            t = numeric(fields.get("running_time(us)"))
            count = numeric(fields.get("call_count"))
            cycles = numeric(fields.get("cycles"))
            key = (label or "<unresolved>", fields.get("pipe"))
            row = groups.setdefault(
                key,
                dict(
                    core=lane,
                    pipe=key[1],
                    **{by: key[0]},
                    file=str(path),
                    row=line,
                    count=0,
                    elapsed_sum_us=0.0,
                    cycles=0,
                ),
            )
            for k, v in [("elapsed_sum_us", t), ("cycles", cycles), ("count", count)]:
                row[k] = row[k] + v if row[k] is not None and v is not None else None
        result.extend(groups.values())
    return sorted(result, key=lambda r: -(r["elapsed_sum_us"] or 0))
