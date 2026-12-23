import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from ascend_profile import compare, metric_summary, read_metrics, read_raw
from ascend_profile.cli import main
from ascend_profile.collection import collect, probe


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def invoke(self, *argv, code=0, text=False):
        with redirect_stdout(io.StringIO()) as out:
            params = list(map(str, argv))
            if not text:
                params.append("--json")
            rc = main(params)
        self.assertEqual(rc, code, out.getvalue()[:160])
        return out.getvalue() if text else json.loads(out.getvalue())

    def fixture(self, folder="left", launch=0, kernel="mixed", reverse=False, amount=100, n=2):
        root = self.root / folder
        path = root / "op" / str(launch)
        path.mkdir(parents=True)
        (path / "OpBasicInfo.csv").write_text(
            f"Op Name,Device Id,Op Type,Block Dim,Mix Block Dim,Task Duration(us)\n{kernel},0,mix,{n},{2 * n},4\n",
            encoding="utf8",
        )
        rows = []
        for i in range(n):
            rows.extend(
                [
                    f"{i},cube0,{amount + i},{i},NA\n",
                    f"{i},vector0,4,NA,{i + 1}\n",
                    f"{i},vector1,6,NA,{i + 3}\n",
                ]
            )
        if reverse:
            rows.reverse()
        (path / "Memory.csv").write_text(
            "block_id,sub_block_id,read(KB),aic_time(us),aiv_time(us)\n" + "".join(rows),
            encoding="utf8",
        )
        return root

    def test_default_role_and_sub_block_groups(self):
        p = self.fixture()
        samples = list(read_metrics(p, select="read"))
        self.assertEqual(samples[0]["block_id"], "0")
        self.assertEqual(samples[1]["sub_block_id"], "vector0")
        default = metric_summary(samples)
        self.assertEqual({r["role"]: r["stats"]["median"] for r in default}, {"AIC": 100.5, "AIV": 5})
        self.assertEqual(default[0]["max_core"], "1/cube0")
        self.assertEqual(read_raw(default[0]["max_ref"]), "101")
        self.assertEqual(
            [r["stats"]["median"] for r in metric_summary(samples, group="sub-block")], [100.5, 4, 6]
        )
        self.assertEqual(metric_summary(samples, group="all")[0]["stats"]["n"], 6)
        selected = self.invoke("metrics", p, "--role", "AIV", "--select", "read", "--per-core")
        self.assertEqual(len(selected["rows"]), 4)
        self.assertEqual(
            self.invoke("metrics", p, "--role", "AIC", "--select", "read", "--rows")["rows"][0][
                "raw"
            ],
            "100",
        )

    def test_top_after_filter_preserves_zero_and_short_text(self):
        name = "_Z" + "operator" * 100
        p = self.fixture(kernel=name, n=20)
        cmd = ("metrics", p, "--select", "ai[cv]_time", "--per-core", "--sort", "median")
        data = self.invoke(*cmd, "--top", 25)
        self.assertEqual((data["total"], data["suppressed"], len(data["rows"])), (60, 60, 25))
        self.assertEqual(data["rows"][0]["core"], "19/vector1")
        self.assertEqual(self.invoke(*cmd, "--all")["rows"][-1]["stats"]["median"], 0)
        self.assertEqual(self.invoke(*cmd, "--include-missing")["total"], 120)
        out = self.invoke(*cmd, "--top", 25, text=True)
        self.assertEqual(out.count(name), 1)
        self.assertLess(len(out.encode()), 3072)
        compact = self.invoke(*cmd, "--compact")
        self.assertEqual(compact["strings"][compact["rows"][0]["kernel"]["$ref"]], name)

    def test_comparison_and_reordered_per_core_launches(self):
        a = self.fixture()
        self.fixture(launch=1, amount=47)
        b = self.fixture("right", reverse=True, amount=500)
        self.fixture("right", launch=1, reverse=True, amount=18)
        rows = compare(a, b, select="read", per_core=True)
        self.assertEqual(len(rows), 12)
        self.assertEqual(
            {r["launch"]: r["delta"] for r in rows if r["role"] == "AIC"}, {"0": 400, "1": -29}
        )
        self.assertTrue(all(r["delta"] == 0 for r in rows if r["role"] == "AIV"))
        self.assertTrue(all(r["comparison"] == "unverified" for r in rows))
        self.assertTrue(all("duration_ratio" not in r for r in rows))
        self.assertEqual(
            len(self.invoke("compare", a, b, "--select", "read", "--per-core")["rows"]), 12
        )

    def test_one_sided_launch(self):
        a, b = self.fixture(), self.fixture("right", launch=2)
        rows = compare(a, b, select="read", per_core=True)
        self.assertEqual({r["status"] for r in rows}, {"left_only", "right_only"})

    def test_manifest_workload_id_and_command_disagreement(self):
        a, b = self.fixture(), self.fixture("right")

        def set_marker(root, shape, workload=None):
            marker = {
                "command": ["msopprof", "--output=some_path", "./run", shape],
                "workload": workload,
                "status": "captured",
            }
            (root / "aprof-run.json").write_text(json.dumps(marker), encoding="utf8")

        set_marker(a, "64")
        set_marker(b, "128")
        r = compare(a, b)[0]
        self.assertEqual(r["comparison"], "unverified")
        self.assertEqual(r["different_args"], [2])
        self.assertNotIn("duration_ratio", r)
        set_marker(a, "64", "short")
        set_marker(b, "128", "long")
        r = compare(a, b, pair=True, workload="short")[0]
        self.assertEqual(r["comparison"], "conflict")
        self.assertNotIn("delta", r)
        self.invoke("compare", a, b, code=1)
        set_marker(b, "64", "short")
        self.assertEqual(compare(a, b)[0]["duration_ratio"], 1)
        self.assertEqual(compare(a / "op" / "0", b / "op" / "0")[0]["comparison"], "verified")

    def test_text_defaults_and_roofline_priority(self):
        summary = {
            "kernel_info": {"kernel_total_clocks": 41},
            "top_level_diagnosis": {"dominant_pipeline": "AIC_SCALAR", "dominant_pipeline_util": 0.7},
            "null": None,
        }
        (self.root / "summary.json").write_text(json.dumps(summary), encoding="utf8")
        r = self.invoke("metrics", self.root)["rows"]
        self.assertEqual(
            next(x for x in r if x["name"].endswith("dominant_pipeline"))["labels"], ["AIC_SCALAR"]
        )
        self.assertNotIn("null", [x["name"] for x in r])
        bubble = [
            {
                "core_id": 0,
                "core_type": "AIC",
                "top_bottleneck": "data",
                "top_5_longest_bubbles": [{"reason": "model evidence"}],
            }
        ]
        (self.root / "bubble_report_summary.json").write_text(json.dumps(bubble), encoding="utf8")
        r = self.invoke("metrics", self.root, "--table", "bubbles", "--per-core")
        self.assertIn(["data"], [x.get("labels") for x in r["rows"]])
        (self.root / "roofline.json").write_text(
            json.dumps(
                {
                    "architecture": {str(i): i for i in range(100)},
                    "kernels": {"mixed": {"point": [1, 2]}},
                }
            ),
            encoding="utf8",
        )
        item = self.invoke("metrics", self.root, "--table", "roofline", "--top", 1)["rows"][0]
        self.assertEqual(item["name"], "kernels.mixed.point[0]")
        self.assertEqual(read_raw(item["raw_ref"]), 1)

    def test_short_flags_and_early_exit_intent(self):
        with (
            patch("ascend_profile.collection.shutil.which", return_value="npusim"),
            patch("ascend_profile.collection.subprocess.run") as run,
        ):
            run.return_value.returncode = 0
            run.return_value.stdout = "  -g, --gen-report\n  -n CORE, --core-id CORE\n"
            self.assertEqual(probe("npusim")["options"], ["-g", "--gen-report", "-n", "--core-id"])
        receipt = collect(
            self.root / "new", ["msopprof", "--kill=true", "./app"], workload="medium", dry_run=True
        )
        self.assertTrue(receipt["early_exit_requested"])
        self.assertEqual(receipt["workload"], "medium")
        self.assertIn("unknown", receipt["application_validation"])
