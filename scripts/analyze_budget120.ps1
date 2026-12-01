# Re-run the pipeline on the 6 existing runs (current x3 + baseline x3) with a strict
# 120fps budget (8.33ms), so ~10ms frames count as over-budget and the kernel can trigger.
# Run: powershell -ExecutionPolicy Bypass -File "D:\perf-agent-mvp\scripts\analyze_budget120.ps1"
$ErrorActionPreference = 'Continue'
$root = 'D:\perf-agent-mvp'
$tp = 'D:\AndroidPerfTools\Perfetto\trace_processor_shell.exe'
$sess = Join-Path $root 'data\sessions'
$out = Join-Path $root 'outputs'
New-Item -ItemType Directory -Force $out | Out-Null

$dirs = @()
$dirs += Get-ChildItem $sess -Directory | Where-Object { $_.Name -like 'vivo_current_minions_r*' }  | Sort-Object Name | ForEach-Object { $_.FullName }
$dirs += Get-ChildItem $sess -Directory | Where-Object { $_.Name -like 'vivo_baseline_minions_r*' } | Sort-Object Name | ForEach-Object { $_.FullName }

Write-Host ("sessions: " + $dirs.Count + "  (budget 8.33ms = 120fps)")
& python (Join-Path $root 'scripts\run_session.py') @dirs --trace-processor $tp --budget-ms 8.33 --output (Join-Path $out 'budget120_report.md') *> (Join-Path $out 'budget120_report.log')
Write-Host "DONE -> outputs\budget120_report.log  /  budget120_report.md"
