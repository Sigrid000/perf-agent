#!/system/bin/sh
rm -rf /data/local/tmp/gpuout
mkdir -p /data/local/tmp/gpuout
COUNTERS='ARM_Mali-G1_GPU_ACTIVE,ARM_Mali-G1_EXEC_CORE_ACTIVE,ARM_Mali-G1_SHADER_CORE_ACTIVE,ARM_Mali-G1_FRAG_ACTIVE,ARM_Mali-G1_FRAG_SHADER_THREADS,ARM_Mali-G1_FRAG_WARPS,ARM_Mali-G1_FRAG_QUADS_RAST,ARM_Mali-G1_FRAG_PARTIAL_QUADS_RAST,ARM_Mali-G1_TILER_ACTIVE,ARM_Mali-G1_L2_EXT_READ,ARM_Mali-G1_L2_EXT_WRITE,ARM_Mali-G1_FRAG_PRIMITIVES_OUT,ARM_Mali-G1_FRAG_PTILES,ARM_Mali-clock-0'
/data/local/tmp/gatord --output /data/local/tmp/gpuout -t 8 -L -C "$COUNTERS" -A /system/bin/sleep 8 >/data/local/tmp/gpuout.log 2>&1
echo "exit=$?"
echo '--- files ---'
ls -lR /data/local/tmp/gpuout.apc 2>/dev/null
echo '--- captured mali keys ---'
grep -a -o 'ARM_Mali[^"]*' /data/local/tmp/gpuout.apc/captured.xml 2>/dev/null | sort -u | head -40
echo '--- log warnings ---'
grep -i -E 'warn|error|exceeded|ending' /data/local/tmp/gpuout.log | head -20
echo '--- done ---'
