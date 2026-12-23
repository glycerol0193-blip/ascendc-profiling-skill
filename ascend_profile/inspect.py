"""Metadata-only inventory of native exports and their alternative views."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from .packed import members
from .raw import reference, sqlite_index
from .reports import DIAGNOSTICS, EXTRAS, csv_fields, discover, open_text
from .visual import block_index


def _diagnostic(path):
    kinds = Counter()
    samples = []
    with open_text(path) as stream:
        line = next(stream, "")
        count = re.search(r"(?:Found\s+|:\s*)(\d+)\s+(?:data-race )?violation", line, re.IGNORECASE)
        for number, text in enumerate(stream, 2):
            match = re.match(r"\s*\[([A-Z][A-Z0-9_]+)(?:\s|\])", text)
            if match:
                kinds[match[1]] += 1
                if len(samples) < 3:
                    samples.append(
                        {"text": text.strip()[:230], "raw_ref": reference(path, row=number)}
                    )
    return {
        "detector": DIAGNOSTICS[path.name],
        "file": str(path),
        "reported": int(count[1]) if count else None,
        "header": line.strip()[:160],
        "record_categories": kinds,
        "examples": samples,
    }


def _location(report, path, kind):
    root = report.root if report.root.is_dir() else report.root.parent
    item = {
        "path": str(path.absolute()),
        "relative": path.relative_to(root).as_posix(),
        "kind": kind,
        "bytes": path.lstat().st_size,
        "recognized": kind != "other",
    }
    for folder in path.parents:
        if folder.name.startswith(("OPPROF_", "PROF_", "npusim_")):
            item["capture"] = str(folder)
            break
    if path.parent.name.isdecimal():
        item.update(kernel=path.parent.parent.name, launch=path.parent.name)
    for folder in path.parents:
        launch = re.fullmatch(r"(\d+)_(.+)_reports", folder.name)
        if launch:
            item.update(kernel=launch[2], launch=launch[1])
            break
    if kind == "trace":
        item["view"] = (
            "merged"
            if path.name.startswith(("trace_chip", "trace_all"))
            else (
                "core"
                if path.name.startswith("trace_core") or path.parent.name.startswith("core")
                else "aggregate"
            )
        )
    if kind == "npu-rep" and (path.parent / "summary.json").is_file():
        item["expanded"] = str(path.parent)
    if kind == "smart":
        item["view"] = "smart"
    if kind == "visual":
        item["view"] = "container"
    return item


def inspect_report(path, *, files=False, examples=1):
    report = discover(path, inventory=True)
    result = report.overview(examples)
    known = {p: k for k, items in report.files.items() for p in items if isinstance(p, Path)}
    if files:
        result["artifacts"] = [
            _location(report, p, known.get(p, "other")) for p in sorted(report.paths)
        ]
    if report.manifests:
        keys = ("status", "workload", "early_exit_requested", "application_validation")
        result["captures"] = [
            {"directory": str(root)} | {k: data[k] for k in keys if k in data}
            for root, data in sorted(report.manifests.items())
        ]
    flags = set()
    if report.runtime():
        flags.add("tasks")
    if (
        report.get("counters")
        or report.get("summary")
        or report.runtime()
        or any(report.get(k) for k in EXTRAS.values())
    ):
        flags.add("metrics")
    if report.get("trace") or report.get("smart"):
        flags.update(["timeline", "hotspots"])
    if report.get("code") or report.get("instr"):
        flags.add("hotspots")
    if report.get("npusim_db"):
        flags.add("dependencies")
    if report.get("device_elf") and report.get("pc_base"):
        flags.add("source")
    if report.get("visual"):
        views = []
        for p in report.get("visual"):
            data = block_index(p, details=files and report.root.is_file())
            if data.get("error"):
                result["warnings"].append(data["error"])
            names = data["counts"]
            if "TRACE" in names:
                flags.update(["timeline", "hotspots"])
            if "FILE_API" in names or "INSTR_API" in names:
                flags.add("hotspots")
            if set(names) - {"CODE", "TRACE", "FILE_API", "INSTR_API"}:
                flags.add("metrics")
            if not report.root.is_file():
                data.pop("entries")
            if report.root.is_file() or files or len(views) < examples:
                views.append({"path": str(p), **data})
        result["visualizations"] = views
    if report.get("npu-rep"):
        flags.add("raw")
        if report.root.is_file() or files:
            indexes = []
            for f in report.get("npu-rep"):
                try:
                    entries = [m.reference() | {"type": m.kind} for m in members(f)]
                except ValueError as exc:
                    if str(exc) not in result["warnings"]:
                        result["warnings"].append(str(exc))
                    continue
                if any(m["member"] == "PipeDependency.csv" for m in entries):
                    flags.add("dependencies")
                indexes.extend(entries)
            result["members"] = indexes
    checks = [_diagnostic(p) for kind in DIAGNOSTICS.values() for p in report.get(kind)]
    if checks:
        result["diagnostics"] = checks
    if report.root.is_file():
        f = report.root
        result["bytes"] = f.stat().st_size
        if f.name.removesuffix(".gz").endswith(".csv"):
            result["columns"] = csv_fields(f)
        if f.suffix == ".db":
            result["tables"] = sqlite_index(f)
    result["views"] = sorted(flags)
    if report.get("smart") and report.get("trace"):
        result["warnings"].append(
            "Smart and standard traces are separate views. Use --smart for smart pipes."
        )
    if not flags:
        result["warnings"].append(
            "No supported measurement view found. Check --files or export the raw collection."
        )
    return result
