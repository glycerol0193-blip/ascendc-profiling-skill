"""Normalize simulator instruction events, retaining units and trace provenance."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .event_reader import event_source
from .packed import Member
from .reports import Report, core_matches, discover

_NPU = re.compile(r"(?:trace_core|core_)(\d+)(?:_tracing_report)?(?:_(\d+))?\.json", re.IGNORECASE)
_CORE = re.compile(r"core\d+(?:\.(?:vec|cube)core\d+)?$", re.IGNORECASE)
_ALIASES = {"VEC": "VECTOR", "FIXP": "FIXPIPE", "MATRIX": "CUBE"}
_SCALE = {"us": 1.0, "ns": 1e-3, "ps": 1e-6, "ms": 1000.0}


@dataclass(slots=True)
class Event:
    core: str
    pipe: str
    name: str
    start_us: float
    end_us: float
    file: str
    index: int
    pc: str | None = None
    source: str | None = None
    detail: str | None = None
    flow_id: str | None = None
    track: str | None = None

    def record(self):
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass
class Trace:
    events: list[Event] = field(default_factory=list)
    flows: list[dict] = field(default_factory=list)
    units: dict[str, dict] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    window: tuple[float, float] | None = None


def _inputs(report: Report, core: str | None):
    paths = report.get("trace")
    if not paths:
        if report.get("hardware"):
            raise ValueError(
                "Runtime timeline found. Use tasks --source hardware --rows to read device events."
            )
        raise ValueError(
            "No simulator trace. Point to trace.json, trace_coreN.json or the expanded report."
        )
    # Prefer an msopprof aggregate over its children. For NPUSim prefer per-core
    # shards, so a single-core query does not decode a chip-wide merged trace.
    aggregates = {p.parent for p in paths if p.name in ("trace.json", "trace.json.gz")}
    groups = defaultdict(list)
    merged = []
    for p in paths:
        match = _NPU.match(p.name)
        if match:
            root = p.archive if isinstance(p, Member) else p.parent
            if re.fullmatch(r"core_?\d+", root.name, re.IGNORECASE):
                root = root.parent
            groups[root].append(p)
        elif p.name.startswith(("trace_chip", "trace_allchips")):
            merged.append(p)
        else:
            parent = p.parent
            if _CORE.fullmatch(parent.name):
                parent = parent.parent
                if parent in aggregates:
                    continue
            groups[parent].append(p)
    if not groups and merged:
        whole = [p for p in merged if p.name.startswith("trace_allchips")]
        for p in whole or merged:
            groups[p].append(p)
    if len(groups) != 1:
        raise ValueError(
            f"{len(groups)} distinct simulator traces. Choose a single launch directory or file."
        )
    result = []
    for p in next(iter(groups.values())):
        match = _NPU.match(p.name)
        if match and core and core.isdecimal() and int(match[1]) != int(core):
            continue
        result.append(p)

    def order(p):
        m = _NPU.match(p.name)
        return (int(m[1]), int(m[2] or 0), str(p)) if m else (0, 0, str(p))

    return sorted(result, key=order)


def _unit(path, header, requested, ghz):
    declared = header.get("time_unit") or header.get("timestampUnit")
    if requested:
        name, origin = requested, "explicit"
    elif declared:
        name, origin = declared, "trace header"
    elif _NPU.match(path.name) or path.name.startswith(("trace_chip", "trace_allchips")):
        name, origin = "us", "npusim Chrome export"
    elif (
        header.get("profilingType") == "op"
        and header.get("schemaVersion") in (1, 2)
        and path.name in ("trace.json", "trace.json.gz")
    ):
        name, origin = "us", "msopprof op schema"
    else:
        raise ValueError(
            f"{path}: unknown ts/dur unit. Pass --time-unit. displayTimeUnit is a viewer preference."
        )
    if name == "cycles":
        if ghz is None or not math.isfinite(ghz) or ghz <= 0:
            raise ValueError("cycles requires a positive --frequency-ghz")
        scale = 1 / (ghz * 1000)
    elif name in _SCALE:
        scale = _SCALE[name]
    else:
        raise ValueError(f"{path}: unsupported time unit {name!r}")
    return scale, {"input": name, "origin": origin, "us_per_unit": scale}


def _lane(path, pid, tid, process, thread, args, name):
    m = _NPU.match(path.name)
    if m:
        unit = (process or pid).split("_")[0]
        core = pid if _CORE.fullmatch(pid) else f"core{m[1]}.{unit}"
        label = args.get("task_id") or thread or tid
    elif path.name.startswith(("trace_chip", "trace_allchips")):
        core = pid
        label = args.get("task_id") or thread or "UNKNOWN"
        if name == "BUBBLE":
            label = pid.split(".")[-1] + "_BUBBLES"
        elif name.startswith(("ICACHE ", "DCACHE ")):
            label = name.split()[0]
        elif name.startswith("TICK_"):
            label = "MARKER"
    elif _CORE.fullmatch(path.parent.name):
        core, label = path.parent.name, process or thread or tid
    elif re.search(r"(?:^|\.)core\d+", pid, re.IGNORECASE):
        core, label = pid, thread or tid
    elif re.match(r"core\d+", process, re.IGNORECASE):
        core, label = process, thread or tid
    else:
        core, label = pid, thread or tid
    label = str(label)
    pipe = re.sub(r"_SLOT\d+$", "", re.sub(r"^\d+_", "", label.upper()))
    pipe = _ALIASES.get(pipe, pipe)
    return core, pipe, label


def _time(value, file, index):
    try:
        result = float(value)
    except (ValueError, TypeError):
        result = float("nan")
    if not math.isfinite(result):
        raise ValueError(f"{file} event {index}: missing or invalid timestamp/duration")
    return result


def _source(args):
    if args.get("code"):
        return str(args["code"])
    file, line = args.get("source"), args.get("line")
    if file and file not in ("?", "??", "NA", "N/A"):
        # NPUSim often stores the path and number together, and the source text in "line".
        if line and str(line).isdecimal() and not re.search(r":\d+$", str(file)):
            return f"{file}:{line}"
        return str(file)
    return None


def read_trace(
    report: Report | str | Path,
    *,
    core: str | None = None,
    window: tuple[float, float] | None = None,
    time_unit: str | None = None,
    frequency_ghz: float | None = None,
) -> Trace:
    if not isinstance(report, Report):
        report = discover(report)
    if window and (not all(math.isfinite(x) for x in window) or window[1] <= window[0]):
        raise ValueError("Use an increasing finite time range in microseconds")
    result = Trace(window=window, warnings=list(report.warnings))
    pending = defaultdict(list)
    unpaired = 0
    processes, threads = {}, {}
    for p in _inputs(report, core):
        header, names, lanes, events = event_source(p)
        scale, provenance = _unit(p, header, time_unit, frequency_ghz)
        file = str(p)
        result.units[file] = provenance
        # A sharded NPUSim trace may put all thread metadata in the first shard.
        shard = _NPU.match(p.name)
        group = shard[1] if shard else file
        processes.setdefault(group, {}).update(names)
        threads.setdefault(group, {}).update(lanes)
        for i, e in enumerate(events):
            phase = e.get("ph")
            if phase not in ("X", "B", "E", "s", "t", "f"):
                continue
            pid, tid = str(e.get("pid", "unknown")), str(e.get("tid", "unknown"))
            args = e.get("args") or {}
            if not isinstance(args, dict):
                raise TypeError(f"{file} event {i}: expected an args object")
            lane, pipe, raw = _lane(
                p,
                pid,
                tid,
                processes[group].get(pid, ""),
                threads[group].get((pid, tid)),
                args,
                str(e.get("name", "")),
            )
            if not core_matches(lane, core):
                continue
            start = _time(e.get("ts"), file, i) * scale
            key = (group, pid, tid)
            if phase in ("s", "t", "f"):
                if not window or window[0] <= start < window[1]:
                    result.flows.append(
                        {
                            "core": lane,
                            "pipe": pipe,
                            "phase": phase,
                            "time_us": start,
                            "id": e.get("id"),
                            "category": e.get("cat"),
                            "name": e.get("name"),
                            "file": file,
                            "index": i,
                        }
                    )
                continue
            if phase == "E":
                if not pending[key]:
                    unpaired += 1
                    continue
                event = pending[key].pop()
                event.end_us = start
            else:
                end = start + _time(e.get("dur"), file, i) * scale if phase == "X" else start
                if end < start:
                    raise ValueError(f"{file} event {i}: negative duration")
                if phase == "X" and window and (start >= window[1] or end <= window[0]):
                    continue
                pc = args.get("pc_addr", args.get("pc"))
                if isinstance(pc, int):
                    pc = hex(pc)
                event = Event(
                    lane,
                    pipe,
                    str(e.get("name", "")),
                    start,
                    end,
                    file,
                    i,
                    str(pc) if pc is not None else None,
                    _source(args),
                    args.get("detail") or args.get("instr_text") or args.get("line"),
                    str(e["id"]) if "id" in e else None,
                    raw if raw != pipe else None,
                )
                if phase == "B":
                    pending[key].append(event)
                    continue
            if event.end_us < event.start_us:
                raise ValueError(f"{file} event {i}: reversed begin/end")
            if window:
                if event.end_us <= window[0] or event.start_us >= window[1]:
                    continue
                event.start_us = max(window[0], event.start_us)
                event.end_us = min(window[1], event.end_us)
            result.events.append(event)
    unpaired += sum(len(stack) for stack in pending.values())
    if unpaired:
        result.warnings.append(
            f"{unpaired} unmatched begin/end events excluded. Trace may be partial."
        )
    if not result.events:
        raise ValueError("No complete events match the selected trace, core or time range")
    return result
