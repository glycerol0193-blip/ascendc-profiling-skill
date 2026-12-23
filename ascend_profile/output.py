"""Small text views. The --json interface keeps full precision and provenance."""

from __future__ import annotations

import json
import shlex
import sys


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
    if d.get("source") and "example" in d and "\n" in d["source"]:
        frames = d["source"].splitlines()
        d["source"] = frames[0] + " → " + frames[-1]
    if "example" in d:
        d["example_pc"] = d["example"].get("pc")
    if "examples" in d:
        d["examples"] = [e["instruction"] for e in d["examples"]]
    if "left" in d:
        for k in ("left", "right"):
            d[k + "_n"] = (d.get(k) or {}).get("stats", {}).get("n")
        if d.get("right") and d["right"]["kernel"] != d["kernel"]:
            d["candidate"] = d["right"]["kernel"]
    return d


_COLUMNS = {
    "tasks": "kernel kernel_count device kind blocks mix_blocks n missing sum median min p90 max union_us span_us shape dtype layout",
    "metrics.fields": "table fields",
    "tasks.rows": "row device stream task launch kernel kind blocks mix_blocks start_ns duration_us shape dtype layout",
    "metrics": "kernel device table core name unit n missing min median mean max text",
    "metrics.rows": "row launch device task kernel table core name raw unit state",
    "compare": "status kernel candidate table name unit before after delta delta_pct duration_ratio left_n right_n",
    "timeline": "core pipe start_us end_us span_us union_us fraction chart overlap_us",
    "timeline.events": "index core pipe name start_us end_us pc flow_id source detail",
    "timeline.flows": "index core pipe phase time_us id category name",
    "timeline.gaps": "core pipe phase start_us end_us duration_us concurrent_us examples wait_count",
    "hotspots": "core pipe instruction pc source count elapsed_sum_us union_us cycles example_pc row",
    "source": "pc offset function location resolved",
}


def render(result, as_json=False):
    if as_json:
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
        return
    for warning in result.get("warnings", []):
        print("! " + _fmt(warning), file=sys.stderr)
    cmd = result["command"]
    if "rows" not in result:
        for key, value in result.items():
            if key in ("command", "warnings"):
                continue
            if key == "files" and cmd == "inspect":
                for name, entry in value.items():
                    print(f"{entry['count']:>6}  {name:<20} {_fmt(entry['examples'])}")
            elif key == "options":
                print("\n".join(value))
            elif key == "argv":
                print(shlex.join(value))
            else:
                print(f"{key}: {_fmt(value)}")
        return
    if "note" in result:
        print(result["note"])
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
            print(f"[{i}] {_fmt(path)}")
    if result.get("truncated"):
        total = f" of {result['total']}" if "total" in result else ""
        print(f"Showing {len(rows)}{total} rows. Use --top or --all for more.")
