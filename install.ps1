# tailpulse installer: https://github.com/SandunRathsara/tailpulse
param(
    [switch]$Peer,
    [switch]$Hub,
    [int]$Port = 0,
    [string]$Ref = $env:TAILPULSE_REF
)
$ErrorActionPreference = 'Stop'
if ($Peer -and $Hub) { throw 'Choose either -Peer or -Hub.' }
if ($PSBoundParameters.ContainsKey('Port') -and ($Port -lt 1 -or $Port -gt 65535)) {
    throw '-Port must be between 1 and 65535.'
}

$repo = if ($env:TAILPULSE_REPO) { $env:TAILPULSE_REPO } else { 'SandunRathsara/tailpulse' }
function Get-HttpStatusCode($ErrorRecord) {
    try { return [int]$ErrorRecord.Exception.Response.StatusCode } catch { return 0 }
}
$tempDir = $null
try {
    $source = $PSScriptRoot
    if (!$source -or !(Test-Path -LiteralPath (Join-Path $source 'app\server.py'))) {
        $tempDir = Join-Path ([IO.Path]::GetTempPath()) ([IO.Path]::GetRandomFileName())
        [void][IO.Directory]::CreateDirectory($tempDir)
        if (!$Ref) {
            try {
                $release = Invoke-RestMethod -UseBasicParsing -Uri "https://api.github.com/repos/$repo/releases/latest" -Headers @{
                    'User-Agent' = 'tailpulse-installer'
                    'Accept' = 'application/vnd.github+json'
                } -ErrorAction Stop
                if ($release -and !$release.draft -and !$release.prerelease -and
                    $release.tag_name -match '^v\d+\.\d+\.\d+$') {
                    $Ref = $release.tag_name
                } else {
                    Write-Warning "No stable GitHub Release found for $repo; falling back to main."
                    $Ref = 'main'
                }
            } catch {
                if ((Get-HttpStatusCode $_) -eq 404) {
                    Write-Warning "No stable GitHub Release found for $repo; falling back to main."
                    $Ref = 'main'
                } else {
                    throw "Couldn't query GitHub Releases for $repo (network error or rate limit). Retry later, or pass -Ref main."
                }
            }
        }
        $archive = Join-Path $tempDir 'tailpulse.zip'
        $encodedRef = [uri]::EscapeDataString($Ref)
        $downloaded = $false
        if ($Ref -match '^v\d+\.\d+\.\d+$') {
            $releaseBase = "https://github.com/$repo/releases/download/$encodedRef"
            $releaseArchive = Join-Path $tempDir "tailpulse-$Ref.zip"
            $sumsFile = Join-Path $tempDir 'SHA256SUMS.txt'
            $haveAssets = $false
            $assetsMissing = $false
            try {
                Invoke-WebRequest -UseBasicParsing -Uri "$releaseBase/tailpulse-$encodedRef.zip" -OutFile $releaseArchive
                Invoke-WebRequest -UseBasicParsing -Uri "$releaseBase/SHA256SUMS.txt" -OutFile $sumsFile
                $haveAssets = $true
            } catch {
                if ((Get-HttpStatusCode $_) -eq 404) {
                    $assetsMissing = $true
                } else {
                    throw "Failed to download release assets for $Ref. Retry later, or pass -Ref main. ($($_.Exception.Message))"
                }
            }
            if ($haveAssets) {
                $archiveName = "tailpulse-$Ref.zip"
                $expected = $null
                foreach ($line in Get-Content -LiteralPath $sumsFile) {
                    if ($line -match '^\s*([0-9a-fA-F]{64})\s+\*?(.+?)\s*$' -and ($Matches[2] -replace '^\./', '') -eq $archiveName) {
                        $expected = $Matches[1]
                        break
                    }
                }
                if (!$expected) { throw "SHA256SUMS.txt is missing an entry for $archiveName." }
                $actual = (Get-FileHash -LiteralPath $releaseArchive -Algorithm SHA256).Hash
                if (![string]::Equals($actual, $expected, [StringComparison]::OrdinalIgnoreCase)) {
                    throw "SHA256 checksum mismatch for $archiveName."
                }
                Expand-Archive -LiteralPath $releaseArchive -DestinationPath $tempDir
                $source = (Get-ChildItem -LiteralPath $tempDir -Directory | Select-Object -First 1).FullName
                $downloaded = $true
            } elseif ($assetsMissing) {
                Write-Warning "Release $Ref has no verified archive assets (404); downloading source archive instead."
            }
        }
        if (!$downloaded) {
            $url = "https://codeload.github.com/$repo/zip/$encodedRef"
            Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $archive
            Expand-Archive -LiteralPath $archive -DestinationPath $tempDir
            $source = (Get-ChildItem -LiteralPath $tempDir -Directory | Select-Object -First 1).FullName
        }
    }
    . (Join-Path $source 'bin\tailpulse.ps1')

    $testPython = 'import sys; sys.exit(sys.version_info < (3, 8))'
    $python = Join-Path $AppDir '.venv\Scripts\python.exe'
    $basePython = $null
    $pythonArgs = @()
    $venvOk = $false
    if (Test-Path -LiteralPath $python) {
        & $python -c $testPython
        $venvOk = $LASTEXITCODE -eq 0
    }
    if (!$venvOk) {
        # Ignore Microsoft Store aliases that may open the Store when run.
        foreach ($candidate in 'py.exe', 'python.exe') {
            $command = Get-Command $candidate -CommandType Application -ErrorAction SilentlyContinue |
                Select-Object -First 1
            if (!$command -or $command.Source -like '*\Microsoft\WindowsApps\*') { continue }
            $pythonArgs = @()
            if ($candidate -eq 'py.exe') { $pythonArgs = @('-3') }
            & $command.Source @pythonArgs -c $testPython
            if ($LASTEXITCODE -eq 0) { $basePython = $command.Source; break }
        }
        if (!$basePython) { throw 'Python 3.8 or newer is required. Install Python for your user and try again.' }
    }

    $displayRef = if ($Ref) { $Ref } else { 'local' }
    Write-Host "==> Installing tailpulse ($displayRef)"
    Stop-TailpulseService
    foreach ($dir in $AppDir, $ConfDir, $BinDir) { [void][IO.Directory]::CreateDirectory($dir) }
    if (!$venvOk) {
        & $basePython @pythonArgs -m venv (Join-Path $AppDir '.venv')
        if ($LASTEXITCODE -ne 0) { throw "Couldn't create the tailpulse virtual environment." }
    }
    $uv = Get-Command uv.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($uv) {
        & $uv.Source pip install --python $python psutil
    } else {
        & $python -m pip install --disable-pip-version-check psutil
    }
    if ($LASTEXITCODE -ne 0) { throw "Couldn't install psutil." }

    $app = Join-Path $AppDir 'app'
    if (Test-Path -LiteralPath $app) { Remove-Item -LiteralPath $app -Recurse -Force }
    Copy-Item -LiteralPath (Join-Path $source 'app') -Destination $app -Recurse -Force
    foreach ($name in 'tailpulse.ps1', 'tailpulse.cmd') {
        Copy-Item -LiteralPath (Join-Path $source "bin\$name") -Destination $BinDir -Force
    }

    $settings = Read-TailpulseConfig
    if (!$Port -and $settings.TAILPULSE_PORT) {
        if (![int]::TryParse($settings.TAILPULSE_PORT, [ref]$Port) -or $Port -lt 1 -or $Port -gt 65535) {
            throw "Invalid TAILPULSE_PORT in $ConfFile. Specify a port with -Port."
        }
    }
    if (!$Port) {
        for ($candidate = 61210; $candidate -le 65535; $candidate++) {
            $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, $candidate)
            try {
                $listener.ExclusiveAddressUse = $true
                $listener.Start()
                $Port = $candidate
                break
            } catch [Net.Sockets.SocketException] {
                continue
            } finally {
                $listener.Stop()
            }
        }
        if (!$Port) { throw 'No free port found. Specify a port with -Port.' }
    }

    foreach ($key in 'TAILPULSE_HOST', 'TAILPULSE_HTTPS_PORT', 'TAILPULSE_DOCKER_SOCK', 'TAILPULSE_PEERS_FILE', 'TAILPULSE_WEB_UPDATE', 'TAILPULSE_UPDATE_CHECK', 'TAILPULSE_UPDATE_INTERVAL', 'TAILPULSE_REPO') {
        $override = [Environment]::GetEnvironmentVariable($key)
        if ($override) { $settings[$key] = $override }
    }
    $settings.TAILPULSE_PORT = $Port
    if (!$settings.TAILPULSE_HOST) { $settings.TAILPULSE_HOST = '127.0.0.1' }
    if (!$settings.TAILPULSE_HTTPS_PORT) { $settings.TAILPULSE_HTTPS_PORT = '8456' }
    if ($Hub) {
        $settings.TAILPULSE_HUB = '1'
        $settings.TAILPULSE_BIND = if ($env:TAILPULSE_BIND) { $env:TAILPULSE_BIND } elseif ($settings.TAILPULSE_BIND) { $settings.TAILPULSE_BIND } else { 'localhost' }
    } else {
        $settings.TAILPULSE_HUB = '0'
        $settings.TAILPULSE_BIND = 'tailscale'
    }
    $lines = foreach ($key in ($settings.Keys | Sort-Object)) { "$key=$($settings[$key])" }
    [IO.File]::WriteAllLines($ConfFile, [string[]]$lines)

    $launcherBody = @'
import os
from pathlib import Path
import runpy
import sys

root = Path(__file__).resolve().parent
config = Path(os.environ["APPDATA"]) / "tailpulse" / "env"
with (root / "tailpulse.log").open("a", encoding="utf-8", buffering=1) as log:
    sys.stdout = sys.stderr = log
    if config.is_file():
        for line in config.read_text(encoding="utf-8-sig").splitlines():
            key, equals, value = line.lstrip().partition("=")
            if equals and key.isidentifier():
                os.environ[key] = value

    server = root / "app" / "server.py"
    sys.path.insert(0, str(server.parent))
    try:
        runpy.run_path(str(server), run_name="__main__")
    except Exception:
        import traceback
        traceback.print_exc()
        sys.exit(1)
'@
    [IO.File]::WriteAllText($Launcher, $launcherBody)
    if (!(Test-Path -LiteralPath $LogFile)) { [IO.File]::WriteAllText($LogFile, '') }

    $taskRegistered = $false
    try {
        $user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
        $action = New-ScheduledTaskAction -Execute $Pythonw -Argument ('"' + $Launcher + '"') -WorkingDirectory $AppDir
        $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
        $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
        $taskSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero)
        Register-ScheduledTask -TaskName tailpulse -TaskPath '\' -Action $action -Trigger $trigger -Principal $principal -Settings $taskSettings -Force | Out-Null
        $taskRegistered = $true
        Start-ScheduledTask -TaskName tailpulse -TaskPath '\'
    } catch {
        if ($taskRegistered) {
            Unregister-ScheduledTask -TaskName tailpulse -TaskPath '\' -Confirm:$false
        }
        Write-Warning "Scheduled Task setup failed. Using the Startup folder. $($_.Exception.Message)"
        $shell = New-Object -ComObject WScript.Shell
        $shortcut = $shell.CreateShortcut($StartupLink)
        $shortcut.TargetPath = $Pythonw
        $shortcut.Arguments = '"' + $Launcher + '"'
        $shortcut.WorkingDirectory = $AppDir
        $shortcut.Save()
        Start-TailpulseService
    }
    if ($taskRegistered -and (Get-TailpulseTask) -and (Test-Path -LiteralPath $StartupLink)) {
        Remove-Item -LiteralPath $StartupLink -Force
    }

    $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    if ($BinDir -notin @($userPath -split ';' | ForEach-Object { $_.TrimEnd('\') })) {
        $entries = @($userPath -split ';' | Where-Object { $_ })
        [Environment]::SetEnvironmentVariable('Path', (($entries + $BinDir) -join ';'), 'User')
        Write-Host "Open a new terminal to use the tailpulse command."
    }

    $LocalTarget = "http://127.0.0.1:$Port"
    $ready = $false
    for ($attempt = 0; $attempt -lt 20; $attempt++) {
        if (Invoke-TailpulseApi '/api/now') { $ready = $true; break }
        Start-Sleep -Milliseconds 500
    }
    if (!$ready) { Write-Warning "The service hasn't answered yet. See $LogFile." }

    $tsIP = Get-TailscaleIP
    if ($tsIP) {
        if ($settings.TAILPULSE_BIND -eq 'tailscale') { Write-Host "Tailnet endpoint: http://${tsIP}:$Port" }
        else { Write-Host "Tailscale address: http://${tsIP}:$Port (tailpulse is bound locally)" }
    } else {
        Write-Host "Connect Tailscale, then run 'tailpulse restart' and 'tailpulse url' for the peer endpoint."
    }
    Write-Host "Local URL: $LocalTarget"
    if ($settings.TAILPULSE_BIND -eq 'tailscale') {
        Write-Host 'If Windows Firewall blocks the peer endpoint, run in an elevated PowerShell:'
        Write-Host ('New-NetFirewallRule -DisplayName "tailpulse (Tailscale)" -Direction Inbound -Protocol TCP -LocalPort {0} -InterfaceAlias "*Tailscale*" -Action Allow' -f $Port)
    }
    Write-Host "Manage it with: tailpulse status | url | peers | logs | restart | update | uninstall"
} finally {
    if ($tempDir) { Remove-Item -LiteralPath $tempDir -Recurse -Force }
}
