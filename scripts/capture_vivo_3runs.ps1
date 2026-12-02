# Capture N "stress" runs on vivo V2502DA (Mali-G1) with THREE sources at once:
#   gatord  -> GPU hardware counters (.apc -> streamline_timeline.csv)
#   simpleperf -> CPU call stacks (no root, via profileable --app) -> simpleperf/perf.data
#   perfetto -> frame/sched trace -> system.perfetto-trace
# Each run lands in its own dir data\sessions\<Label>_r<k>_<stamp>\ (never overwrites others).
#
# Usage (game must be in a heavy combat segment when a run starts):
#   powershell -ExecutionPolicy Bypass -File scripts\capture_vivo_3runs.ps1 `
#       -Label vivo_stress -ApkLabel current -Scene boss_ult -BudgetMs 8.33 -DurationSec 30 -Runs 3
param(
  [int]$Runs = 3,
  [int]$StartRun = 1,
  [int]$DurationSec = 30,
  [string]$Label = 'vivo_stress',
  [string]$ApkLabel = 'current',
  [string]$Scene = 'boss_ult',
  [double]$BudgetMs = 8.33,
  [int]$CooldownSec = 45,
  [string]$StreamlineCli = 'C:\Program Files\ARM\Arm Performance Studio 2026.6\streamline\Streamline-cli.exe',
  [switch]$Auto
)
# NOTE: keep 'Continue' — adb writes routine progress to stderr; 'Stop' would kill the run mid-pull.
$ErrorActionPreference = 'Continue'
$adb = 'D:\AndroidPerfTools\platform-tools\adb.exe'
$projectRoot = 'D:\perf-agent-mvp'
$pkg = 'com.Unity.com.unity.multiplayer.samples.coop'

# Push the device-side 3-in-1 capture script and a perfetto cfg whose duration matches DurationSec.
# Push the device-side 3-in-1 capture script AND normalize to LF.
# Windows CRLF breaks the Android shell: a trailing '\r' corrupts redirections/
# sleep/wait (e.g. "2>&$'1\r'", "sleep: Unknown suffix", "wait: ... process id").
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$shSrc = [IO.File]::ReadAllText((Join-Path $projectRoot 'scripts\device_capture_full.sh'))
$tmpSh = Join-Path $env:TEMP 'device_capture_full.lf.sh'
[IO.File]::WriteAllText($tmpSh, ($shSrc -replace "`r`n", "`n"), $utf8NoBom)
& $adb push $tmpSh /data/local/tmp/device_capture_full.sh 2>$null | Out-Null

# Perfetto cfg whose duration matches DurationSec; also normalize to LF.
$cfg = [IO.File]::ReadAllText((Join-Path $projectRoot 'configs\bossroom_capture.cfg')) -replace "`r`n", "`n"
$cfg = $cfg -replace 'duration_ms:\s*\d+', "duration_ms: $($DurationSec * 1000)"
$tmpCfg = Join-Path $env:TEMP "bossroom_capture_$($DurationSec)s.cfg"
[IO.File]::WriteAllText($tmpCfg, $cfg, $utf8NoBom)
& $adb push $tmpCfg /data/local/tmp/bossroom_capture.cfg 2>$null | Out-Null

# Preflight: the device-side script assumes gatord + simpleperf already exist on device.
# (!) 127 in a run usually means these binaries were never pushed.
$have = ((& $adb shell "ls /system/bin/simpleperf /data/local/tmp/simpleperf /data/local/tmp/gatord 2>/dev/null") -join "`n")
if ($have -notmatch 'gatord')     { Write-Warning "device missing /data/local/tmp/gatord — push it or gatord_rc will be 127" }
if ($have -notmatch 'simpleperf') { Write-Warning "device missing simpleperf (/system/bin or /data/local/tmp) — simpleperf_rc will be 127" }

$targetFps = [math]::Round(1000.0 / $BudgetMs, 1)
Write-Host ("BudgetMs={0} (~{1} fps target). Stress scene='{2}', {3}s x {4} runs." -f $BudgetMs, $targetFps, $Scene, $DurationSec, $Runs)

for ($r = $StartRun; $r -lt ($StartRun + $Runs); $r++) {
  $session = "{0}_r{1}_{2}" -f $Label, $r, (Get-Date -Format 'yyyyMMdd_HHmmss')
  Write-Host ("===== RUN {0}  session={1}  dur={2}s  budget={3}ms =====" -f $r, $session, $DurationSec, $BudgetMs)
  if (-not $Auto) {
    Read-Host ("游戏进入 Boss 放大招/粒子爆发段并保持前台，准备好按回车开始第 {0} 局" -f $r) | Out-Null
  }

  # Clear strays from a previous run so traced service + GPU + perf_event are free.
  & $adb shell "killall gatord 2>/dev/null; killall perfetto 2>/dev/null; killall simpleperf 2>/dev/null; true" | Out-Null
  # Allow simpleperf to open perf_event (otherwise: "failed to set security.perf_harden to 0").
  & $adb shell "setprop security.perf_harden 0" 2>$null | Out-Null
  $ph = ((& $adb shell "getprop security.perf_harden") -join '').Trim()
  if ($ph -ne '0') { Write-Warning ("security.perf_harden='" + $ph + "' (want 0); simpleperf will likely fail") }
  Start-Sleep -Milliseconds 500

  # Foreground 3-in-1 capture (gatord + simpleperf + perfetto); prints CAPTURE_DONE when finished.
  & $adb shell "sh /data/local/tmp/device_capture_full.sh $session $DurationSec"

  $dest = Join-Path $projectRoot "data\sessions\$session"
  $spDir = Join-Path $dest 'simpleperf'
  New-Item -ItemType Directory -Force $dest  | Out-Null
  New-Item -ItemType Directory -Force $spDir | Out-Null

  & $adb pull "/data/local/tmp/gpuout_$session.apc" (Join-Path $dest 'gpuout.apc') 2>$null
  & $adb pull "/data/local/tmp/gpu_start_$session.bt" (Join-Path $dest 'gpu_start_boottime.txt') 2>$null
  & $adb pull "/sdcard/Download/$session.perfetto-trace" (Join-Path $dest 'system.perfetto-trace') 2>$null
  if (-not (Test-Path (Join-Path $dest 'system.perfetto-trace'))) {
    & $adb pull "/data/misc/perfetto-traces/$session.perfetto-trace" (Join-Path $dest 'system.perfetto-trace') 2>$null
  }
  # simpleperf data: pull the original under /data/local/tmp first (more reliable than the
  # /sdcard copy), then fall back to the /sdcard copy if needed.
  & $adb pull "/data/local/tmp/perf_$session.data" (Join-Path $spDir 'perf.data') 2>$null
  if (-not (Test-Path (Join-Path $spDir 'perf.data'))) {
    & $adb pull "/sdcard/Download/perf_$session.data" (Join-Path $spDir 'perf.data') 2>$null
  }

  # Free device /data space by deleting ONLY the large perfetto traces, and only after they are
  # confirmed on PC. Never auto-delete perf.data here (it is small; deleting it risks losing data).
  if ((Test-Path (Join-Path $dest 'system.perfetto-trace')) -and ((Get-Item (Join-Path $dest 'system.perfetto-trace')).Length -gt 100000)) {
    & $adb shell "rm -f '/sdcard/Download/$session.perfetto-trace' '/data/misc/perfetto-traces/$session.perfetto-trace'" 2>$null | Out-Null
  }

  # GPU BOOTTIME anchor (seconds since boot, from /proc/uptime just before gatord started).
  $gpuStartS = ''
  $btFile = Join-Path $dest 'gpu_start_boottime.txt'
  if (Test-Path $btFile) {
    $btParts = ((Get-Content $btFile -Raw).Trim() -split '\s+')
    if ($btParts.Count -ge 1 -and $btParts[0] -match '^[0-9.]+$') { $gpuStartS = $btParts[0] }
  }

  $meta = @"
session_id: $session
apk_label: $ApkLabel
package: $pkg
device: vivo V2502DA
gpu: Mali-G1
machine: mid
scene: $Scene
run: $r
duration_sec: $DurationSec
frame_budget_ms: $BudgetMs
target_fps: $targetFps
stress: true
gpu_start_boottime_s: $gpuStartS
capture: gatord(Mali)+simpleperf(--app -g -f1000)+perfetto
"@
  [IO.File]::WriteAllText((Join-Path $dest 'meta.yaml'), $meta)

  # Best-effort: export Mali counters to streamline_timeline.csv inside the session dir.
  if ((Test-Path $StreamlineCli) -and (Test-Path (Join-Path $dest 'gpuout.apc'))) {
    & $StreamlineCli -report (Join-Path $dest 'gpuout.apc') -timeline -format csv -output $dest 2>$null | Out-Null
    $tl = Join-Path $dest 'timeline.csv'
    if (Test-Path $tl) { Move-Item $tl (Join-Path $dest 'streamline_timeline.csv') -Force }
  }

  $traceLen = if (Test-Path (Join-Path $dest 'system.perfetto-trace')) { (Get-Item (Join-Path $dest 'system.perfetto-trace')).Length } else { 0 }
  $perfLen  = if (Test-Path (Join-Path $spDir 'perf.data'))         { (Get-Item (Join-Path $spDir 'perf.data')).Length }         else { 0 }
  Write-Host ("  apc={0}  trace={1:N0} bytes  perf.data={2:N0} bytes" -f (Test-Path (Join-Path $dest 'gpuout.apc')), $traceLen, $perfLen)
  if ($traceLen -lt 100KB) { Write-Warning "trace too small/missing for $session — re-run this slot" }
  if ($perfLen  -lt 10KB)  { Write-Warning "simpleperf perf.data missing/small for $session — check game was running" }

  if ($r -lt ($StartRun + $Runs - 1)) {
    Write-Host ("冷却 {0} 秒（可选：想抓热降频可把 CooldownSec 设 0）..." -f $CooldownSec)
    if ($Auto) { Start-Sleep $CooldownSec } else { Read-Host "冷却中 / 准备下一局，按回车继续" | Out-Null }
  }
}
Write-Host "ALL_DONE"
