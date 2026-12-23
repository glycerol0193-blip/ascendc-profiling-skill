"""Thin launcher around native commands. No system, clock or device changes."""

from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from .reports import discover
from .runtime import read_tasks

TOOLS = {
    "msprof": ["msprof"],
    "msopprof": ["msopprof"],
    "simulator": ["msopprof", "simulator"],
    "npusim": ["npusim", "record"],
    "npusim-report": ["npusim", "report"],
}


def probe(tool, match=None):
    command = TOOLS[tool]
    binary = shutil.which(command[0])
    if not binary:
        raise ValueError(f"{command[0]} not on PATH. Source the desired CANN environment.")
    result = subprocess.run(
        [*command, "--help"],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=30,
        text=True,
        errors="replace",
    )
    if result.returncode:
        raise ValueError(f"{tool} --help failed: {result.stdout[-400:]}")
    lines = result.stdout.splitlines()
    if match:
        regex = re.compile(match, re.IGNORECASE)
        lines = [line for line in lines if regex.search(line)]
    else:
        lines = list(
            dict.fromkeys(
                re.findall(r"(?<![\w-])(?:--[a-zA-Z][\w-]*|-[a-zA-Z](?![\w-]))", result.stdout)
            )
        )
    return {"tool": tool, "binary": str(Path(binary).resolve()), "options": lines}


def plan(output: str | Path, argv: list[str]) -> list[str]:
    if not argv:
        raise ValueError("Supply a native command after --")
    prefix = [Path(argv[0]).name, *argv[1:3]]
    length = max((len(parts) for parts in TOOLS.values() if prefix[: len(parts)] == parts), default=0)
    if not length:
        raise ValueError("Expected msprof, msopprof [simulator] or npusim record/report")
    if prefix[:2] == ["msprof", "op"]:
        length = 3 if prefix[2:] == ["simulator"] else 2
    if len(argv) == length:
        raise ValueError("Add a target application or npusim report arguments")
    # Validate the profiler option prefix only. An application's --output belongs to the application.
    for arg in argv[length:]:
        if (
            prefix[0] == "msprof"
            and length == 1
            and arg.split("=")[0] in ("--export", "--parse", "--query")
        ):
            raise ValueError("Use msprof export/parse/query on the original PROF directory")
        if not arg.startswith("-") or arg == "--":
            break
        if arg.split("=")[0] in ("--output", "-o"):
            raise ValueError("Use --out to choose the new capture directory")
    if prefix[0] == "npusim" and any(
        arg.split("=")[0] in ("--output", "-o") for arg in argv[length:]
    ):
        raise ValueError("Use --out instead of passing an extra npusim output directory")
    return [
        *argv[:length],
        "--output=" + str(Path(output).expanduser().resolve() / "data"),
        *argv[length:],
    ]


_FAILURE = re.compile(
    r"data collection failed|kernel context save failed|dump kernel args failed|"
    r"timeout has reached|forcibly killed|profiling failed|profiling data parse failed|"
    r"child process exited with return value [1-9]|running task failed|^\s*\[ERROR\]",
    re.IGNORECASE,
)


def collect(output, argv, *, cwd=None, dry_run=False, workload=None):
    """Run once in a fresh directory. Save the native log and terminal state even on failure."""
    root = Path(output).expanduser().resolve()
    command = plan(root, argv)
    work = Path(cwd or Path.cwd()).expanduser().resolve()
    result = {"command": command, "cwd": str(work), "output": str(root), "status": "planned"}
    if workload is not None:
        if not workload.strip():
            raise ValueError("Empty workload label")
        result["workload"] = workload.strip()
    if "--kill=true" in command or any(
        a == "--kill" and b == "true" for a, b in itertools.pairwise(command)
    ):
        result["early_exit_requested"] = True
        result["application_validation"] = "unknown (early exit requested)"
    if dry_run:
        return result
    if not work.is_dir():
        raise NotADirectoryError(work)
    if (
        not shutil.which(command[0], path=os.environ.get("PATH"))
        and not (work / command[0]).is_file()
    ):
        raise ValueError(f"Cannot find {command[0]}. Source the desired CANN environment.")
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    marker = root / "aprof-run.json"
    log = root / "capture.log"

    def save(status):
        result["status"] = status
        temp = marker.with_suffix(".tmp")
        temp.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temp.replace(marker)

    save("running")
    try:
        with log.open("wb") as stream:
            proc = subprocess.run(
                command, cwd=work, stdout=stream, stderr=subprocess.STDOUT, check=False
            )
        result["returncode"] = proc.returncode
        with log.open(encoding="utf-8", errors="replace") as stream:
            error = next((line.strip()[:240] for line in stream if _FAILURE.search(line)), None)
        if proc.returncode or error:
            raise ValueError(
                f"Profiler exit={proc.returncode}: {error or 'command failed'}. See {log}"
            )
        data = root / "data"
        if not data.is_dir():
            raise ValueError(f"No data directory created. See {log}")
        report = discover(data)
        result["files"] = {k: len(v) for k, v in report.files.items()}
        if report.get("record") and not report.get("summary") and not report.get("trace"):
            if "-g" in command or any(arg.startswith("--gen-report") for arg in command):
                raise ValueError(f"Report requested but missing. See {log}")
            recordings = [p.parent for p in report.get("record") if any(p.parent.rglob("*.db"))]
            if not recordings:
                raise ValueError(f"No recording DB. See {log}")
            result["recordings"] = [str(p.parent if p.name == "record" else p) for p in recordings]
            result["note"] = "Use npusim report -e with a path in recordings."
            save("recorded")
            return result
        if report.runtime():
            if not any(task.duration_us is not None for task in read_tasks(report)):
                raise ValueError(f"No task durations. See {log}")
        elif not any(
            (p.stat().st_size if isinstance(p, Path) else p.size)
            for kind in ("summary", "trace", "counters", "visual", "smart")
            for p in report.get(kind)
        ):
            raise ValueError(f"No nonempty supported report files. See {log}")
        result["note"] = (
            "Files discovered. Check the selected workload and coverage before interpreting timings."
        )
        save("captured")
    except BaseException as exc:
        result["error"] = str(exc)
        save("failed")
        raise
    return result
