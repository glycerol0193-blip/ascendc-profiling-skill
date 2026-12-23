# 定位与回读原始数据

`AP` 指向仓库的 `aprof.py`。所有读取操作均可在只读目录进行。目录里存在多份报告时，传入单个文件或具体 launch 目录可以缩小范围。

## 看有哪些数据

```bash
python3 "$AP" inspect "$RUN"
python3 "$AP" inspect "$RUN" --files --json
python3 "$AP" inspect "$BIN"
python3 "$AP" inspect "$REP"
```

第一条列出文件类型、数量、字节数、示例、可查询的视图及采集告警。`--files` 另列出全部实际文件，含未识别产物、相对路径和绝对路径。`BIN` 是 `visualize_data.bin`，`REP` 是 `.npu-rep`。直接传 CSV 或数据库文件可查看字段或表结构。查包目录不读取 trace 载荷。`raw FILE` 省略选择器也只展示索引。

采集目录和包中经常包含同一份导出的不同表示。`inspect` 分别列出标准图、合并图、smart pipe、内嵌 TRACE 和包内成员。默认离线视图优先展开的数据。需要检查某份副本时，直接指定其文件路径。

## msopprof 的可视化文件

```bash
python3 "$AP" metrics "$BIN" --fields
python3 "$AP" metrics "$BIN" --table Occupancy --select 'cycles|throughput' --per-core --sort max
python3 "$AP" metrics "$BIN" --table Roofline --select 'point'
python3 "$AP" metrics "$BIN" --table MemoryDetail --select 'throughput|active rate'
python3 "$AP" hotspots "$BIN" --by source --source-filter 'kernel[.]cpp:' --json
python3 "$AP" hotspots "$BIN" --by pc --metric 'Instructions Executed'
```

| 原生块 | 查询方式 |
|---|---|
| `OP_BASIC_INFO` | `--table BasicInfo`，含名称、分块和各核时长 |
| `COMPUTE_LOAD_FIGURE` / `COMPUTE_LOAD_TABLE` | `--table ComputeLoad` / `--table ComputeTable`，`native:N` 表示保留工具的单位编码 |
| `STORAGE_ACCESS_TABLE` / `STORAGE_ACCESS_HEAT_MAP` | `--table MemoryDetail` / `--table MemoryMap` |
| `OCCUPANCY_MAP` | `--table Occupancy`，包含工具的原始建议、cycles 和子核数据 |
| `ROOF_LINE` / `CACHELINE_HEAT_MAP` | `--table Roofline` / `--table Cacheline` |
| `FILE_API` / `INSTR_API` | `hotspots --by source` / `hotspots --by pc`。`--metric` 取块内实际字段 |
| `TRACE` | 对仿真文件用 `timeline "$BIN"`。目录中存在独立图时优先独立图 |
| `CODE` | 按需读取某个源码块，`inspect "$BIN" --files` 可查该块记录的路径 |

同时存在 CSV 和可视化文件时，`metrics DIR` 默认使用 CSV。指定 `--source visual`、`--table` 或直接传文件可读取可视化指标。MemoryMap、Cacheline 适合显式选表。`hotspots DIR --from-visual` 强制走原生计数器。`ALL` 是聚合范围，无法还原逐核计数。只对已记录的字段排序，负值哨兵可在原始记录中查看。遇到无效长度、填充或版本，索引报告出错偏移和之前已验证的部分。

参考 [msopprof 块类型](https://github.com/Ascend/msopprof/blob/master/csrc/op_profiling/common/visualize.h)和[写入布局](https://github.com/Ascend/msopprof/blob/master/csrc/op_profiling/common/visualize.cpp)。当前读取器适用于已验证的 12 字节公共头和带 4096 字节路径区的 CODE 块。`block_index` 在同一类型内从零开始，重复块需明确指定。`CODE` 可能包含项目源码，仅按显式请求读取，内嵌路径按记录文本处理。

## 读取一条记录

```bash
python3 "$AP" raw "$BIN" --block FILE_API --pointer /Files/0/Lines/0
python3 "$AP" raw "$BIN" --block ROOF_LINE --pointer /multiple_rooflines/0
python3 "$AP" raw "$REP" --member summary.json --pointer /kernel_info
python3 "$AP" raw "$REP" --member KernelInfo.csv --key KernelInfoAttr=frequency_ghz
python3 "$AP" raw "$CSV" --row 2 --column 'Task Duration(us)'
python3 "$AP" raw "$DB" --table TASK --key globalTaskId=0
python3 "$AP" raw "$TRACE" --event 0 --json
```

按实际块、行和键替换参数。CSV 和文本的物理行从 1 开始，CSV 记录从首行计，包括表头、空行和跨行单元格。`--event` 取 trace 中从零开始的原事件序号，可结合 `--pointer /args`。`--key` 可重复，组合需唯一。JSON Pointer 对键中的 `~`、`/` 分别使用 `~0`、`~1`。省略指针且已明确选中块或成员时，可能得到整块文本。

```python
from ascend_profile import blocks, inspect_report, open_binary, read_metrics, read_raw

inventory = inspect_report("profiles/pipe", files=True)
for item in inventory["artifacts"]:
    if item["kind"] == "visual":
        path = item["path"]
        print([(b.kind, b.size) for b in blocks(path) if b.kind != "CODE"])
        for measurement in read_metrics(path, table="Occupancy", select="cycles"):
            print(measurement["core"], read_raw(measurement["raw_ref"]))
            with open_binary(measurement["raw_ref"]) as section:
                print(section.read(32))
            break
```

`raw_ref` 绑定原文件和原始位置。容器引用另存块标识或成员名及字节边界。重新打开时核对头和偏移。`open_binary` 只按文件或选中块的边界提供流，`read_raw` 继续解析字段。相对路径按生成结果时的工作目录解释。SQLite 指标可能来自多表连接，原始定位保留任务或计数器的键，归一化后的时长由任务起止时间计算。

聚合行的 `files`、分组字段和结果顶层 `query` 说明统计范围。使用 `--rows` 可重放原始观测。`min_ref`、`max_ref` 是极值示例，单条观测可直接使用 `raw_ref`。中位数等统计量可能对应多行。
