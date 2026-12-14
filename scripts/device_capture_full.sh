#!/system/bin/sh
# One foreground shell: gatord(Mali GPU counters) + simpleperf(CPU call stacks, no root via --app) + perfetto(trace).
# Invoked by capture_vivo_3runs.ps1 as:  sh /data/local/tmp/device_capture_full.sh <SESSION> <DUR>
#
# Mali-G1 注意：硬件侧没有独立的 "GPU Utilization/Busy%" 计数器；Busy% 只能由
# GPU_ACTIVE / (时长×频率) 估算。本列表补 EXEC_CORE_ACTIVE + fragment 系列，
# 让 overdraw/填充可判，并让估算 Busy 更稳。
SESSION="$1"
DUR="${2:-30}"
PKG="com.Unity.com.unity.multiplayer.samples.coop"
OUT="/data/local/tmp/gpuout_${SESSION}"
TRACE="/data/misc/perfetto-traces/${SESSION}.perfetto-trace"
PERF="/data/local/tmp/perf_${SESSION}.data"
SP=/system/bin/simpleperf
[ -x "$SP" ] || SP=/data/local/tmp/simpleperf

rm -rf "$OUT"; rm -f "$TRACE" "$PERF"

# P0 GPU 时间 / 着色 / 总线（原有）+ P0 片段/overdraw（新增）+ EXEC 活跃度
# 若个别计数器不被本机 gatord 接受，gatord 会跳过或写 log，不影响其余源。
COUNTERS='ARM_Mali-G1_GPU_ACTIVE,ARM_Mali-G1_EXEC_CORE_ACTIVE,ARM_Mali-G1_SHADER_CORE_ACTIVE,ARM_Mali-G1_FRAG_ACTIVE,ARM_Mali-G1_FRAG_SHADER_THREADS,ARM_Mali-G1_FRAG_WARPS,ARM_Mali-G1_FRAG_QUADS_RAST,ARM_Mali-G1_FRAG_PARTIAL_QUADS_RAST,ARM_Mali-G1_TILER_ACTIVE,ARM_Mali-G1_L2_EXT_READ,ARM_Mali-G1_L2_EXT_WRITE,ARM_Mali-G1_FRAG_PRIMITIVES_OUT,ARM_Mali-G1_FRAG_PTILES,ARM_Mali-clock-0'

# GPU counters (gatord)
# BOOTTIME anchor (seconds since boot) right before gatord starts, so the capture-relative
# Streamline CSV can be mapped onto Perfetto's BOOTTIME axis for frame-window alignment.
cat /proc/uptime > "/data/local/tmp/gpu_start_${SESSION}.bt"
/data/local/tmp/gatord --output "$OUT" -t "$DUR" -L -C "$COUNTERS" -A /system/bin/sleep "$DUR" >"/data/local/tmp/gpuout_${SESSION}.log" 2>&1 &
GATOR=$!

# CPU call stacks (simpleperf attaches to the running app; profileable shell=true => no root)
# Re-arm perf right before simpleperf: security.perf_harden can flip back to 1 once gatord/perfetto start.
setprop security.perf_harden 0 2>/dev/null
sleep 0.3
"$SP" record --app "$PKG" -g -f 1000 --duration "$DUR" -o "$PERF" >"/data/local/tmp/perf_${SESSION}.log" 2>&1 &
SPERF=$!

sleep 1
# Frame/sched trace (perfetto) in foreground; cfg duration already matches DUR
cat /data/local/tmp/bossroom_capture.cfg | perfetto --txt --config - --out "$TRACE" 2>&1
echo "perfetto_rc=$?"
wait $GATOR;   echo "gatord_rc=$?"
wait $SPERF;   echo "simpleperf_rc=$?"

# Safe copies (traces under /data/misc get truncated after capture)
cp "$TRACE" "/sdcard/Download/${SESSION}.perfetto-trace" 2>/dev/null
cp "$PERF"  "/sdcard/Download/perf_${SESSION}.data" 2>/dev/null
sync
echo '--- apc ---';  ls -l "$OUT.apc/" 2>/dev/null
echo '--- trace ---'; ls -l "$TRACE" 2>/dev/null
echo '--- perf ---';  ls -l "$PERF" 2>/dev/null
echo '--- perf.log tail ---'; tail -5 "/data/local/tmp/perf_${SESSION}.log" 2>/dev/null
echo '--- gatord.log counters hint ---'
grep -E -i 'counter|util|frag|exec|error|fail|denied' "/data/local/tmp/gpuout_${SESSION}.log" 2>/dev/null | head -20
echo CAPTURE_DONE
