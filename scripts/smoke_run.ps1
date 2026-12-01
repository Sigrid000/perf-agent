# scripts/smoke_run.ps1
# 一键跑通 explore 段冒烟测试：装 baseline/current 包 -> 采集 2+2 局 20s -> 出报告
# 用法： .\scripts\smoke_run.ps1
# 可选： .\scripts\smoke_run.ps1 -DurationSec 20 -Machine mid -Scene explore
# 若已手动装好包并已在 BossRoom，可加 -SkipInstall 只做采集

param(
  [int]$DurationSec = 20,
  [string]$Machine = "mid",
  [string]$Scene = "explore",
  [switch]$SkipInstall,
  [switch]$RequireSnapdragon
)

$ErrorActionPreference = 'Stop'
$root    = Split-Path $PSScriptRoot -Parent
$adb     = 'D:\AndroidPerfTools\platform-tools\adb.exe'
$pkg     = 'com.Unity.com.unity.multiplayer.samples.coop'
$apkBase = 'D:\BossRoom\Builds\Android\BossRoom-Android.apk'
$apkCur  = 'D:\BossRoom\Builds\Android\BossRoom-Android-new.apk'
$cap     = Join-Path $root 'scripts\capture_three_tools.ps1'

function Assert-Device {
  $d = (& $adb devices | Out-String)
  if ($d -notmatch '\bdevice\b') {
    throw "没有已连接的设备。先 adb devices 确认。"
  }
}

function Install-And-Launch($apk, $label) {
  if (-not (Test-Path $apk)) { throw "找不到 APK: $apk" }
  Write-Host "安装 $label 包 ... ($apk)" -ForegroundColor Yellow
  $out = (& $adb install -r -d $apk 2>&1 | Out-String)
  if ($out -notmatch 'Success') {
    Write-Host $out
    throw "安装失败。可能签名不一致，先执行: & '$adb' uninstall $pkg"
  }
  & $adb shell svc power stayon true | Out-Null
  & $adb shell am force-stop $pkg
  & $adb shell monkey -p $pkg -c android.intent.category.LAUNCHER 1 | Out-Null
  Write-Host "已启动 $label，等待你进入 BossRoom ..." -ForegroundColor Yellow
}

function Wait-InRoom($label, $expectBanner) {
  Write-Host ""
  Write-Host "================= 请在手机上操作 =================" -ForegroundColor Cyan
  Write-Host "1) 主菜单点 Host / Play（离线即可）"
  Write-Host "2) 选角色（建议 Tank，血厚），点开始/Start"
  Write-Host "3) 等待进入 BossRoom 场景"
  Write-Host "4) 走到离传送门远一点的地方站好（不刷怪、不会死）"
  if ($expectBanner) {
    Write-Host "5) 确认左上角出现黄框：PERF REGRESSION ON（说明是 current 包）" -ForegroundColor Yellow
  } else {
    Write-Host "5) 确认左上角没有黄框（说明是 baseline 包）" -ForegroundColor Yellow
  }
  Write-Host "=================================================" -ForegroundColor Cyan
  Read-Host "站好后按回车开始 [$label] 采集" | Out-Null
}

function Capture($id, $label) {
  if ($RequireSnapdragon) {
    Write-Host ">>> 在 Snapdragon Profiler 点 Start Trace（勾 GPU % Busy / Utilization + Read/Write Bandwidth + Clocks）" -ForegroundColor Yellow
    Read-Host "Snapdragon 已开始录制后按回车" | Out-Null
  }
  Write-Host ">>> 采集 $id（${DurationSec}s，期间请保持游戏在前台、别死）" -ForegroundColor Green
  & $cap -SessionId $id -ApkLabel $label -Machine $Machine -Scene $Scene -DurationSec $DurationSec -RequireSnapdragon:$RequireSnapdragon
}

Assert-Device

if (-not $SkipInstall) {
  Install-And-Launch $apkBase 'baseline'
  Wait-InRoom 'baseline' $false
  Capture 'baseline1_explore' 'baseline'
  Capture 'baseline2_explore' 'baseline'

  Install-And-Launch $apkCur 'current'
  Wait-InRoom 'current（黄框）' $true
  Capture 'current1_explore' 'current'
  Capture 'current2_explore' 'current'
} else {
  Wait-InRoom '当前已装包' $false
  $lbl = Read-Host "这批是哪个包？输入 baseline 或 current"
  $lbl = $lbl.Trim().ToLower()
  $i = Read-Host "局号（如 1 或 2）"
  Capture ("{0}{1}_explore" -f $lbl, $i) $lbl
}

Write-Host "`n分析中 ..." -ForegroundColor Green
$reportName = if ($RequireSnapdragon) { 'formal-report.md' } else { 'smoke-report.md' }
Push-Location $root
try {
  python scripts\run_session.py `
    data\sessions\baseline1_explore data\sessions\baseline2_explore `
    data\sessions\current1_explore  data\sessions\current2_explore `
    --trace-processor 'D:\AndroidPerfTools\Perfetto\trace_processor_shell.exe' `
    --output "outputs\$reportName"
} finally {
  Pop-Location
}
Write-Host "`n完成，报告：outputs\$reportName" -ForegroundColor Green
