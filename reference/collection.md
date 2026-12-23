# 采集速查

`AP` 是仓库根目录下 `aprof.py` 的绝对路径。在目标程序的工作目录执行，或给 `collect` 加 `--cwd /path/to/project`。示例中的程序和输入按当前工程替换。

| 问题 | 起点 | 读取入口 |
|---|---|---|
| 一次调用实际启动了哪些任务，涉及哪些 stream | `msprof` 或已有 PyTorch Profiler 导出 | `tasks --rows` |
| 一个 kernel 的流水、内存和资源冲突 | `msopprof` | `metrics --fields` |
| 指令时间线、搬运、同步和源码 | `msopprof simulator` | `timeline`、`hotspots` |
| 950 的模型周期、流水利用率、指令与 VF | `npusim record` 和 `npusim report` | `metrics`、`timeline` |

## 本机能力

```bash
python3 "$AP" probe msprof --match 'task-time|aic-mode|aic-metrics'
python3 "$AP" probe msopprof --match 'set|replay|launch|kernel'
python3 "$AP" probe simulator
python3 "$AP" probe npusim
python3 "$AP" probe npusim-report
msopprof --list-sets
```

`probe` 查询 PATH 上对应工具的 `--help`。参数出现只表示 CLI 认识它，具体 SoC 和构建是否能产出相应数据还要看日志与导出文件。

`collect --out NEW_DIR -- 原生命令` 给工具插入绝对 `--output` 路径，保留其余参数和当前环境。不要再给 profiler 传输出路径。`--workload ID` 可以记录工程定义的负载标识。例如用同一输入清单的版本号标记基线和候选。`--dry-run` 放在 `--` 之前，可在没有 CANN 的环境查看参数。也可以直接执行原生命令并把已有输出交给离线工具。

- `NEW_DIR/data/` 存放原生产物。`capture.log` 保存程序及 profiler 输出。`aprof-run.json` 记录命令、工作目录、退出状态和产物数量。命令行和日志可能包含私有路径或参数，分享前检查。
- `captured` 表示发现了可识别的产物。确认目标名、实际调用数、输入、频率和核覆盖后再解释数值。`recorded` 表示留下 NPUSim 记录，可继续生成报告。失败采集保留现场，`compare` 会拒绝带失败标记的数据。

## 应用任务和多 stream

```bash
python3 "$AP" collect --out profiles/survey -- \
  msprof --task-time=on --aic-mode=task-based --aic-metrics=PipeUtilization ./app
python3 "$AP" tasks profiles/survey --rows --top 30
python3 "$AP" tasks profiles/survey --source db --kernel 'reduce'
```

`op_summary` 适合查看计算任务，`--source task_time` 包含更广的任务序列和控制记录。只拿到时间线 JSON 时可直接用 `tasks FILE --source hardware --rows`。需要算子内多次提交或通算重叠时，先确定 device、stream、rank 和迭代窗口。`--by-capture` 统计所选任务跨 kernel 的时间覆盖，范围由输入和筛选决定。

只有原始 `PROF_*` 时，使用已安装的官方解析器。该命令会在指定的采集目录下写入导出文件。

```bash
msprof --export=on --output="$PROF_DIR" --type=text
python3 "$AP" inspect "$PROF_DIR"
```

参考 [msProf 快速入门](https://github.com/Ascend/msprof/blob/master/docs/en/quick_start/msprof_quick_start.md)和[导出选项](https://github.com/Ascend/msprof/blob/master/docs/en/user_guide/msprof_parsing_instruct.md)。

## 上板 PMU

```bash
python3 "$AP" collect --out profiles/pmu -- \
  msopprof --kernel-name=vector_add --launch-count=3 \
  --aic-metrics=PipeUtilization,Memory ./app
python3 "$AP" metrics profiles/pmu --table PipeUtilization --per-core
```

- `--kernel-name` 是工具侧的前缀匹配。离线 `--kernel` 用正则。`--launch-skip-before-match` 在匹配前跳过 launch，`--launch-count` 限制采集数量。示例需要应用实际启动足够多的目标 kernel。
- `--warm-up` 控制 profiler 预热。应用预热、计时迭代、计数器重放分别记录。`--replay-mode` 可选 `kernel`、`application` 或 `range`，有状态更新或多算子依赖时核对重放语义和输出。
- `--set=default|detailed|full` 是工具预设。`--set` 与 `--aic-metrics` 互斥，也与 `--replay-mode=range` 互斥。查看 `--list-sets` 确认本机展开。部分增强项只写入 `visualize_data.bin`，用 `inspect` 和 [`raw`](raw.md) 按块读取。
- 常见组包括 `PipeUtilization`、`Memory`、`MemoryL0`、`MemoryUB`、`ArithmeticUtilization`、`ResourceConflictRatio`、`L2Cache`。按问题选组能减少重放与输出量。

- 已在程序里添加 MSTX 区间的工程，可按 `--mstx=true --mstx-include=RANGE` 选择与该消息匹配的范围。核内打点与跨核流水见[阶段与同步](stages.md)。
- `--kill=true` 可在收满 `--launch-count` 后提前结束程序。适用于能安全跳过后续工作的独立测试。它可能跳过校验、收尾和文件写入，`collect` 在回执中标明提前退出请求，正确性需单独确认。

参考 [msOpProf 参数和芯片约束](https://github.com/Ascend/msopprof/blob/master/docs/en/user_guide/msopprof_user_guide.md)与[不同调用方式](https://github.com/Ascend/msopprof/blob/master/docs/en/user_guide/msopprof_usage.md)。

## msopprof simulator

```bash
python3 "$AP" collect --out profiles/model -- \
  msopprof simulator --soc-version=Ascend910B3 --core-id=0 --timeout=2 ./app
```

`--timeout` 以分钟计。`--core-id` 选择解析范围，应用 launch 的 BlockDim 由程序决定。若在 A2/A3 遇到模型库未加载或初始化失败，可使用下面的子进程环境。这条路径已在 910B3 的独立 ACL 程序验证，运行前核对本机库文件。

```bash
(
  model="$ASCEND_HOME_PATH/tools/simulator/Ascend910B3/lib"
  export LD_LIBRARY_PATH="$model:$LD_LIBRARY_PATH"
  export LD_PRELOAD="$model/libruntime_camodel.so:$model/libnpu_drv_camodel.so"
  python3 "$AP" collect --out profiles/model_isolated -- \
    msopprof simulator --soc-version=Ascend910B3 --core-id=0 --timeout=2 ./app
)
```

遇到 `aclError:507033`、`107002` 或空 dump，可检查 `readelf -d ./app` 中的 `NEEDED`、`RPATH`、`RUNPATH` 和 `ldd ./app` 实际加载的运行库。真实工程可能固定链接 `libascend_hal.so` 或把 devlib stub 写入搜索路径。此时可在独立构建目录启用工程自身的模拟选项，例如 CATLASS 的 `-DENABLE_SIMULATOR=True`。支持对应开关的 ASC 工程可以检查 `CMAKE_ASC_RUN_MODE=sim`。只在确认冲突后调整链接设置。使用优化编译加 `-g` 并保留设备行表，检查 Release 链接是否用 `-s` 去掉了符号。

950 上由 `--soc-version` 指定型号。模型库加载配置限于相应的仿真进程。保留编译优化并为 device 代码增加 `-g`，有助于源码定位。参考 [Simulator 命令](https://github.com/Ascend/msopprof/blob/master/docs/en/user_guide/msopprof_simulator_user_guide.md)。

## NPUSim

```bash
python3 "$AP" collect --out profiles/sim950 -- \
  npusim record ./app950 -s Ascend950 -n 0 -g -u "2 1"
python3 "$AP" metrics profiles/sim950 --source summary
python3 "$AP" timeline profiles/sim950 --core 0
```

`-u` 将应用参数作为一个字符串传入，`-g` 自动生成报告。`-n` 在 record 阶段影响记录的核，在 report 阶段选择要导出的核。要调查核间差异，按实际负载选取核范围或 `-n all`，注意日志量。仿真应用的编译目标应与模型匹配。

已有记录时可单独导出，`RECORD_DIR` 指向含 `record/` 的 `npusim_*` 目录。先前没有记录的核无法通过重新导出补齐。

```bash
python3 "$AP" collect --out profiles/sim950_view -- \
  npusim report -e "$RECORD_DIR" -n 0
```

需要合并图或 smart pipe 时，先用 `probe npusim-report` 查看 `-m`、`--smart-pipes` 的可用性。明确传入 `-n` 选取记录范围。离线 `timeline --smart` 使用 smart 视图，避免重复统计同一段工作。

参考 [NPUSim 使用指南](https://gitcode.com/cann/npu-simulator/blob/master/docs/zh/user_guide/01_user_guide.md)。

## 没有得到预期数据时

| 现象 | 快速检查 |
|---|---|
| 退出码 0，报告空 | 查看 `capture.log` 中应用退出状态、dump 错误和解析结果，确认过滤的名称和 launch 次数 |
| CSV 缺少某个计数器 | `inspect` 查看表，再用 `metrics --fields` 查看列名。核对采集组、芯片和实际执行路径 |
| 目录包含多次采集或多份子报告 | 缩小到一份导出或指定 `--source`。同名 PMU pass 可能重复执行原任务 |
| 热点显示 unresolved | 确认目标 device ELF 有行信息，检查 `dump/pc_start_addr.txt` 是否属于同次采集 |
| 需要继续分析失败运行 | `inspect`、`metrics`、`timeline` 可读局部产物，保留失败标记和可见范围 |
