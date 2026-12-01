param(
  [Parameter(Mandatory = $true)][string]$SessionId,
  [int]$DurationSec = 50,
  [string]$Package = "com.Unity.com.unity.multiplayer.samples.coop",
  [string]$ApkLabel = "baseline",
  [string]$Machine = "mid",
  [string]$Scene = "boss_fight",
  [switch]$RequireSnapdragon
)

# Perfetto + simpleperf same window (doc A4). Snapdragon Profiler is GUI — CSV dropped into snapdragon/.
$ErrorActionPreference = 'Stop'
. D:\AndroidPerfTools\env.ps1

$projectRoot = Split-Path $PSScriptRoot -Parent
$tools = 'D:\AndroidPerfTools'
$adb = Join-Path $tools 'platform-tools\adb.exe'
$sessionRoot = Join-Path $projectRoot "data\sessions\$SessionId"
$mirrorRoot = Join-Path $tools "frame-drop-agent\data\sessions\$SessionId"
$traceDir = Join-Path $tools 'Perfetto\traces'
$spDir = Join-Path $sessionRoot 'simpleperf'
$sdpDir = Join-Path $sessionRoot 'snapdragon'
New-Item -ItemType Directory -Force -Path $sessionRoot, $mirrorRoot, $traceDir, $spDir, $sdpDir | Out-Null

$stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
$gp = (& $adb shell pidof $Package | Out-String).Trim()
if (-not $gp) { throw "Game not running: $Package" }
Write-Host "pid=$gp session=$SessionId duration=${DurationSec}s"

$spDuration = [Math]::Max(5, $DurationSec - 2)
$spCmd = "/data/local/tmp/simpleperf record --app $Package -e cpu-clock -c 250000 --clockid boottime -g --duration $spDuration -o /data/local/tmp/perf_${SessionId}_$stamp.data"

$metaText = @"
session_id: $SessionId
apk_label: $ApkLabel
package: $Package
pid: $gp
machine: $Machine
scene: $Scene
started_local: __STARTED_LOCAL__
duration_sec: $DurationSec
capture: perfetto(atrace_apps package-only)+simpleperf cpu-clock boottime
snapdragon_time_base: auto
simpleperf_cmd: $spCmd
"@

$cfgLocal = Join-Path $projectRoot 'configs\bossroom_capture.cfg'
$cfgText = (Get-Content $cfgLocal -Raw) -replace 'duration_ms:\s*\d+', "duration_ms: $($DurationSec * 1000)"
$cfgRun = Join-Path $env:TEMP "bossroom_capture_$stamp.cfg"
[System.IO.File]::WriteAllText($cfgRun, $cfgText)
& $adb push $cfgRun /sdcard/Download/bossroom_capture.cfg | Out-Null

$remoteTrace = "/data/misc/perfetto-traces/${SessionId}_$stamp.perfetto-trace"
$localTrace = Join-Path $sessionRoot 'system.perfetto-trace'
$remotePerf = "/data/local/tmp/perf_${SessionId}_$stamp.data"
$localPerf = Join-Path $spDir 'perf.data'

& $adb push "$tools\simpleperf\bin\android\arm64\simpleperf" /data/local/tmp/simpleperf | Out-Null
& $adb shell 'chmod a+x /data/local/tmp/simpleperf'
& $adb shell "rm -f $remotePerf $remoteTrace" | Out-Null
& $adb shell 'svc power stayon true' | Out-Null

@"
# Snapdragon Profiler Trace（不要拖 Preset）

设备: 50071ce7 / 23013RK75C
进程: $Package
导出到: $sdpDir

1. File → New Trace
2. 选中游戏进程
3. 只勾 GPU % Busy / Utilization + Read/Write Bandwidth（可加 Clocks）
4. Start Trace，与本脚本同时打 $DurationSec 秒
5. Stop → Export CSV 到本目录
"@ | Set-Content -Encoding UTF8 (Join-Path $sdpDir 'TRACE_README.txt')

# meta 写盘时刻尽量贴近 perfetto 真正开始，缩小 PC 墙钟与手机 BOOTTIME 的对齐误差
$metaText.Replace('__STARTED_LOCAL__', (Get-Date -Format o)) |
  Set-Content -Encoding UTF8 (Join-Path $sessionRoot 'meta.yaml')

Write-Host "=== CAPTURE ${DurationSec}s — keep the game in foreground ==="
$spProc = Start-Process -FilePath $adb -ArgumentList @('shell', $spCmd) -WindowStyle Hidden -PassThru
Start-Sleep -Milliseconds 800
& $adb shell "cat /sdcard/Download/bossroom_capture.cfg | perfetto -c - --txt -o $remoteTrace"

Write-Host '=== pull perfetto ==='
& $adb pull $remoteTrace $localTrace
Copy-Item $localTrace (Join-Path $traceDir "${SessionId}_$stamp.perfetto-trace") -Force
Write-Host "perfetto size=$((Get-Item $localTrace).Length)"

Write-Host '=== wait/pull simpleperf ==='
if (-not $spProc.HasExited) {
  Wait-Process -Id $spProc.Id -Timeout ([Math]::Max(60, $DurationSec + 30)) -ErrorAction SilentlyContinue
}
Start-Sleep 1
$spOk = $false
try { & $adb pull $remotePerf $localPerf } catch { }
if ((Test-Path $localPerf) -and ((Get-Item $localPerf).Length -gt 100KB)) {
  $spOk = $true
  Write-Host "simpleperf OK size=$((Get-Item $localPerf).Length)"
}
else {
  Write-Warning "simpleperf not captured (non-debuggable app / no root on vivo) - Perfetto only"
}

$manifestFiles = @(@{ path = 'system.perfetto-trace'; machine = @{ name = $Machine } })
if ($spOk) {
  $manifestFiles += @{
    path = 'simpleperf/perf.data';
    machine = @{ name = $Machine };
    clocks = @{ sync_to = @{ file = 'system.perfetto-trace'; clock = 'BOOTTIME' }; offset_ns = 0 }
  }
}
$manifest = @{
  file_name = 'perfetto_manifest.json';
  trace_time = @{ clock = 'BOOTTIME' };
  files = $manifestFiles
} | ConvertTo-Json -Depth 6
[System.IO.File]::WriteAllText((Join-Path $sessionRoot 'perfetto_manifest.json'), $manifest)

$snapCsvs = @(Get-ChildItem -Path $sdpDir -Filter *.csv -ErrorAction SilentlyContinue)
if ($snapCsvs.Count -gt 0) {
  Write-Host "Snapdragon CSV: $($snapCsvs.Name -join ', ')"
}
else {
  $msg = "本局没有 Snapdragon CSV：GPU 带宽/Busy/频率将为空，GPU 证据只剩 FsProbe 粒子/SetPass。"
  if ($RequireSnapdragon) {
    Write-Warning "$msg"
    Write-Host "请在 Snapdragon Profiler 里 Stop -> Export CSV 到：$sdpDir"
    Read-Host "导出完成后按回车" | Out-Null
    $snapCsvs = @(Get-ChildItem -Path $sdpDir -Filter *.csv -ErrorAction SilentlyContinue)
    if ($snapCsvs.Count -eq 0) {
      throw "$msg 仍未在 $sdpDir 找到 CSV"
    }
    Write-Host "Snapdragon CSV: $($snapCsvs.Name -join ', ')"
  }
  else {
    Write-Warning "$msg 正式报告请补导 CSV 到 $sdpDir"
  }
}

Copy-Item -Recurse -Force $sessionRoot\* $mirrorRoot
Write-Host "session=$sessionRoot"
Write-Host "mirror=$mirrorRoot"
Write-Host 'CAPTURE_DONE'
