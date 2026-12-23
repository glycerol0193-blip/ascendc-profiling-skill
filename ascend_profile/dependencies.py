"""NPUSim dependency endpoints from recorded SQLite or the corresponding package tables."""

from __future__ import annotations

import re
from collections import defaultdict
from contextlib import closing

from .packed import members
from .raw import reference
from .reports import Report, core_matches, csv_rows, discover
from .runtime import database, numeric
from .trace import read_trace

# Column names here are constants. Never run SQL from reports or CLI arguments.
_COLUMNS = {
    "PipeDependency": ("EventId", "CategoryId", "FlowEnd", "EventName", "ExecInstrId"),
    "ExecutedInstructions": (
        "ExecInstrId",
        "SourceInstrAddr",
        "ExecInstrTickStart",
        "ExecInstrTickEnd",
        "ExecInstrCoreId",
        "CoreTypeId",
        "InstrTypeId",
        "ExecInstrName",
    ),
    "KernelInfo": ("KernelInfoAttr", "KernelInfoVal"),
    "CoreTypes": ("CoreTypeId", "CoreTypeName"),
    "InstrTypes": ("InstrTypeId", "InstrTypeName"),
    "DispatchTime": ("ExecInstrId", "DispatchTimeTick"),
}


def _tables(path, db):
    package = {} if db else {m.name.removesuffix(".csv"): m for m in members(path) if m.kind == 4}
    tables = (
        set(package)
        if not db
        else {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    )
    required = {"PipeDependency", "ExecutedInstructions"}
    if not required <= tables:
        raise ValueError(f"{path}: missing NPUSim tables: {sorted(required - tables)}")

    def rows(name, ids=None):
        if name not in tables:
            return
        fields = _COLUMNS[name]
        if db:
            sql = f"SELECT {','.join(fields)} FROM {name}"
            if ids is not None:
                sql += " WHERE ExecInstrId IN (SELECT ExecInstrId FROM PipeDependency)"
            for data in db.execute(sql):
                if ids is not None and str(data["ExecInstrId"]) not in ids:
                    continue
                keys = fields[:3] if name == "PipeDependency" else fields[:1]
                loc = reference(path, table=name, key={k: data[k] for k in keys})
                yield dict(data), loc
        else:
            for i, data in csv_rows(package[name]):
                if ids is not None and data.get("ExecInstrId") not in ids:
                    continue
                yield {k: data[k] for k in fields}, reference(package[name], row=i)

    return rows


def _read(path, db, event_id):
    rows = _tables(path, db)
    kernel = {x["KernelInfoAttr"]: x["KernelInfoVal"] for x, _ in rows("KernelInfo")}
    freq = numeric(kernel.get("frequency_ghz"))
    cores = {str(x["CoreTypeId"]): x["CoreTypeName"] for x, _ in rows("CoreTypes")}
    pipes = {str(x["InstrTypeId"]): x["InstrTypeName"] for x, _ in rows("InstrTypes")}
    edges = defaultdict(list)
    needed = set()
    for row, loc in rows("PipeDependency"):
        identity = str(row["EventId"])
        if event_id is not None and identity != str(event_id):
            continue
        instr = str(row["ExecInstrId"])
        needed.add(instr)
        edges[str(row["CategoryId"]), identity].append(
            (str(row["FlowEnd"]), instr, row["EventName"], loc)
        )
    if not needed:
        return []
    instructions = {}
    for r, loc in rows("ExecutedInstructions", needed):
        ident = str(r["ExecInstrId"])
        if ident in instructions:
            raise ValueError(f"Nonunique ExecInstrId {ident} in {path}")
        start = int(r["ExecInstrTickStart"])
        end = int(r["ExecInstrTickEnd"])
        if start > end:
            raise ValueError(f"Reversed tick interval at {ident}")
        core = cores.get(str(r["CoreTypeId"]), str(r["CoreTypeId"]))
        addr = str(r["SourceInstrAddr"])
        point = {
            "exec_id": ident,
            "core": f"core{r['ExecInstrCoreId']}.{core}",
            "pipe": pipes.get(str(r["InstrTypeId"]), str(r["InstrTypeId"])),
            "name": r["ExecInstrName"],
            "pc": hex(int(addr)) if addr.isdecimal() else addr,
            "start_tick": start,
            "end_tick": end,
            "instruction_ticks": end - start,
            "instruction_ref": loc,
        }
        if freq and freq > 0:
            point["start_us"] = start / (freq * 1000)
        instructions[ident] = point
    for r, loc in rows("DispatchTime", needed):
        point = instructions.get(str(r["ExecInstrId"]))
        if point is None or r["DispatchTimeTick"] in (None, ""):
            continue
        if "dispatch_tick" in point:
            raise ValueError(f"Ambiguous dispatch for {point['exec_id']}")
        point["dispatch_tick"] = int(r["DispatchTimeTick"])
        point["dispatch_to_execution_ticks"] = point["start_tick"] - point["dispatch_tick"]
        point["dispatch_ref"] = loc
    result = []
    for (category, identity), group in edges.items():
        ends = []
        for side, ident, label, loc in group:
            point = instructions.get(ident, {"exec_id": ident})
            ends.append(point | {"side": side, "raw_ref": loc, "event_name": label})
        starts = [x for x in ends if x["side"] == "0"]
        finishes = [x for x in ends if x["side"] == "1"]
        if any("instruction_ref" not in x for x in ends):
            status = "missing_instruction"
        elif len(starts) > 1 or len(finishes) > 1 or len(starts) + len(finishes) != len(ends):
            status = "ambiguous"
        elif not starts:
            status = "missing_start"
        elif not finishes:
            status = "missing_end"
        else:
            status = "paired"
        rec = {
            "event_id": identity,
            "category_id": category,
            "name": group[0][2],
            "status": status,
            "endpoints": ends,
            "file": str(path),
            "frequency_ghz": freq,
        }
        for label, items in (("from", starts), ("to", finishes)):
            if len(items) == 1:
                for k in ("core", "pipe", "pc", "start_tick"):
                    rec[label + "_" + k] = items[0].get(k)
        if status == "paired":
            rec["marker_delta_ticks"] = finishes[0]["start_tick"] - starts[0]["start_tick"]
            rec["dispatch_to_execution_ticks"] = finishes[0].get("dispatch_to_execution_ticks")
        result.append(rec)
    return result


def _verify(rows, trace):
    """Check the simulator's flow ID, location and timestamp. Trace instr_id is a separate ID."""
    markers = defaultdict(list)
    positions = defaultdict(list)
    for m in trace.flows:
        if m["category"] and "dispatch" in m["category"].lower():
            continue
        markers[str(m["id"]), m["phase"]].append(m)
    for e in (*trace.events, *trace.instants):
        if e.pc:
            positions[e.core, e.pc.lower(), e.name].append(e)
    for row in rows:
        freq = row.get("frequency_ghz")
        for point in row["endpoints"]:
            if not freq or "start_us" not in point:
                point["trace_status"] = "unavailable"
                continue
            phase = "s" if point["side"] == "0" else "f"
            tolerance = 0.5 / (freq * 1000)
            candidates = [
                m
                for m in markers[row["event_id"], phase]
                if m["name"] == point["event_name"]
                and m["core"] == point["core"]
                and abs(m["time_us"] - point["start_us"]) < tolerance
            ]
            inst = [
                e
                for e in positions[point["core"], point["pc"].lower(), point["name"]]
                if abs(e.start_us - point["start_us"]) < tolerance
            ]
            if len(candidates) == len(inst) == 1:
                point.update(
                    trace_status="verified",
                    marker_ref=candidates[0]["raw_ref"],
                    event_ref=inst[0].raw_ref,
                )
            elif not candidates or not inst:
                point["trace_status"] = "unmatched"
            else:
                point["trace_status"] = "ambiguous"
        marks = {p["trace_status"] for p in row["endpoints"]}
        row["trace_status"] = next(iter(marks)) if len(marks) == 1 else "partial"


def dependencies(
    report, *, source="auto", core=None, pipe=None, name=None, event_id=None, verify_trace=False
):
    """Return paired and incomplete native edges. Filter after pairing to retain peers."""
    if not isinstance(report, Report):
        report = discover(report)
    if source not in ("auto", "db", "packed"):
        raise ValueError("Unknown dependency source")
    dbs = report.get("npusim_db") if source != "packed" else []
    sources = dbs or (report.get("npu-rep") if source != "db" else [])
    if not sources:
        raise ValueError("Select a NPUSim recording database or a .npu-rep with PipeDependency")
    if verify_trace and len(sources) != 1:
        raise ValueError("Choose a single kernel for trace verification")
    result = []
    for path in sources:
        if dbs:
            with closing(database(path)) as db:
                rows = _read(path, db, event_id)
        else:
            rows = _read(path, None, event_id)
        for row in rows:
            if any(
                (not core or core_matches(p.get("core", ""), core))
                and (not pipe or re.search(pipe, p.get("pipe", ""), re.IGNORECASE))
                and (
                    not name
                    or re.search(name, row["name"], re.IGNORECASE)
                    or re.search(name, p.get("name", ""), re.IGNORECASE)
                )
                for p in row["endpoints"]
            ):
                result.append(row)
    if verify_trace:
        trace = read_trace(report if verify_trace is True else verify_trace)
        _verify(result, trace)
    return sorted(result, key=lambda x: (x["file"], x.get("from_start_tick") or 0, x["event_id"]))
