# Record a 15s 3-in-1 capture of the OVERDRAW build just installed:
#   gatord  -> Mali GPU counters (.apc -> streamline_timeline.csv)
#   simpleperf -> CPU call stacks (profileable --app)
#   perfetto -> frame/sched trace
#
# The overdraw effect (PerfOverdrawStress) is ON by default: 32 layers, alpha 0.12, always on.
# To change strength and/or limit it to a time window, push a cfg BEFORE recording:
#   file perf_overdraw.cfg (no adb root needed):
#       layers=48
#       alpha=0.12
#       start=5
#       duration=20        # 0 = always on
#   adb push perf_overdraw.cfg "/sdcard/Android/data/com.Unity.com.unity.multiplayer.samples.coop/files/perf_overdraw.cfg"
#   adb shell am force-stop com.Unity.com.unity.multiplayer.samples.coop
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File scripts\capture_overdraw_15s.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\capture_overdraw_15s.ps1 -Runs 3 -DurationSec 15
param(
  [int]$Runs = 1,
  [int]$DurationSec = 15,
  [double]$BudgetMs = 8.33,
  [int]$CooldownSec = 30,
  [string]$Label = 'vivo_current',
  [string]$ApkLabel = 'current',
  [string]$Scene = 'boss_phase2'
)

$main = Join-Path $PSScriptRoot 'capture_vivo_3runs.ps1'
if (-not (Test-Path $main)) {
  throw "missing capture_vivo_3runs.ps1 next to this script: $main"
}

Write-Host ("Recording {0} run(s) x {1}s of the overdraw build (ApkLabel={2})." -f $Runs, $DurationSec, $ApkLabel)
Write-Host "When prompted, make sure the game is in the heavy combat/boss segment and in the foreground."
& $main -Label $Label -ApkLabel $ApkLabel -Scene $Scene -BudgetMs $BudgetMs -DurationSec $DurationSec -Runs $Runs -CooldownSec $CooldownSec
