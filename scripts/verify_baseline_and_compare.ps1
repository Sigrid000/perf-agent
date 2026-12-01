# One-shot: clean failed baseline r2 + scratch, validate baseline dirs, then run
# the project pipeline on baseline + current and write reports.
# Run: powershell -ExecutionPolicy Bypass -File "D:\perf-agent-mvp\scripts\verify_baseline_and_compare.ps1"
$ErrorActionPreference = 'Continue'
$root = 'D:\perf-agent-mvp'
$sess = Join-Path $root 'data\sessions'
$tp = 'D:\AndroidPerfTools\Perfetto\trace_processor_shell.exe'
$out = Join-Path $root 'outputs'
New-Item -ItemType Directory -Force $out | Out-Null

# 1) remove the known-failed r2 (no trace) and Streamline scratch dirs inside every apc
$failed = Join-Path $sess 'vivo_baseline_minions_r2_20261127_004817'
if (Test-Path $failed) { Remove-Item $failed -Recurse -Force; Write-Host "removed failed: vivo_baseline_minions_r2_20261127_004817" }
foreach ($d in (Get-ChildItem $sess -Directory)) {
  $apcd = Join-Path $d.FullName 'gpuout.apc'
  if (Test-Path $apcd) {
    foreach ($s in @('report-new', 'db', 'report')) {
      $p = Join-Path $apcd $s
      if (Test-Path $p) { Remove-Item $p -Recurse -Force -ErrorAction SilentlyContinue }
    }
  }
}

# 2) validate baseline dirs (files + trace metrics)
$lines = New-Object System.Collections.ArrayList
[void]$lines.Add("# Baseline verify " + (Get-Date -Format 'yyyy-MM-dd HH:mm'))
$base = Get-ChildItem $sess -Directory | Where-Object { $_.Name -like 'vivo_baseline_minions_r*' } | Sort-Object Name
foreach ($d in $base) {
  $trace = Join-Path $d.FullName 'system.perfetto-trace'
  $apc = Join-Path $d.FullName 'gpuout.apc'
  $csv = Join-Path $d.FullName 'streamline_timeline.csv'
  $meta = Join-Path $d.FullName 'meta.yaml'
  $trlen = if (Test-Path $trace) { (Get-Item $trace).Length } else { 0 }
  $aft = ''; $unity = ''; $span = ''
  if (Test-Path $trace) {
    $q = "SELECT (SELECT COUNT(*) FROM actual_frame_timeline_slice) aft,(SELECT COUNT(*) FROM thread WHERE name='UnityMain') unity,(SELECT ROUND((MAX(ts)-MIN(ts))/1e9,2) FROM slice) span_s"
    $row = (& $tp query --quiet --no-agent --format csv $trace $q 2>$null | Select-Object -Last 1)
    $parts = ($row -replace '"', '') -split ','
    if ($parts.Count -ge 3) { $aft = $parts[0]; $unity = $parts[1]; $span = $parts[2] }
  }
  $ok = (Test-Path $apc) -and (Test-Path $csv) -and (Test-Path $meta) -and ($trlen -gt 100000)
  $line = ("{0} | ok={1} | apc={2} csv={3} meta={4} trace={5:N0} | aft={6} unity={7} span={8}s" -f $d.Name, $ok, (Test-Path $apc), (Test-Path $csv), (Test-Path $meta), $trlen, $aft, $unity, $span)
  Write-Host $line
  [void]$lines.Add($line)
}
$lines -join "`n" | Set-Content (Join-Path $out 'baseline_verify_summary.txt') -Encoding UTF8

# 3) run project pipeline on baseline + current for comparison
$bl = @($base | ForEach-Object { $_.FullName })
$cur = @(Get-ChildItem $sess -Directory | Where-Object { $_.Name -like 'vivo_current_minions_r*' } | Sort-Object Name | ForEach-Object { $_.FullName })
$all = $bl + $cur
Write-Host ("running run_session.py on " + $all.Count + " sessions ...")
& python (Join-Path $root 'scripts\run_session.py') @all --trace-processor $tp --output (Join-Path $out 'baseline_current_compare.md') *> (Join-Path $out 'baseline_current_compare.log')
Write-Host "DONE. outputs: baseline_verify_summary.txt / baseline_current_compare.md / baseline_current_compare.log"
