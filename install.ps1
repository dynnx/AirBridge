# AirBridge installer / updater for Windows 10 and 11.  No administrator rights needed.
#
#   irm https://raw.githubusercontent.com/dynnx/AirBridge/main/install.ps1 | iex
#
# What it does:
#   1. downloads the latest release from GitHub and checks its SHA-256
#   2. unpacks it to %LOCALAPPDATA%\Programs\AirBridge
#   3. creates Desktop and Start-menu shortcuts
#   4. starts AirBridge
#
# Your pairing and settings live in %LOCALAPPDATA%\AirBridge and are kept across updates.
#
# Optional, set before running:
#   $env:AIRBRIDGE_INSTALL_DIR = 'D:\Apps\AirBridge'   install somewhere else
#   $env:AIRBRIDGE_NO_LAUNCH   = '1'                   no shortcuts, do not start the app
#   $env:AIRBRIDGE_BETA        = '1'                   also accept a pre-release, if that is newer

& {
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'
    $repo = 'dynnx/AirBridge'
    $installDir = if ($env:AIRBRIDGE_INSTALL_DIR) { $env:AIRBRIDGE_INSTALL_DIR } else { Join-Path $env:LOCALAPPDATA 'Programs\AirBridge' }
    $installDir = [IO.Path]::GetFullPath($installDir)
    # An update empties the folder, so it must be one of AirBridge's own and never a place for everything
    $shared = @([IO.Path]::GetPathRoot($installDir), $env:USERPROFILE, $env:LOCALAPPDATA, $env:APPDATA, $env:ProgramFiles, ${env:ProgramFiles(x86)},
        $env:ProgramData, $env:SystemRoot, $env:PUBLIC, (Join-Path $env:LOCALAPPDATA 'Programs'), (Join-Path $env:USERPROFILE 'Downloads'),
        [Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('MyDocuments'))
    if (@($shared | Where-Object { $_ -and $_.TrimEnd('\') -eq $installDir.TrimEnd('\') }).Count) {
        throw "$installDir is not a folder of AirBridge's own - choose one, for example $(Join-Path $installDir 'AirBridge')."
    }

    Write-Host ''
    Write-Host '  AirBridge - show this PC''s screen on an iPad or Apple TV' -ForegroundColor Cyan
    Write-Host ''

    if ([Environment]::OSVersion.Version.Major -lt 10 -or -not [Environment]::Is64BitOperatingSystem) {
        throw 'AirBridge needs 64-bit Windows 10 or 11.'
    }

    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    $newest = if ($env:AIRBRIDGE_BETA -eq '1') { 'releases?per_page=1' } else { 'releases/latest' }
    $release = Invoke-RestMethod "https://api.github.com/repos/$repo/$newest" -Headers @{ 'User-Agent' = 'AirBridge-Installer' }
    $release = $release | Select-Object -First 1
    if (-not $release) { throw 'No release was found.' }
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
        } else {
            # GitHub gave no fingerprint: use the list that belongs to the release
            $sums = $release.assets | Where-Object { $_.name -eq 'SHA256SUMS.txt' } | Select-Object -First 1
            if (-not $sums) { throw 'The release has no checksum - nothing was installed.' }
            $list = Join-Path $work 'SHA256SUMS.txt'
            Invoke-WebRequest $sums.browser_download_url -OutFile $list -UseBasicParsing
            $line = Get-Content -LiteralPath $list | Where-Object { $_ -match ('\s\*?' + [regex]::Escape($asset.name) + '$') } | Select-Object -First 1
            $expected = ([string]$line -split '\s+')[0]
        }
        $actual = (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash
        if ($actual -ne $expected) { throw 'The download failed its checksum - nothing was installed.' }
        Write-Host '  Checksum verified.'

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
            # Everything goes except what is not part of the package: portable settings, and the
            # uninstaller of an AirBridge that was installed with the setup program.
            Get-ChildItem -LiteralPath $installDir -Force |
                Where-Object { $_.Name -ne 'data' -and $_.Name -notlike 'unins*' } |
                Remove-Item -Recurse -Force
        }
        New-Item -ItemType Directory -Force -Path $installDir | Out-Null
        Get-ChildItem -LiteralPath $unpacked -Force | Copy-Item -Destination $installDir -Recurse -Force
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
            $link.Description = 'AirBridge - show this PC''s screen on an iPad or Apple TV'
            $link.Save()
        }
    }

    Write-Host ''
    Write-Host ("  AirBridge {0} is installed in {1}" -f $release.tag_name, $installDir) -ForegroundColor Green
    Write-Host '  Open it from the Start menu or the Desktop; it lives in the system tray.'
    Write-Host '  If Windows asks whether AirBridge may use the network, either answer is fine.'
    Write-Host ''
    if ($env:AIRBRIDGE_NO_LAUNCH -ne '1') { Start-Process -FilePath $exe }
}
