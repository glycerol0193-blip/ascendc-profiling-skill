"""Small text views. The --json interface keeps full precision and provenance."""

from __future__ import annotations

import json
import shlex
import sys
from collections import Counter


def _fmt(value):
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.8g}"
    if isinstance(value, (list, tuple)):
        return ",".join(map(_fmt, value)) or "-"
    if isinstance(value, dict):
        return " ".join(f"{k}={_fmt(v)}" for k, v in value.items()) or "-"
    return str(value).replace("\n", r"\n").replace("\r", r"\r").replace("\t", r"\t")


def _flat(row):
    d = dict(row)
    for key in ("duration_us", "stats"):
        if isinstance(d.get(key), dict):
            d.update(d[key])
    if "labels" in d:
        d["text"] = d["labels"]
    if d.get("source") and "\n" in d["source"]:
        frames = d["source"].splitlines()
        d["source"] = frames[0] + " → " + frames[-1]
    if "example" in d:
        d["example_pc"] = d["example"].get("pc")
    for key in ("text", "detail", "source"):
        if key in d and len(_fmt(d[key])) > 180:
            label = _fmt(d[key])
            d[key] = label[:88] + " … " + label[-87:]
    if isinstance(d.get("examples"), list):
        d["examples"] = [e["instruction"] for e in d["examples"]]
    if "left" in d:
        for k in ("left", "right"):
            d[k + "_n"] = (d.get(k) or {}).get("stats", {}).get("n")
        if d.get("right") and d["right"]["kernel"] != d["kernel"]:
            d["candidate"] = d["right"]["kernel"]
    return d


_COLUMNS = {
    "dependencies": "event_id status name from_core from_pipe from_start_tick to_core to_pipe to_start_tick marker_delta_ticks dispatch_to_execution_ticks trace_status",
    "tasks": "kernel kernel_count device launch kind blocks mix_blocks n missing sum median min p90 max union_us span_us shape dtype layout",
    "metrics.fields": "table fields",
    "tasks.rows": "row device stream task launch kernel kind blocks mix_blocks start_ns duration_us shape dtype layout",
    "metrics": "kernel device launch table role sub_block_id core name unit n missing min median mean max max_core text reason",
    "metrics.rows": "row launch device task kernel table role core name raw unit state",
    "compare": "status comparison kernel candidate table role core launch name unit before after delta delta_pct duration_ratio left_n right_n reason",
    "timeline": "core pipe start_us end_us span_us union_us fraction axis_start_us axis_end_us chart overlap_us sibling_overlap_us",
    "timeline.events": "index core pipe kind name start_us end_us duration_us pc instr_id wait_time flow_id source detail",
    "timeline.flows": "index core pipe phase time_us id category name pair_status",
    "timeline.links": "status id from_core to_core marker_span_us crosses_window category name",
    "timeline.sync": "core name intervals instructions dispatch other_points wait_known wait_positive",
    "timeline.gaps": "core pipe phase start_us end_us duration_us concurrent_us examples wait_count sync_count flow_count sibling_us",
    "hotspots": "kernel domain core pipe instruction pc source metric value count elapsed_sum_us union_us cycles example_pc row",
    "source": "pc offset function location resolved",
}


def _compact(result):
    counts = Counter()

    def walk(obj, refs=None):
        if isinstance(obj, dict):
            return {k: walk(v, refs) for k, v in obj.items()}
        if isinstance(obj, list):
            return [walk(v, refs) for v in obj]
        if isinstance(obj, str) and len(obj) >= 32:
            if refs is None:
                counts[obj] += 1
            elif obj in refs:
                return {"$ref": refs[obj]}
        return obj

    walk(result)
    names = [name for name, n in counts.items() if n > 1]
    return walk(result, {name: i for i, name in enumerate(names)}) | {"strings": names}


def render(result, as_json=False, *, compact=False):
    if as_json:
        if compact:
            result = _compact(result)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
        return
    for warning in result.get("warnings", []):
        print("! " + _fmt(warning), file=sys.stderr)
    cmd = result["command"]
    if "rows" not in result:
        for key, value in result.items():
            if key in ("command", "warnings"):
                continue
            if key == "files" and cmd in ("inspect", "raw"):
                for name, entry in value.items():
                    print(
                        f"{entry['count']:>6}  {name:<20} {entry['bytes']:>12} B  {_fmt(entry['examples'])}"
                    )
            elif key == "value" and cmd == "raw":
                print(json.dumps(value, ensure_ascii=False, indent=2))
            elif key == "artifacts":
                for f in value:
                    print(f"{f['kind']:<16} {f['bytes']:>12} B  {_fmt(f['path'])}")
            elif key == "visualizations":
                for f in value:
                    print(f"{_fmt(f['path'])}   {_fmt(f['counts'])}")
                    for b in f.get("entries", []):
                        print(
                            f"  {b['block']}[{b['block_index']}]  offset={b['payload_offset']} bytes={b['payload_bytes']} v={b['version']} {_fmt(b.get('source_path', ''))}"
                        )
            elif key == "members":
                for f in value:
                    print(f"{f['member']}  offset={f['payload_offset']} bytes={f['payload_bytes']}")
            elif key == "diagnostics":
                for f in value:
                    print(f"{_fmt(f['file'])}  {_fmt(f['header'])}  {_fmt(f['record_categories'])}")
            elif key == "tables":
                for tab, fields in value.items():
                    print(f"{tab}: {_fmt(fields)}")
            elif key == "options":
                print("\n".join(value))
            elif key == "argv":
                print(shlex.join(value))
            else:
                print(f"{key}: {_fmt(value)}")
        return
    if "note" in result:
        print(result["note"])
    if result.get("window_us"):
        print(f"Window (us): {_fmt(result['window_us'])}")
    if "units" in result:
        print(
            "Trace input:",
            ", ".join(sorted({f"{v['input']} ({v['origin']})" for v in result["units"].values()})),
        )
    rows = [_flat(r) for r in result["rows"]]
    if not rows:
        print("No matching records.")
        return
    view = cmd + ("." + result["view"] if result.get("view") else "")
    cols = [c for c in _COLUMNS[view].split() if any(c in r for r in rows)]
    names = {}
    for r in rows:
        for field in ("kernel", "candidate"):
            name = r.get(field)
            if name and len(name) > 40:
                r[field] = names.setdefault(name, f"K{len(names) + 1}")
        if view == "metrics" and "core" in r:
            for key in ("max_core", "sub_block_id"):
                if key in cols:
                    cols.remove(key)
    for name, alias in names.items():
        print(f"[{alias}] {_fmt(name)}")
    if result.get("suppressed"):
        print(f"Hidden empty combinations: {result['suppressed']} (--include-missing to show).")
    if view == "metrics" and all(r["n"] <= 1 for r in rows):
        for r in rows:
            r["value"] = r.get("median")
        cols = [k for k in cols if k not in ("min", "median", "mean", "max", "n")]
        cols.insert(cols.index("unit"), "value")
    # Use short source identifiers only when the result spans multiple files/captures.
    key = "file" if any("file" in r for r in rows) else "capture"
    paths = list(dict.fromkeys(r[key] for r in rows if key in r))
    if len(paths) > 1:
        cols.insert(0, "ref")
        for r in rows:
            r["ref"] = paths.index(r[key]) + 1
    print("\t".join(cols))
    for r in rows:
        print("\t".join(_fmt(r.get(k)) for k in cols))
    if paths:
        for i, path in enumerate(paths, 1):
            for name, alias in names.items():
                path = path.replace(name, "{" + alias + "}")
            print(f"[{i}] {_fmt(path)}")
    if result.get("truncated"):
        total = f" of {result['total']}" if "total" in result else ""
        print(f"Showing {len(rows)}{total} rows. Use --top or --all for more.")
