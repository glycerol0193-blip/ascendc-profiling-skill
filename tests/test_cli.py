import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from ascend_profile import compare, discover
from ascend_profile.cli import main
from ascend_profile.collection import collect, plan, probe

CLI = Path(__file__).resolve().parents[1] / "aprof.py"


class CommandTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.run_dir = self.root / "results folder"
        self.native = ["msopprof", "--launch-count=3", "./app", "--output", "my data"]

    def invoke(self, *args, code=0):
        with redirect_stdout(io.StringIO()) as out:
            actual = main([*map(str, args), "--json"])
        self.assertEqual(actual, code, out.getvalue())
        return json.loads(out.getvalue())

    def test_checkout_works_from_an_unrelated_directory(self):
        p = self.root / "op_summary.csv"
        p.write_text("Op Name,Task Duration(us)\nreduce,5\nreduce,8\n", encoding="utf8")
        r = subprocess.run(
            [sys.executable, "-B", str(CLI), "tasks", ".", "--json"],
            cwd=self.root,
            capture_output=True,
            check=True,
        )
        self.assertEqual(json.loads(r.stdout)["rows"][0]["duration_us"]["median"], 6.5)
        self.assertEqual(self.invoke("inspect", self.root)["runtime_sources"], {"op_summary": 1})
        self.assertEqual(set(self.root.iterdir()), {p})

    def test_schema_only_reads_headers_and_supports_tagged_exports(self):
        export = self.root / "op_summary_first.csv"
        export.write_text("Op Name,Task Duration(us),Block Num\nreduce,3,4\n", encoding="utf8")
        self.assertEqual(self.invoke("tasks", self.root)["rows"][0]["kernel"], "reduce")
        renamed = export.rename(self.root / "result.csv")
        self.assertEqual(self.invoke("tasks", renamed)["rows"][0]["duration_us"]["median"], 3)
        renamed.write_text("Op Name,Task Duration(us),Block Num\n", encoding="utf8")
        self.assertIn("Block Num", self.invoke("metrics", renamed, "--fields")["rows"][0]["fields"])
        self.invoke("tasks", renamed, code=1)

    def test_field_filters_and_limits(self):
        (self.root / "OpBasicInfo.csv").write_text(
            "Op Name,Task Duration(us)\nadd,5\n", encoding="utf8"
        )
        (self.root / "PipeUtilization.csv").write_text(
            "block_id,aiv_vec_ratio,aic_mac_ratio\n1,0,NA\n2,0.5,NA\n", encoding="utf8"
        )
        result = self.invoke("metrics", self.root, "--fields")
        self.assertIn("aiv_vec_ratio", result["rows"][-1]["fields"])
        records = self.invoke("metrics", self.root, "--rows", "--select", "aiv_vec_ratio", "--top", 1)
        self.assertTrue(records["truncated"])
        self.assertEqual(records["rows"][0]["value"], 0)
        self.assertEqual(
            self.invoke("metrics", self.root, "--select", "mac_ratio")["rows"][0]["stats"]["missing"],
            2,
        )
        self.assertEqual(self.invoke("tasks", self.root, "--kernel", "nope", code=1)["rows"], [])
        self.assertIn("error", self.invoke("metrics", self.root, "--select", "[", code=2))

    def test_trace_cli_views(self):
        p = self.root / "trace.json"
        p.write_text(
            json.dumps(
                {
                    "time_unit": "us",
                    "traceEvents": [
                        {"pid": "core0", "tid": "MTE2", "name": "COPY", "ts": 1, "dur": 3, "ph": "X"},
                        {
                            "pid": "core0",
                            "tid": "VECTOR",
                            "name": "ADD",
                            "ts": 0,
                            "dur": 1,
                            "ph": "X",
                        },
                        {
                            "pid": "core0",
                            "tid": "VECTOR",
                            "name": "ADD",
                            "ts": 4,
                            "dur": 2,
                            "ph": "X",
                        },
                        {
                            "pid": "core0",
                            "tid": "VECTOR",
                            "name": "flow",
                            "ts": 4,
                            "ph": "f",
                            "id": "vec",
                        },
                    ],
                }
            ),
            encoding="utf8",
        )
        self.assertEqual(
            self.invoke("timeline", p, "--pipe", "VECTOR", "--gaps")["rows"][0]["duration_us"], 3
        )
        self.assertEqual(self.invoke("timeline", p, "--flows")["rows"][0]["id"], "vec")
        self.assertEqual(
            self.invoke("timeline", p, "--events", "--range", "1:4")["rows"][0]["name"], "COPY"
        )
        self.assertEqual(len(self.invoke("hotspots", p)["rows"]), 2)

    def test_native_passthrough(self):
        for prefix in [
            ["msprof"],
            ["msopprof"],
            ["msopprof", "simulator"],
            ["npusim", "record"],
            ["npusim", "report"],
        ]:
            cmd = prefix + ["--flag=xyz", "target path"]
            planned = plan(self.run_dir, cmd)
            self.assertEqual(planned[: len(prefix)], prefix)
            self.assertEqual(planned[len(prefix)], "--output=" + str(self.run_dir.resolve() / "data"))
            self.assertEqual(planned[len(prefix) + 1 :], cmd[len(prefix) :])
        self.assertEqual(
            collect(self.run_dir, self.native, dry_run=True)["command"][2:], self.native[1:]
        )
        self.assertFalse(self.run_dir.exists())
        for cmd in [
            ["unknown", "app"],
            ["msprof", "--output=elsewhere", "app"],
            ["msprof", "--export=on"],
            ["npusim", "record", "app", "-o", "existing"],
        ]:
            with self.assertRaises(ValueError):
                plan(self.run_dir, cmd)

    def test_np_sim_record_only_returns_reexport_root(self):
        def record(command, **kwargs):
            path = self.run_dir / "data" / "npusim_example" / "record"
            path.mkdir(parents=True)
            (path / ".soc-version").write_text("Ascend950", encoding="utf8")
            (path / "launch.db").write_bytes(b"example")
            return subprocess.CompletedProcess(command, 0)

        with (
            patch("ascend_profile.collection.subprocess.run", side_effect=record),
            patch("ascend_profile.collection.shutil.which", return_value="/usr/bin/npusim"),
        ):
            result = collect(self.run_dir, ["npusim", "record", "app", "-s", "Ascend950"])
        self.assertEqual(result["status"], "recorded")
        self.assertEqual(
            result["recordings"], [str(self.run_dir.resolve() / "data" / "npusim_example")]
        )

    def _fake(self, message="", rows="add,2", status=0):
        def execute(command, **kwargs):
            self.assertEqual(self.native[1:], command[2:])
            self.assertNotIn("shell", kwargs)
            out = Path(command[1].split("=", 1)[1])
            out.mkdir()
            (out / "OpBasicInfo.csv").write_text(
                f"Op Name,Task Duration(us)\n{rows}\n", encoding="utf8"
            )
            kwargs["stdout"].write(message.encode())
            return subprocess.CompletedProcess(command, status)

        return execute

    @patch("ascend_profile.collection.shutil.which", return_value="/path/msopprof")
    def test_capture_does_not_overwrite_and_keeps_log(self, which):
        with patch("ascend_profile.collection.subprocess.run", side_effect=self._fake(message="OK")):
            data = collect(self.run_dir, self.native)
            self.assertEqual(data["status"], "captured")
            self.assertEqual((self.run_dir / "capture.log").read_text(), "OK")
            with self.assertRaises(FileExistsError):
                collect(self.run_dir, self.native)

    @patch("ascend_profile.collection.shutil.which", return_value="/path/msopprof")
    def test_failed_partial_data_cannot_be_compared(self, which):
        for idx, fake in enumerate(
            [
                self._fake("[ERROR] Profiling data parse failed."),
                self._fake(rows=""),
                self._fake(status=7),
            ]
        ):
            path = self.run_dir / str(idx)
            with (
                patch("ascend_profile.collection.subprocess.run", side_effect=fake),
                self.assertRaises(ValueError),
            ):
                collect(path, self.native)
            child = path / "data/OpBasicInfo.csv"
            self.assertTrue(discover(child).incomplete)
            self.assertEqual(
                json.loads((path / "aprof-run.json").read_text("utf8"))["status"], "failed"
            )
            with self.assertRaisesRegex(ValueError, "failed"):
                compare(child, child)

    @patch("ascend_profile.collection.shutil.which", return_value="/path/msopprof")
    def test_probe_short_native_flag_list(self, which):
        proc = subprocess.CompletedProcess(
            ["msopprof"], 0, stdout="--set <LEVEL>\n--output=DIR\n--set\n"
        )
        with patch("ascend_profile.collection.subprocess.run", return_value=proc):
            self.assertEqual(probe("msopprof")["options"], ["--set", "--output"])
            self.assertEqual(probe("msopprof", "level")["options"], ["--set <LEVEL>"])
