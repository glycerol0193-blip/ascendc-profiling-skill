import gzip
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from ascend_profile import (
    dependencies,
    gaps,
    hotspots,
    read_raw,
    read_trace,
    selected_events,
    sync_summary,
    timeline,
)
from ascend_profile.cli import main


def event(pipe, start, duration, name, phase="X", pid="core0.cubecore0", **args):
    return {
        "name": name,
        "ph": phase,
        "pid": pid,
        "tid": pipe,
        "ts": start,
        "dur": duration,
        "args": args,
    }


def marker(phase, at, ident, pipe="MTE1", pid="core0.AIC", name="ready", cat="flags"):
    return {"name": name, "ph": phase, "pid": pid, "tid": pipe, "ts": at, "id": ident, "cat": cat}


class TraceEvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, events, name="trace.json"):
        p = self.root / name
        with (gzip.open if name.endswith(".gz") else open)(p, "wt", encoding="utf8") as f:
            json.dump({"time_unit": "us", "traceEvents": events}, f)
        return p

    def invoke(self, *args, code=0):
        with redirect_stdout(io.StringIO()) as out:
            rc = main([*map(str, args), "--json"])
        self.assertEqual(rc, code, out.getvalue()[:250])
        return json.loads(out.getvalue())

    def test_axis_alignment_preserves_lane_coverage(self):
        p = self.write(
            [
                event("CUBE", 0, 4, "MMA"),
                event("VECTOR", 2, 6, "ADD", pid="core0.veccore0"),
                event("VECTOR", 10, 20, "ADD", pid="core1.veccore1"),
            ]
        )
        trace = read_trace(p)
        lanes = timeline(trace, width=8, pipe="CUBE|VECTOR")
        self.assertEqual([r["axis_end_us"] for r in lanes], [8, 8, 30])
        self.assertEqual([r["fraction"] for r in lanes], [1, 1, 1])
        self.assertEqual(lanes[0]["chart"], "####    ")
        self.assertEqual(lanes[0]["sibling_overlap_us"], {"core0.veccore0.VECTOR": 2})
        self.assertEqual([r["axis_end_us"] for r in timeline(trace, align="lane")], [4, 8, 30])
        self.assertEqual([r["axis_end_us"] for r in timeline(trace, align="global")], [30, 30, 30])
        self.assertEqual(timeline(read_trace(p, window=(1, 6)))[0]["axis_start_us"], 1)
        p = self.write([event("CUBE", 1, 2, "MMA", pid=f"CHIP0.KERNEL{i}.CORE0.AIC") for i in (1, 2)])
        with self.assertRaisesRegex(ValueError, "one chip"):
            timeline(read_trace(p), align="global")

    def test_instant_and_dispatch_separation(self):
        events = [
            event("CUBE", 0, 2, "MMA"),
            event("CUBE", 5, 1, "MMA"),
            event("MTE2", 2, 3, "LOAD", pid="core0.veccore0"),
            event("CUBE", 2.2, 1, "WAIT_FLAG", "i", instr_id=1, wait_time=0),
            event("CUBE", 2.5, 1, "WAIT_FLAG", "I", instr_id=2, wait_time=8),
            event("CUBE_DISPATCH", 2.5, 1, "WAIT_FLAG", "i"),
            event("MTE2", 3.0, 1, "SET_FLAG", "i", instr_id=3),
            event("ICACHE", 3, 0, "ICACHE_HIT", "i"),
            marker("s", 3.2, 42, pid="core0.cubecore0"),
        ]
        p = self.write(events)
        trace = read_trace(p)
        self.assertEqual(len(trace.instants), 5)
        self.assertEqual(timeline(trace, pipe="CUBE")[0]["union_us"], 3)
        s = sync_summary(trace, name="WAIT")[0]
        self.assertEqual(
            (s["instructions"], s["dispatch"], s["wait_known"], s["wait_positive"]), (2, 1, 2, 1)
        )
        gap = gaps(trace, pipe="CUBE", phase="internal")[0]
        self.assertEqual((gap["sync_count"], gap["wait_count"], gap["flow_count"]), (3, 2, 1))
        self.assertEqual(gap["sibling_us"]["core0.veccore0.MTE2"], 3)
        self.assertEqual(len(list(selected_events(trace, name="WAIT_FLAG"))), 3)
        self.assertNotIn("ICACHE_HIT", {x["name"] for x in selected_events(trace)})
        self.assertEqual(len(list(selected_events(trace, include_all=True))), 8)
        self.assertEqual(len(self.invoke("timeline", p, "--events", "--min-dur", "2")["rows"]), 2)
        self.assertEqual(
            self.invoke("timeline", p, "--sync", "--name", "WAIT")["rows"][0]["instructions"], 2
        )
        self.assertEqual(
            self.invoke("timeline", p, "--gaps", "--pipe", "CUBE", "--phase", "internal")["rows"][0][
                "wait_count"
            ],
            2,
        )

    def test_explicit_marks_preserve_context_without_extending_active_time(self):
        path = self.write(
            [
                event("USERMARK", 2, 0.1, "Mark 0x7", trace_start="a.asc:6", trace_stop="a.asc:8"),
                event("VECTOR", 2.12, 0.02, "VADD"),
            ]
        )
        t = read_trace(path)
        self.assertAlmostEqual(timeline(t)[0]["span_us"], 0.02)
        self.assertEqual(next(selected_events(t, name="Mark"))["source"], "a.asc:6")
        self.assertEqual(
            self.invoke("timeline", path, "--mark", "0x7", "--events", "--pad-us", 0.1)["rows"][0][
                "name"
            ],
            "VADD",
        )
        self.invoke("timeline", path, "--mark", "0x7", "--range", "0:5", code=2)
        self.invoke("timeline", path, "--mark", "absent", code=2)

    def test_link_pairing_precedes_window_and_subcore_filter(self):
        events = [
            marker("s", 1, 42),
            marker("f", 5, 42, pid="core0.AIV1"),
            marker("s", 2, 42, cat="dispatch"),
            marker("s", 3, 7),
            marker("t", 3.5, 7),
            marker("f", 3, 8),
            marker("s", 3, 8),
        ]
        path = self.write(events)
        trace = read_trace(path, window=(2, 4))
        self.assertEqual(
            [m["status"] for m in trace.links], ["paired", "missing_end", "step_only", "paired"]
        )
        self.assertEqual(trace.links[-1]["marker_span_us"], 0)
        self.assertTrue(trace.links[0]["crosses_window"])
        self.assertEqual(len(trace.flows), 5)
        selected = read_trace(path, window=(2, 4), core="AIV1")
        self.assertEqual(len(selected.links), 1)
        self.assertEqual(selected.links[0]["from_core"], "core0.AIC")
        self.assertEqual(selected.flows, [])
        self.assertEqual(read_raw(selected.links[0]["markers"][0]["raw_ref"]), events[0])

    def test_window_source_and_unresolved_ranking(self):
        p = self.write(
            [
                event("SCALAR", 1, 10, "META", code="gen.h:0"),
                event("SCALAR", 1, 1, "A", code="sdk.h:1\nop.asc:8"),
                event("SCALAR", 1, 1, "A", code="sdk.h:1\nop.asc:8"),
                event("SCALAR", 3, 1.8, "B", code="sdk.h:2\nop.asc:12"),
            ]
        )
        t = read_trace(p)
        self.assertEqual(hotspots(t, by="source", source_filter="op.asc")[0]["source"], "op.asc:12")
        self.assertEqual(
            hotspots(t, by="source", source_filter="op.asc", sort="sum")[0]["source"], "op.asc:8"
        )
        self.assertEqual(hotspots(t, by="source")[-1]["source"], "<unresolved>")
        row = self.invoke("timeline", p, "--range", "3.1:4", "--events", "--source-filter", "op.asc")[
            "rows"
        ][0]
        self.assertEqual((row["ts"], row["start_us"], row["source"]), (3, 3.1, "op.asc:12"))
        self.assertEqual(read_raw(row["raw_ref"])["dur"], 1.8)
        with patch(
            "ascend_profile.cli.symbolize",
            return_value=[
                {"resolved": True, "frames": [{"location": "sdk.h:20"}, {"location": "op.asc:12"}]}
            ],
        ):
            data = self.invoke(
                "source", "--elf", "dummy", "--base", "0", "0x21", "--source-filter", "op.asc"
            )
            self.assertEqual(data["rows"][0]["location"], "op.asc:12")

    def test_smart_and_normal_select_one(self):
        normal = self.write([event("CUBE", 0, 1, "MMA")], "trace_core0.json.gz")
        smart = self.write([event("CUBE", 1, 2, "SMART")], "trace_core0_smart_pipe.json.gz")
        self.assertEqual([e.name for e in read_trace(self.root).events], ["MMA"])
        self.assertEqual([e.name for e in read_trace(self.root, smart=True).events], ["SMART"])
        self.assertEqual(len(self.invoke("timeline", self.root, "--smart")["rows"]), 1)
        self.assertEqual(read_trace(smart).events[0].name, "SMART")
        with self.assertRaises(ValueError):
            read_trace(normal, smart=True)

    def test_sqlite_edges_and_evidence_matching(self):
        path = self.root / "record.db"
        db = sqlite3.connect(path)
        db.executescript("""
            CREATE TABLE PipeDependency(EventId,CategoryId,FlowEnd,EventName,ExecInstrId);
            INSERT INTO PipeDependency VALUES(37,2,0,'ready',400),(37,2,1,'ready',500),(39,2,0,'pending',400);
            CREATE TABLE ExecutedInstructions(ExecInstrId,SourceInstrAddr,ExecInstrTickStart,ExecInstrTickEnd,
                ExecInstrCoreId,CoreTypeId,InstrTypeId,ExecInstrName);
            INSERT INTO ExecutedInstructions VALUES(400,100,1000,1001,0,1,2,'SET_FLAG'),(500,200,2000,2002,0,2,3,'WAIT_FLAG');
            CREATE TABLE DispatchTime(ExecInstrId,DispatchTimeTick);
            INSERT INTO DispatchTime VALUES(500,1972);
            CREATE TABLE KernelInfo(KernelInfoAttr,KernelInfoVal);
            INSERT INTO KernelInfo VALUES('frequency_ghz',1);
            CREATE TABLE CoreTypes(CoreTypeId,CoreTypeName);
            INSERT INTO CoreTypes VALUES(1,'AIC'),(2,'AIV0');
            CREATE TABLE InstrTypes(InstrTypeId,InstrTypeName);
            INSERT INTO InstrTypes VALUES(2,'CUBE'),(3,'VECTOR');
        """)
        db.close()
        events = [
            marker("s", 1, 37, "CUBE"),
            marker("f", 2, 37, "VECTOR", "core0.AIV0"),
            event("CUBE", 1, 0.001, "SET_FLAG", "i", pid="core0.AIC", pc="0x64", instr_id=1),
            event("VECTOR", 2, 0.002, "WAIT_FLAG", "i", pid="core0.AIV0", pc="0xc8", instr_id=2),
        ]
        trace = self.write(events)
        rows = dependencies(path, verify_trace=trace)
        r = next(e for e in rows if e["event_id"] == "37")
        self.assertEqual(r["trace_status"], "verified")
        self.assertEqual((r["marker_delta_ticks"], r["dispatch_to_execution_ticks"]), (1000, 28))
        self.assertEqual(r["endpoints"][1]["instruction_ticks"], 2)
        self.assertEqual(read_raw(r["endpoints"][0]["instruction_ref"])["ExecInstrId"], 400)
        self.assertEqual(len(dependencies(path, core="AIV0")), 1)
        self.assertEqual(dependencies(path, event_id=39)[0]["status"], "missing_end")
        events[-1]["args"]["pc"] = "0xff"
        self.write(events)
        r = self.invoke("dependencies", path, "--event-id", 37, "--verify-trace", trace)["rows"][0]
        self.assertEqual(r["trace_status"], "partial")
