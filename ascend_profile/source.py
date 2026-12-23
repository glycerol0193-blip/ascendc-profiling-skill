"""Resolve device PCs using an explicitly selected relocation bias or a single dump."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path


def dump_files(directory):
    root = Path(directory)
    pairs = [
        (p, p.with_name("pc_start_addr.txt"))
        for p in root.rglob("aicore_binary.o")
        if p.with_name("pc_start_addr.txt").is_file()
    ]
    if len(pairs) != 1:
        raise ValueError(
            f"{root}: expected a single aicore_binary.o with pc_start_addr.txt, found {len(pairs)}"
        )
    binary, bias = pairs[0]
    return binary, int(bias.read_text(encoding="ascii").strip(), 0)


def _find_llvm():
    for name in ("ASCEND_HOME_PATH", "ASCEND_TOOLKIT_HOME"):
        if os.environ.get(name):
            for suffix in ("tools/msopprof/bin/llvm-symbolizer", "bin/llvm-symbolizer"):
                tool = Path(os.environ[name]) / suffix
                if tool.is_file():
                    return str(tool)
    return shutil.which("llvm-symbolizer")


def _call(command, offsets):
    r = subprocess.run(
        command,
        input="\n".join(offsets) + "\n",
        capture_output=True,
        text=True,
        errors="replace",
        timeout=60,
        check=False,
    )
    if r.returncode:
        raise ValueError(f"{command[0]} failed: {r.stderr[:400]}")
    return r.stdout.splitlines()


def _llvm(tool, binary, offsets):
    lines = _call(
        [tool, "--obj=" + str(binary), "--output-style=JSON", "--inlines", "--demangle"], offsets
    )
    for line, expected in zip(lines, offsets, strict=True):
        item = json.loads(line)
        if not isinstance(item, dict) or int(item.get("Address", "-1"), 0) != int(expected, 0):
            raise ValueError("Unexpected LLVM symbolizer output")
        frames = []
        for frame in item.get("Symbol", []):
            file = frame.get("FileName")
            number = frame.get("Line")
            if file and file != "??" and number:
                frames.append(
                    {
                        "function": frame.get("FunctionName") or None,
                        "location": f"{file}:{number}",
                        "column": frame.get("Column"),
                    }
                )
        yield frames


def _gnu(tool, binary, offsets):
    lines = _call([tool, "-f", "-C", "-e", str(binary)], offsets)
    if len(lines) != 2 * len(offsets):
        raise ValueError("Unexpected addr2line response")
    for i in range(len(offsets)):
        function, location = lines[2 * i : 2 * i + 2]
        if re.search(r":[1-9]\d*(?:\s|$)", location) and not location.startswith("??"):
            yield [{"function": function, "location": location}]
        else:
            yield []


def symbolize(pcs, *, elf, base: int, tool=None, symbolizer=None):
    """Use the matching device binary. Return all inline frames when LLVM is available."""
    binary = Path(elf).expanduser().resolve()
    with binary.open("rb") as f:
        if f.read(4) != b"\x7fELF":
            raise ValueError("Expected the matching device ELF")
    addresses = list(dict.fromkeys(pcs))
    if not addresses or base < 0 or min(addresses) < base:
        raise ValueError("PCs must be at or above a nonnegative relocation base")
    offsets = [hex(pc - base) for pc in addresses]
    llvm = symbolizer or (None if tool else _find_llvm())
    if llvm:
        groups = _llvm(llvm, binary, offsets)
    else:
        tool = tool or shutil.which("llvm-addr2line") or shutil.which("addr2line")
        if not tool:
            raise ValueError("Supply --symbolizer or --addr2line for the target architecture")
        groups = _gnu(tool, binary, offsets)
    rows = []
    for pc, offset, frames in zip(addresses, offsets, groups, strict=True):
        first = frames[0] if frames else {}
        rows.append(
            {
                "pc": hex(pc),
                "offset": offset,
                "function": first.get("function"),
                "location": first.get("location"),
                "frames": frames,
                "resolved": bool(frames),
            }
        )
    return rows
