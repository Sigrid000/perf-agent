param(
  [Parameter(Mandatory = $true)][string]$SessionId,
  [int]$DurationSec = 120,
  [string]$Scene = "in_game",
  [string]$ApkLabel = "current",
  [string]$Machine = "mid",
  [string]$Package = "com.Unity.com.unity.multiplayer.samples.coop",
  [int]$WaitForGameSec = 600
)
$ErrorActionPreference = 'Stop'
$adb = 'D:\AndroidPerfTools\platform-tools\adb.exe'
$projectRoot = Split-Path $PSScriptRoot -Parent
$sessionRoot = Join-Path $projectRoot "data\sessions\$SessionId"
New-Item -ItemType Directory -Force -Path $sessionRoot | Out-Null
$gamePid = (& $adb shell pidof $Package | Out-String).Trim()
if (-not $gamePid) {
  Write-Host "WAITING_FOR_GAME package=$Package timeout=${WaitForGameSec}s"
  $deadline = (Get-Date).AddSeconds($WaitForGameSec)
  while (-not $gamePid -and (Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 3
    $gamePid = (& $adb shell pidof $Package | Out-String).Trim()
  }
}
if (-not $gamePid) { throw "Game never started: $Package" }
Write-Host "pid=$gamePid session=$SessionId duration=${DurationSec}s"
$cfg = (Get-Content (Join-Path $PSScriptRoot '_capture_minions_120.cfg') -Raw) -replace 'duration_ms:\s*\d+', "duration_ms: $($DurationSec * 1000)"
$cfg = $cfg -replace 'size_kb:\s*\d+', "size_kb: $([int]($DurationSec * 4500))"
$cfgPath = Join-Path $env:TEMP "bossroom_capture_$SessionId.cfg"
[IO.File]::WriteAllText($cfgPath, $cfg)
& $adb push $cfgPath /data/local/tmp/bossroom_capture.cfg | Out-Null
& $adb push (Join-Path $PSScriptRoot '_capture_vivo.sh') /data/local/tmp/capture_vivo.sh | Out-Null
& $adb shell 'svc power stayon true' | Out-Null
Write-Host "RECORDING $DurationSec seconds; keep game foreground"
# Keep adb shell alive for the entire capture; do not background this remote script.
& $adb shell "sh /data/local/tmp/capture_vivo.sh $SessionId $DurationSec"
$remoteTrace = "/data/misc/perfetto-traces/$SessionId.perfetto-trace"
$remoteCopy = "/sdcard/Download/$SessionId.perfetto-trace"
& $adb pull $remoteCopy (Join-Path $sessionRoot 'system.perfetto-trace')
& $adb pull "/data/local/tmp/gpuout_${SessionId}.apc" (Join-Path $sessionRoot 'gpuout.apc')
& $adb pull "/data/local/tmp/gpuout_${SessionId}.log" (Join-Path $sessionRoot 'gatord.log')
$trace = Join-Path $sessionRoot 'system.perfetto-trace'
$apc = Join-Path $sessionRoot 'gpuout.apc'
$traceOk = (Test-Path $trace) -and ((Get-Item $trace).Length -gt 1MB)
$apcOk = Test-Path (Join-Path $apc 'counters.xml')
$meta = @"
session_id: $SessionId
apk_label: $ApkLabel
package: $Package
pid: $gamePid
device: vivo V2502DA
gpu: Mali-G1 / mali
machine: $Machine
scene: $Scene
duration_sec: $DurationSec
capture: gatord(Streamline Mali counters)+perfetto(atrace apps package-only)
no_simpleperf: true
no_snapdragon: true
perfetto_trace_bytes: $(if ($traceOk) {(Get-Item $trace).Length} else {0})
gpu_counters: $(if ($apcOk) {'ok'} else {'missing'})
"@
[IO.File]::WriteAllText((Join-Path $sessionRoot 'meta.yaml'), $meta)
if ($apcOk) { python (Join-Path $PSScriptRoot '_summarize_streamline.py') $apc --out (Join-Path $sessionRoot 'streamline_timeline.csv') }
Write-Host "session=$sessionRoot perfetto_ok=$traceOk gpu_counters_ok=$apcOk"
Write-Host CAPTURE_DONE