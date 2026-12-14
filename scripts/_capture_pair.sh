#!/system/bin/sh
rm -rf /data/local/tmp/gpuout /data/misc/perfetto-traces/vivo_pair.perfetto-trace /data/local/tmp/perfetto.log /data/local/tmp/capture_pair_outer.log
COUNTERS='ARM_Mali-G1_GPU_ACTIVE,ARM_Mali-G1_EXEC_CORE_ACTIVE,ARM_Mali-G1_SHADER_CORE_ACTIVE,ARM_Mali-G1_FRAG_ACTIVE,ARM_Mali-G1_FRAG_SHADER_THREADS,ARM_Mali-G1_FRAG_WARPS,ARM_Mali-G1_FRAG_QUADS_RAST,ARM_Mali-G1_FRAG_PARTIAL_QUADS_RAST,ARM_Mali-G1_TILER_ACTIVE,ARM_Mali-G1_L2_EXT_READ,ARM_Mali-G1_L2_EXT_WRITE,ARM_Mali-G1_FRAG_PRIMITIVES_OUT,ARM_Mali-G1_FRAG_PTILES,ARM_Mali-clock-0'
nohup /data/local/tmp/gatord --output /data/local/tmp/gpuout -t 120 -L -C "$COUNTERS" -A /system/bin/sleep 120 >/data/local/tmp/gpuout.log 2>&1 &
sleep 1
cat /data/local/tmp/bossroom_capture_120.cfg | perfetto --txt --config - --out /data/misc/perfetto-traces/vivo_pair.perfetto-trace >/data/local/tmp/perfetto.log 2>&1
echo "perfetto_rc=$?"
sleep 6
echo '--- apc ---'
ls -l /data/local/tmp/gpuout.apc/0000000000 2>/dev/null
echo '--- trace ---'
ls -l /data/misc/perfetto-traces/vivo_pair.perfetto-trace 2>/dev/null
echo '--- perfetto.log ---'
tail -8 /data/local/tmp/perfetto.log
echo done
