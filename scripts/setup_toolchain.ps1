# Sets up the build toolchain used to compile the native media engine:
# a private MSYS2 (UCRT64) with GCC, CMake, Ninja, GStreamer and libplist.
# Everything is placed under <AirBridge>\_toolchain and can be deleted after the build.
param([switch]$SkipUpdate)

$ProgressPreference = 'SilentlyContinue'
$root = Split-Path -Parent $PSScriptRoot
$tc   = Join-Path $root '_toolchain'
$msys = Join-Path $tc 'msys64'
$bash = Join-Path $msys 'usr\bin\bash.exe'
New-Item -ItemType Directory -Force -Path $tc | Out-Null

if (-not (Test-Path $bash)) {
    $sfx = Join-Path $tc 'msys2-base.sfx.exe'
    Write-Host '== Downloading MSYS2 base (official msys2-installer release) =='
    & curl.exe -sS -L --fail --retry 3 -o $sfx 'https://github.com/msys2/msys2-installer/releases/download/nightly-x86_64/msys2-base-x86_64-latest.sfx.exe'
    if ($LASTEXITCODE -ne 0) { Write-Host 'DOWNLOAD FAILED'; exit 1 }
    Write-Host ("   size: {0:N1} MB" -f ((Get-Item $sfx).Length / 1MB))
    Write-Host '== Extracting =='
    & $sfx -y "-o$tc" | Out-Null
    Remove-Item $sfx -Force
    if (-not (Test-Path $bash)) { Write-Host 'EXTRACT FAILED'; exit 1 }
}

$env:MSYSTEM = 'UCRT64'
$env:CHERE_INVOKING = '1'

function Invoke-Msys([string]$cmd) {
    & $bash -lc $cmd
    Write-Host "[exit $LASTEXITCODE] $cmd"
}

Write-Host '== First-run initialisation =='
Invoke-Msys 'true'
if (-not $SkipUpdate) {
    Write-Host '== Updating core packages =='
    Invoke-Msys 'pacman --noconfirm -Syuu'
    Invoke-Msys 'pacman --noconfirm -Syuu'
}
Write-Host '== Installing compiler, GStreamer and libraries =='
$pkgs = @(
    'git',
    'mingw-w64-ucrt-x86_64-gcc',
    'mingw-w64-ucrt-x86_64-cmake',
    'mingw-w64-ucrt-x86_64-ninja',
    'mingw-w64-ucrt-x86_64-pkgconf',
    'mingw-w64-ucrt-x86_64-libplist',
    'mingw-w64-ucrt-x86_64-gstreamer',
    'mingw-w64-ucrt-x86_64-gst-plugins-base',
    'mingw-w64-ucrt-x86_64-gst-plugins-good',
    'mingw-w64-ucrt-x86_64-gst-plugins-bad',
    'mingw-w64-ucrt-x86_64-gst-libav',
    'mingw-w64-ucrt-x86_64-ntldd'
) -join ' '
Invoke-Msys "pacman --noconfirm -S --needed $pkgs"
Write-Host '== Toolchain versions =='
Invoke-Msys 'gcc --version | head -1; cmake --version | head -1; gst-launch-1.0 --version | head -1; ffmpeg -version | head -1'
Write-Host 'TOOLCHAIN_DONE'
