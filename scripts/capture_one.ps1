# 一键采集「一局」BossRoom 数据（vivo / Windows PowerShell）
# 用法（在仓库根目录或任意位置）：
#   powershell -ExecutionPolicy Bypass -File scripts\capture_one.ps1
# 可选参数：
#   -SessionId vivo_current_r1_xxx   -Scene boss_ult   -ApkLabel current|baseline
#   -Device "vivo V2502DA"
#
# 前提：手机已 usb 连接、adb 可用、BossRoom 已安装。
# 流程：推配置 → 你手动开游戏进场景预热 → 回车开始录 50s → 拉 trace → 写 meta.yaml。

param(
    [string]$SessionId = ("vivo_current_r1_" + (Get-Date -Format "yyyyMMdd_HHmmss")),
    [string]$Device = "vivo V2502DA",
    [string]$Scene = "boss_ult",
    [ValidateSet("current", "baseline")][string]$ApkLabel = "current"
)

$ErrorActionPreference = "Stop"
$pkg = "com.Unity.com.unity.multiplayer.samples.coop"
$root = Split-Path -Parent $PSScriptRoot
$cfg = Join-Path $root "configs\bossroom_capture.cfg"
$sessionDir = Join-Path $root "data\sessions\$SessionId"
$remoteCfg = "/data/local/tmp/bossroom_capture.cfg"
$remoteTrace = "/data/local/tmp/bossroom.perfetto-trace"

New-Item -ItemType Directory -Force -Path $sessionDir | Out-Null

Write-Host "== 1/4 设备检查 ==" -ForegroundColor Cyan
adb devices -l

Write-Host "== 2/4 推送 perfetto 配置（时长见 configs\bossroom_capture.cfg = 50s）==" -ForegroundColor Cyan
adb push $cfg $remoteCfg | Out-Null

Write-Host ""
Write-Host "请先在手机上打开 BossRoom 并进入场景【$Scene】，预热约 10 秒，保持画面不操作。" -ForegroundColor Yellow
Read-Host "准备好后按回车开始录制（约 50 秒）"

Write-Host "== 3/4 录制中，请勿操作…==" -ForegroundColor Cyan
adb shell perfetto --txt -c $remoteCfg -o $remoteTrace

Write-Host "== 4/4 拉取 trace 并写 meta.yaml ==" -ForegroundColor Cyan
adb pull $remoteTrace (Join-Path $sessionDir "system.perfetto-trace") | Out-Null

# 写 meta.yaml：用行数组而非 here-string，避免 @"/"@ 终止符对缩进/隐藏字符敏感。
$metaLines = @(
    "device: $Device",
    "os: Android",
    "package: $pkg",
    "apk_label: $ApkLabel",
    "session_id: $SessionId",
    "machine: $Device",
    "scene: $Scene",
    "target_frame_rate: 120",
    "refresh_rate_hz: 120",
    "brightness: 500"
)
Set-Content -Path (Join-Path $sessionDir "meta.yaml") -Value $metaLines -Encoding UTF8

$tracePath = Join-Path $sessionDir "system.perfetto-trace"
Write-Host ""
Write-Host "完成。会话目录：" -ForegroundColor Green
Write-Host "  $sessionDir"
Write-Host ""
Write-Host "下一步 — 数据体检（先确认 fs.frame / UnityMain / swappy 是否齐全）：" -ForegroundColor Green
Write-Host "  python scripts\trace_health.py `"$tracePath`""
Write-Host ""
Write-Host "下一步 — 归约+跑报告（单局只出聚合，无回归配对）：" -ForegroundColor Green
Write-Host "  python scripts\run_session.py `"$sessionDir`" --budget-ms 21.66 --output outputs\vivo_check.md"
