"""Bounded, read-only streams for NPUSim v1 report members."""

from __future__ import annotations

import io
import struct
from dataclasses import dataclass
from pathlib import Path

_HEADER = struct.Struct("<8sIHHIIIQ")
_ENTRY = struct.Struct("<8s128sHHIQQ")
_MAGIC = b"npu-rep\0"


class Slice(io.RawIOBase):
    def __init__(self, file, start, size):
        self.file = io.FileIO(file, "rb")
        self.file.seek(start)
        self.remaining = size

    def readable(self):
        return True

    def readinto(self, buffer):
        if self.remaining <= 0:
            return 0
        n = self.file.readinto(memoryview(buffer)[: self.remaining])
        if not n:
            raise OSError("Truncated report section")
        self.remaining -= n
        return n

    def close(self):
        self.file.close()
        super().close()


@dataclass(frozen=True)
class Member:
    archive: Path
    name: str
    size: int
    start: int
    kind: int = 2

    def __str__(self):
        return f"{self.archive}!{self.name}"

    @property
    def parent(self):
        return self.archive.parent

    def open_text(self):
        return io.TextIOWrapper(self.open_binary(), encoding="utf-8-sig", newline="")

    def open_binary(self):
        return io.BufferedReader(Slice(self.archive, self.start, self.size))

    def reference(self):
        return {
            "path": str(self.archive),
            "member": self.name,
            "payload_offset": self.start,
            "payload_bytes": self.size,
        }


def members(path: Path):
    length = path.stat().st_size
    with path.open("rb") as f:
        header = f.read(_HEADER.size)
        if len(header) != _HEADER.size:
            raise ValueError(f"{path}: truncated .npu-rep")
        magic, version, _, base, count, stride, flags, size = _HEADER.unpack(header)
        if (
            magic != _MAGIC
            or version != 0x10000
            or base != _HEADER.size
            or stride != _ENTRY.size
            or flags
            or size != length
        ):
            raise ValueError(f"{path}: invalid or unsupported .npu-rep header")
        payload = base + count * stride
        if payload > size:
            raise ValueError(f"{path}: invalid directory size")
        names = set()
        for _ in range(count):
            record = f.read(stride)
            if len(record) != stride:
                raise ValueError(f"{path}: incomplete entry")
            tag, name, typ, encoding, reserved, length, offset = _ENTRY.unpack(record)
            name = name.rstrip(b"\0").decode("utf-8")
            if (
                tag != _MAGIC
                or encoding
                or reserved
                or offset < payload
                or offset + length > size
                or not name
                or "/" in name
                or "\\" in name
                or "\0" in name
                or name in names
            ):
                raise ValueError(f"{path}: invalid archive member")
            names.add(name)
            yield Member(path, name, length, offset, typ)
