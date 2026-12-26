# Removes AirBridge (as installed by install.ps1 or the setup program).
#
#   irm https://raw.githubusercontent.com/dynnx/AirBridge/main/uninstall.ps1 | iex
#
# Optional, set before running:
#   $env:AIRBRIDGE_INSTALL_DIR = 'D:\Apps\AirBridge'   if you installed somewhere else
#   $env:AIRBRIDGE_KEEP_DATA   = '1'                   keep your pairing and settings

& {
    $ErrorActionPreference = 'Stop'
    $installDir = if ($env:AIRBRIDGE_INSTALL_DIR) { $env:AIRBRIDGE_INSTALL_DIR } else { Join-Path $env:LOCALAPPDATA 'Programs\AirBridge' }
    $installDir = [IO.Path]::GetFullPath($installDir)
    # Everything in the folder is deleted, so it must be one of AirBridge's own and never a place for everything
    $shared = @([IO.Path]::GetPathRoot($installDir), $env:USERPROFILE, $env:LOCALAPPDATA, $env:APPDATA, $env:ProgramFiles, ${env:ProgramFiles(x86)},
        $env:ProgramData, $env:SystemRoot, $env:PUBLIC, (Join-Path $env:LOCALAPPDATA 'Programs'), (Join-Path $env:USERPROFILE 'Downloads'),
        [Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('MyDocuments'))
    if (@($shared | Where-Object { $_ -and $_.TrimEnd('\') -eq $installDir.TrimEnd('\') }).Count) {
        throw "$installDir holds more than AirBridge - nothing was removed. Delete AirBridge's files there by hand."
    }
    $dataDir = Join-Path $env:LOCALAPPDATA 'AirBridge'
    $exe = Join-Path $installDir 'AirBridge.exe'

    if ((Test-Path -LiteralPath $installDir) -and -not (Test-Path -LiteralPath $exe)) {
        throw "$installDir does not look like an AirBridge installation - nothing was removed."
    }

    Get-Process -Name AirBridge, airbridge-capture -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -and $_.Path.StartsWith($installDir + '\', [StringComparison]::OrdinalIgnoreCase) } |
        Stop-Process -Force
    Start-Sleep -Milliseconds 800

    # shortcuts and the "start with Windows" entry - only the ones that point at this installation
    $shell = New-Object -ComObject WScript.Shell
    foreach ($folder in @([Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs'))) {
        $link = Join-Path $folder 'AirBridge.lnk'
        if (Test-Path -LiteralPath $link) {
            $target = $shell.CreateShortcut($link).TargetPath
            if ($target -and $target.StartsWith($installDir + '\', [StringComparison]::OrdinalIgnoreCase)) { Remove-Item -LiteralPath $link -Force }
        }
    }
    $runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
    $autostart = (Get-ItemProperty -Path $runKey -Name 'AirBridge' -ErrorAction SilentlyContinue).AirBridge
    if ($autostart -and $autostart.IndexOf($installDir + '\', [StringComparison]::OrdinalIgnoreCase) -ge 0) {
        Remove-ItemProperty -Path $runKey -Name 'AirBridge' -ErrorAction SilentlyContinue
    }

    # the firewall rule (removing it needs administrator permission, like adding it did)
    $netsh = Join-Path $env:SystemRoot 'System32\netsh.exe'
    & $netsh advfirewall firewall show rule name="AirBridge" | Out-Null
    if ($LASTEXITCODE -eq 0) {
        try {
            Start-Process -FilePath $netsh -ArgumentList ('advfirewall firewall delete rule name=all program="{0}"' -f $exe) -Verb RunAs -WindowStyle Hidden -Wait
        } catch {
            Write-Host 'The "AirBridge" Windows Firewall rule was left in place (no permission to remove it).' -ForegroundColor Yellow
        }
    }

    # installed with the setup program: let its uninstaller remove the entry in Windows' app list
    $setup = Join-Path $installDir 'unins000.exe'
    if (Test-Path -LiteralPath $setup) { Start-Process -FilePath $setup -ArgumentList '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART' -Wait }

    if (Test-Path -LiteralPath $installDir) { Remove-Item -LiteralPath $installDir -Recurse -Force }
    if ($env:AIRBRIDGE_KEEP_DATA -ne '1' -and (Test-Path -LiteralPath $dataDir)) { Remove-Item -LiteralPath $dataDir -Recurse -Force }

    Write-Host 'AirBridge was removed.' -ForegroundColor Green
    Write-Host 'If you installed the virtual display driver for extra screens, remove it under Settings > Apps > Installed apps > "Parsec Virtual Display Driver".'
}
