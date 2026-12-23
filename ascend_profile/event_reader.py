"""Incremental reader for Chrome JSON event arrays and traceEvents objects."""

from __future__ import annotations

import json
from pathlib import Path

from .packed import Member
from .reports import open_text
from .visual import Block


class _Reader:
    def __init__(self, stream):
        self.stream = stream
        self.decoder = json.JSONDecoder()
        self.buf = ""
        self.pos = 0

    def fill(self):
        block = self.stream.read(256 * 1024)
        self.buf = self.buf[self.pos :] + block
        self.pos = 0
        return bool(block)

    def peek(self):
        while True:
            while self.pos < len(self.buf) and self.buf[self.pos].isspace():
                self.pos += 1
            if self.pos < len(self.buf):
                return self.buf[self.pos]
            if not self.fill():
                return ""

    def take(self, expected):
        if self.peek() != expected:
            raise ValueError(f"Malformed trace JSON: expected {expected!r}")
        self.pos += 1

    def value(self):
        self.peek()
        while True:
            try:
                value, end = self.decoder.raw_decode(self.buf, self.pos)
            except json.JSONDecodeError:
                if self.fill():
                    continue
                raise
            if isinstance(value, (int, float)) and end >= len(self.buf) - 1 and self.fill():
                continue
            self.pos = end
            return value

    def events(self):
        self.take("[")
        if self.peek() != "]":
            while True:
                if self.peek() != "{":
                    raise ValueError("Trace event must be a JSON object")
                yield self.value()
                if self.peek() == "]":
                    break
                self.take(",")
        self.take("]")

    def parse(self, header):
        if self.peek() == "[":
            yield from self.events()
        else:
            self.take("{")
            seen = False
            while self.peek() != "}":
                field = self.value()
                self.take(":")
                if field == "traceEvents":
                    seen = True
                    yield from self.events()
                else:
                    header[field] = self.value()
                if self.peek() == "}":
                    break
                self.take(",")
            self.take("}")
            if not seen:
                raise ValueError("Expected a traceEvents array")
        if self.peek():
            raise ValueError("Trailing data in trace")


def stream_events(path, header):
    with open_text(path) as f:
        yield from _Reader(f).parse(header)


def event_source(path: Path | Member | Block, *, labels=None):
    """Resolve metadata before events, even if the producer emits it last."""
    header = {}
    processes, threads = {}, {}
    size = path.size if not isinstance(path, Path) else path.stat().st_size
    if size <= 24 * 1024**2 and not path.name.endswith(".gz"):
        with open_text(path) as f:
            data = json.load(f)
        if isinstance(data, dict):
            events = data.pop("traceEvents", None)
            header.update(data)
        else:
            events = data
        if not isinstance(events, list):
            raise ValueError(f"{path}: expected a traceEvents array")
    else:
        events = stream_events(path, header)
    for e in events:
        if not isinstance(e, dict):
            raise TypeError(f"{path}: invalid trace event")
        if e.get("ph") == "M":
            pid, tid = str(e.get("pid")), str(e.get("tid"))
            attrs = e.get("args") or {}
            if not isinstance(attrs, dict):
                raise TypeError(f"{path}: invalid trace metadata")
            if labels is not None and e.get("name") == "process_labels":
                labels[pid] = str(attrs.get("labels", ""))
            name = attrs.get("name")
            if name and e.get("name") == "process_name":
                processes[pid] = str(name)
            if name and e.get("name") == "thread_name":
                # Merged NPUSim streams can reuse one numeric tid for several pipes.
                old = threads.setdefault((pid, tid), str(name))
                if old != str(name):
                    threads[pid, tid] = None
    if not isinstance(events, list):
        events = stream_events(path, {})
    return header, processes, threads, events
