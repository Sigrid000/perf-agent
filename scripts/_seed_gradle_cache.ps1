$ErrorActionPreference = 'Stop'

$cache = "$env:USERPROFILE\.gradle\caches\modules-2\files-2.1"

$items = @(
    @{
        Src   = 'D:\Unity\edit\6000.0.52f1\Editor\Data\PlaybackEngines\AndroidPlayer\SDK\cmdline-tools\16.0\lib\external\org\bouncycastle\bcprov-jdk18on\1.77\bcprov-jdk18on-1.77.jar'
        Group = 'org.bouncycastle'
        Name  = 'bcprov-jdk18on'
        Ver   = '1.77'
        File  = 'bcprov-jdk18on-1.77.jar'
    },
    @{
        Src   = 'D:\Unity\edit\6000.0.52f1\Editor\Data\PlaybackEngines\AndroidPlayer\SDK\cmdline-tools\16.0\lib\external\org\jetbrains\kotlin\kotlin-reflect\1.9.20\kotlin-reflect-1.9.20.jar'
        Group = 'org.jetbrains.kotlin'
        Name  = 'kotlin-reflect'
        Ver   = '1.9.20'
        File  = 'kotlin-reflect-1.9.20.jar'
    }
)

foreach ($i in $items) {
    if (-not (Test-Path $i.Src)) {
        throw "missing source: $($i.Src)"
    }
    $sha1 = (Get-FileHash -Path $i.Src -Algorithm SHA1).Hash.ToLower()
    $dir = Join-Path $cache "$($i.Group)\$($i.Name)\$($i.Ver)\$sha1"
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    $dst = Join-Path $dir $i.File
    Copy-Item -Path $i.Src -Destination $dst -Force
    $len = (Get-Item $dst).Length
    Write-Output "seeded $($i.Group):$($i.Name):$($i.Ver) sha1=$sha1 size=$len"
}
