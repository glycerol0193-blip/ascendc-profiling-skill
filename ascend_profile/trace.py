"""Normalize simulator instruction events, retaining units and trace provenance."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field, fields
from pathlib import Path

from .event_reader import event_source
from .packed import Member
from .raw import reference
from .reports import Report, core_matches, discover
from .visual import Block, blocks

_NPU = re.compile(
    r"(?:trace_core|core_)(\d+)(?:_(?:smart_pipe|tracing)(?:_report)?)?(?:_(\d+))?(?:_smart_pipe)?\.json",
    re.IGNORECASE,
)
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
    phase: str = "X"
    kind: str = "interval"
    ts: int | float | str | None = None
    dur: int | float | str | None = None
    instr_id: int | str | None = None
    wait_time: int | float | None = None
    origin: dict | None = field(default=None, repr=False)
    end_ref: dict | None = None

    @property
    def is_sync(self):
        return bool(
            re.search(
                r"(?:^|_)(?:WAIT|SET|BAR|BARRIER|SYNC|PIPEBAR)(?:_|$)", self.name, re.IGNORECASE
            )
        )

    @property
    def raw_ref(self):
        return (self.origin or {"path": self.file}) | {"event": self.index}

    def record(self):
        obj = {
            f.name: getattr(self, f.name)
            for f in fields(self)
            if f.name != "origin" and getattr(self, f.name) is not None
        }
        obj["raw_ref"] = self.raw_ref
        if self.kind == "interval":
            obj["duration_us"] = self.end_us - self.start_us
        return obj


@dataclass
class Trace:
    events: list[Event] = field(default_factory=list)
    flows: list[dict] = field(default_factory=list)
    units: dict[str, dict] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    window: tuple[float, float] | None = None
    instants: list[Event] = field(default_factory=list)
    links: list[dict] = field(default_factory=list)


def _inputs(report: Report, core: str | None, smart=False):
    if smart and not report.get("smart"):
        raise ValueError("No smart pipe trace in the selected report")
    paths = report.get("smart") if smart else (report.get("trace") or report.get("smart"))
    if not paths:
        paths = [b for path in report.get("visual") for b in blocks(path) if b.tag == 2]
        if len(paths) > 1:
            raise ValueError("Multiple embedded traces. Select a single visualization file.")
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
    elif isinstance(path, Block) and path.tag == 2:
        name, origin = "us", "msopprof embedded simulation"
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
    if args.get("trace_start"):
        return str(args["trace_start"])
    if args.get("code"):
        return str(args["code"])
    file, line = args.get("source"), args.get("line")
    if file and file not in ("?", "??", "NA", "N/A"):
        # NPUSim often stores the path and number together, and the source text in "line".
        if line and str(line).isdecimal() and not re.search(r":\d+$", str(file)):
            return f"{file}:{line}"
        return str(file)
    return None


def physical_core(lane):
    """Preserve any chip/launch prefix in a merged stream."""
    return re.sub(r"\.(?:(?:vec|cube)core\d+|AIC\d*|AIV\d*)$", "", lane, flags=re.IGNORECASE)


def _instant_kind(process, track, args, name):
    if "DISPATCH" in (process + " " + track).upper():
        return "dispatch"
    if (
        args.get("instr_id") is not None
        or args.get("pc") is not None
        or args.get("pc_addr") is not None
    ):
        return "instruction"
    if name.startswith(("ICACHE", "DCACHE", "TICK_")):
        return "annotation"
    return "instant"


def _link_flows(result, markers, core):
    """Pair before clipping. Link spans are distances between markers, never stall times."""
    groups = defaultdict(list)
    dispatch = set()
    for marker in markers:
        key = (marker["scope"], marker["category"], str(marker["id"]))
        if marker["id"] is None:
            key += (marker["index"],)
        groups[key].append(marker)
        if marker["phase"] == "s" and "dispatch" in (marker["category"] or "").lower():
            dispatch.add((marker["core"], marker["name"], marker["time_us"]))
    for point in result.instants:
        if point.kind == "instant" and (point.core, point.name, point.start_us) in dispatch:
            point.kind = "dispatch"
    window = result.window
    for items in groups.values():
        # Equal-time dispatch and execution may be serialized in reverse track order.
        items.sort(key=lambda m: (m["time_us"], "stf".index(m["phase"])))
        starts = [m for m in items if m["phase"] == "s"]
        ends = [m for m in items if m["phase"] == "f"]
        first, last = items[0], items[-1]
        if first["id"] is None:
            status = "missing_id"
        elif len(starts) > 1 or len(ends) > 1:
            status = "ambiguous"
        elif not starts:
            status = "missing_start"
        elif not ends and last["phase"] == "t":
            status = "step_only"
        elif not ends:
            status = "missing_end"
        elif first["phase"] != "s" or last["phase"] != "f":
            status = "reversed"
        else:
            status = "paired"
        if not any(core_matches(m["core"], core) for m in items):
            continue
        if window and (last["time_us"] < window[0] or first["time_us"] >= window[1]):
            continue
        for m in items:
            m["pair_status"] = status
            if core_matches(m["core"], core) and (
                not window or window[0] <= m["time_us"] < window[1]
            ):
                result.flows.append(m)
        link = {k: first[k] for k in ("category", "name", "id", "scope")}
        link.update(
            status=status,
            markers=items,
            from_core=starts[0]["core"] if len(starts) == 1 else None,
            to_core=ends[0]["core"] if len(ends) == 1 else None,
        )
        if status == "paired":
            link["marker_span_us"] = last["time_us"] - first["time_us"]
        if window:
            link["crosses_window"] = first["time_us"] < window[0] or last["time_us"] >= window[1]
        result.links.append(link)
    result.flows.sort(key=lambda m: m["time_us"])
    result.links.sort(key=lambda link: link["markers"][0]["time_us"])


def read_trace(
    report: Report | str | Path,
    *,
    core: str | None = None,
    window: tuple[float, float] | None = None,
    time_unit: str | None = None,
    frequency_ghz: float | None = None,
    smart: bool = False,
    mark: str | None = None,
    pad_us: float = 0,
) -> Trace:
    if mark and window:
        raise ValueError("Choose either a mark or a time range")
    if not math.isfinite(pad_us) or pad_us < 0 or (pad_us and not mark):
        raise ValueError("--pad-us requires a mark and a nonnegative margin")
    if not isinstance(report, Report):
        report = discover(report)
    if window and (not all(math.isfinite(x) for x in window) or window[1] <= window[0]):
        raise ValueError("Use an increasing finite time range in microseconds")
    result = Trace(window=window, warnings=list(report.warnings))
    pending = defaultdict(list)
    unpaired = 0
    processes, threads = {}, {}
    markers = []
    for p in _inputs(report, core, smart):
        header, names, lanes, events = event_source(p)
        scale, provenance = _unit(p, header, time_unit, frequency_ghz)
        file = str(p)
        origin = reference(p)
        result.units[file] = provenance
        shard = _NPU.match(p.name)
        group = shard[1] if shard else file
        processes.setdefault(group, {}).update(names)
        threads.setdefault(group, {}).update(lanes)
        for i, e in enumerate(events):
            phase = e.get("ph")
            if phase not in ("X", "B", "E", "s", "t", "f", "i", "I"):
                continue
            pid, tid = str(e.get("pid", "unknown")), str(e.get("tid", "unknown"))
            args = e.get("args") or {}
            if not isinstance(args, dict):
                raise TypeError(f"{file} event {i}: expected an args object")
            process = processes[group].get(pid, "")
            name = str(e.get("name", ""))
            lane, pipe, raw = _lane(p, pid, tid, process, threads[group].get((pid, tid)), args, name)
            start = _time(e.get("ts"), file, i) * scale
            if phase in ("s", "t", "f"):
                namespace = re.match(r"CHIP\d+\.KERNEL\d+", pid, re.IGNORECASE)
                markers.append(
                    {
                        "core": lane,
                        "pipe": pipe,
                        "phase": phase,
                        "time_us": start,
                        "ts": e["ts"],
                        "id": e.get("id"),
                        "category": e.get("cat"),
                        "name": name,
                        "scope": namespace[0] if namespace else group,
                        "file": file,
                        "index": i,
                        "raw_ref": origin | {"event": i},
                    }
                )
                continue
            if not core_matches(lane, core):
                continue
            key = (group, pid, tid)
            if phase == "E":
                if not pending[key]:
                    unpaired += 1
                    continue
                event = pending[key].pop()
                event.end_us = start
                event.end_ref = origin | {"event": i}
            else:
                point = phase in ("i", "I")
                end = start + _time(e.get("dur"), file, i) * scale if phase == "X" else start
                if end < start:
                    raise ValueError(f"{file} event {i}: negative duration")
                if (
                    window
                    and phase != "B"
                    and (start >= window[1] or (start < window[0] if point else end <= window[0]))
                ):
                    continue
                pc = args.get("pc_addr", args.get("pc"))
                if isinstance(pc, int):
                    pc = hex(pc)
                event = Event(
                    lane,
                    pipe,
                    name,
                    start,
                    end,
                    file,
                    i,
                    pc=str(pc) if pc is not None else None,
                    source=_source(args),
                    detail=args.get("detail")
                    or args.get("instr_text")
                    or args.get("line")
                    or args.get("trace_stop"),
                    flow_id=str(e["id"]) if "id" in e else None,
                    track=raw if raw != pipe else None,
                    phase=phase,
                    ts=e["ts"],
                    dur=e.get("dur"),
                    instr_id=args.get("instr_id"),
                    wait_time=args.get("wait_time"),
                    origin=origin,
                )
                if point:
                    event.kind = _instant_kind(process, raw, args, name)
                    result.instants.append(event)
                    continue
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
    if mark:
        matched = [
            e
            for e in result.events
            if e.pipe == "USERMARK" and re.search(mark, e.name, re.IGNORECASE)
        ]
        if len(matched) != 1:
            raise ValueError(
                f"Found {len(matched)} matching USERMARK intervals. Select a core or use --range."
            )
        selected = matched[0]
        left, right = selected.start_us - pad_us, selected.end_us + pad_us
        if right <= left:
            raise ValueError("Selected mark has no duration. Supply --pad-us.")
        result.window = (left, right)
        result.events = [e for e in result.events if e.start_us < right and e.end_us > left]
        for event in result.events:
            event.start_us = max(left, event.start_us)
            event.end_us = min(right, event.end_us)
        result.instants = [e for e in result.instants if left <= e.start_us < right]
    _link_flows(result, markers, core)
    if not (result.events or result.instants or result.links):
        raise ValueError("No events match the selected trace, core or time range")
    return result
