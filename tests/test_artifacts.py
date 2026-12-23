"""Synthetic native exports. These tests require neither an SDK nor device access."""

import io
import json
import sqlite3
import struct
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from ascend_profile import (
    blocks,
    dependencies,
    discover,
    field_names,
    inspect_report,
    open_binary,
    read_metrics,
    read_raw,
    read_trace,
)
from ascend_profile.cli import main
from ascend_profile.visual_views import visual_hotspots


def block(tag, data, *, version=90, path=None):
    payload = data if isinstance(data, bytes) else json.dumps(data).encode()
    pad = -len(payload) % 4
    header = struct.pack("<QBBBB", len(payload) + pad, tag, pad, version, 90)
    if tag == 1:
        header += (path or b"kernel.asc").ljust(4096, b"\0")
    return header + payload + bytes(pad)


def package(entries):
    base = 36 + 160 * len(entries)
    payload, index = b"", b""
    for name, data in entries.items():
        typ = 4 if name.endswith(".csv") else 2
        buf = data.encode() if isinstance(data, str) else json.dumps(data).encode()
        index += struct.pack(
            "<8s128sHHIQQ", b"npu-rep", name.encode(), typ, 0, 0, len(buf), base + len(payload)
        )
        payload += buf
    return (
        struct.pack("<8sIHHIIIQ", b"npu-rep", 65536, 1, 36, len(entries), 160, 0, base + len(payload))
        + index
        + payload
    )


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bin = self.root / "visualize_data.bin"
        self.rep = self.root / "demo.npu-rep"

    def invoke(self, *args, code=0):
        with redirect_stdout(io.StringIO()) as out:
            rc = main([*map(str, args), "--json"])
        self.assertEqual(rc, code, out.getvalue())
        return json.loads(out.getvalue())

    def test_block_offsets_versions_and_selection(self):
        source = block(1, b"not a JSON record ZZ{", path=b"outside/path.cpp")
        first = block(5, {"name": "demo", "a/b": [{"~": 5}]})
        self.bin.write_bytes(
            source + first + block(33, b"other") + block(4, {"Instructions": []}, version=0)
        )
        index = inspect_report(self.bin)["visualizations"][0]
        self.assertEqual(index["counts"]["CODE"], 1)
        self.assertNotIn("outside/path.cpp", str(index))
        self.assertEqual(index["entries"][0]["header_offset"], len(source))
        self.assertEqual(index["entries"][0]["payload_offset"], len(source) + 12)
        self.assertEqual(index["entries"][-1]["version"], 0)
        self.assertEqual(read_raw(self.bin, block=1), "not a JSON record ZZ{")
        self.assertEqual(read_raw(self.bin, block="OP_BASIC_INFO", pointer="/a~1b/0/~0"), 5)
        data = self.invoke("raw", self.bin, "--block", "5", "--pointer", "/name")
        self.assertEqual(data["value"], "demo")
        self.assertEqual(read_raw(data["raw_ref"]), "demo")
        with open_binary(list(blocks(self.bin))[2].reference()) as stream:
            self.assertEqual(stream.read(), b"other")
        self.bin.write_bytes(block(1, b"larger" * 30) + first)
        with self.assertRaisesRegex(ValueError, "Stale"):
            read_raw(data["raw_ref"])

    def test_duplicate_and_bad_blocks(self):
        first = block(5, {"name": "A"})
        self.bin.write_bytes(first + block(5, {"name": "B"}))
        with self.assertRaisesRegex(ValueError, "Repeated"):
            read_raw(self.bin, block=5)
        self.assertEqual(read_raw(self.bin, block=5, block_index=1)["name"], "B")
        for broken in [
            b"abc",
            block(5, {}, version=9),
            block(1, b"src")[:100],
            block(5, b"aa")[:-1] + b"X",
            struct.pack("<QBBBB", 2**61, 5, 1, 90, 90),
        ]:
            with self.subTest(broken=broken[:12]):
                self.bin.write_bytes(first + broken)
                d = inspect_report(self.bin)
                self.assertIn(f"offset {len(first)}:", d["warnings"][0])
                self.assertEqual(d["visualizations"][0]["counts"]["OP_BASIC_INFO"], 1)
                with self.assertRaises(ValueError):
                    list(blocks(self.bin))
                self.assertEqual(read_raw(self.bin, block=5, block_index=0)["name"], "A")

    def test_native_counters_keep_pointer_and_scope(self):
        files = {
            "Cores": ["ALL"],
            "Files": [
                {
                    "Source": "a.cpp",
                    "Lines": [
                        {"Line": 6, "Instructions Executed": [300]},
                        {"Line": 7, "Instructions Executed": [0]},
                    ],
                }
            ],
        }
        ins = {
            "Cores": ["ALL"],
            "Instructions": [
                {
                    "Address": "0x4",
                    "Pipe": "MTE1",
                    "Instructions Executed": [33],
                    "Source": "COPY",
                    "AscendC Inner Code": "a.cpp:6",
                }
            ],
        }
        self.bin.write_bytes(
            block(1, b"private contents")
            + block(3, files)
            + block(4, ins, version=0)
            + block(5, {"name": "mixed"})
        )
        report = discover(self.bin)
        rows = visual_hotspots(report)
        self.assertEqual(
            [(x["source"], x["value"]) for x in rows], [("a.cpp:6", 300), ("a.cpp:7", 0)]
        )
        self.assertEqual(read_raw(rows[0]["raw_ref"]), 300)
        self.assertEqual(visual_hotspots(report, core="0"), [])
        self.assertEqual(visual_hotspots(report, by="pc")[0]["pc"], "0x4")
        self.assertEqual(
            self.invoke("hotspots", self.root, "--by", "source")["rows"][0]["kernel"], "mixed"
        )
        with self.assertRaisesRegex(ValueError, "No RealStallCycles"):
            visual_hotspots(report, metric="RealStallCycles")

    def test_native_metrics_with_cores(self):
        payload = block(
            12,
            {
                "op_detail": [
                    {
                        "core_id": 3,
                        "core_detail": [
                            {"subcore_type": "cube", "subcore_id": 0, "cycles": "451"},
                            {"subcore_type": "vector", "subcore_id": 1, "cycles": "24"},
                        ],
                    }
                ]
            },
        )
        payload += block(
            13, {"multiple_rooflines": [{"title": "test", "rooflines": [{"point": [1, 2]}]}]}
        )
        payload += block(
            9,
            {
                "table_per_block": [
                    {
                        "block_id": "0",
                        "table_detail": [
                            {
                                "table_name": "GM Vector Core1",
                                "header_name": ["", "requests"],
                                "row": [{"name": "read", "value": ["7"]}],
                            }
                        ],
                    }
                ]
            },
        )
        self.bin.write_bytes(payload)
        rows = list(read_metrics(self.bin, table="Occupancy"))
        self.assertEqual(
            [(r["core"], r["value"]) for r in rows], [("3/cube0", 451), ("3/vector1", 24)]
        )
        self.assertEqual([read_raw(r["raw_ref"]) for r in rows], ["451", "24"])
        self.assertEqual(
            [r["value"] for r in read_metrics(self.bin, table="ROOF_LINE", select="point")], [1, 2]
        )
        self.assertEqual(next(read_metrics(self.bin, table="MemoryDetail"))["core"], "0/vector1")
        self.assertIn("Occupancy", [r["table"] for r in field_names(self.bin)])

    def test_embedded_trace_and_external_view_count_once(self):
        sample = {
            "profilingType": "op",
            "schemaVersion": 2,
            "traceEvents": [
                {"ph": "X", "pid": "core0", "tid": "CUBE", "ts": 1, "dur": 2, "name": "MMA"}
            ],
        }
        self.bin.write_bytes(block(2, sample))
        hot = self.invoke(
            "hotspots", self.bin, "--by", "instruction", "--sort", "union", "--range", "1:2"
        )
        self.assertEqual(hot["rows"][0]["union_us"], 1)
        event = read_trace(self.bin).events[0]
        self.assertEqual(read_raw(event.raw_ref)["name"], "MMA")
        (self.root / "trace.json").write_text(json.dumps(sample), encoding="utf8")
        self.assertEqual(len(read_trace(self.root).events), 1)
        self.assertEqual(read_trace(self.root).events[0].file, str(self.root / "trace.json"))

    def test_index_lists_unknowns_without_reading_payloads(self):
        (self.root / "unknown.dump").write_bytes(b"\xff\xfe\xfd")
        (self.root / "trace_core1.json.gz").write_bytes(b"not decoded")
        (self.root / "sync_instruction_detection_report.txt").write_text(
            "[sync_instruction_detection] Found 16 violation(s)\n  [MIX_MODE_UNCONSUMED] detail\n",
            encoding="utf8",
        )
        (self.root / "data_race_detection_report.txt").write_text(
            "[data_race_detection] Found 559 data-race violation(s):\n", encoding="utf8"
        )
        info = self.invoke("inspect", self.root, "--files")
        self.assertEqual({x["reported"] for x in info["diagnostics"]}, {16, 559})
        self.assertEqual(len(info["artifacts"]), 4)
        self.assertEqual(
            [x["relative"] for x in info["artifacts"] if not x["recognized"]], ["unknown.dump"]
        )
        self.assertIn(
            "MIX_MODE_UNCONSUMED", read_raw(info["diagnostics"][0]["examples"][0]["raw_ref"])
        )

    def test_csv_and_db_locations(self):
        csv = self.root / "Memory.csv"
        csv.write_text('block_id,v\n0,"a\nb"\n1, 0 \n', encoding="utf8", newline="")
        self.assertEqual(read_raw(csv, row=4, column="v"), " 0 ")
        self.assertEqual(read_raw(csv, key={"block_id": "0"}, column="v"), "a\nb")
        db = self.root / "other.db"
        with sqlite3.connect(db) as cx:
            cx.executescript(
                "CREATE TABLE sample(id INTEGER,value REAL); INSERT INTO sample VALUES(1,2);"
            )
        cx.close()
        before = db.read_bytes()
        self.assertEqual(
            self.invoke("raw", db, "--table", "sample", "--key", "id=1", "--column", "value")[
                "value"
            ],
            2,
        )
        self.assertEqual(inspect_report(db)["tables"]["sample"], ["id", "value"])
        with self.assertRaises(ValueError):
            read_raw(db, table="missing", key={"id": "1"})
        self.assertEqual(db.read_bytes(), before)

    def test_package_replays_native_edge_keys(self):
        self.rep.write_bytes(
            package(
                {
                    "PipeDependency.csv": "EventId,CategoryId,FlowEnd,EventName,ExecInstrId\n99999999999999999,2,1,ready,8\n99999999999999999,2,0,ready,7\n",
                    "ExecutedInstructions.csv": "ExecInstrId,SourceInstrAddr,ExecInstrTickStart,ExecInstrTickEnd,ExecInstrCoreId,CoreTypeId,InstrTypeId,ExecInstrName\n7,28,9,10,3,1,2,SET_FLAG\n8,32,16,17,3,1,3,WAIT_FLAG\n",
                    "DispatchTime.csv": "ExecInstrId,DispatchTimeTick\n8,14\n",
                    "KernelInfo.csv": "KernelInfoAttr,KernelInfoVal\nfrequency_ghz,2\n",
                    "CoreTypes.csv": "CoreTypeId,CoreTypeName\n1,AIC\n",
                    "InstrTypes.csv": "InstrTypeId,InstrTypeName\n2,CUBE\n3,MTE1\n",
                }
            )
        )
        edge = dependencies(self.rep, core="3", pipe="MTE1", event_id="99999999999999999")[0]
        self.assertEqual((edge["marker_delta_ticks"], edge["dispatch_to_execution_ticks"]), (7, 2))
        self.assertEqual(edge["from_pipe"], "CUBE")
        self.assertEqual(edge["endpoints"][0]["start_us"], 0.008)
        self.assertEqual(read_raw(edge["endpoints"][0]["instruction_ref"])["ExecInstrId"], "8")
        self.assertEqual(read_raw(edge["endpoints"][0]["raw_ref"])["FlowEnd"], "1")

    def test_raw_members_and_json_locator(self):
        self.rep.write_bytes(
            package(
                {
                    "summary.json": {"kernel_info": {"kernel_total_clocks": 5}},
                    "KernelInfo.csv": "a,b\nx,5\n",
                    "core_1_smart_pipe_report_0.json": {"traceEvents": []},
                }
            )
        )
        self.assertEqual(len(self.invoke("inspect", self.rep)["members"]), 3)
        self.assertEqual(read_raw(self.rep, member="KernelInfo.csv", row=2, column="b"), "5")
        data = next(read_metrics(self.rep))
        self.assertEqual(read_raw(data["raw_ref"]), 5)
        self.assertEqual(data["raw_ref"]["member"], "summary.json")
        self.assertIn("smart", discover(self.rep).files)
        with self.assertRaises(ValueError):
            read_raw(self.rep, member="summary.json", pointer="/bad~2name")
        with self.assertRaises(ValueError):
            read_raw(self.rep, member="absent")
