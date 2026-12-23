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
from .dependencies import dependencies
from .inspect import inspect_report
from .metrics import compare, field_names, metric_summary, read_metrics
from .output import render
from .pipeline import csv_hotspots, gaps, hotspots, selected_events, sync_summary, timeline
from .raw import read_raw, reference, resolve
from .reports import EXTRAS, RUNTIME, discover
from .runtime import Query, read_tasks, summarize
from .source import dump_files, symbolize
from .trace import read_trace
from .visual import blocks
from .visual_views import visual_hotspots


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
            p.add_argument(
                "--compact",
                action="store_true",
                help="JSON with a dictionary for repeated names and paths",
            )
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
    p.add_argument(
        "--files", action="store_true", help="include paths of all files, including unrecognized ones"
    )
    p = sub(
        "raw",
        "Read an indexed section, native row or JSON value. No selector lists the index.",
        False,
    )
    p.add_argument("path", type=Path)
    section = p.add_mutually_exclusive_group()
    section.add_argument("--block", help="visualize_data.bin block name or numeric tag")
    section.add_argument("--member", help="exact .npu-rep member name")
    p.add_argument("--block-index", type=int, help="zero-based occurrence within this block type")
    p.add_argument("--pointer", help="JSON Pointer within the selected document or event")
    p.add_argument("--event", type=int, help="zero-based trace event index")
    p.add_argument("--row", type=int, help="physical CSV or text line, counted from 1")
    p.add_argument("--table", help="SQLite table")
    p.add_argument(
        "--key", action="append", metavar="NAME=VALUE", help="unique SQLite or CSV key, repeatable"
    )
    p.add_argument("--column", help="return one column of a record")

    p = sub("dependencies", "Inspect native NPUSim edges, instruction ticks and dispatch timing")
    p.add_argument("path", type=Path)
    p.add_argument("--source", choices=("auto", "db", "packed"), default="auto")
    p.add_argument("--core", help="core or sub-core regex")
    p.add_argument("--pipe", help="endpoint pipe regex")
    p.add_argument("--name", help="dependency or instruction name regex")
    p.add_argument("--event-id", help="exact native event identifier")
    p.add_argument(
        "--verify-trace",
        nargs="?",
        const=True,
        metavar="TRACE",
        help="cross-check IDs, PC, core and time against this report or a trace path",
    )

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
            sources += ("summary", "counters", "visual", *EXTRAS.values())
            p.add_argument("--select", help="case-insensitive field regex")
            p.add_argument("--table", help="table or CSV name regex")
            p.add_argument("--core", help="block number or core/sub-block regex")
            p.add_argument(
                "--role",
                type=str.upper,
                choices=("AIC", "AIV", "UNKNOWN"),
                help="filter compute role",
            )
            p.add_argument(
                "--group",
                choices=("role", "sub-block", "all"),
                default="role",
                help="pool within a role, a sub-block type or across roles",
            )
            p.add_argument("--include-missing", action="store_true", help="keep empty combinations")
        p.add_argument(
            "--by-launch", action="store_true", help="keep launch indices separate when available"
        )
        p.add_argument("--source", choices=sources, default="auto", help="select one export format")
        if name == "compare":
            p.add_argument("candidate", type=Path)
            p.add_argument(
                "--per-core", action="store_true", help="pair core, sub-block and launch indices"
            )
            p.add_argument("--workload", help="confirm that both captures used this workload ID")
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
                    "--sort",
                    choices=("median", "max", "min", "mean", "p90", "sum", "n"),
                    help="descending by statistic",
                )
    for name, desc in [
        ("timeline", "Inspect simulator coverage, individual events, flow endpoints or gaps"),
        ("hotspots", "Rank simulator instructions, addresses or source lines"),
    ]:
        p = sub(name, desc)
        p.add_argument("path", type=Path)
        p.add_argument("--core", help="core number or lane regex, e.g. core0.veccore1")
        p.add_argument("--pipe", help="case-insensitive pipeline regex")
        p.add_argument("--mark", help="use one matching USERMARK interval as the window")
        p.add_argument("--pad-us", type=float, default=0, help="expand both sides of --mark in us")
        p.add_argument(
            "--range", type=_window, dest="window", metavar="START:END", help="clip to window in us"
        )
        p.add_argument(
            "--time-unit",
            choices=("us", "ns", "ps", "ms", "cycles"),
            help="override trace ts/dur unit",
        )
        p.add_argument("--frequency-ghz", type=float, help="required for cycles")
        p.add_argument(
            "--smart",
            action="store_true",
            help="select NPUSim smart pipes rather than standard traces",
        )
        if name == "timeline":
            p.add_argument(
                "--align",
                choices=("core", "global", "lane"),
                default="core",
                help="shared chart axis, default within a physical core",
            )
            p.add_argument(
                "--phase",
                choices=("internal", "leading", "trailing"),
                help="filter --gaps before ranking",
            )
            p.add_argument("--name", help="regex on event or flow names")
            p.add_argument("--source-filter", help="source frame regex for events or sync points")
            p.add_argument(
                "--min-dur", type=float, help="minimum clipped interval length in us for --events"
            )
            p.add_argument(
                "--include-instant",
                action="store_true",
                help="show all zero-duration and instant markers with --events",
            )
            g = p.add_mutually_exclusive_group()
            g.add_argument(
                "--sync",
                action="store_true",
                help="count sync instructions, dispatch records and intervals separately",
            )
            g.add_argument(
                "--links", action="store_true", help="show complete and partial flow chains"
            )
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
                "--sort",
                choices=("sum", "union", "count"),
                help="trace ranking (source defaults to union)",
            )
            p.add_argument(
                "--expand-unresolved",
                action="store_true",
                help="retain original source stacks, including line zero",
            )
            p.add_argument(
                "--source-filter", help="regex on source frames, use the first matching frame"
            )
            p.add_argument(
                "--metric", help="native FILE_API/INSTR_API metric, e.g. Instructions Executed"
            )
            modes = p.add_mutually_exclusive_group()
            modes.add_argument(
                "--from-visual",
                action="store_true",
                help="rank native counters from visualize_data.bin",
            )
            modes.add_argument(
                "--from-csv", action="store_true", help="read code_exe/instr_exe instead of a trace"
            )

    p = sub("source", "Resolve PC addresses against an exact device ELF", False)
    p.add_argument(
        "--source-filter",
        help="show the first matching inline frame and keep the full frame list in JSON",
    )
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
    p.add_argument("--workload", help="record a caller-defined workload ID for comparisons")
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
    if table.lower() == "roofline":
        return 0 if name.startswith("kernels") or ".point" in name else 5
    if table in ("bubbles", "bubble_detail"):
        return (
            0
            if name
            in (
                "main_pipeline",
                "top_bottleneck",
                "subtype_summary",
                "total_duration_us",
                "bubble_count",
            )
            else (1 if name.endswith((".category", ".reason", ".sub_type", ".gap_us")) else 3)
        )
    if name.endswith("_stall_time(us)") and table == "PipeUtilization":
        return 1
    if name in (
        "Op Name",
        "OP Name",
        "Name",
        "kernel_name",
        "kernel_info.kernel_name",
        "Pid",
        "task_id",
        "block_id",
        "sub_block_id",
    ):
        return 6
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


def _visible(rows, selected):
    """Show unavailable fields once. Structural NA combinations do not consume the page."""
    available = set()
    missing = {}
    result = []
    for r in rows:
        key = tuple(r.get(k) for k in ("capture", "kernel", "device", "table", "name", "launch"))
        if r["stats"]["n"] or r.get("labels"):
            available.add(key)
            result.append(r)
        elif selected:
            if key not in missing:
                summary = {
                    k: v
                    for k, v in r.items()
                    if k not in ("core", "role", "block_id", "sub_block_id")
                }
                summary.update(stats={"n": 0, "missing": 0}, reason="No recorded value for selection")
                missing[key] = summary
            missing[key]["stats"]["missing"] += r["stats"]["missing"]
    return result + [r for k, r in missing.items() if k not in available]


def _runtime(args, report):
    query = Query(args.kernel, args.device, args.stream, args.task, args.launch)
    options = {"query": query, "source": args.source}
    if args.command == "tasks":
        records = read_tasks(report, **options)
        if args.rows:
            return _result(args, (t.fields() for t in records), view="rows", warnings=report.warnings)
        return _result(
            args,
            summarize(records, by_capture=args.by_capture, by_launch=args.by_launch),
            warnings=report.warnings,
            note="Device tasks in us. Sum counts all tasks. Union and span use available timestamps.",
        )
    options.update(core=args.core, select=args.select, table=args.table)
    role = "unknown" if args.role == "UNKNOWN" else args.role
    if args.command == "metrics":
        if args.fields:
            return _result(
                args,
                field_names(report, **options, role=role),
                view="fields",
                warnings=report.warnings,
            )
        observations = read_metrics(report, **options)
        if role:
            observations = (r for r in observations if r.get("role") == role)
        if args.rows:
            if args.sort:
                raise ValueError("--sort orders aggregate statistics. Omit --rows.")
            if not args.include_missing:
                observations = (row for row in observations if row["state"] != "missing")
            return _result(args, observations, view="rows", warnings=report.warnings)
        rows = metric_summary(
            observations, per_core=args.per_core, group=args.group, by_launch=args.by_launch
        )
        before = len(rows)
        if not args.include_missing:
            rows = _visible(rows, args.select)
        if args.sort:
            rows.sort(key=lambda r: r["stats"].get(args.sort, -float("inf")), reverse=True)
        elif not args.select:
            rows.sort(key=_priority)
        return _result(
            args,
            rows,
            warnings=report.warnings,
            note="Statistics over recorded fields. Unqualified units are marked raw.",
            suppressed=before - len(rows),
            query={
                k: v
                for k, v in vars(args).items()
                if v and k not in ("path", "json", "compact", "top", "all", "sort", "command")
            },
            path=str(args.path),
        )
    right = discover(args.candidate)
    if args.candidate_kernel:
        options["right_query"] = Query(
            args.candidate_kernel, args.device, args.stream, args.task, args.launch
        )
    rows = compare(
        report,
        right,
        **options,
        stat=args.stat,
        pair=args.pair,
        role=role,
        per_core=args.per_core,
        by_launch=args.by_launch,
        workload=args.workload,
        group=args.group,
    )
    if not args.include_missing:
        visible = [r for r in rows if r["before"] is not None or r["after"] is not None]
        rows = visible or rows[:1]
    rows.sort(key=lambda r: (r["status"] != "matched", r["comparison"] == "conflict"))
    return _result(
        args,
        rows,
        warnings=report.warnings + right.warnings,
        note=f"{args.stat}: delta = candidate - baseline. Verify workload, hardware and capture settings.",
    )


def _simulation(args, report):
    if args.command == "hotspots":
        has_trace = bool(report.get("trace") or report.get("smart"))
        if not (has_trace or args.from_csv or args.from_visual or args.metric):
            has_trace = any(b.tag == 2 for p in report.get("visual") for b in blocks(p))
        native = (
            args.from_visual
            or args.metric
            or (
                not args.from_csv
                and report.get("visual")
                and not has_trace
                and not (report.get("code") or report.get("instr"))
            )
        )
        csv_view = args.from_csv or not native and not has_trace
        if native or csv_view:
            if (
                args.window
                or args.mark
                or args.pad_us
                or args.time_unit
                or args.frequency_ghz
                or args.smart
                or args.sort
                or args.expand_unresolved
            ):
                raise ValueError("Window, scaling, smart, sorting and stack options require a trace")
            options = {
                "by": args.by,
                "core": args.core,
                "pipe": args.pipe,
                "source_filter": args.source_filter,
            }
            if native:
                if args.from_csv:
                    raise ValueError("Use --metric with native visual records")
                rows = visual_hotspots(
                    report, **options, metric=args.metric or "Instructions Executed"
                )
                note = "Native counters from visualization records."
            else:
                rows = csv_hotspots(report, **options)
                note = "Simulator CSV aggregates in us. Accumulated times may overlap."
            return _result(args, rows, warnings=report.warnings, note=note)
    trace = read_trace(
        report,
        core=args.core,
        window=args.window,
        time_unit=args.time_unit,
        frequency_ghz=args.frequency_ghz,
        smart=args.smart,
        mark=args.mark,
        pad_us=args.pad_us,
    )
    options = {
        "warnings": trace.warnings,
        "note": "Simulation elapsed time in us. Concurrent intervals can overlap.",
        "units": trace.units,
        "window_us": trace.window,
    }
    if args.command == "hotspots":
        return _result(
            args,
            hotspots(
                trace,
                by=args.by,
                pipe=args.pipe,
                source_filter=args.source_filter,
                sort=args.sort,
                expand_unresolved=args.expand_unresolved,
            ),
            **options,
        )
    if args.phase and not args.gaps:
        raise ValueError("--phase requires --gaps")
    if (args.min_dur is not None or args.include_instant) and not args.events:
        raise ValueError("Use --events for --min-dur or --include-instant")
    if args.source_filter and not (args.events or args.sync):
        raise ValueError("Use --events or --sync for --source-filter")
    if args.name and not (args.events or args.sync or args.flows or args.links):
        raise ValueError("Use --events, --sync, --flows or --links for --name")
    if args.gaps:
        if not args.pipe:
            raise ValueError("Choose a pipeline with --pipe for --gaps")
        rows = gaps(trace, pipe=args.pipe, limit=None if args.all else args.top + 1, phase=args.phase)
        return _result(args, iter(rows), view="gaps", **options)
    if args.events:
        rows = selected_events(
            trace,
            pipe=args.pipe,
            name=args.name,
            min_dur=args.min_dur,
            source_filter=args.source_filter,
            include_all=args.include_instant,
        )
        return _result(args, rows, view="events", **options)
    if args.sync:
        rows = sync_summary(trace, pipe=args.pipe, name=args.name, source_filter=args.source_filter)
        options["note"] = (
            "Instruction and dispatch counts are separate. wait_known counts reported wait_time fields."
        )
        return _result(args, rows, view="sync", **options)
    if args.flows or args.links:

        def matches(marker):
            return (not args.pipe or re.search(args.pipe, marker["pipe"], re.IGNORECASE)) and (
                not args.name or re.search(args.name, marker["name"], re.IGNORECASE)
            )

        options["note"] = "Flow endpoints. The distance between markers is not a stall duration."
        if args.links:
            rows = [link for link in trace.links if any(matches(m) for m in link["markers"])]
            return _result(args, rows, view="links", **options)
        return _result(args, [m for m in trace.flows if matches(m)], view="flows", **options)
    return _result(
        args, timeline(trace, pipe=args.pipe, width=args.width, align=args.align), **options
    )


def execute(args):
    cmd = args.command
    if getattr(args, "top", 1) < 1 or getattr(args, "examples", 1) < 0:
        raise ValueError("--top must be positive and --examples nonnegative")
    if cmd == "source":
        if bool(args.dump) == (args.base is not None):
            raise ValueError("Use --dump or both --elf and --base")
        elf, base = dump_files(args.dump) if args.dump else (args.elf, args.base)
        rows = symbolize(args.pc, elf=elf, base=base, tool=args.addr2line, symbolizer=args.symbolizer)
        if args.source_filter:
            for row in rows:
                match = next(
                    (
                        f
                        for f in row["frames"]
                        if re.search(args.source_filter, f["location"], re.IGNORECASE)
                    ),
                    None,
                )
                row.update(
                    location=match["location"] if match else None,
                    function=match.get("function") if match else None,
                    frame_matched=bool(match),
                )
        return _result(args, rows, elf=str(elf), base=hex(base))
    if cmd == "probe":
        return dict(command=cmd, **probe(args.tool, args.match))
    if cmd == "collect":
        argv = args.native[1:] if args.native[:1] == ["--"] else args.native
        data = collect(args.out, argv, cwd=args.cwd, dry_run=args.dry_run, workload=args.workload)
        data["argv"] = data.pop("command")
        return dict(command=cmd, **data)
    if cmd == "raw":
        selected = {
            key: getattr(args, key)
            for key in (
                "block",
                "member",
                "block_index",
                "pointer",
                "event",
                "row",
                "table",
                "column",
            )
            if getattr(args, key) is not None
        }
        if args.key:
            selected["key"] = dict(k.split("=", 1) for k in args.key)
        if selected:
            ref = reference(args.path, **selected)
            file = resolve(ref)
            return {"command": "raw", "raw_ref": ref | reference(file), "value": read_raw(ref)}
        return {"command": cmd, **inspect_report(args.path)}
    if cmd == "inspect":
        return {"command": cmd, **inspect_report(args.path, files=args.files, examples=args.examples)}
    report = discover(args.path)
    if cmd == "dependencies":
        rows = dependencies(
            report,
            source=args.source,
            core=args.core,
            pipe=args.pipe,
            name=args.name,
            event_id=args.event_id,
            verify_trace=args.verify_trace,
        )
        return _result(
            args,
            rows,
            warnings=report.warnings,
            note="NPUSim native ticks. Dispatch-to-execution and marker distances have different meanings.",
        )
    if cmd in ("tasks", "metrics", "compare"):
        return _runtime(args, report)
    return _simulation(args, report)


def main(argv=None):
    args = parser().parse_args(argv)
    compact = getattr(args, "compact", False)
    args.json = args.json or compact
    try:
        data = execute(args)
        render(data, args.json, compact=compact)
        if "rows" in data and not data["rows"]:
            return 1
        if args.command == "compare" and not any(
            r["status"] == "matched" and r["comparison"] != "conflict" for r in data["rows"]
        ):
            return 1
        if args.command == "source" and not any(
            r["resolved"] and r.get("frame_matched", True) for r in data["rows"]
        ):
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
