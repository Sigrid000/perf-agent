#!/system/bin/sh
# vivo V2502DA / Mali-G1: gatord(Streamline counters) + perfetto in ONE foreground shell.
# No simpleperf (app not debuggable, no root), no Snapdragon Profiler (Mali GPU).
# Must be invoked as a foreground `adb shell` command: children die as soon as the adb shell exits,
# so the local driver keeps this call alive for the whole capture window.
SESSION="$1"
DUR="${2:-120}"
OUT="/data/local/tmp/gpuout_${SESSION}"
TRACE="/data/misc/perfetto-traces/${SESSION}.perfetto-trace"
rm -rf "$OUT"
rm -f "$TRACE"
# perfetto runs in a SELinux domain that cannot write /data/local/tmp: config goes via stdin,
# output must stay under /data/misc/perfetto-traces.
# Mali-G1 无硬件 Utilization 计数器；补 EXEC_CORE_ACTIVE + fragment 系列做 Busy 估算与 overdraw。
COUNTERS='ARM_Mali-G1_GPU_ACTIVE,ARM_Mali-G1_EXEC_CORE_ACTIVE,ARM_Mali-G1_SHADER_CORE_ACTIVE,ARM_Mali-G1_FRAG_ACTIVE,ARM_Mali-G1_FRAG_SHADER_THREADS,ARM_Mali-G1_FRAG_WARPS,ARM_Mali-G1_FRAG_QUADS_RAST,ARM_Mali-G1_FRAG_PARTIAL_QUADS_RAST,ARM_Mali-G1_TILER_ACTIVE,ARM_Mali-G1_L2_EXT_READ,ARM_Mali-G1_L2_EXT_WRITE,ARM_Mali-G1_FRAG_PRIMITIVES_OUT,ARM_Mali-G1_FRAG_PTILES,ARM_Mali-clock-0'
/data/local/tmp/gatord --output "$OUT" -t "$DUR" -L -C "$COUNTERS" -A /system/bin/sleep "$DUR" >"/data/local/tmp/gpuout_${SESSION}.log" 2>&1 &
GATOR=$!
sleep 1
cat /data/local/tmp/bossroom_capture.cfg | perfetto --txt --config - --out "$TRACE" 2>&1
echo "perfetto_rc=$?"
wait $GATOR
echo "gatord_rc=$?"
# Snapshot immediately: traces under /data/misc/perfetto-traces get truncated by the OS after capture.
cp "$TRACE" "/sdcard/Download/${SESSION}.perfetto-trace"
sync
echo '--- apc ---'
ls -l "$OUT.apc/" 2>/dev/null
echo '--- trace ---'
ls -l "$TRACE" "/sdcard/Download/${SESSION}.perfetto-trace" 2>/dev/null
echo CAPTURE_DONE
