# Builds native\build\airbridge-capture.exe with the project's private MSYS2 UCRT64 toolchain
# (set it up once with scripts\setup_toolchain.ps1).
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$bash = Join-Path $root '_toolchain\msys64\usr\bin\bash.exe'
if (-not (Test-Path $bash)) { Write-Host 'toolchain missing - run scripts\setup_toolchain.ps1'; exit 1 }

$env:MSYSTEM = 'UCRT64'
$env:CHERE_INVOKING = '1'          # keep the login shell in the current folder
Push-Location $PSScriptRoot
try {
    New-Item -ItemType Directory -Force -Path 'build' | Out-Null
    $target = Join-Path $PSScriptRoot 'build\airbridge-capture.exe'
    $before = if (Test-Path $target) { (Get-Item $target).LastWriteTimeUtc } else { [datetime]::MinValue }

    # One argument with no double quotes in it: Windows PowerShell would mangle those.
    & $bash -lc 'gcc -O2 -Wall -o build/airbridge-capture.exe capture/airbridge-capture.c capture/window-source.c $(pkgconf --cflags --libs gstreamer-1.0 gstreamer-base-1.0 gstreamer-app-1.0 gstreamer-video-1.0 gstreamer-d3d11-1.0) -ld3d11 -lruntimeobject -lwinmm'
    if ($LASTEXITCODE -ne 0) { Write-Host "compile failed (exit $LASTEXITCODE)"; exit $LASTEXITCODE }
    if (-not (Test-Path $target) -or (Get-Item $target).LastWriteTimeUtc -le $before) {
        Write-Host 'compile reported success but the helper was not rebuilt (is it still running?)'; exit 1
    }
    $item = Get-Item $target
    Write-Host ("built {0} ({1:N0} bytes)" -f $item.FullName, $item.Length)
} finally {
    Pop-Location
}
