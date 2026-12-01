# 符号化 perf.data：自动用构建缓存里 build-id 匹配的带符号 libil2cpp，生成带符号 bundle.tar。
# 用法：
#   powershell -ExecutionPolicy Bypass -File scripts\symbolize_perf.ps1 `
#     -PerfData "data\sessions\<session>\simpleperf\perf.data"
#
# 产出：<perf.data 同目录>\perf.bundle.tar（带符号，供 trace_processor 按窗口统计脚本/GC）。
# 依赖：
#   - llvm-symbolizer（Unity 自带 NDK）
#   - 构建缓存 Library\Bee\artifacts\Android\il2cppOutput\build\<arch>\libil2cpp.dbg.so（带符号，build-id 与 APK 一致）
param(
  [Parameter(Mandatory = $true)][string]$PerfData,
  [string]$Out = "",
  [string]$LlvmBin = "D:\unity\edit\6000.0.52f1\Editor\Data\PlaybackEngines\AndroidPlayer\NDK\toolchains\llvm\prebuilt\windows-x86_64\bin",
  [string]$Il2cppSymDir = "",
  [string]$TraceProcessor = "D:\AndroidPerfTools\Perfetto\trace_processor_shell.exe"
)

$ErrorActionPreference = "Stop"
if (-not (Test-Path $PerfData)) { throw "perf.data not found: $PerfData" }
if (-not $Out) { $Out = Join-Path (Split-Path $PerfData) "perf.bundle.tar" }
$env:PATH = "$LlvmBin;$env:PATH"

if (-not $Il2cppSymDir) {
  $base = "D:\BossRoom\BossRoom-v3.0.0\com.unity.multiplayer.samples.coop-main\Library\Bee\artifacts\Android\il2cppOutput\build"
  $arch = Get-ChildItem $base -Directory -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($arch) { $Il2cppSymDir = $arch.FullName }
}
if (-not $Il2cppSymDir -or -not (Test-Path $Il2cppSymDir)) {
  throw "build cache libil2cpp dir not found; pass -Il2cppSymDir pointing at a folder containing libil2cpp.dbg.so"
}

Write-Host "symbolize: $PerfData"
Write-Host "  symbol dir = $Il2cppSymDir"
Write-Host "  output     = $Out"
& $TraceProcessor bundle --symbol-paths $Il2cppSymDir $PerfData $Out
Write-Host ("done, exit=" + $LASTEXITCODE)
