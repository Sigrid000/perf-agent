# 构建后归档符号：按 build-id 保存 symbols.zip 内容并记录索引，避免版本错位。
# 用法：
#   powershell -ExecutionPolicy Bypass -File scripts\archive_symbols.ps1 `
#     -SymbolsZip "D:\BossRoom\Builds\Android\BossRoom-Android-il2cpp-symbols.zip" `
#     -Apk "D:\BossRoom\Builds\Android\BossRoom-Android-overdraw.apk"
#
# 产出：
#   <StoreRoot>\<build-id>\...            解压后的符号文件（libil2cpp.so / libunity.so ...）
#   <StoreRoot>\symbols_index.json         build-id -> 符号目录 / apk / 时间 的索引
# 之后 reduce 可按 perf.data 里的 build-id 查这份索引，自动选对版本的符号。
param(
  [Parameter(Mandatory = $true)][string]$SymbolsZip,
  [string]$Apk = "",
  [string]$StoreRoot = "D:\BossRoom\Builds\Android\symbols_store",
  [string]$LlvmBin = "D:\unity\edit\6000.0.52f1\Editor\Data\PlaybackEngines\AndroidPlayer\NDK\toolchains\llvm\prebuilt\windows-x86_64\bin"
)

$ErrorActionPreference = "Stop"
$readelf = Join-Path $LlvmBin "llvm-readelf.exe"
if (-not (Test-Path $readelf)) { throw "llvm-readelf not found: $readelf" }
if (-not (Test-Path $SymbolsZip)) { throw "symbols zip not found: $SymbolsZip" }
New-Item -ItemType Directory -Force -Path $StoreRoot | Out-Null

# 解压到临时目录读 build-id（zip 里通常是 libil2cpp.sym.so / libunity.so）
$tmp = Join-Path $env:TEMP ("symarch_" + [guid]::NewGuid().ToString("N"))
Expand-Archive -Path $SymbolsZip -DestinationPath $tmp -Force

function Get-BuildId([string]$path) {
  $out = & $readelf -n $path 2>$null
  $line = ($out | Select-String -Pattern "Build ID:\s*([0-9a-fA-F]+)").Matches
  if ($line.Count -gt 0) { return $line[0].Groups[1].Value.Trim() }
  return ""
}

$il2cpp = Get-ChildItem -Path $tmp -Recurse -Filter "libil2cpp*.so" -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $il2cpp) { throw "libil2cpp*.so not found inside $SymbolsZip" }
$buildId = Get-BuildId $il2cpp.FullName
if (-not $buildId) { throw "no build-id in $($il2cpp.FullName)" }

$target = Join-Path $StoreRoot $buildId
if (Test-Path $target) { Remove-Item -Path $target -Recurse -Force }
New-Item -ItemType Directory -Force -Path $target | Out-Null
Copy-Item -Path (Join-Path $tmp "*") -Destination $target -Recurse -Force
Remove-Item -Path $tmp -Recurse -Force

# 更新索引
$manifestPath = Join-Path $StoreRoot "symbols_index.json"
$list = @()
if (Test-Path $manifestPath) {
  try { $list = @(Get-Content $manifestPath -Raw | ConvertFrom-Json) } catch { $list = @() }
}
$list = @($list | Where-Object { $_.build_id -ne $buildId })
$apkPath = if ($Apk -and (Test-Path $Apk)) { (Resolve-Path $Apk).Path } else { "" }
$list += [pscustomobject]@{
  build_id    = $buildId
  symbols_zip = (Resolve-Path $SymbolsZip).Path
  symbols_dir = $target
  apk         = $apkPath
  archived_at = (Get-Date).ToString("s")
}
$list | ConvertTo-Json -Depth 5 | Set-Content -Path $manifestPath -Encoding utf8

Write-Host "Archived symbols for build-id $buildId"
Write-Host "  dir      = $target"
Write-Host "  manifest = $manifestPath"
