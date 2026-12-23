"""Interval coverage and evidence for drill-down. All values here are simulated."""

from __future__ import annotations

import itertools
import math
import re
from collections import defaultdict
from pathlib import Path

from .reports import Report, core_matches, csv_rows, discover
from .runtime import coalesce, numeric
from .trace import Trace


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
    return pipe not in {"ALL", "CACHEMISS", "ICACHE", "DCACHE"} and not pipe.endswith(
        ("BUBBLES", "_DISPATCH")
    )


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


def timeline(trace: Trace, *, pipe=None, width=0) -> list[dict]:
    """Elapsed-time union per lane. Optional ASCII chart in a common time window per core."""
    if not 0 <= width <= 300:
        raise ValueError("Width must be from 0 to 300")
    result = []
    for core, start, end, _, lanes in _cores(trace, pipe):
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
                "union_us": length,
                "fraction": length / span if span > 0 else None,
            }
            if pipe:
                row["overlap_us"] = {
                    p: _overlap(iv, other)
                    for p, other in sorted(lanes.items())
                    if p != name and _matches(p, None)
                }
            if width and span > 0:
                step = span / width
                chart = []
                # Sweep each lane once, including intervals spanning bin edges.
                i = 0
                for k in range(width):
                    a, b = start + k * step, start + (k + 1) * step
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


def gaps(trace: Trace, *, pipe: str, limit: int | None = 10) -> list[dict]:
    """Longest uncovered spans and coincident activity. No causal classification."""
    candidates, by_core = [], {}
    for core, start, end, events, lanes in _cores(trace, pipe):
        by_core[core] = events
        for name, iv in lanes.items():
            if not iv or not _matches(name, pipe):
                continue
            bounds = [("leading", start, iv[0][0])]
            bounds.extend(("internal", a[1], b[0]) for a, b in itertools.pairwise(iv))
            bounds.append(("trailing", iv[-1][1], end))
            for phase, a, b in bounds:
                if b > a:
                    candidates.append(
                        {
                            "core": core,
                            "pipe": name,
                            "phase": phase,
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
    return selected


def _frame(source, pattern):
    if not source:
        return None
    return next((s for s in source.splitlines() if re.search(pattern, s, re.IGNORECASE)), None)


def hotspots(trace: Trace, *, by="instruction", pipe=None, source_filter=None) -> list[dict]:
    """Rank instructions, program counters, or source locations within a lane."""
    if by not in ("pc", "instruction", "source"):
        raise ValueError("Choose pc, instruction or source")
    groups = defaultdict(list)
    for event in trace.events:
        if event.end_us <= event.start_us or not _matches(event.pipe, pipe):
            continue
        label = {"pc": event.pc, "instruction": event.name, "source": event.source}[by]
        if source_filter:
            frame = _frame(event.source, source_filter)
            if not frame:
                continue
            if by == "source":
                label = frame
        key = (event.core, event.pipe, label or "<unresolved>")
        groups[key].append(event)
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
    return sorted(rows, key=lambda r: -r["elapsed_sum_us"])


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
