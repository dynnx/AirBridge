# AirBridge installer / updater for Windows 10 and 11.
#
#   irm https://raw.githubusercontent.com/dynnx/AirBridge/main/install.ps1 | iex
#
# What it does:
#   1. downloads the latest release from GitHub and checks its SHA-256
#   2. unpacks it to %LOCALAPPDATA%\Programs\AirBridge (no admin rights needed)
#   3. creates Desktop and Start-menu shortcuts
#   4. adds one Windows Firewall rule so the TV can reach AirBridge - the only step that
#      asks for administrator permission; say No and AirBridge offers it again later
#   5. starts AirBridge
#
# Your pairing and settings live in %LOCALAPPDATA%\AirBridge and are kept across updates.
#
# Optional, set before running:
#   $env:AIRBRIDGE_INSTALL_DIR    = 'D:\Apps\AirBridge'   install somewhere else
#   $env:AIRBRIDGE_SKIP_FIREWALL  = '1'                   do not add the firewall rule
#   $env:AIRBRIDGE_NO_LAUNCH      = '1'                   no shortcuts, do not start the app

& {
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'
    $repo = 'dynnx/AirBridge'
    $installDir = if ($env:AIRBRIDGE_INSTALL_DIR) { $env:AIRBRIDGE_INSTALL_DIR } else { Join-Path $env:LOCALAPPDATA 'Programs\AirBridge' }
    $installDir = [IO.Path]::GetFullPath($installDir)

    Write-Host ''
    Write-Host '  AirBridge - mirror or extend this PC to an Apple TV' -ForegroundColor Cyan
    Write-Host ''

    if ([Environment]::OSVersion.Version.Major -lt 10 -or -not [Environment]::Is64BitOperatingSystem) {
        throw 'AirBridge needs 64-bit Windows 10 or 11.'
    }

    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    $release = Invoke-RestMethod "https://api.github.com/repos/$repo/releases/latest" -Headers @{ 'User-Agent' = 'AirBridge-Installer' }
    $asset = $release.assets | Where-Object { $_.name -like 'AirBridge-*-win64.zip' } | Select-Object -First 1
    if (-not $asset) { throw "No Windows package found in release $($release.tag_name)." }

    $work = Join-Path ([IO.Path]::GetTempPath()) ('AirBridge-install-' + [Guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $work | Out-Null
    try {
        $zip = Join-Path $work $asset.name
        Write-Host ("  Downloading {0} ({1:N0} MB)..." -f $asset.name, ($asset.size / 1MB))
        Invoke-WebRequest $asset.browser_download_url -OutFile $zip -UseBasicParsing

        if ($asset.digest -like 'sha256:*') {
            $expected = $asset.digest.Substring(7)
            $actual = (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash
            if ($actual -ne $expected) { throw 'The download failed its checksum - nothing was installed.' }
            Write-Host '  Checksum verified.'
        }

        Write-Host '  Unpacking...'
        $tar = Join-Path $env:SystemRoot 'System32\tar.exe'               # much faster than Expand-Archive
        $unpacked = Join-Path $work 'AirBridge'                            # the zip holds one AirBridge\ folder
        if (Test-Path -LiteralPath $tar) { & $tar -xf $zip -C $work }
        if (-not (Test-Path -LiteralPath (Join-Path $unpacked 'AirBridge.exe'))) {
            Expand-Archive -LiteralPath $zip -DestinationPath $work -Force
        }
        if (-not (Test-Path -LiteralPath (Join-Path $unpacked 'AirBridge.exe'))) { throw 'The package did not contain AirBridge.exe.' }

        $running = Get-Process -Name AirBridge, airbridge-capture -ErrorAction SilentlyContinue |
            Where-Object { $_.Path -and $_.Path.StartsWith($installDir + '\', [StringComparison]::OrdinalIgnoreCase) }
        if ($running) { Write-Host '  Closing the running AirBridge...'; $running | Stop-Process -Force; Start-Sleep -Seconds 1 }

        Write-Host "  Installing to $installDir"
        if (Test-Path -LiteralPath $installDir) {
            # only ever replace a folder that really is an AirBridge installation (or is empty)
            $isAirBridge = Test-Path -LiteralPath (Join-Path $installDir 'AirBridge.exe')
            $isEmpty = -not (Get-ChildItem -LiteralPath $installDir -Force | Select-Object -First 1)
            if (-not ($isAirBridge -or $isEmpty)) { throw "$installDir exists and is not an AirBridge installation - choose another folder." }
            Remove-Item -LiteralPath $installDir -Recurse -Force
        }
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $installDir) | Out-Null
        Move-Item -LiteralPath $unpacked -Destination $installDir
    } finally {
        Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
    }

    $exe = Join-Path $installDir 'AirBridge.exe'

    if ($env:AIRBRIDGE_NO_LAUNCH -ne '1') {
        $shell = New-Object -ComObject WScript.Shell
        foreach ($folder in @([Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs'))) {
            $link = $shell.CreateShortcut((Join-Path $folder 'AirBridge.lnk'))
            $link.TargetPath = $exe
            $link.WorkingDirectory = $installDir
            $link.Description = 'AirBridge - mirror or extend this PC to an Apple TV'
            $link.Save()
        }
    }

    # Windows Firewall.  While mirroring, the TV sends clock packets back to this PC; without a
    # rule Windows drops them and the picture never starts.  The rule is as narrow as it can be:
    # inbound UDP, to AirBridge.exe only, from the local subnet only.
    if ($env:AIRBRIDGE_SKIP_FIREWALL -ne '1') {
        Write-Host '  Adding a Windows Firewall rule so the TV can reach AirBridge (Windows may ask for permission)...'
        $netsh = Join-Path $env:SystemRoot 'System32\netsh.exe'
        try {
            $delete = '"{0}" advfirewall firewall delete rule name=all program="{1}"' -f $netsh, $exe
            $add = '"{0}" advfirewall firewall add rule name="AirBridge" dir=in action=allow program="{1}" protocol=udp remoteip=localsubnet profile=any enable=yes' -f $netsh, $exe
            Start-Process -FilePath (Join-Path $env:SystemRoot 'System32\cmd.exe') -ArgumentList ('/c "{0} & {1}"' -f $delete, $add) -Verb RunAs -WindowStyle Hidden -Wait
        } catch { }
        & $netsh advfirewall firewall show rule name="AirBridge" | Out-Null
        if ($LASTEXITCODE -eq 0) { Write-Host '  Firewall rule added.' }
        else { Write-Host '  Skipped - AirBridge will offer to add it the first time you connect.' -ForegroundColor Yellow }
    }

    Write-Host ''
    Write-Host ("  AirBridge {0} is installed in {1}" -f $release.tag_name, $installDir) -ForegroundColor Green
    Write-Host '  Open it from the Start menu or the Desktop; it lives in the system tray.'
    Write-Host ''
    if ($env:AIRBRIDGE_NO_LAUNCH -ne '1') { Start-Process -FilePath $exe }
}
