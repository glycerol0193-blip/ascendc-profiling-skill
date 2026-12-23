"""Discover exported reports. Discovery never loads trace payloads."""

from __future__ import annotations

import csv
import gzip
import json
import os
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from .packed import Member, members
from .visual import Block


def open_text(path: Path | Member | Block):
    if isinstance(path, (Member, Block)):
        return path.open_text()
    opener = gzip.open if path.suffix.lower() == ".gz" else open
    return opener(path, "rt", encoding="utf-8-sig", newline="")


def read_json(path: Path | Member) -> dict:
    with open_text(path) as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise TypeError(f"{path}: expected a JSON object")
    return data


def _header(reader, path):
    header = [key.strip() for key in next(reader, [])]
    names = [key for key in header if key]
    if not names or len(names) != len(set(names)):
        raise ValueError(f"{path}: empty or ambiguous CSV header")
    return header


def csv_fields(path: Path):
    with open_text(path) as f:
        return [key for key in _header(csv.reader(f, strict=True), path) if key]


def csv_rows(path: Path) -> Iterator[tuple[int, dict[str, str]]]:
    """Yield physical start line, fields. A repeated empty trailing column is harmless."""
    with open_text(path) as f:
        reader = csv.reader(f, strict=True)
        header = _header(reader, path)
        required = max(i for i, name in enumerate(header) if name) + 1
        line = reader.line_num + 1
        for row in reader:
            start, line = line, reader.line_num + 1
            if not any(c.strip() for c in row):
                continue
            if len(row) < required or any(x.strip() for x in row[len(header) :]):
                raise ValueError(f"{path}:{start}: malformed CSV record")
            yield start, {key: value.strip() for key, value in zip(header, row, strict=False) if key}


def table_name(path: Path) -> str:
    return re.sub(r"(?:_\d+)?\.csv(?:\.gz)?$", "", path.name, flags=re.IGNORECASE)


RUNTIME = ("op_summary", "kernel_details", "task_time", "db", "OpBasicInfo", "op_index", "hardware")
EXTRAS = {
    "aicore_utilization.json": "utilization",
    "roofline.json": "roofline",
    "bubble_report_summary.json": "bubbles",
    "bubble_report_detailed.json": "bubble_detail",
}
DIAGNOSTICS = {
    "sync_instruction_detection_report.txt": "sync_check",
    "data_race_detection_report.txt": "race_check",
}
TABLES = {
    "PipeUtilization",
    "ArithmeticUtilization",
    "Memory",
    "MemoryL0",
    "MemoryUB",
    "L2Cache",
    "ResourceConflictRatio",
    "MemoryDetail",
    "Occupancy",
    "Roofline",
    "PipeTimeline",
    "TimelineDetail",
    "Source",
    "PCSampling",
    "InstrTimeline",
}
TRACE = re.compile(
    r"trace(?:_core\d+(?:_\d+)?|_allchips|_chip\d+_kernel\d+)?\.json(?:\.gz)?$", re.IGNORECASE
)


def classify(path: Path, explicit: bool = False) -> str | None:
    name = path.name.lower().removesuffix(".gz")
    if name == "visualize_data.bin":
        return "visual"
    if name in DIAGNOSTICS:
        return DIAGNOSTICS[name]
    if re.fullmatch(r"trace_core\d+(?:_\d+)?_smart_pipe(?:_\d+)?\.json", name):
        return "smart"
    if name == "pc_start_addr.txt":
        return "pc_base"
    if name == "aicore_binary.o":
        return "device_elf"
    if name.endswith(".csv"):
        stem = table_name(path)
        if name == "summary.csv":
            with open_text(path) as f:
                columns = set(next(csv.reader(f), []))
            if {"Op Name", "Task Duration(us)", "Block Dim"} <= columns:
                return "op_index"
        if stem in {"kernel_details", "op_summary", "task_time", "OpBasicInfo"}:
            return stem
        if stem.endswith(("_code_exe", "_instr_exe")):
            return stem.rsplit("_", 2)[1]
        if explicit or name.startswith(
            ("op_summary_", "task_time_", "opbasicinfo_", "kernel_details_")
        ):
            # Accept individually renamed or tagged exports. Avoid scanning unrelated CSVs.
            columns = set(csv_fields(path))
            if {"kernel_name", "task_time(us)"} <= columns:
                return "task_time"
            if {"Name", "Duration(us)"} <= columns:
                return "kernel_details"
            if "Task Duration(us)" in columns and columns & {"Op Name", "OP Name"}:
                return (
                    "OpBasicInfo"
                    if "Block Dim" in columns or name.startswith("opbasicinfo")
                    else "op_summary"
                )
        if stem in TABLES or explicit:
            return "counters"
    if name.endswith(".db"):
        if name.startswith(("msprof", "ascend_pytorch_profiler")):
            return "db"
        if path.parent.name == "record" and (path.parent / ".soc-version").is_file():
            return "npusim_db"
        if explicit:
            with closing(
                sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
            ) as db:
                tables = {
                    x[0] for x in db.execute("select name from sqlite_master where type='table'")
                }
            if "ExecutedInstructions" in tables:
                return "npusim_db"
            return "db" if "TASK" in tables else "sqlite"
    if TRACE.fullmatch(path.name):
        return "trace"
    if name == "summary.json":
        # Many applications write an unrelated summary.json.
        with open_text(path) as f:
            if explicit or '"kernel_info"' in f.read(65536):
                return "summary"
    if name in EXTRAS:
        return EXTRAS[name]
    if name == ".soc-version":
        return "record"
    if name.endswith(".npu-rep"):
        return "npu-rep"
    if name == "trace_view.json" or re.fullmatch(r"msprof(?:_\d+)+\.json", name):
        return "hardware"
    if explicit and name.endswith(".json"):
        with open_text(path) as f:
            head = f.read(65536)
        if '"traceEvents"' in head or head.lstrip().startswith("["):
            return "trace"
        if '"kernel_info"' in head:
            return "summary"
    return None


def _session(path: Path) -> Path:
    # msprof puts the DB next to the directory containing the text export.
    if path.parent.name == "mindstudio_profiler_output":
        return path.parent.parent
    return path.parent


def core_matches(core: str, pattern: str | None) -> bool:
    if pattern is None:
        return True
    if pattern.isdecimal():
        return bool(
            re.search(rf"(?:^|[.])(?:core[_ ]?)?0*{int(pattern)}(?:[./]|$)", core, re.IGNORECASE)
        )
    return re.search(pattern, core, re.IGNORECASE) is not None


@dataclass
class Report:
    root: Path
    files: dict[str, list[Path | Member]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    incomplete: bool = False
    manifests: dict[Path, dict] = field(default_factory=dict)
    paths: list[Path] = field(default_factory=list)

    def get(self, kind: str) -> list[Path | Member]:
        return self.files.get(kind, [])

    def manifest(self, path):
        if not self.manifests:
            return {}
        p = Path(str(path).split("!", 1)[0]).resolve()
        for directory in (p, *p.parents):
            if directory in self.manifests:
                return self.manifests[directory]
        return {}

    def runtime(self, source: str = "auto") -> list[tuple[str, Path]]:
        if source != "auto":
            if source not in RUNTIME:
                raise ValueError(f"Not a runtime format: {source}")
            return sorted(((source, p) for p in self.get(source)), key=_path_order)
        result = [("OpBasicInfo", f) for f in self.get("OpBasicInfo")]
        for f in self.get("op_index"):
            root = f.parent.parent if f.parent.name == "summary" else f.parent
            if not any(p.is_relative_to(root) for p in self.get("OpBasicInfo")):
                result.append(("op_index", f))
        seen = set()
        for kind in ("op_summary", "kernel_details", "db", "task_time", "hardware"):
            current = [(kind, p) for p in self.get(kind) if _session(p) not in seen]
            result.extend(current)
            seen.update(_session(p) for _, p in current)
        return sorted(result, key=_path_order)

    def overview(self, limit: int = 3) -> dict:
        warnings = list(self.warnings)
        selected = self.runtime()
        if len(selected) < sum(len(self.get(k)) for k in RUNTIME):
            warnings.append(
                "One runtime format per session selected. Use --source to select another export."
            )
        return {
            "path": str(self.root),
            "files": {
                key: {
                    "count": len(paths),
                    "examples": [str(p) for p in paths[:limit]],
                    "bytes": sum(
                        f.size if isinstance(f, Member) else f.stat().st_size for f in paths
                    ),
                }
                for key, paths in sorted(self.files.items())
            },
            "runtime_sources": dict(Counter(k for k, _ in selected)),
            "counter_tables": dict(Counter(table_name(f) for f in self.get("counters"))),
            "warnings": warnings,
        }


def _path_order(item):
    # Launch directories use unpadded indices, e.g. 2 and 10.
    _, p = item
    return tuple((0, int(part)) if part.isdecimal() else (1, part) for part in p.parts)


def discover(path: str | Path, *, inventory=False) -> Report:
    root = Path(path).expanduser()
    if not root.exists():
        raise FileNotFoundError(root)
    report = Report(root)
    grouped = defaultdict(list)
    markers = set()
    folder = root if root.is_dir() else root.parent
    for parent in (folder.resolve(), *folder.resolve().parents):
        marker = parent / "aprof-run.json"
        if marker.is_file():
            markers.add(marker)
            break
    if root.is_file():
        paths = [root]
    else:

        def on_error(error):
            raise error

        paths = []
        for base, dirs, names in os.walk(root, onerror=on_error):
            dirs[:] = [d for d in dirs if d not in {".git", "__pycache__", ".venv"}]
            for name in names:
                if inventory:
                    report.paths.append(Path(base) / name)
                if (
                    name.endswith((".csv", ".json", ".gz", ".db", ".npu-rep"))
                    or name in DIAGNOSTICS
                    or name in ("visualize_data.bin", "pc_start_addr.txt", "aicore_binary.o")
                    or name == ".soc-version"
                ):
                    p = Path(base) / name
                    if name == "aprof-run.json":
                        markers.add(p.resolve())
                    else:
                        paths.append(p)
    if root.is_file():
        report.paths = [root]
    for p in sorted(paths):
        if not root.is_file() and (p.is_symlink() or not p.is_file()):
            continue
        kind = classify(p, root.is_file())
        if kind:
            grouped[kind].append(p)
    for marker in sorted(markers):
        info = read_json(marker)
        report.manifests[marker.parent] = info
        status = info.get("status")
        if info.get("early_exit_requested") or "--kill=true" in info.get("command", []):
            report.warnings.append(
                f"{marker}: early exit requested. Capture does not establish application validation."
            )
        if status not in ("captured", "recorded"):
            report.warnings.append(f"{marker}: capture {status}, for inspection only")
            report.incomplete = True
    if not grouped and not inventory:
        raise ValueError(
            f"{root}: no exported profiling data found. For raw PROF data use msprof --export=on --output=PATH"
        )
    expanded = {p.parent for p in grouped.get("summary", [])}
    for archive in grouped.get("npu-rep", []):
        if archive.parent in expanded:
            continue
        try:
            contents = list(members(archive))
        except ValueError as error:
            if not inventory:
                raise
            report.warnings.append(str(error))
            continue
        for entry in contents:
            if entry.name == "summary.json":
                grouped["summary"].append(entry)
            elif entry.name in EXTRAS:
                grouped[EXTRAS[entry.name]].append(entry)
            elif re.fullmatch(r"core_\d+_smart_pipe_report_\d+\.json", entry.name):
                grouped["smart"].append(entry)
            elif re.fullmatch(r"core_\d+_tracing_report_\d+\.json", entry.name) or TRACE.fullmatch(
                entry.name
            ):
                grouped["trace"].append(entry)
    report.files = dict(grouped)
    if report.get("record") and not report.get("summary"):
        report.warnings.append(
            "NPUSim recording: run npusim report -e RECORD_DIR to generate a summary."
        )
    return report
