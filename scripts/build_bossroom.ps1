# BossRoom Android IL2CPP 打包脚本（封装 Unity batchmode + 立即归档符号 + build-id 强校验）。
#
# 用法（baseline）：
#   powershell -ExecutionPolicy Bypass -File scripts\build_bossroom.ps1 -Variant baseline
# 用法（current，编译期全屏粒子回归）：
#   powershell -ExecutionPolicy Bypass -File scripts\build_bossroom.ps1 -Variant current
#
# ─────────────────────────────────────────────────────────────────────────────
# 这里把《构建与符号归档.md》里已经踩过、纠正过的坑写死成脚本行为，避免重犯：
#
# [纠正 1] symbols.zip 文件名固定、每次构建被覆盖 → 不归档就永远丢，perf.data 会
#          对不上 build-id，调用栈无法符号化、GC 测不出。
#          本脚本：构建成功后【立即】按 build-id 调 archive_symbols.ps1 归档；
#          并校验 symbols.zip 必须是本次构建【新生成】的（旧文件=构建没导出符号，直接报错）。
#
# [纠正 2] 旧 symbols.zip 会被覆盖丢失（历史 11/16 符号已对不上 11/29 采集）→
#          归档到按 build-id 分子目录的 store，保留历史，绝不覆盖。
#
# [纠正 3] build-id 必须与被打进 APK 的 libil2cpp 一致；用错版本时【不会报错】，
#          只会给出「看似合理但错误」的函数名。
#          本脚本：从 APK 的 lib/arm64-v8a/libil2cpp.so 和 symbols.zip 的 libil2cpp*.so
#          各读一次 build-id，二者不一致直接报错（挡住符号错位）。
#
# [纠正 4] overdraw 是【运行时 cfg】开关，不是编译期差异：baseline 与 current
#          共用同一 APK，靠 perf_overdraw.cfg 切换。→ 本脚本不再为 overdraw 单独出包，
#          构建完只打印 push cfg / 重启 App 的提醒。
#
# [纠正 5] defines：压力包默认 FS_PROBE=ON（A7 计数器）；造回归才用 PERF_REGRESSION=on。
#          构建方法内置 IL2CPP + ARM64 + stripEngineCode + createSymbols=Debugging + debugSymbolLevel=Full。
# ─────────────────────────────────────────────────────────────────────────────
param(
  [ValidateSet('baseline', 'current')]
  [string]$Variant = 'baseline',
  # 显式覆盖 PERF_REGRESSION（不传则按 Variant 推导：current=on，baseline=off）。
  [switch]$PerfRegression,
  [ValidateSet('on', 'off')]
  [string]$FsProbe = 'on',
  [string]$ApkName = '',
  [string]$UnityExe = 'D:\unity\edit\6000.0.52f1\Editor\Unity.exe',
  [string]$ProjectPath = 'D:\BossRoom\BossRoom-v3.0.0\com.unity.multiplayer.samples.coop-main',
  [string]$BuildOutput = 'D:\BossRoom\Builds\Android',
  [string]$SymbolsZipName = 'BossRoom-Android-il2cpp-symbols.zip',
  [string]$StoreRoot = 'D:\BossRoom\Builds\Android\symbols_store',
  [string]$LlvmBin = 'D:\unity\edit\6000.0.52f1\Editor\Data\PlaybackEngines\AndroidPlayer\NDK\toolchains\llvm\prebuilt\windows-x86_64\bin',
  # 只构建、不归档（仅排障用；正常务必让其归档）。
  [switch]$SkipArchive
)

$ErrorActionPreference = 'Stop'

function Get-BuildId([string]$elfPath) {
  $readelf = Join-Path $LlvmBin 'llvm-readelf.exe'
  if (-not (Test-Path $readelf)) { throw "llvm-readelf not found: $readelf" }
  $out = & $readelf -n $elfPath 2>$null
  $m = ($out | Select-String -Pattern 'Build ID:\s*([0-9a-fA-F]+)').Matches
  if ($m.Count -gt 0) { return $m[0].Groups[1].Value.Trim() }
  return ''
}

# 从 symbols.zip 里找 libil2cpp*.so 的 build-id。
function Get-SymbolsBuildId([string]$zip) {
  $tmp = Join-Path $env:TEMP ('symsym_' + [guid]::NewGuid().ToString('N'))
  try {
    Expand-Archive -Path $zip -DestinationPath $tmp -Force
    $so = Get-ChildItem -Path $tmp -Recurse -Filter 'libil2cpp*.so' -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $so) { throw "libil2cpp*.so not found inside $zip" }
    return Get-BuildId $so.FullName
  } finally {
    if (Test-Path $tmp) { Remove-Item -Path $tmp -Recurse -Force -ErrorAction SilentlyContinue }
  }
}

# 从 APK 里抽出 lib/arm64-v8a/libil2cpp.so 的 build-id（这是真正被打进包的二进制）。
function Get-ApkBuildId([string]$apk) {
  $tmp = Join-Path $env:TEMP ('apksym_' + [guid]::NewGuid().ToString('N'))
  New-Item -ItemType Directory -Force -Path $tmp | Out-Null
  try {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [System.IO.Compression.ZipFile]::OpenRead($apk)
    try {
      $entry = $zip.Entries | Where-Object { $_.FullName -match '^lib/arm64-v8a/libil2cpp\.so$' } | Select-Object -First 1
      if (-not $entry) { throw "lib/arm64-v8a/libil2cpp.so not found inside $apk" }
      $dst = Join-Path $tmp 'libil2cpp.so'
      [System.IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $dst, $true)
    } finally {
      $zip.Dispose()
    }
    return Get-BuildId $dst
  } finally {
    if (Test-Path $tmp) { Remove-Item -Path $tmp -Recurse -Force -ErrorAction SilentlyContinue }
  }
}

# ── 参数推导 ──
if (-not $ApkName) {
  $ApkName = if ($Variant -eq 'current') { 'BossRoom-Android-new.apk' } else { 'BossRoom-Android.apk' }
}
# 注意：PowerShell 参数名大小写不敏感，不能再用 $perfRegression 覆盖 [switch]$PerfRegression。
$perfRegressionArg = if ($PSBoundParameters.ContainsKey('PerfRegression')) {
  if ($PerfRegression) { 'on' } else { 'off' }
} else {
  if ($Variant -eq 'current') { 'on' } else { 'off' }
}

$apkPath = Join-Path $BuildOutput $ApkName
$symbolsZip = Join-Path $BuildOutput $SymbolsZipName
$logFile = Join-Path $BuildOutput "android-build-$Variant.log"

foreach ($p in @($UnityExe, (Join-Path $projectPath 'Assets'))) {
  if (-not (Test-Path $p)) { throw "missing required path: $p" }
}
New-Item -ItemType Directory -Force -Path $BuildOutput | Out-Null

Write-Host "==== BossRoom build ====" -ForegroundColor Cyan
Write-Host "  variant        = $Variant"
Write-Host "  perfRegression = $perfRegressionArg  (FS_PROBE=$FsProbe)"
Write-Host "  apk            = $apkPath"
Write-Host "  log            = $logFile"

# 记录构建起点：用于判定 APK / symbols.zip 是否为本次【新生成】（防用旧符号）。
$buildStart = Get-Date

$unityArgs = @(
  '-batchmode', '-nographics', '-quit',
  '-projectPath', $projectPath,
  '-executeMethod', 'BossRoomBuild.BuildAndroidIl2Cpp',
  '-logFile', $logFile,
  '-buildOutput', $BuildOutput,
  '-apkName', $ApkName,
  '-perfRegression', $perfRegressionArg,
  '-fsProbe', $FsProbe
)
Write-Host "  unity ..." -ForegroundColor DarkGray
# Windows MAX_PATH=260：Cursor sandbox 会把 GRADLE_USER_HOME 指到超长 Temp 路径，
# 导致 ninja Stat(libswappy.a) 失败。强制短路径 + Start-Process -Wait 拿可靠 ExitCode。
$gradleHome = 'D:\gradle'
$tmpHome = 'D:\tmp'
New-Item -ItemType Directory -Force -Path $gradleHome, $tmpHome | Out-Null
$env:GRADLE_USER_HOME = $gradleHome
$env:TEMP = $tmpHome
$env:TMP = $tmpHome
Write-Host "  GRADLE_USER_HOME=$env:GRADLE_USER_HOME  TEMP=$env:TEMP" -ForegroundColor DarkGray
$unityProc = Start-Process -FilePath $UnityExe -ArgumentList $unityArgs -Wait -PassThru -NoNewWindow
$unityExit = $unityProc.ExitCode
if ($null -eq $unityExit -or $unityExit -ne 0) {
  throw "Unity build failed (exit=$unityExit). 详见日志: $logFile"
}

# ── [纠正 1] 构建后必须产出【本次新】APK 与 symbols.zip；否则视为构建没导出符号 ──
if (-not (Test-Path $apkPath)) { throw "APK not produced: $apkPath（Unity 日志: $logFile）" }
$apkTime = (Get-Item $apkPath).LastWriteTime
if ($apkTime -lt $buildStart) {
  throw "APK 不是本次构建产出的（mtime=$apkTime < 构建开始）。检查 -apkName/构建是否真的成功。"
}
if (-not (Test-Path $symbolsZip)) {
  throw "symbols.zip 未生成: $symbolsZip —— 构建方法应内置 createSymbols=Debugging，检查构建配置。"
}
$symTime = (Get-Item $symbolsZip).LastWriteTime
if ($symTime -lt $buildStart) {
  throw "symbols.zip 是旧的（mtime=$symTime < 构建开始）——说明本次没导出符号；绝不能拿旧符号归档，会导致 perf.data 无法符号化。"
}

# ── [纠正 3] APK 二进制 vs symbols 的 build-id 必须一致 ──
Write-Host "校验 build-id（APK 内 libil2cpp.so  vs  symbols.zip）..." -ForegroundColor DarkGray
$apkBuildId = Get-ApkBuildId $apkPath
$symBuildId = Get-SymbolsBuildId $symbolsZip
if (-not $apkBuildId) { throw "读不到 APK 内 libil2cpp 的 build-id：$apkPath" }
if (-not $symBuildId) { throw "读不到 symbols.zip 内 libil2cpp 的 build-id：$symbolsZip" }
if ($apkBuildId -ne $symBuildId) {
  throw ("build-id 不一致！APK libil2cpp=$apkBuildId ≠ symbols=$symBuildId`n" +
         "用错版本符号不会报错、只会给出看似合理的错函数名（GC 测不出）。请勿归档/采集，先排查构建。")
}
Write-Host "  build-id 一致 = $apkBuildId" -ForegroundColor Green

# ── [纠正 1/2] 立即按 build-id 归档符号（保留历史，永不覆盖）──
if (-not $SkipArchive) {
  $archive = Join-Path $PSScriptRoot 'archive_symbols.ps1'
  if (-not (Test-Path $archive)) { throw "archive_symbols.ps1 not found: $archive" }
  & $archive -SymbolsZip $symbolsZip -Apk $apkPath -StoreRoot $StoreRoot -LlvmBin $LlvmBin
} else {
  Write-Host "  [SkipArchive] 已跳过归档 —— 这批符号可能随时间丢失，务必尽快归档。" -ForegroundColor Yellow
}

# ── [纠正 4] overdraw 是运行时 cfg，不用为此重建 ──
Write-Host ""
Write-Host "下一步：" -ForegroundColor Cyan
Write-Host "  - build-id = $apkBuildId（采集后核对 perf.data 里的 build-id 必须等于它）" -ForegroundColor Green
Write-Host "  - 安装：adb install -r -d `"$apkPath`""
Write-Host "  - overdraw 回归【无需重新构建】，改运行时 cfg 即可："
Write-Host "      current(开)：adb push perf_overdraw.cfg /sdcard/Android/data/com.Unity.com.unity.multiplayer.samples.coop/files/perf_overdraw.cfg"
Write-Host "      baseline(关)：adb shell rm -f /sdcard/Android/data/com.Unity.com.unity.multiplayer.samples.coop/files/perf_overdraw.cfg"
Write-Host "      切换后必须【强制停止并重启 App】才生效。"
Write-Host "  - 采集：scripts\capture_vivo_3runs.ps1 ..."
