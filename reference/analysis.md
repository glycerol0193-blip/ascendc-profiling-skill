# 分析速查

`AP` 指向 `aprof.py`。读取命令可以直接传目录、单个报告或单个 CSV。`--top N` 控制返回行数，`--json --all` 适合继续处理。字段和 kernel 正则使用不区分大小写的搜索，精确匹配可加 `^` 和 `$`。

## 时间与样本

```bash
python3 "$AP" tasks "$REPORT" --kernel 'vector_add' --rows
python3 "$AP" tasks "$REPORT" --device 0 --stream 47 --task 3
python3 "$AP" tasks "$REPORT" --by-capture --kernel 'copy|reduce'
python3 "$AP" compare "$A" "$B" --kernel '^reduce' --stat median
```

`tasks` 默认按采集、设备、kernel、任务类型、可用的输入形状、dtype、layout 和分块配置分组，按 `sum` 降序排列。`--rows` 看实际记录，`--by-capture` 跨 kernel 汇总选中任务。多个 stream 可能重叠。

| 字段 | 读法 |
|---|---|
| `n`、`missing` | 有效数值和缺失数。实测 0 参与统计 |
| `median`、`mean`、`p90` | 中位数、算术平均、最近秩 90 分位。少量样本时同时看原始值 |
| `sum` | 所有选中任务的 device duration 之和，单位 µs |
| `union_us` | 同设备上任务时间区间的并集长度，重叠只算一次 |
| `span_us` | 首个任务开始至最后一个任务结束，包括空闲时间 |
| `start_ns` | 原始开始时间换算为整数纳秒。缺少开始时间时只提供 duration 统计 |

例如两条任务占用 `[0, 5)` 和 `[3, 7)`，另一条占用 `[9, 10)`，则 sum 为 10、union 为 8、span 为 10 µs。完整调用和端到端延迟还需要调用边界、同步与主机侧计时信息。launch 序列变化时可用 `--rows` 逐次核对。

### 数据来源

同一次导出中优先选择 `op_summary`、`kernel_details`、`db`、`task_time`、`hardware` 中最靠前的可用类型。msopprof 优先使用逐 launch 的 `OpBasicInfo`，缺少明细时可读 `summary/summary.csv`。`--source` 可以指定其中一种，汇总 CSV 对应 `op_index`。目录中有多次导出的同类文件时分别保留，选择单个文件可进一步缩小范围。

`--source hardware` 从 `msprof_*.json` 或 `trace_view.json` 中选取 `Ascend Hardware` 进程的 X 事件，排除同时记录的主机活动与重叠分析轨道。`row` 是从零开始的事件位置，时间线也可能含控制任务。若需要单个 kernel，可结合 `--kernel` 筛选。

SQLite 只读连接 `TASK`、`COMPUTE_TASK_INFO` 与 `STRING_IDS`，只列有计算任务信息的记录。`--source db --table TASK_PMU_INFO` 可读表内原始计数器。文本与 DB 的字段名和单位可能不同。使用已关闭、完成写入的数据库。`row` 在 CSV 中是物理起始行号，在 DB 中是 `globalTaskId`。详见 [msProf CSV 字段](https://github.com/Ascend/msprof/blob/master/docs/en/user_guide/profile_data_file_references.md)和 [DB 表结构](https://github.com/Ascend/msprof/blob/master/docs/en/user_guide/profile_data_file_references_db.md)。

### 比较

`compare` 默认比较单 task duration 的中位数，`--stat` 支持 `min`、`median`、`mean`、`p90`、`max` 和 `sum`。`delta` 为 B−A。负载可比时给出 `delta_pct`，以 A 为分母。任务耗时的 `duration_ratio` 为 A/B，只对正值计算。比较指标时加 `--select`，可参考以下用法。

```bash
python3 "$AP" compare "$A" "$B" --table PipeUtilization --select 'vec_ratio|mte2_ratio'
python3 "$AP" compare "$A" "$B" --kernel '^old$' --candidate-kernel '^new$' --pair
python3 "$AP" compare "$A" "$B" --table PipeUtilization --select 'aic_time' --per-core
```

同一指标在原始单位下做差。百分比字段做差得到百分点。匹配键包含来源表、指标、单位、设备、已知的输入属性和 kernel 名。`--pair` 允许两边各一个 kernel 改名。多项匹配时缩小目录或筛选范围，单边记录标为 `left_only` 或 `right_only`。工具无法从空缺的输入属性恢复 workload，跨运行对比还需要核对设备、输入、频率和计时范围。

`status=matched` 表示键对齐。`comparison` 另行说明已知输入条件。`--per-core` 按角色、block、sub-block 和可用的 launch 索引匹配，跨核映射变化时优先看分布。

| 状态 | 解读 |
|---|---|
| `verified` | 有共同的 workload 标识，或 shape、dtype、layout 一致且没有已知命令差异。设备状态和完整调用范围仍需另行核对 |
| `unverified` | 证据不全、命令参数不同或逐核映射有变化。只给原值和描述性差值。`different_args` 列出去掉自动输出路径后的参数差异索引 |
| `conflict` | 已声明的 workload 标识不同。保留双方原值，省略收益和差值 |
| `not_paired` | 单边记录、字段缺失或没有可对齐的键 |

可在 `collect` 时传入由工程定义的 `--workload ID`。对已有数据，确认了相同负载才用 `compare A B --workload ID`，它无法覆盖已记录的标识冲突。`--pair` 仅放宽 kernel 名匹配。`--by-launch` 适用于需要保留单次 launch 的查询。

## PMU 与逐核观测

```bash
python3 "$AP" metrics "$REPORT" --fields
python3 "$AP" metrics "$REPORT" --table PipeUtilization --select 'aiv_vec_ratio|aiv_mte2_ratio' --per-core
python3 "$AP" metrics "$REPORT" --launch 0 --core 1 --select 'ratio|GB/s' --rows --json
```

默认视图优先展示时长、核配置、流水、缓存和搬运。`--select` 可直接按原名查询，文字诊断和有效零值默认可见。全空组合在排序前过滤，`--include-missing` 可恢复明细。显式选中但全部缺失的字段只列一次。`--rows` 保留原始字符串、来源文件、行号和核标识。每个表单独统计，多个 launch 的逐核样本可用 `--launch` 隔离。只有一行基本信息时才将同一目录的计数器关联到该任务。显式传入独立计数器 CSV 可查看无关联的表。

对混核表，默认 `--group role` 按 AIC、AIV 和未知角色分别统计。`--group sub-block` 继续拆分 vector0、vector1 等。需要显式合并时可用 `--group all`。`--per-core` 保留每条子核，`--role AIC` 或 `--role AIV` 过滤角色，`--sort median` 等按统计值降序。`min_core`、`max_core` 可定位极值，原生 block 编号按实际导出解释。

```bash
python3 "$AP" metrics "$REPORT" --table '^Memory$' --select 'main_memory_datas' --group sub-block
python3 "$AP" metrics "$REPORT" --table PipeUtilization --select 'ai[cv]_time' --per-core --sort median
```

上板还可以用 `--source visual` 单独读取二进制数据，见[原始文件与数据块](raw.md)。

| 问题 | 可查的观测 |
|---|---|
| 慢核集中在哪 | `--table PipeUtilization --select 'ai[cv]_time' --per-core`，按 sub-block 类型比较绝对时差和任务分布 |
| 数据搬运是否限制计算 | 配合观察 MTE 时间、实际字节、带宽、重复读取和计算流水空闲区间。比较峰值时匹配芯片、通路和统计窗口 |
| 流水利用率为何变化 | 将 `PipeUtilization` 的变化与 `Memory`、`L2Cache` 和 `ResourceConflictRatio` 对照。计数器重放可能经过多次执行 |
| 问题来自启动、稳定段还是排空 | 在仿真时间线上找对应时间窗，结合指令、数据依赖和源行判断 |

`fraction` 保留小数比例，`%` 保留百分数，`raw` 表示未确定单位。`n` 对 PMU 表计数的是有效字段观测，可能跨多个 block 与 launch。算术均值不含时长或流量加权。参阅 [msOpProf 各组字段](https://github.com/Ascend/msopprof/blob/master/docs/en/user_guide/msopprof_performance_data.md)。

## 模拟器

```bash
python3 "$AP" metrics "$MODEL" --source summary --select 'kernel_info|overlap|imbalance'
python3 "$AP" metrics "$MODEL" --table utilization --per-core
python3 "$AP" timeline "$TRACE" --core 0 --pipe 'VECTOR|MTE2'
python3 "$AP" timeline "$TRACE" --core 0 --pipe VECTOR --gaps --top 3 --json
python3 "$AP" timeline "$TRACE" --range 2.1:2.4 --events
python3 "$AP" timeline "$TRACE" --range 2.1:2.4 --flows
```

**NPUSim** 的 `summary.json` 和 `.npu-rep` 可独立查模型时钟和流水汇总。`--table utilization`、`--table bubbles`、`--table bubble_detail`、`--table roofline` 分别读取子核活跃区间、空泡汇总、空泡明细和 Roofline 数据。`--fields` 列出可用项。`per_core[i]` 保留导出数组下标，具体核号以报告记录为准。`kernel_total_clocks` 是模拟时钟周期。已知匹配时钟时，微秒数为 `cycles / (GHz × 1000)`。

**Trace** 以一次仿真为范围。msopprof 目录优先聚合图。NPUSim 优先逐核分片，支持 gzip 和合并图。`--core 0` 匹配该核的各子核，`--core 'core0[.]veccore1'` 缩小到一条子核。`--pipe` 匹配实际流水名，`VEC` 和 `FIXP` 统一为 `VECTOR` 和 `FIXPIPE`，RVEC 各子流水保留原名。默认跳过聚合、缓存和空泡等标注轨道，显式选择可查看。

- `timeline` 合并同流水重叠的完整事件。图中 `#`、`+`、`.` 分别表示一个格子内覆盖至少 75%、至少 25%、大于零。同一物理核默认共享时间轴 `axis_start_us` 至 `axis_end_us`。`--align lane` 按子核显示，`--align global` 在同一时间基准下对齐全图。`fraction` 以子核自身 `span_us` 为分母，显式 `--range` 则用指定窗口，`overlap_us` 为与另一条流水的交集长度。
- `--gaps` 返回选中流水在窗口内的前段、内部、尾段空闲区间。`concurrent_us` 按其他流水分别取并集。结合 `--events` 中的 WAIT、SET 和 `--flows` 的关联 ID 查找生产者。并发活动本身不足以确定等待原因。
- `--range` 是半开区间，按 µs 裁剪。`--events` 默认列出正时长区间和同步点，`--include-instant` 展开全部瞬时标记。可用 `--name`、`--source-filter`、`--min-dur` 筛选。`--flows` 列出 s/t/f 端点，`--links` 显示配对状态。详见[阶段与同步](stages.md)。`index` 是原文件中从零开始的事件位置。`--json` 返回时间单位及来源。
- 已识别的 [msopprof 模型事件](https://github.com/Ascend/msopprof/tree/master/csrc/op_profiling/parse/data_visualizer/timeline_visualizer)和 [NPUSim 流水](https://gitcode.com/cann/npu-simulator/blob/master/npusim/prof/src/frontend/tracing/chrome_tracing_default.py)按生产者的 µs 语义读取。未知格式使用 `--time-unit us|ns|ps|ms|cycles`，cycles 另传 `--frequency-ghz`。`displayTimeUnit` 只影响查看器。

### 指令与源码

```bash
python3 "$AP" hotspots "$TRACE" --by pc --top 8
python3 "$AP" hotspots "$TRACE" --by source --source-filter 'add[.]asc:' --top 5
python3 "$AP" hotspots "$TRACE" --from-csv --by instruction
python3 "$AP" source --dump "$MODEL" 0x10d0d088 --json
```

`elapsed_sum_us` 累加指令区间，`union_us` 合并相互重叠的部分。时间区间可能含排队。源码默认按并集排序，`--sort sum` 恢复累计排序，`--expand-unresolved` 展开内联栈和行号 0。`--from-csv` 读取模型 `*_instr_exe.csv` 或 `*_code_exe.csv` 累计值，不应用时间窗。`--source-filter` 从内联链中选择第一个匹配的帧。

PC 请换成本次采集的地址。`--dump` 查找唯一一对 `aicore_binary.o` 和 `pc_start_addr.txt`，也可指定 `--elf FILE --base 0x...`。工具从 PC 减去给定的加载偏移。使用同一构建、带行信息的设备 ELF。优先查找 CANN 的 `llvm-symbolizer`，也支持 `--symbolizer PATH` 或 `--addr2line PATH`。JSON 保留 LLVM 的内联帧和未解析状态。

## Python

从仓库根目录、已安装的包或将仓库加入 `PYTHONPATH` 后调用。

```python
from ascend_profile import Query, discover, read_tasks, read_metrics, read_trace, gaps

report = discover("profiles/pipe")
target = Query(kernel="vector_add", device="0")
for task in read_tasks(report, target):
    print(task.duration_us, task.file, task.row)
for row in read_metrics(report, target, table="PipeUtilization", select="vec_ratio"):
    print(row["core"], row["value"], row["unit"])

trace = read_trace("profiles/model", core="0")
for gap in gaps(trace, pipe="VECTOR", limit=3):
    print(gap["start_us"], gap["end_us"], gap["concurrent_us"])
```

`read_tasks` 和 `read_metrics` 返回迭代器。`read_trace` 对大文件与 gzip 分块解码，选中的区间和 flow 需要驻留内存。`--top` 限制结果行数，`--core` 与 `--range` 可减少保留的事件。只需汇总时可直接操作 `summary.json`。

`--compact` 生成保留结构的 JSON，重复长字符串用 `{"$ref": i}` 替代，值在顶层 `strings[i]`。普通 `--json` 直接提供完整值。`raw_ref` 可传入 `read_raw` 读取原始行或字段。

表格命令在有结果时返回 0，无匹配、无可比项或全部 PC 未解析时返回 1。解析、采集或用法错误返回 2。`--json` 结果包含 `rows`、`warnings` 和 `truncated`，运行错误带 `error`，参数语法错误由命令行解析器写入 stderr。
