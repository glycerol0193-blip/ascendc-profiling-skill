# 融合算子的阶段和同步

同一份 trace 可按时间、PC、源码和已有标记切片。保留原始调用、输入和设备信息，便于区分实机观测与缩小负载的模拟实验。

## 从空闲区间查到生产者

```bash
python3 "$AP" timeline "$TRACE" --core 0 --align core --pipe 'CUBE|VECTOR|FIXPIPE'
python3 "$AP" timeline "$TRACE" --core 0 --pipe CUBE --gaps --phase internal --top 5
python3 "$AP" timeline "$TRACE" --range 5.8:8.0 --events --name 'WAIT|SET'
python3 "$AP" timeline "$TRACE" --range 5.8:8.0 --links --json
python3 "$AP" hotspots "$TRACE" --by source --source-filter 'sync|epilogue' --sort union
```

窗口按实际图上的微秒值替换。`sibling_overlap_us` 是同一物理核内不同子核所选流水之间的交集。`sibling_us` 是空泡内其他子核的并发区间长度。各通路可相互重叠。`wait_count` 表示同一子核这个窗口里出现的等待区间与等待点，分项为 `interval_wait_count` 和 `instant_wait_count`。直接依赖还需核对事件 ID、生产与消费位置，以及队列反压。仅凭同时出现不能确定因果。

## NPUSim 的同步证据

```bash
python3 "$AP" timeline "$TRACE" --core 0 --sync
python3 "$AP" timeline "$TRACE" --core 0 --events --name 'WAIT_FLAG' --json
python3 "$AP" timeline "$TRACE" --core 0 --flows --name 'awaiting'
python3 "$AP" timeline "$RUN" --smart --core 0
python3 "$AP" dependencies "$RUN" --core 0 --verify-trace
python3 "$AP" dependencies "$REP" --source packed --name 'INTRA_BLOCK' --json
```

- `--sync` 分列区间、瞬时指令、dispatch 和其他标记。`wait_known` 是带 `wait_time` 的指令数，`wait_positive` 只计正值。缺字段、零和正值分开。dispatch 和执行轨可能对应同一条指令。瞬时事件即使带 `dur` 也不计入流水活跃区间。
- `--flows` 显示窗口内 s/t/f 端点，`--links` 在裁剪前配对，保留跨窗对端、缺失、歧义和仅观测到后续步骤的 `step_only` 链。`marker_span_us` 仅表示端点间隔。合并图可能改变 ID，验证时优先同一次记录的逐核图。
- `dependencies` 从 `PipeDependency` 出发，使用同源 `ExecInstrId` 查 `ExecutedInstructions` 与 `DispatchTime`。默认优先 recording DB，`--source packed` 使用 `.npu-rep` 表。`--event-id` 选择原生 EventId。过滤单个端点时保留可用的另一端。
- `--verify-trace` 适用于单个记录与其配套图。单独传 DB 时在该选项后给出 trace 路径。核对 flow ID、名称、核、PC 和时间，容差为半个源时钟周期。`args.instr_id` 和 DB 中的完整指令 ID 可能属于不同编号空间。保留 `trace_status` 和已验证的原始引用。
- `instruction_ticks` 是该指令自身的起止差，`dispatch_to_execution_ticks` 是执行开始与提交时刻之差，`marker_delta_ticks` 是两个事件的标记间隔。三者各有含义。只有报告给出可用主频时才换算时间。
- `inspect` 单列同步与数据竞争检测器的报告数、类别和示例位置。工具告警需要结合程序的同步协议核查。同一记录多次导出的诊断各自展示。

## 需要新打点时

下表记录 CANN 9.3.0-beta.2 上的验证范围。优先使用已有标记。加入探针后保持对照构建，留意指令调度、同步、缓存和记录开销。

| 目的 | 接口及验证范围 |
|---|---|
| 在设备端选择 PMU 关注区间 | 将 `AscendC::MetricsProfStart()` 和 `AscendC::MetricsProfStop()` 放在目标段两侧。910B3 已验证插桩后能执行并用 `msopprof --aic-metrics=PipeUtilization` 采集。计数范围要结合实际产物核实 |
| 在模拟图中标出一段程序 | `TRACE_START(7)` 和 `TRACE_STOP(7)`，编译传 `-DASCENDC_TRACE_ON`。已在 910B3 模拟器观察到 `USERMARK` 轨的 `Mark 0x7` |
| 设备时间戳 | `__asc_aicore::asc_time_stamp(7)`，`-DASCENDC_TIME_STAMP_ON`。在 dav-2201 做过编译验证，输出缓冲与读取方式依工程而定 |
| 按流水打点 | `AscendC::MarkStamp<PIPE_V>(7)` 已在 dav-3510 做过编译验证。支持的 pipe 和型号查当前安装头文件 |
| 查询流水队列余量 | `asc/include/c_api/experimental/asc_get_pipe_idle_slot_count.h` 列出实验接口，具体可用性按目标架构核实 |

```bash
python3 "$AP" timeline "$TRACE" --events --name '^Mark'
python3 "$AP" timeline "$TRACE" --mark '^Mark 0x7$' --pad-us 0.05 --events
python3 "$AP" hotspots "$TRACE" --mark '^Mark 0x7$' --pad-us 0.05 --by pc
```

`--mark` 在选中的核里匹配唯一的 USERMARK 区间。重复时可缩小 `--core` 或改用 `--range`。实测单个向量加法的标记结束后，异步 VADD 才开始执行。`--pad-us` 在两端各增加指定的观察范围，方便检查后一段流水。

本机可查 `$ASCEND_HOME_PATH/asc/include/basic_api/kernel_prof_trace_intf.h`、`asc/impl/basic_api/kernel_prof_trace.h` 和 `asc/include/utils/debug/asc_time.h`。另见 [MetricsProfStart](https://www.hiascend.com/document/detail/en/CANNCommunityEdition/910/API/ascendcopapi/docs/en/api/SIMD-API/basic_api/debug_interface/performance_stats/MetricsProfStart.md)、[NPUSim 流水生成逻辑](https://gitcode.com/cann/npu-simulator/blob/master/npusim/prof/src/frontend/tracing/chrome_tracing_default.py)。
