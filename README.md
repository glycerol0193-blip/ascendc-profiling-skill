# AscendC Profiling

用一条命令查看 Ascend C 算子的耗时、逐核计数器、流水空泡和指令热点。支持直接读取已有报告，也可从当前 CANN 环境发起采集。

## 快速使用

```bash
git clone https://github.com/glycerol0193-blip/ascendc-profiling-skill.git ascendc-profiling
AP="$PWD/ascendc-profiling/aprof.py"
python3 "$AP" --help
```

Python 3.10+，离线解析只用标准库。可直接使用上面的脚本，或在仓库根目录运行 `python3 -m pip install .` 安装 `aprof` 命令。作为 skill 使用时，把完整仓库放到技能目录下，入口是 [SKILL.md](SKILL.md)。

### 已有报告

```bash
python3 "$AP" inspect "$REPORT"
python3 "$AP" tasks "$REPORT" --top 8
python3 "$AP" metrics "$REPORT" --select 'mte2_ratio|vec_ratio' --per-core
python3 "$AP" compare "$BEFORE" "$AFTER" --kernel 'vector_add'
```

`REPORT` 可以是采集目录、单个 CSV、SQLite 文件、NPUSim 的 `summary.json` 或 `.npu-rep`。`tasks` 读取实机任务，仿真结果用 `metrics` 或 `timeline` 查询。`--json` 适合脚本处理，表格默认最多展示 20 行，`--all` 返回全部。

### 新采集

在已加载 CANN 的 Linux 环境中，下面两种采集分别用于看应用的任务序列和单个算子的流水指标。

```bash
python3 "$AP" collect --out profiles/survey -- msprof --task-time=on ./app
python3 "$AP" collect --out profiles/pipe -- msopprof --aic-metrics=PipeUtilization ./app
```

`collect` 保留原生参数，在新目录中保存数据、日志和实际命令。加 `--dry-run` 可在无设备环境预览。更多用例见 [采集速查](reference/collection.md)。

### 仿真下钻

```bash
python3 "$AP" timeline "$TRACE" --core 0
python3 "$AP" timeline "$TRACE" --pipe VECTOR --gaps --top 5
python3 "$AP" hotspots "$TRACE" --by pc --range 2.1:2.4 --json
```

`TRACE` 可指向一次仿真、单份流水文件或 NPUSim 报告包。区间单位为微秒。读数示例、筛选、逐核比较和 Python 用法见 [分析速查](reference/analysis.md)。

| 产物 | 可提取的信息 |
|---|---|
| msprof `op_summary`、`task_time`、`msprof_*.db`、`msprof_*.json` | 任务、stream、时间窗口、PMU |
| PyTorch `kernel_details.csv`、`ascend_pytorch_profiler.db`、`trace_view.json` | kernel、shape、数据类型和设备耗时 |
| msopprof `OpBasicInfo`、`PipeUtilization`、`Memory` 等 CSV | launch、频率、逐核计数和统计 |
| msopprof simulator 的 `trace.json`、`*_instr_exe.csv`、`*_code_exe.csv` | 流水重叠、空泡、同步、PC 和源行 |
| NPUSim `summary.json`、`trace_core*.json[.gz]`、`.npu-rep` | 模型周期、流水、逐核活跃区间、Roofline 和空泡统计 |

## 验证

仓库根目录运行 `python3 -m unittest discover -s tests -v` 即可完成离线测试。测试使用合成数据，不依赖芯片或私有归档。

另有[可选上板测试](tests/device/smoke.py)，会编译[向量加法](tests/device/add.asc)、校验结果、采集两次并比较、核对 CSV 与数据库。以下命令还会运行 910B3 和 950 的仿真，适用于安装了相应模型库的环境。省略 `--camodel-soc` 和 `--npusim` 仅验证实机。

```bash
python3 tests/device/smoke.py --arch dav-2201 --device 0 \
    --camodel-soc Ascend910B3 --npusim --out profiles/smoke
```

以上组合已在 AArch64、Ascend 910B3、CANN 9.3.0-beta.2 和 msopprof 26.3.0 验证。950 部分使用 NPUSim。实际可用的采集项取决于工具、SoC 和运行环境。
