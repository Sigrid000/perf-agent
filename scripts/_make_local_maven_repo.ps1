$ErrorActionPreference = 'Stop'

$repo = 'D:\gradle-local-repo'
$cache = "$env:USERPROFILE\.gradle\caches\modules-2\files-2.1"

$items = @(
    @{
        Group = 'org.bouncycastle'; Name = 'bcprov-jdk18on'; Ver = '1.77'
        Jar   = 'D:\Unity\edit\6000.0.52f1\Editor\Data\PlaybackEngines\AndroidPlayer\SDK\cmdline-tools\16.0\lib\external\org\bouncycastle\bcprov-jdk18on\1.77\bcprov-jdk18on-1.77.jar'
        Pom   = "$cache\org.bouncycastle\bcprov-jdk18on\1.77\74bb7e46ca1ee431a3774ec6f437afd2e7707de3\bcprov-jdk18on-1.77.pom"
    },
    @{
        Group = 'org.jetbrains.kotlin'; Name = 'kotlin-reflect'; Ver = '1.9.20'
        Jar   = 'D:\Unity\edit\6000.0.52f1\Editor\Data\PlaybackEngines\AndroidPlayer\SDK\cmdline-tools\16.0\lib\external\org\jetbrains\kotlin\kotlin-reflect\1.9.20\kotlin-reflect-1.9.20.jar'
        Pom   = "$cache\org.jetbrains.kotlin\kotlin-reflect\1.9.20\476ae7a409377d13b2bd1def9ad51afddbaef0c2\kotlin-reflect-1.9.20.pom"
    }
)

foreach ($i in $items) {
    $gpath = $i.Group.Replace('.', '\')
    $dir = Join-Path $repo "$gpath\$($i.Name)\$($i.Ver)"
    New-Item -ItemType Directory -Force -Path $dir | Out-Null

    if (-not (Test-Path $i.Jar)) { throw "missing jar: $($i.Jar)" }
    if (-not (Test-Path $i.Pom)) { throw "missing pom: $($i.Pom)" }

    Copy-Item $i.Jar (Join-Path $dir "$($i.Name)-$($i.Ver).jar") -Force
    Copy-Item $i.Pom (Join-Path $dir "$($i.Name)-$($i.Ver).pom") -Force
    Write-Output "published $($i.Group):$($i.Name):$($i.Ver)"
}

Write-Output '=== repo tree ==='
Get-ChildItem $repo -Recurse -File | ForEach-Object { $_.FullName.Substring($repo.Length) + '  ' + $_.Length }
