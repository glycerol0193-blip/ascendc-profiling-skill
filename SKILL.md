---
name: ascendc-profiling
description: 采集或分析 Ascend C 算子的实机性能、PMU 计数和仿真流水。适用于 msprof、msopprof、msprof op、PyTorch NPU Profiler、CAModel、NPUSim 报告的读取、性能对比、空泡分析和源码热点定位。
---

# AscendC Profiling

`AP` 指向本文件同目录的 `aprof.py`。离线读取只需 Python 3.10+ 标准库，直接输出到终端。已有数据可从任意一条查询开始。

| 想知道什么 | 命令 |
|---|---|
| 目录有哪些报告 | `python3 "$AP" inspect DIR` |
| 哪些 kernel 耗时最多 | `python3 "$AP" tasks DIR --top 8` |
| 某次任务的原始记录 | `python3 "$AP" tasks DIR --kernel REGEX --rows` |
| 有哪些可查指标 | `python3 "$AP" metrics DIR --fields` |
| 流水占比和逐核差异 | `python3 "$AP" metrics DIR --select 'vec_ratio|cube_ratio|mte2_ratio' --per-core` |
| 两份采集的耗时变化 | `python3 "$AP" compare A B` |
| 仿真中一条流水的空闲区间 | `python3 "$AP" timeline TRACE --pipe VECTOR --gaps --top 5` |
| 该区间内有哪些指令 | `python3 "$AP" timeline TRACE --range 2.1:2.4 --events` |
| 热点对应哪段代码 | `python3 "$AP" hotspots TRACE --by source --source-filter 'kernel[.]asc:'` |

`--json` 返回结构化数据，`--all` 取消行数限制。可用 [Python API](reference/analysis.md) 做自定义统计。采集命令和按芯片选择工具见 [采集速查](reference/collection.md)。本机参数可用 `python3 "$AP" probe msopprof --match 'set|replay'` 查询。

## 解读口径

- 区分单个 device task、完整调用与端到端时间。检查任务边界、输入和采集范围后再比较。`--launch-count` 是采集上限，应用重复和计数器重放分开看。
- PMU 占比、仿真区间和实机延迟分别解释。流水可能重叠，空泡内同时出现的活动可用于追查依赖。
- 区分缺失值与实测零值。逐核结论限于观测范围。字段、单位、符号映射见 [分析速查](reference/analysis.md)。
