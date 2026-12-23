"""Read existing Ascend exports or run a native profiler."""

from __future__ import annotations

import argparse
import csv
import itertools
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

from .collection import TOOLS, collect, probe
from .metrics import compare, field_names, metric_summary, read_metrics, summaries
from .output import render
from .pipeline import csv_hotspots, gaps, hotspots, timeline
from .reports import EXTRAS, RUNTIME, discover
from .runtime import Query, read_tasks, summarize
from .source import dump_files, symbolize
from .trace import read_trace


def _window(raw):
    try:
        a, b = map(float, raw.split(":"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("START:END in microseconds") from exc
    return a, b


def _address(value):
    return int(value, 0)


def parser():
    app = argparse.ArgumentParser(prog="aprof", description=__doc__)
    subs = app.add_subparsers(dest="command", required=True)

    def sub(name, description, limited=True):
        p = subs.add_parser(name, help=description, description=description)
        p.add_argument("--json", action="store_true", help="emit a machine-readable object")
        if limited:
            g = p.add_mutually_exclusive_group()
            g.add_argument(
                "--top", type=int, default=20, metavar="N", help="limit returned rows (default 20)"
            )
            g.add_argument("--all", action="store_true", help="no output limit")
        return p

    p = sub("inspect", "List exported artifacts without opening trace payloads", False)
    p.add_argument("path", type=Path)
    p.add_argument("--examples", type=int, default=1, help="example paths per artifact type")

    for name, desc in [
        ("tasks", "Rank runtime task groups by total device time or show individual tasks"),
        ("metrics", "Extract counters, task fields and NPUSim summary values"),
        ("compare", "Compare two captures. Task duration by default, --select for metrics"),
    ]:
        p = sub(name, desc)
        p.add_argument("path", type=Path)
        p.add_argument("--kernel", help="case-insensitive regex on kernel name")
        p.add_argument("--device", help="device ID")
        p.add_argument("--stream", help="stream ID")
        p.add_argument("--task", help="task ID")
        p.add_argument("--launch", help="msopprof launch index or NPUSim report index")
        sources = ("auto", *RUNTIME)
        if name != "tasks":
            sources += ("summary", "counters", *EXTRAS.values())
            p.add_argument("--select", help="case-insensitive field regex")
            p.add_argument("--table", help="table or CSV name regex")
            p.add_argument("--core", help="block number or core/sub-block regex")
        p.add_argument("--source", choices=sources, default="auto", help="select one export format")
        if name == "compare":
            p.add_argument("candidate", type=Path)
            p.add_argument("--pair", action="store_true", help="allow renamed kernels, one per side")
            p.add_argument("--candidate-kernel", help="different name filter for the right side")
            p.add_argument(
                "--stat", choices=("min", "median", "mean", "p90", "max", "sum"), default="median"
            )
        else:
            g = p.add_mutually_exclusive_group()
            g.add_argument(
                "--rows", action="store_true", help="keep individual records and locations"
            )
            if name == "tasks":
                g.add_argument(
                    "--by-capture",
                    action="store_true",
                    help="group selected tasks per device and capture, across kernels",
                )
            if name == "metrics":
                g.add_argument(
                    "--fields", action="store_true", help="list available field names per table"
                )
                g.add_argument(
                    "--per-core", action="store_true", help="group statistics per core/sub-block"
                )
                p.add_argument(
                    "--include-missing", action="store_true", help="include all empty fields"
                )
    for name, desc in [
        ("timeline", "Inspect simulator coverage, individual events, flow endpoints or gaps"),
        ("hotspots", "Rank simulator instructions, addresses or source lines"),
    ]:
        p = sub(name, desc)
        p.add_argument("path", type=Path)
        p.add_argument("--core", help="core number or lane regex, e.g. core0.veccore1")
        p.add_argument("--pipe", help="case-insensitive pipeline regex")
        p.add_argument(
            "--range", type=_window, dest="window", metavar="START:END", help="clip to window in us"
        )
        p.add_argument(
            "--time-unit",
            choices=("us", "ns", "ps", "ms", "cycles"),
            help="override trace ts/dur unit",
        )
        p.add_argument("--frequency-ghz", type=float, help="required for cycles")
        if name == "timeline":
            g = p.add_mutually_exclusive_group()
            g.add_argument("--gaps", action="store_true", help="largest uncovered spans on --pipe")
            g.add_argument(
                "--events",
                action="store_true",
                help="chronological event intervals (clipped to range)",
            )
            g.add_argument(
                "--flows", action="store_true", help="chronological flow markers (s, t, f)"
            )
            p.add_argument(
                "--width", type=int, default=48, help="ASCII timeline columns, 0 to disable"
            )
        else:
            p.add_argument("--by", choices=("instruction", "source", "pc"), default="instruction")
            p.add_argument(
                "--source-filter", help="regex on source frames, use the first matching frame"
            )
            p.add_argument(
                "--from-csv", action="store_true", help="read code_exe/instr_exe instead of a trace"
            )

    p = sub("source", "Resolve PC addresses against an exact device ELF", False)
    files = p.add_mutually_exclusive_group(required=True)
    files.add_argument(
        "--dump", help="single profiler dump with aicore_binary.o and pc_start_addr.txt"
    )
    files.add_argument("--elf", help="exact device ELF, requires --base")
    p.add_argument("--base", type=_address, help="runtime relocation bias, decimal or hex")
    tools = p.add_mutually_exclusive_group()
    tools.add_argument("--addr2line", help="addr2line-compatible tool")
    tools.add_argument(
        "--symbolizer", help="llvm-symbolizer executable with JSON and inlining support"
    )
    p.add_argument("pc", type=_address, nargs="+")
    p = sub("probe", "Show flags advertised by an installed native command", False)
    p.add_argument("tool", choices=TOOLS)
    p.add_argument("--match", help="print matching lines of native --help")
    p = sub("collect", "Run a native command into a fresh directory", False)
    p.add_argument(
        "--out", required=True, type=Path, help="new directory for data, log and invocation"
    )
    p.add_argument("--cwd", type=Path, help="working directory for target")
    p.add_argument(
        "--dry-run", action="store_true", help="print command only. No tools or device required"
    )
    p.add_argument("native", nargs=argparse.REMAINDER, help="-- msopprof [flags] ./app [args]")
    return app


def _result(args, data, *, view="", warnings=(), note="", **extra):
    limit = None if getattr(args, "all", False) else getattr(args, "top", None)
    rows = list(data if limit is None else itertools.islice(data, limit + 1))
    result = dict(
        command=args.command,
        view=view,
        warnings=list(warnings),
        rows=rows[:limit],
        truncated=limit is not None and len(rows) > limit,
        **extra,
    )
    if hasattr(data, "__len__"):
        result["total"] = len(data)
    if note:
        result["note"] = note
    return result


def _priority(row):
    """Order the first screen by measurement type, independent of recorded values."""
    name, table = row["name"], row["table"]
    if name in {
        "Task Duration(us)",
        "Duration(us)",
        "task_time(us)",
        "Block Dim",
        "Block Num",
        "Mix Block Dim",
        "Mix Block Num",
        "Current Freq",
        "Rated Freq",
    } or name.startswith("kernel_info."):
        return 0
    if name.startswith(("top_level_diagnosis.", "pipeline_overlap.")) or name.endswith(".mean"):
        return 1
    if table in {"PipeUtilization", "kernel_details", "op_summary", "TASK_PMU_INFO"} and re.fullmatch(
        r"ai[cv]_(?:(?:vec|cube|mac|mte[123]|scalar|fixpipe)_ratio|time\(us\)|total_time)", name
    ):
        return 1
    if "total_hit_rate" in name or "main_memory_datas" in name or "total_cflt_ratio" in name:
        return 2
    if name.lower().endswith(("id", "_id", "id)")):
        return 4
    return 3


def _runtime(args, report):
    query = Query(args.kernel, args.device, args.stream, args.task, args.launch)
    options = {"query": query, "source": args.source}
    if args.command == "tasks":
        records = read_tasks(report, **options)
        if args.rows:
            return _result(args, (t.fields() for t in records), view="rows", warnings=report.warnings)
        return _result(
            args,
            summarize(records, by_capture=args.by_capture),
            warnings=report.warnings,
            note="Device tasks in us. Sum counts all tasks. Union and span use available timestamps.",
        )
    options.update(core=args.core, select=args.select, table=args.table)
    if args.command == "metrics":
        if args.fields:
            return _result(
                args,
                field_names(report, **options),
                view="fields",
                warnings=report.warnings,
            )
        observations = read_metrics(report, **options)
        if args.rows:
            if not args.select and not args.include_missing:
                observations = (row for row in observations if row["state"] == "number")
            return _result(args, observations, view="rows", warnings=report.warnings)
        rows = metric_summary(observations, per_core=args.per_core)
        if not args.select and not args.include_missing:
            rows = [r for r in rows if r["stats"]["n"]]
            rows.sort(key=_priority)
        return _result(
            args,
            rows,
            warnings=report.warnings,
            note="Statistics over recorded fields. Unqualified units are marked raw.",
        )
    right = discover(args.candidate)
    if args.candidate_kernel:
        options["right_query"] = Query(
            args.candidate_kernel, args.device, args.stream, args.task, args.launch
        )
    rows = compare(report, right, **options, stat=args.stat, pair=args.pair)
    rows.sort(key=lambda r: r["status"] != "matched")
    return _result(
        args,
        rows,
        warnings=report.warnings + right.warnings,
        note=f"{args.stat}: delta = candidate - baseline. Verify workload, hardware and capture settings.",
    )


def _simulation(args, report):
    note = "Simulation elapsed time in us. Concurrent intervals can overlap."
    if args.command == "hotspots" and (args.from_csv or not report.get("trace")):
        if args.window or args.time_unit or args.frequency_ghz:
            raise ValueError("CSV aggregates cannot be windowed or rescaled")
        return _result(
            args,
            csv_hotspots(
                report, by=args.by, core=args.core, pipe=args.pipe, source_filter=args.source_filter
            ),
            warnings=report.warnings,
            note=note,
        )
    trace = read_trace(
        report,
        core=args.core,
        window=args.window,
        time_unit=args.time_unit,
        frequency_ghz=args.frequency_ghz,
    )
    options = {"warnings": trace.warnings, "note": note, "units": trace.units}
    if args.command == "hotspots":
        return _result(
            args,
            hotspots(trace, by=args.by, pipe=args.pipe, source_filter=args.source_filter),
            **options,
        )
    if args.gaps:
        if not args.pipe:
            raise ValueError("Choose a pipeline with --pipe for --gaps")
        rows = gaps(trace, pipe=args.pipe, limit=None if args.all else args.top + 1)
        return _result(args, iter(rows), view="gaps", **options)
    if args.events:
        rows = (
            event.record()
            for event in sorted(trace.events, key=lambda e: e.start_us)
            if not args.pipe or re.search(args.pipe, event.pipe, re.IGNORECASE)
        )
        return _result(args, rows, view="events", **options)
    if args.flows:
        rows = sorted(
            (
                e
                for e in trace.flows
                if not args.pipe or re.search(args.pipe, e["pipe"], re.IGNORECASE)
            ),
            key=lambda e: e["time_us"],
        )
        return _result(args, rows, view="flows", **options)
    return _result(args, timeline(trace, pipe=args.pipe, width=args.width), **options)


def execute(args):
    cmd = args.command
    if getattr(args, "top", 1) < 1 or getattr(args, "examples", 1) < 0:
        raise ValueError("--top must be positive and --examples nonnegative")
    if cmd == "source":
        if bool(args.dump) == (args.base is not None):
            raise ValueError("Use --dump or both --elf and --base")
        elf, base = dump_files(args.dump) if args.dump else (args.elf, args.base)
        return _result(
            args,
            symbolize(args.pc, elf=elf, base=base, tool=args.addr2line, symbolizer=args.symbolizer),
            elf=str(elf),
            base=hex(base),
        )
    if cmd == "probe":
        return dict(command=cmd, **probe(args.tool, args.match))
    if cmd == "collect":
        argv = args.native[1:] if args.native[:1] == ["--"] else args.native
        data = collect(args.out, argv, cwd=args.cwd, dry_run=args.dry_run)
        data["argv"] = data.pop("command")
        return dict(command=cmd, **data)
    report = discover(args.path)
    if cmd == "inspect":
        info = report.overview(args.examples)
        if report.get("summary"):
            info["kernel_info"] = [
                d["kernel_info"] for _, d in itertools.islice(summaries(report), args.examples)
            ]
        return dict(command=cmd, **info)
    if cmd in ("tasks", "metrics", "compare"):
        return _runtime(args, report)
    return _simulation(args, report)


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        data = execute(args)
        render(data, args.json)
        if "rows" in data and not data["rows"]:
            return 1
        if args.command == "compare" and not any(r["status"] == "matched" for r in data["rows"]):
            return 1
        if args.command == "source" and not any(r["resolved"] for r in data["rows"]):
            return 1
        return 0
    except BrokenPipeError:
        return 0
    except (
        ValueError,
        OSError,
        re.error,
        sqlite3.Error,
        csv.Error,
        subprocess.SubprocessError,
        EOFError,
        TypeError,
        KeyError,
    ) as exc:
        if args.json:
            render({"command": args.command, "error": str(exc)}, True)
        else:
            print(f"aprof: {exc}", file=sys.stderr)
        return 2
