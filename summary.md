# 会话续接摘要（perf-agent-mvp）

## 目标
用 perf-agent 分析游戏（Unity Boss Room, 包名 com.Unity.com.unity.multiplayer.samples.coop）掉帧。最终要求：current（overdraw 256 层）与 baseline（原版 stock 包）各录 3 局，**三件套（gatord GPU / simpleperf CPU / perfetto 帧）都采集成功且时间对齐**，然后 6 局一起喂程序做"无预设"分析。

## 关键结论（已用数据验证）
- **simpleperf 对齐**：设备内核拒绝 `--clockid boottime`（EINVAL，perf.data=0 字节）。改用 simpleperf 默认 **CLOCK_MONOTONIC**，再用 perfetto trace 的 `clock_snapshot` 表算 `BOOTTIME−MONOTONIC` 偏移（中位数）换算到 BOOTTIME。原理：clock_snapshot 是 perfetto 录制时自动写入的"同一瞬间多时钟读数"，两两相减得恒定偏移。
- **GPU 对齐**：Streamline CSV 时间列是采集相对秒（Index (s) 0~15s），无绝对时钟。采集开始时读 `/proc/uptime`（开机秒，与 BOOTTIME 同基准）作锚点存入 meta `gpu_start_boottime_s`；reduce 把 CSV 每行 `锚点 + t` 映射到 BOOTTIME，构造 CounterSample，调 `snapdragon.py` 的 `aggregate_window`（时间加权窗口聚合）到帧区间。此方法已与项目文档第3步/snapdragon 路径统一。

## 代码改动（本次）
1. `scripts/device_capture_full.sh`：回退 `--clockid boottime`（simpleperf 行现为 `-g -f 1000` 默认单调）；gatord 前新增 `cat /proc/uptime > /data/local/tmp/gpu_start_${SESSION}.bt`。
2. `scripts/capture_vivo_3runs.ps1`：perf.data 优先从 `/data/local/tmp` 拉（兜底 /sdcard）；清理只删大 trace、不删 perf；拉 `gpu_start_$session.bt` 并在 meta 写 `gpu_start_boottime_s`；meta 增加 simpleperf_cmd。
3. `src/perf_agent/ingest/simpleperf.py`：clockid 检测默认 "monotonic"（显式识别 boottime/monotonic）。
4. `src/perf_agent/ingest/streamline.py`：`parse_streamline_csv` 现返回 `series`（metric→[[t_s,val],...]）与 `time_col`。
5. `src/perf_agent/ingest/reduce.py`：Streamline 分支用 `gpu_start_boottime_s`（兜底 capture_start_boottime_ns）映射 BOOTTIME + `aggregate_window` 窗口化，覆盖 gpu_freq_min/busy/read_bw，并加 note。

## 数据集
- baseline（stock，dc~231–256，无掉帧）：`vivo_baseline_r1_20261129_015641`、`r2_015044`、`r3_015141`。旧 `r1_014940` 不完整（apc 只有 events.xml、无 trace）已弃用。
- current（overdraw 256）：`vivo_current_r1_20261129_012345`、`r2_012543`、`r3_012651`。

## 最新一次 6 局运行结果（控制台）
- baseline r3：p95=10.67ms，49.7% 超预算，dc=231，GPU freq_avg=259MHz（无掉帧）
- current r1：p95=21.22ms，dc=531，freq_avg=1469MHz
- current r2：p95=21.08ms，dc=513，freq_avg=1240MHz
- current r3：p95=20.69ms，dc=455，freq_avg=884MHz
→ current p95 ≈ baseline 2 倍、dc ≈ 2 倍、GPU 频率 3–6 倍：**GPU-bound 掉帧**。

## 待解决问题（用户说"不大对"）
1. **质量门槛误报**：reduce.py 的 `_simpleperf_quality` 对 clockid=monotonic 仍警告"不是 boottime，跨源会对不齐"，但上面已显示"MONOTONIC 已换算 BOOTTIME"，自相矛盾。应让门槛接受"monotonic 经换算"。
2. **baseline r1(015641)/r2(015044) 未出现在控制台输出**（只有 r3），需确认是否被处理或报错（可能 run_session 在某条 trace 上失败跳过，或用户粘贴被截断）。

## 环境/命令
- 运行：`python scripts/run_session.py <sessions...> --trace-processor "D:/AndroidPerfTools/Perfetto/trace_processor_shell.exe" --budget-ms 8.33 --output outputs\xxx.md`
- 工具通道不稳定：Shell/Read/Grep 时常被误路由到 ReadLints；Glob 较可靠；adb 可用。
- baseline APK：`D:\BossRoom\Builds\Android\BossRoom-Android.apk`（stock、profileable、不读 perf_overdraw.cfg）。
- current 用 `perf_overdraw.cfg`（layers=256）放于 `/sdcard/Android/data/com.Unity.../files/`。

## 下一步
1. 修 `_simpleperf_quality`：monotonic 经 clock_snapshot 换算后视为已对齐，不再误报。
2. 确认 baseline r1/r2 为何没进输出（重跑或查错），确保 6 局都参与配对。
3. 出"无预设"的 baseline↔current 对比报告：可用性、p95/超预算、GPU 频率/active cycles、simpleperf 热点差异。
