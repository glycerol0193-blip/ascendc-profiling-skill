"""Read msopprof visualization blocks by offset, without unpacking embedded sources."""

from __future__ import annotations

import io
import json
import struct
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .packed import Slice

# Layout: Ascend/msopprof csrc/op_profiling/common/visualize.{h,cpp}.
HEADER = struct.Struct("<QBBBB")
PATH_BYTES = 4096
TAGS = {
    1: "CODE",
    2: "TRACE",
    3: "FILE_API",
    4: "INSTR_API",
    5: "OP_BASIC_INFO",
    6: "COMPUTE_LOAD_FIGURE",
    7: "COMPUTE_LOAD_TABLE",
    8: "STORAGE_ACCESS_HEAT_MAP",
    9: "STORAGE_ACCESS_TABLE",
    12: "OCCUPANCY_MAP",
    13: "ROOF_LINE",
    14: "CACHELINE_HEAT_MAP",
    15: "TOP_STALL_REASON",
}


@dataclass(frozen=True)
class Block:
    file: Path
    tag: int
    ordinal: int
    version: int
    header_offset: int
    start: int
    size: int
    padding: int

    @property
    def kind(self):
        return TAGS.get(self.tag, f"UNKNOWN_{self.tag:02X}")

    @property
    def parent(self):
        return self.file.parent

    @property
    def name(self):
        return "trace.json" if self.tag == 2 else self.kind

    def __str__(self):
        return f"{self.file}!{self.kind}[{self.ordinal}]"

    def reference(self):
        return {
            "path": str(self.file),
            "block": self.kind,
            "block_index": self.ordinal,
            "version": self.version,
            "header_offset": self.header_offset,
            "payload_offset": self.start,
            "payload_bytes": self.size,
        }

    def open_binary(self):
        return io.BufferedReader(Slice(self.file, self.start, self.size))

    def open_text(self):
        if self.tag not in TAGS:
            raise ValueError(f"{self}: unknown block. Use open_binary() to access its bytes.")
        return io.TextIOWrapper(self.open_binary(), encoding="utf-8-sig")

    def decode(self):
        with self.open_text() as stream:
            if self.tag == 1:
                return stream.read()
            return json.load(stream)

    def code_path(self):
        """Return the recorded filename as metadata. Never open that path."""
        if self.tag != 1:
            return None
        with self.file.open("rb") as f:
            f.seek(self.header_offset + HEADER.size)
            return f.read(PATH_BYTES).split(b"\0", 1)[0].decode("utf8", errors="replace")


def blocks(path):
    """Yield verified blocks, stopping at the first unverifiable boundary."""
    p = Path(path)
    length = p.stat().st_size
    counts = Counter()
    with p.open("rb") as f:
        if length == 0:
            raise ValueError(f"{p}: offset 0: empty visualization")
        while f.tell() < length:
            offset = f.tell()
            prefix = f"{p}: offset {offset}: "
            header = f.read(HEADER.size)
            if len(header) != HEADER.size:
                raise ValueError(prefix + "truncated block header")
            size, tag, pad, version, reserved = HEADER.unpack(header)
            allowed = (0, 0x5A) if tag == 4 else (0x5A,)
            if version not in allowed or reserved != 0x5A:
                raise ValueError(
                    prefix + f"unsupported header (version {version}, reserved {reserved})"
                )
            start = f.tell() + (PATH_BYTES if tag == 1 else 0)
            if pad > 3 or size % 4 or pad > size or start + size > length:
                raise ValueError(prefix + "invalid block length or padding")
            f.seek(start + size - pad)
            if f.read(pad) != bytes(pad):
                raise ValueError(prefix + "nonzero padding")
            yield Block(p, tag, counts[tag], version, offset, start, size - pad, pad)
            counts[tag] += 1


def select_block(path, kind, index=None):
    """Repeated blocks require an explicit occurrence number."""
    found = None
    for block in blocks(path):
        if str(kind).upper() not in {
            block.kind,
            str(block.tag),
            f"0X{block.tag:X}",
            f"0X{block.tag:02X}",
        }:
            continue
        if index is not None:
            if block.ordinal == index:
                return block
            continue
        if found:
            raise ValueError(f"Repeated {kind} block. Choose --block-index (zero-based)")
        found = block
    if not found:
        raise ValueError(f"No matching {kind} block in {path}")
    return found


def block_index(path, *, details=False):
    """Read only headers and alignment bytes. Never retain CODE payloads."""
    counts = Counter()
    sizes = Counter()
    index = []
    result = {"counts": counts, "payload_bytes": sizes, "entries": index}
    try:
        for b in blocks(path):
            counts[b.kind] += 1
            sizes[b.kind] += b.size
            if details or b.tag != 1:
                entry = b.reference()
                del entry["path"]
                entry["tag"] = b.tag
                if details and b.tag == 1:
                    entry["source_path"] = b.code_path()
                index.append(entry)
    except ValueError as exc:
        result["error"] = str(exc)
    return result
