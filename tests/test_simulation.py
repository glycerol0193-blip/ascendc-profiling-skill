import gzip
import io
import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ascend_profile import (
    compare,
    csv_hotspots,
    discover,
    gaps,
    hotspots,
    read_metrics,
    read_trace,
    timeline,
)
from ascend_profile.event_reader import _Reader
from ascend_profile.source import dump_files, symbolize


def x(t, d, pipe="VECTOR", name="ADD", **args):
    return {
        "pid": "core0.veccore0",
        "tid": pipe,
        "ts": t,
        "dur": d,
        "name": name,
        "ph": "X",
        "args": args,
    }


def rep(data):
    """Minimal independent v1 directory fixture. Offsets are absolute."""
    start = 36 + 160 * len(data)
    payload, index = b"", b""
    for name, obj in data.items():
        buf = json.dumps(obj).encode()
        index += struct.pack(
            "<8s128sHHIQQ", b"npu-rep", name.encode(), 2, 0, 0, len(buf), start + len(payload)
        )
        payload += buf
    return (
        struct.pack("<8sIHHIIIQ", b"npu-rep", 65536, 1, 36, len(data), 160, 0, start + len(payload))
        + index
        + payload
    )


class SimulationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def write(self, name, obj):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with (gzip.open if name.endswith(".gz") else open)(path, "wt", encoding="utf-8") as f:
            json.dump(obj, f)
        return path

    def test_timestamps_and_conversion(self):
        p = self.write("unknown.json", {"displayTimeUnit": "ns", "traceEvents": [x(1000, 2000)]})
        with self.assertRaisesRegex(ValueError, "displayTimeUnit"):
            read_trace(p)
        with self.assertRaisesRegex(ValueError, "frequency"):
            read_trace(p, time_unit="cycles")
        for unit, span in [("us", 2000), ("ns", 2), ("ps", 0.002), ("cycles", 1)]:
            self.assertAlmostEqual(
                timeline(read_trace(p, time_unit=unit, frequency_ghz=2))[0]["span_us"], span
            )
        p = self.write(
            "trace.json",
            {
                "profilingType": "op",
                "schemaVersion": 2,
                "displayTimeUnit": "ns",
                "traceEvents": [x(0, 2)],
            },
        )
        self.assertEqual(read_trace(p).events[0].end_us, 2)
        self.write("trace.json", {"time_unit": "us", "traceEvents": [x(1, -2)]})
        with self.assertRaisesRegex(ValueError, "negative"):
            read_trace(p)

    def test_union_gaps_waits_and_window(self):
        events = [
            x(0, 10, "SCALAR"),
            x(1, 3),
            x(2, 2),
            x(7, 2),
            x(3, 4, "MTE2", "COPY"),
            x(4, 1, "MTE2", "WAIT_FLAG", pc="0x20"),
            x(0, 20, "AIV0_BUBBLES"),
            x(0, 10, "ALL"),
        ]
        p = self.write("trace_core0.json", {"traceEvents": events})
        trace = read_trace(p)
        vector = timeline(trace, pipe="vector", width=10)[0]
        self.assertEqual(
            (vector["union_us"], vector["span_us"], vector["overlap_us"]["MTE2"]), (5, 10, 1)
        )
        self.assertEqual(vector["chart"], " ###   ## ")
        gaps_found = gaps(trace, pipe="vector")
        self.assertEqual([g["duration_us"] for g in gaps_found], [3, 1, 1])
        self.assertEqual(gaps_found[0]["phase"], "internal")
        self.assertEqual(gaps_found[0]["concurrent_us"], {"SCALAR": 3, "MTE2": 3})
        self.assertEqual(gaps_found[0]["waits"][0]["pc"], "0x20")
        hot = hotspots(trace, pipe="vector")[0]
        self.assertEqual((hot["count"], hot["elapsed_sum_us"], hot["union_us"]), (3, 7, 5))
        self.assertNotIn("AIV0_BUBBLES", [e["pipe"] for e in hotspots(trace)])
        clipped = read_trace(p, window=(3, 8))
        self.assertEqual(timeline(clipped, pipe="vector")[0]["union_us"], 2)
        self.assertEqual(gaps(clipped, pipe="vector")[0]["duration_us"], 3)
        with self.assertRaises(ValueError):
            read_trace(p, window=(3, 3))

    def test_simulation_tick_markers_do_not_extend_the_coverage_window(self):
        path = self.write(
            "trace_core0.json",
            {
                "traceEvents": [
                    x(0, 0, "SCALAR", "TICK_START_EVENT"),
                    x(0, 5, "AIV0_BUBBLES", "BUBBLE"),
                    x(3, 2, "MTE2", "LOAD"),
                    x(10, 0, "SCALAR", "TICK_END_EVENT"),
                ]
            },
        )
        t = read_trace(path)
        self.assertEqual(len(t.events), 4)
        self.assertEqual(timeline(t)[0]["span_us"], 2)
        self.assertEqual(timeline(t, pipe="BUBBLES")[0]["fraction"], 1)
        self.assertEqual(len(hotspots(t)), 1)
        self.assertEqual(gaps(t, pipe="MTE2"), [])
        self.assertEqual(timeline(read_trace(path, window=(0, 6)))[0]["span_us"], 6)

    def test_chrome_scopes_and_flow_steps(self):
        events = [
            {"ph": ph, "ts": t, "pid": "core1", "tid": "MTE3", "id": 12, "name": n}
            for ph, t, n in [
                ("B", 0, "OUTER"),
                ("s", 1, ""),
                ("B", 2, "WAIT"),
                ("t", 3, ""),
                ("E", 4, ""),
                ("E", 5, ""),
                ("f", 6, ""),
                ("B", 7, ""),
            ]
        ]
        p = self.write("trace.json", events)
        t = read_trace(p, time_unit="us")
        self.assertEqual([(e.name, e.end_us) for e in t.events], [("WAIT", 4), ("OUTER", 5)])
        self.assertEqual([f["phase"] for f in t.flows], ["s", "t", "f"])
        self.assertTrue(t.warnings)

    def test_aggregate_vs_per_core_and_multiple_launches(self):
        p = self.write("op/simulator/trace.json", {"time_unit": "us", "traceEvents": [x(1, 2)]})
        child = self.write(
            "op/simulator/core0.veccore0/trace.json",
            {
                "time_unit": "us",
                "traceEvents": [
                    {"ph": "X", "pid": 5, "tid": 0, "ts": 1, "dur": 2, "name": "ALU"},
                    {
                        "ph": "M",
                        "pid": 5,
                        "tid": 0,
                        "name": "process_name",
                        "args": {"name": "0_FIXP"},
                    },
                ],
            },
        )
        self.assertEqual(len(read_trace(self.root).events), 1)
        self.assertEqual(read_trace(child).events[0].pipe, "FIXPIPE")
        self.assertEqual(read_trace(p).events[0].pipe, "VECTOR")
        self.write("other/simulator/trace.json", {"time_unit": "us", "traceEvents": [x(0, 2)]})
        with self.assertRaisesRegex(ValueError, "distinct"):
            read_trace(self.root)

    def test_merged_timeline_disambiguates_reused_thread_ids(self):
        pid = "CHIP0.KERNEL0.CORE16.AIV1"
        events = [
            {"pid": pid, "tid": 0, "ph": "M", "name": "thread_name", "args": {"name": name}}
            for name in ("MTE2_SLOT00", "RVECLD_SLOT00", "AIV1_BUBBLES")
        ]
        for name, pipe in [("LOAD", "MTE2"), ("READ", "RVECLD"), ("BUBBLE", None)]:
            events.append(
                {
                    "pid": pid,
                    "tid": 0,
                    "ph": "X",
                    "name": name,
                    "ts": 1,
                    "dur": 2,
                    "args": {"task_id": pipe},
                }
            )
        events.append({"pid": pid, "tid": 0, "ph": "s", "name": "flow", "ts": 1, "id": 123})
        trace = read_trace(self.write("trace_allchips.json", {"traceEvents": events}), core="16")
        self.assertEqual({x["pipe"] for x in timeline(trace)}, {"MTE2", "RVECLD"})
        self.assertEqual(trace.flows[0]["pipe"], "UNKNOWN")

    def test_shards_and_thread_metadata(self):
        meta = [
            {"ph": "M", "pid": 1, "name": "process_name", "args": {"name": "AIV1_MAIN"}},
            {"ph": "M", "pid": 1, "tid": 2, "name": "thread_name", "args": {"name": "RVECLD_SLOT00"}},
        ]
        self.write("core_8/trace_core8.json.gz", {"traceEvents": meta})
        self.write(
            "core_8/trace_core8_1.json.gz",
            {
                "traceEvents": [
                    {
                        "ph": "X",
                        "pid": 1,
                        "tid": 2,
                        "name": "LD",
                        "ts": 0,
                        "dur": 2,
                        "args": {"pc": "0xff", "source": "kernel.asc:23", "line": "line of code"},
                    }
                ]
            },
        )
        self.write("trace_allchips.json", {"traceEvents": [x(1, 9)]})
        trace = read_trace(self.root, core="8")
        self.assertEqual(len(trace.events), 1)
        event = trace.events[0]
        self.assertEqual(
            (event.core, event.pipe, event.source), ("core8.AIV1", "RVECLD", "kernel.asc:23")
        )
        self.assertEqual(event.track, "RVECLD_SLOT00")
        self.assertEqual(event.detail, "line of code")

    def test_packed_and_expanded_reports_equivalent(self):
        contents = {
            "kernel_info": {"kernel_total_clocks": 200, "kernel_name": "sample"},
            "pipeline_overlap": {"copy": None},
        }
        trace = {"traceEvents": [x(0, 2, pc_addr="0x120", code="lib.h:100\nproj.asc:4")]}
        archive = self.root / "sample.npu-rep"
        archive.write_bytes(rep({"summary.json": contents, "core_0_tracing_report_0.json": trace}))
        packed = read_trace(archive)
        self.assertEqual(
            hotspots(packed, by="source", source_filter="proj")[0]["source"], "proj.asc:4"
        )
        self.assertEqual(next(read_metrics(archive, select="clocks"))["unit"], "cycles")
        self.assertEqual(list(self.root.iterdir()), [archive])
        self.write("summary.json", contents)
        self.write("core_0/trace_core0.json", trace)
        self.assertEqual(len(discover(self.root).get("trace")), 1)
        self.assertEqual(timeline(read_trace(self.root)), timeline(packed))
        self.assertEqual(compare(self.root, archive, select="clocks")[0]["delta"], 0)
        archive.write_bytes(archive.read_bytes()[:-2])
        with self.assertRaisesRegex(ValueError, "header"):
            discover(archive)

    def test_summary_independent_of_trace_and_extra_views(self):
        self.write(
            "summary.json",
            {
                "kernel_info": {"kernel_total_clocks": 0, "ai_core_active": 3},
                "top_level_diagnosis": {"imbalance_ratio": 1.4},
                "pipeline_overlap": {"p": None},
            },
        )
        self.write("trace.json", {"traceEvents": [x(2, 2)]})
        self.write(
            "aicore_utilization.json",
            {
                "traceEvents": [
                    {
                        "ph": "X",
                        "pid": 0,
                        "tid": 1,
                        "name": "AIV0",
                        "ts": 0.2,
                        "dur": 1,
                        "args": {"utilization": "87%"},
                    }
                ]
            },
        )
        rows = list(read_metrics(self.root))
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[-1]["state"], "missing")
        self.assertEqual(rows[0]["value"], 0)
        r = next(read_metrics(self.root, source="utilization", select="utilization", core="0"))
        self.assertEqual((r["core"], r["value"], r["unit"]), ("core0.AIV0", 87, "%"))
        with self.assertRaises(ValueError):
            read_trace(self.root)

    def test_streaming_reader_handles_chunks_and_truncation(self):
        item = x(2, 100, name="x" * 300000)
        header = {}
        data = json.dumps({"traceEvents": [item], "time_unit": "ns"})
        self.assertEqual(list(_Reader(io.StringIO(data)).parse(header)), [item])
        self.assertEqual(header["time_unit"], "ns")
        with self.assertRaises(ValueError):
            list(_Reader(io.StringIO(data[:-2])).parse({}))

    def test_csv_aggregate(self):
        p = self.root / "core0.veccore1_instr_exe.csv"
        p.write_text(
            "instr,addr,pipe,call_count,cycles,running_time(us)\nLD,42,MTE2,3,45,.2\nLD,42,MTE2,2,30,.1\n",
            encoding="utf-8",
        )
        row = csv_hotspots(p, by="pc", core="0")[0]
        self.assertEqual((row["pc"], row["count"], row["cycles"]), ("0x2a", 5, 75))
        self.assertAlmostEqual(row["elapsed_sum_us"], 0.3)

    def test_matching_device_elf_inline_frames(self):
        binary = self.root / "aicore_binary.o"
        binary.write_bytes(b"\x7fELF")
        (self.root / "pc_start_addr.txt").write_text("0x100", encoding="ascii")
        elf, base = dump_files(self.root)
        with patch(
            "ascend_profile.source._call",
            return_value=[
                json.dumps(
                    {
                        "Address": "0x10",
                        "Symbol": [
                            {"FileName": "lib.h", "Line": 1},
                            {"FileName": "a.asc", "Line": 70},
                        ],
                    }
                )
            ],
        ):
            result = symbolize([0x110], elf=elf, base=base, symbolizer="llvm-symbolizer")[0]
            self.assertEqual(result["frames"][-1]["location"], "a.asc:70")
        with patch("ascend_profile.source._call", return_value=["??", "a.asc:?"]):
            self.assertFalse(symbolize([0x110], elf=elf, base=base, tool="addr2line")[0]["resolved"])
        with self.assertRaises(ValueError):
            symbolize([0], elf=elf, base=base)
