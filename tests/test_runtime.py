import csv
import gzip
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from ascend_profile import (
    Query,
    compare,
    discover,
    metric_summary,
    read_metrics,
    read_tasks,
    summarize,
)
from ascend_profile.runtime import stats


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def write(self, name, content):
        f = self.root / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(content, encoding="utf-8-sig")
        return f

    def op(self, name, duration, op="add", blocks=4):
        return self.write(
            f"{name}/OpBasicInfo_123.csv",
            f"Op Name,Device Id,Task Duration(us),Block Dim,Mix Block Dim,\n{op},0,{duration},{blocks},NA,\n",
        )

    def test_physical_row_numbers_zero_and_empty(self):
        path = self.write(
            "op_summary_80.csv",
            "Device_id,Task ID,Stream ID,Op Name,Task Duration(us),Input Shapes,aiv_vec_ratio\n"
            '0,11,1,add,1.7,"2,\n4",0.1\n\n0,12,1,add,0,"2,4",NA\n0,13,2,mul,,8,0\n',
        )
        tasks = list(read_tasks(path))
        self.assertEqual([t.row for t in tasks], [2, 5, 6])
        self.assertEqual([t.duration_us for t in tasks], [1.7, 0, None])
        r = list(read_metrics(path, select="vec_ratio"))
        self.assertEqual([(x["row"], x["value"]) for x in r], [(2, 0.1), (5, None), (6, 0)])
        self.assertEqual(r[1]["state"], "missing")
        self.assertEqual(r[2]["unit"], "fraction")
        filtered = list(read_tasks(path, Query("^add$", device="0", task="12", stream="1")))
        self.assertEqual([t.row for t in filtered], [5])

    def test_hardware_timeline_distinguishes_device_and_host(self):
        events = [
            {
                "name": "add",
                "ph": "X",
                "pid": 20,
                "tid": 12,
                "ts": "1700000000000000.003",
                "dur": 3.00025,
                "args": {"Task Id": 15, "Task Type": "AI_VECTOR_CORE"},
            },
            {"name": "add", "ph": "X", "pid": 21, "tid": 42, "ts": 1, "dur": 9},
            {"name": "process_name", "ph": "M", "pid": 20, "args": {"name": "Ascend Hardware"}},
            {"name": "process_labels", "ph": "M", "pid": 20, "args": {"labels": "NPU 2"}},
            {"name": "process_name", "ph": "M", "pid": 21, "args": {"name": "CANN"}},
        ]
        path = self.write("trace_view.json", json.dumps(events))
        self.assertEqual(len(list(read_tasks(path))), 1)
        selected = next(read_tasks(path, Query(device="2", stream="12", task="15")))
        self.assertEqual(
            (selected.row, selected.start_ns, selected.duration_us), (0, 1700000000000000003, 3.00025)
        )
        self.write("kernel_details.csv", "Name,Duration(us)\nadd,3\n")
        self.assertEqual([x.duration_us for x in read_tasks(self.root)], [3])
        self.assertEqual(next(read_tasks(self.root, source="hardware")).duration_us, 3.00025)

    def test_numeric_launch_order(self):
        for i in (10, 0, 8, 3):
            self.op(f"op/{i}", 1)
        self.assertEqual([t.launch for t in read_tasks(self.root)], ["0", "3", "8", "10"])

    def test_multistream_window_preserves_epoch_ns(self):
        p = self.write(
            "kernel_details.csv",
            "Name,Device_id,Stream ID,Start Time(us),Duration(us),Accelerator Core\n"
            "a,0,10,1700000000000000.001,0.013,AI_VECTOR_CORE\n"
            "b,0,11,1700000000000000.010,0.008,MIX_AIC\n"
            "a,0,10,1700000000000000.021,0.002,AI_VECTOR_CORE\n"
            "a,1,10,1700000000000000.021,10,MIX_AIC\n",
        )
        self.assertEqual(len(summarize(read_tasks(p))), 3)
        items = summarize(read_tasks(p), by_capture=True)
        self.assertEqual(len(items), 2)
        row = items[1]
        self.assertEqual(row["streams"], ["10", "11"])
        self.assertEqual(row["kernel_count"], 2)
        self.assertAlmostEqual(row["duration_us"]["sum"], 0.023)
        self.assertAlmostEqual(row["span_us"], 0.022)
        self.assertAlmostEqual(row["union_us"], 0.019)
        self.assertEqual(next(read_tasks(p)).start_ns, 1700000000000000001)

    def test_launch_attachments_and_table_collisions(self):
        for launch in [0, 1]:
            self.op(f"run/add/{launch}", 4 + launch)
            self.write(
                f"run/add/{launch}/PipeUtilization.csv",
                "block_id,sub_block_id,aiv_vec_ratio,aic_time(us)\n0,vec0,0.5,NA\n1,vec1,0,NA\n",
            )
            self.write(
                f"run/add/{launch}/Memory.csv",
                "block_id,sub_block_id,aiv_vec_ratio,bw(GB/s)\n0,vec0,0.8,12\n",
            )
        self.write("run/summary/summary.csv", "Op Name,Task Duration(us),Block Dim\nadd,9,4\n")
        result = summarize(read_tasks(self.root))
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["duration_us"]["median"], 4.5)
        self.assertNotIn("union_us", result[0])
        self.assertEqual(next(read_tasks(self.root, source="op_index")).duration_us, 9)
        rows = list(read_metrics(self.root, Query(launch="1"), select="vec_ratio"))
        self.assertEqual(len(rows), 3)
        grouped = metric_summary(rows, per_core=True)
        self.assertEqual({x["table"] for x in grouped}, {"Memory", "PipeUtilization"})
        self.assertEqual({x["core"] for x in grouped}, {"0/vec0", "1/vec1"})
        self.assertEqual(
            [r["value"] for r in read_metrics(self.root, core="1", select="vec_ratio")], [0, 0]
        )
        self.assertEqual(next(read_metrics(self.root, table="Memory", select="bw"))["unit"], "GB/s")

    def test_grouped_statistics_do_not_cross_prof_passes(self):
        for i in range(2):
            self.write(f"pass{i}/op_summary.csv", f"Op Name,Task Duration(us)\nfoo,{i + 1}\n")
        self.assertEqual(len(summarize(read_tasks(self.root))), 2)
        with self.assertRaisesRegex(ValueError, "multiple captures"):
            compare(self.root, self.root)
        self.assertEqual(stats([0, 0, 100, None])["p90"], 100)

    def test_compare_unmatched_and_renamed(self):
        left = self.op("A", 0)
        right = self.op("B", 7, "fused", blocks=8)
        rows = compare(left, right)
        self.assertEqual([r["status"] for r in rows], ["left_only", "right_only"])
        paired = compare(left, right, pair=True)[0]
        self.assertEqual(paired["delta"], 7)
        self.assertIsNone(paired["delta_pct"])
        self.assertNotIn("duration_ratio", paired)
        self.assertEqual(paired["right"]["blocks"], "8")
        self.op("A", 14)
        self.assertNotIn("duration_ratio", compare(left, right, pair=True)[0])
        self.assertAlmostEqual(
            compare(left, right, pair=True, workload="same")[0]["duration_ratio"], 2
        )
        self.assertEqual(
            compare(left, right, pair=True, select="Mix Block")[0]["status"], "unavailable"
        )

    def test_different_shapes_do_not_match(self):
        for n in (8, 16):
            self.write(
                f"run{n}/op_summary.csv", f"Op Name,Task Duration(us),Input Shapes\nreduce,3,{n}\n"
            )
        rows = compare(self.root / "run8", self.root / "run16", pair=True)
        self.assertEqual({r["status"] for r in rows}, {"left_only", "right_only"})

    def test_standalone_task_time_gzip(self):
        path = self.root / "task_time_1.csv.gz"
        with gzip.open(path, "wt", encoding="utf-8") as f:
            f.write(
                "kernel_name,kernel_type,task_time(us),task_id,task_start(us)\nload,AIC,3.2,8,0\n"
            )
        self.assertEqual(next(read_tasks(path)).duration_us, 3.2)
        self.assertEqual(list(read_tasks(path, Query("missing"))), [])

    def test_sqlite_read_only_and_no_duplicate_text_exports(self):
        p = self.root / "msprof_7.db"
        db = sqlite3.connect(p)
        db.executescript("""
            CREATE TABLE TASK(globalTaskId INTEGER,deviceId INTEGER,streamId INTEGER,taskId INTEGER,startNs INTEGER,endNs INTEGER);
            CREATE TABLE COMPUTE_TASK_INFO(globalTaskId INTEGER,name INTEGER,blockNum INTEGER,taskType INTEGER);
            CREATE TABLE STRING_IDS(id INTEGER,value TEXT);
            CREATE TABLE TASK_PMU_INFO(globalTaskId INTEGER,name INTEGER,value REAL);
            INSERT INTO TASK VALUES(52,1,7,3,1750000000000000000,1750000000000000123);
            INSERT INTO COMPUTE_TASK_INFO VALUES(52,20,12,21);
            INSERT INTO STRING_IDS VALUES(20,'add'),(21,'AIV'),(22,'aiv_mte2_ratio');
            INSERT INTO TASK_PMU_INFO VALUES(52,22,0.4);
        """)
        db.close()
        before = p.read_bytes()
        self.write(
            "mindstudio_profiler_output/op_summary_5.csv", "Op Name,Task Duration(us)\nadd,0.123\n"
        )
        self.write(
            "mindstudio_profiler_output/task_time_5.csv", "kernel_name,task_time(us)\nadd,0.123\n"
        )
        self.assertEqual([t.source for t in read_tasks(self.root)], ["op_summary"])
        self.assertEqual(discover(self.root).overview()["runtime_sources"], {"op_summary": 1})
        task = next(read_tasks(self.root, source="db"))
        self.assertEqual(
            (task.row, task.blocks, task.duration_us, task.kind), (52, "12", 0.123, "AIV")
        )
        m = next(read_metrics(p, Query(device="1"), select="mte2"))
        self.assertEqual((m["table"], m["value"], m["row"]), ("TASK_PMU_INFO", 0.4, 52))
        self.assertEqual(before, p.read_bytes())
        self.assertEqual(list(self.root.glob("*-wal")), [])

    def test_bad_inputs_and_ambiguous_attachment(self):
        for contents in [
            "a,b\n3,4\n",
            "Op Name,Task Duration(us)\nfoo,-2\n",
            'Op Name,Task Duration(us)\n"x,2\n',
            "Op Name,Task Duration(us)\nfoo\n",
        ]:
            with self.subTest(contents=contents), self.assertRaises((ValueError, csv.Error)):
                list(read_tasks(self.write("op_summary.csv", contents)))
        self.write("ops/OpBasicInfo.csv", "Op Name,Task Duration(us)\na,1\nb,3\n")
        self.write("ops/Memory.csv", "A,B\n1,3\n")
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            list(read_metrics(self.root / "ops"))
        self.assertEqual(len(list(read_tasks(self.root / "ops"))), 2)
