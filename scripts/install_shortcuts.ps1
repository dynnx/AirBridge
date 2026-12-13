# Creates the AirBridge shortcuts (Desktop + Start menu).  Safe to run again.
#   powershell -ExecutionPolicy Bypass -File scripts\install_shortcuts.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\install_shortcuts.ps1 -Remove
param([switch]$Remove)

$root = Split-Path -Parent $PSScriptRoot
$pythonw = Join-Path $root '.venv\Scripts\pythonw.exe'
$launcher = Join-Path $root 'AirBridge.pyw'
$icon = Join-Path $root 'assets\airbridge.ico'
$targets = @(
    (Join-Path ([Environment]::GetFolderPath('Desktop')) 'AirBridge.lnk'),
    (Join-Path ([Environment]::GetFolderPath('Programs')) 'AirBridge.lnk')
)

if ($Remove) {
    foreach ($path in $targets) {
        if (Test-Path -LiteralPath $path) { [System.IO.File]::Delete($path); Write-Host "removed $path" }
    }
    exit 0
}

if (-not (Test-Path -LiteralPath $pythonw)) { Write-Host "missing $pythonw"; exit 1 }
$shell = New-Object -ComObject WScript.Shell
foreach ($path in $targets) {
    $link = $shell.CreateShortcut($path)
    $link.TargetPath = $pythonw
    $link.Arguments = '"' + $launcher + '"'
    $link.WorkingDirectory = $root
    if (Test-Path -LiteralPath $icon) { $link.IconLocation = $icon }
    $link.Description = 'AirBridge - mirror or extend this PC to an Apple TV'
    $link.Save()
    Write-Host "created $path"
}
