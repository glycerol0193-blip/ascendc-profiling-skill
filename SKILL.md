---
name: ascendc-profiling
description: 采集或分析 Ascend C 算子的实机耗时、PMU、混核负载、仿真流水和源码热点。支持 msprof、msopprof、msprof op、PyTorch NPU Profiler、CAModel 和 NPUSim 的原始数据与性能对比。
---

# AscendC Profiling

`AP` 指向本文件旁的 `aprof.py`。离线查询只需 Python 3.10+ 标准库，能直接读取原生报告。从当前问题选择任一入口即可。

| 想知道什么 | 命令 |
|---|---|
| 有哪些报告和数据块 | `python3 "$AP" inspect PATH` |
| 查看包内原始值 | `python3 "$AP" raw FILE --member summary.json --pointer /kernel_info` |
| 耗时最高的 kernel | `python3 "$AP" tasks DIR --top 8` |
| 可用指标 | `python3 "$AP" metrics DIR --fields` |
| 最慢的 Cube 或 Vector 核 | `python3 "$AP" metrics DIR --table PipeUtilization --select 'ai[cv]_time' --per-core --sort median` |
| 两次采集的差异 | `python3 "$AP" compare A B` |
| 上板源码计数 | `python3 "$AP" hotspots visualize_data.bin --by source` |
| 同核 Cube / Vector 时序 | `python3 "$AP" timeline TRACE --core 0 --align core` |
| 指定时间窗内的等待 | `python3 "$AP" timeline TRACE --range 2.1:2.4 --events --name WAIT` |
| NPUSim 依赖端点 | `python3 "$AP" dependencies REPORT --core 0 --verify-trace` |

`inspect DIR --files` 列原始路径，`--json` 保留完整字段，`--compact` 去重长字符串，`--all` 取消行数限制。`raw_ref` 可交给 `read_raw` 回查。[原始数据](reference/raw.md) · [统计与 Python API](reference/analysis.md) · [采集参数](reference/collection.md) · [阶段与打点](reference/stages.md)

实机 task、完整调用、PMU 重放和仿真区间各有范围。`matched` 表示键匹配，`comparison` 说明负载是否可比。同步点、dispatch 和 flow 可能描述同一条指令，流水重叠与等待因果要分开看。
