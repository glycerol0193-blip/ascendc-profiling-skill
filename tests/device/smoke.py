"""Opt-in device integration check. Run after loading the target CANN environment."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
CLI = HERE.parents[1] / "aprof.py"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--arch", required=True, help="Bisheng device architecture for the installed chip"
    )
    parser.add_argument("--device", type=int, default=0)
    parser.add_argument(
        "--mixed", action="store_true", help="run the dav-2201 mixed GEMM and vector epilogue check"
    )
    parser.add_argument("--camodel-soc", help="also run msopprof simulator for this A2/A3 SoC")
    parser.add_argument(
        "--npusim", action="store_true", help="also build for dav-3510 and simulate Ascend950"
    )
    parser.add_argument(
        "--out", type=Path, help="new directory (default: a fresh temporary directory)"
    )
    args = parser.parse_args()
    if not __debug__:
        parser.error("Enable assertions when running device checks")
    if args.mixed and args.arch != "dav-2201":
        parser.error("The mixed test targets dav-2201")
    home = Path(os.environ["ASCEND_HOME_PATH"])
    if args.out:
        out = args.out.resolve()
        out.mkdir(mode=0o700, parents=True)
    else:
        out = Path(tempfile.mkdtemp(prefix="profile-"))
    print(f"Artifacts in {out}", flush=True)

    def build(arch, name, source="add.asc"):
        subprocess.run(
            [
                "bisheng",
                "-x",
                "asc",
                f"--npu-arch={arch}",
                "-std=c++17",
                "-O2",
                "-g",
                str(HERE / source),
                f"-L{home / 'lib64'}",
                "-lascendcl",
                "-o",
                name,
            ],
            cwd=out,
            check=True,
        )

    def run(*argv, env=None):
        cmd = [sys.executable, str(CLI), *map(str, argv)]
        print(" ".join(cmd[2:]), flush=True)
        proc = subprocess.run(cmd, cwd=out, env=env, stdout=subprocess.PIPE, text=True, check=False)
        if proc.returncode:
            raise RuntimeError(f"Exit {proc.returncode}: {proc.stdout}")
        return json.loads(proc.stdout)

    def rows(cmd, path, *flags):
        return run(cmd, path, "--json", "--all", *flags)["rows"]

    def capture(label, *cmd, env=None):
        receipt = run("collect", "--json", "--out", label, "--", *cmd, env=env)
        assert receipt["status"] == "captured"
        return out / label

    device = str(args.device)
    build(args.arch, "add")
    subprocess.run(["./add", "4", "3", device], cwd=out, check=True)
    survey = capture(
        "survey",
        "msprof",
        "--task-time=on",
        "--aic-mode=task-based",
        "--aic-metrics=PipeUtilization",
        "./add",
        "4",
        "5",
        device,
    )

    def durations(source):
        tasks = rows("tasks", survey, "--source", source, "--kernel", "vector_add", "--rows")
        assert len(tasks) == 5
        return sorted((x["start_ns"], x["duration_us"]) for x in tasks)

    text = durations("op_summary")
    assert text == durations("db")
    for (start, duration), (event, time) in zip(text, durations("hardware"), strict=True):
        assert start == event and abs(duration - time) <= 0.001
    for name in ("base", "repeat"):
        capture(
            name,
            "msopprof",
            "--launch-count=3",
            "--kernel-name=vector_add",
            "--aic-metrics=PipeUtilization,Memory",
            "./add",
            "4",
            "3",
            device,
        )
        counter = rows(
            "metrics", name, "--select", "aiv_vec_ratio", "--table", "PipeUtilization", "--per-core"
        )
        assert len(counter) == 4 and all(r["stats"]["n"] == 3 for r in counter)
    delta = run("compare", "base", "repeat", "--json")["rows"]
    assert len(delta) == 1 and delta[0]["status"] == "matched"
    if args.mixed:
        build(args.arch, "mixed", "mixed.asc")
        subprocess.run(["./mixed", device], cwd=out, check=True, timeout=60)
        board = capture("mixed_board", "msopprof", "--set=full", "./mixed", device)
        mixed = rows(
            "metrics", board, "--table", "PipeUtilization", "--select", "ai[cv]_time", "--per-core"
        )
        assert {(r["core"], r["role"]) for r in mixed} == {
            ("0/cube0", "AIC"),
            ("0/vector0", "AIV"),
            ("0/vector1", "AIV"),
        }
        source = rows("hotspots", board, "--by", "source", "--source-filter", "mixed[.]asc:")[0]
        ref = source["raw_ref"]
        val = run(
            "raw",
            ref["path"],
            "--block",
            ref["block"],
            "--block-index",
            ref["block_index"],
            "--pointer",
            ref["pointer"],
            "--json",
        )["value"]
        assert val == source["value"] and val > 0
        assert rows("metrics", board, "--table", "Occupancy", "--select", "cycles")
    if args.camodel_soc:
        model = home / "tools/simulator" / args.camodel_soc / "lib"
        env = dict(os.environ)
        env["LD_LIBRARY_PATH"] = str(model) + ":" + env.get("LD_LIBRARY_PATH", "")
        env["LD_PRELOAD"] = ":".join(
            str(model / f) for f in ("libruntime_camodel.so", "libnpu_drv_camodel.so")
        )
        sim = capture(
            "camodel",
            "msopprof",
            "simulator",
            "--soc-version=" + args.camodel_soc,
            "--core-id=0",
            "--timeout=2",
            "./add",
            "2",
            "1",
            env=env,
        )
        assert rows("timeline", sim, "--pipe", "VECTOR")[0]["union_us"] > 0
        hot = rows("hotspots", sim, "--by", "source", "--source-filter", "add[.]asc:")
        pc = hot[0]["example"]["pc"]
        info = run("source", "--json", "--dump", sim, pc)["rows"][0]
        assert info["resolved"] and any("add.asc:" in f["location"] for f in info["frames"])
        if args.mixed:
            mix = capture(
                "mixed_model",
                "msopprof",
                "simulator",
                "--soc-version=" + args.camodel_soc,
                "--core-id=0",
                "--timeout=2",
                "./mixed",
                env=env,
            )
            lanes = rows("timeline", mix, "--pipe", "CUBE|VECTOR")
            assert len({(r["axis_start_us"], r["axis_end_us"]) for r in lanes}) == 1
            assert {r["pipe"] for r in lanes if r["union_us"] > 0} == {"CUBE", "VECTOR"}
            signals = rows("timeline", mix, "--sync", "--name", "CROSS_CORE|WAIT_FLAG_DEV")
            assert sum(r["intervals"] for r in signals) >= 3
            assert (
                rows("timeline", next(mix.rglob("visualize_data.bin")), "--pipe", "CUBE|VECTOR")
                == lanes
            )
    if args.npusim:
        build("dav-3510", "add950")
        model = capture(
            "npusim", "npusim", "record", "./add950", "-s", "Ascend950", "-n", "0", "-g", "-u", "2 1"
        )
        assert rows("metrics", model, "--select", "kernel_total_clocks")[0]["stats"]["median"] > 0
        expanded = rows("timeline", model)
        packed = rows("timeline", next(model.rglob("*.npu-rep")))
        assert packed == expanded and expanded
    print("All requested device checks passed.")


if __name__ == "__main__":
    main()
