$AppDir = Join-Path $env:LOCALAPPDATA 'tailpulse'
$ConfDir = Join-Path $env:APPDATA 'tailpulse'
$BinDir = Join-Path $AppDir 'bin'
$ConfFile = Join-Path $ConfDir 'env'
$LogFile = Join-Path $AppDir 'tailpulse.log'
$Launcher = Join-Path $AppDir 'run.pyw'
$Pythonw = Join-Path $AppDir '.venv\Scripts\pythonw.exe'
$StartupLink = Join-Path ([Environment]::GetFolderPath('Startup')) 'tailpulse.lnk'

function Read-TailpulseConfig {
    $settings = @{}
    if (Test-Path -LiteralPath $ConfFile) {
        foreach ($line in Get-Content -LiteralPath $ConfFile -Encoding UTF8) {
            if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)=(.*)$') {
                $settings[$Matches[1]] = $Matches[2]
            }
        }
    }
    $settings
}

function Get-TailscaleIP {
    $ts = Get-Command tailscale.exe -CommandType Application -ErrorAction SilentlyContinue
    $exe = $ts.Source
    if (!$exe -and $env:ProgramFiles) {
        $candidate = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe'
        if (Test-Path -LiteralPath $candidate) { $exe = $candidate }
    }
    if ($exe) {
        try {
            $addresses = & $exe ip -4 2>$null
            if ($LASTEXITCODE -eq 0) { $addresses | Select-Object -First 1 }
        } catch { return }
    }
}

function Get-TailpulseTask {
    if (Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue) {
        Get-ScheduledTask -TaskName tailpulse -TaskPath '\' -ErrorAction SilentlyContinue
    }
}

function Get-TailpulseProcess {
    $launcherPattern = '(?:^|\s)"?' + [regex]::Escape($Launcher) + '"?(?:\s|$)'
    Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe'" |
        Where-Object { $_.CommandLine -match $launcherPattern }
}

function Stop-TailpulseService {
    if (Get-TailpulseTask) {
        Stop-ScheduledTask -TaskName tailpulse -TaskPath '\' -ErrorAction Stop
    }
    Get-TailpulseProcess | ForEach-Object {
        $process = Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue
        if ($process) {
            Stop-Process -InputObject $process -Force
            $process.WaitForExit(5000) | Out-Null
        }
    }
}

function Start-TailpulseService {
    if (Test-Path -LiteralPath $StartupLink) {
        Start-Process -FilePath $Pythonw -ArgumentList ('"' + $Launcher + '"') -WorkingDirectory $AppDir
    } else {
        Start-ScheduledTask -TaskName tailpulse -TaskPath '\'
    }
}

function Invoke-TailpulseApi([string]$Path) {
    try {
        $data = Invoke-RestMethod -UseBasicParsing -TimeoutSec 2 -Uri "$LocalTarget$Path" -ErrorAction Stop
        return @{ Data = $data }
    } catch { return $null }
}

function Get-PeerUrl([string]$Value) {
    $value = $Value.Trim()
    $hasScheme = $value -match '^https?://'
    if (!$hasScheme) {
        $address = $null
        if ([Net.IPAddress]::TryParse($value, [ref]$address) -and
            $address.AddressFamily -eq [Net.Sockets.AddressFamily]::InterNetworkV6 -and
            !$value.StartsWith('[')) {
            $value = "[$value]"
        }
        $value = "http://$value"
    }
    $authority = ($value -split '://', 2)[1] -split '[/#?]', 2 | Select-Object -First 1
    $uri = $null
    if ($value -match '[\s\\?#]' -or $authority -match '@|:$' -or
        ![uri]::TryCreate($value, [UriKind]::Absolute, [ref]$uri) -or
        !$uri.Host -or $uri.Port -eq 0 -or $uri.UserInfo) {
        throw 'Expected an HTTP(S) URL or a host with a valid port.'
    }
    if (!$hasScheme -and $authority -notmatch ':\d+$') {
        $builder = [UriBuilder]::new($uri)
        $builder.Port = 61210
        $uri = $builder.Uri
    }
    if ($authority -match ':\d+$' -and $uri.IsDefaultPort) {
        return "$($uri.Scheme)://$($uri.Host):$($uri.Port)$($uri.AbsolutePath.TrimEnd('/'))"
    }
    $uri.GetLeftPart([UriPartial]::Path).TrimEnd('/')
}

function Format-PeerPercent($Value) {
    if ($null -eq $Value) { return '-' }
    if ($Value -is [pscustomobject]) {
        if ($null -ne $Value.percent) { $Value = $Value.percent } else { $Value = $Value.pct }
    }
    if ($null -eq $Value) { return '-' }
    if ($Value -is [ValueType]) { return "$Value%" }
    $Value
}

function Show-PeerDevices($Devices) {
    $rows = foreach ($device in $Devices) {
        $metrics = $device.now
        if (!$metrics) { $metrics = $device }
        $cpu = $metrics.cpu_pct
        if ($null -eq $cpu) { $cpu = $metrics.cpu }
        $mem = $metrics.mem_pct
        if ($null -eq $mem) { $mem = $metrics.mem }
        if ($null -eq $mem) { $mem = $metrics.memory }
        $name = $device.name
        if (!$name) { $name = $device.hostname }
        if (!$name) { $name = $device.id }
        $status = $device.status
        if (!$status -and $null -ne $device.online) {
            $status = if ($device.online) { 'online' } else { 'offline' }
        }
        $os = $device.os
        if (!$os) { $os = $device.os_type }
        [pscustomobject][ordered]@{
            NAME = $name
            OS = $os
            STATUS = $status
            CPU = Format-PeerPercent $cpu
            MEM = Format-PeerPercent $mem
            SOURCE = $device.source
        }
    }
    $rows | Format-Table -AutoSize
    "$(@($Devices).Count) device(s)"
}

function Invoke-Peers {
    $action = 'list'
    if ($args.Count) { $action = $args[0] }
    $value = $args[1]
    $name = $null
    switch ($action) {
        'list' {
            if ($args.Count -gt 1) { throw 'Usage: tailpulse peers list' }
            $live = Invoke-TailpulseApi '/api/devices'
            if ($live) {
                $data = $live.Data
                if ($data -is [array]) { Show-PeerDevices $data; return }
                if ($data.PSObject.Properties['devices']) { Show-PeerDevices $data.devices; return }
            }
        }
        'add' {
            if (!$value -or ($args.Count -ne 2 -and
                ($args.Count -ne 4 -or $args[2] -ne '--name' -or !$args[3]))) {
                throw 'Usage: tailpulse peers add <host-or-url> [--name <alias>]'
            }
            $name = $args[3]
        }
        { $_ -in 'remove', 'hide', 'unhide' } {
            if (!$value -or $args.Count -ne 2) { throw "Usage: tailpulse peers $action <id-or-host>" }
        }
        default { throw 'Usage: tailpulse peers [list|add|remove|hide|unhide]' }
    }

    $file = $settings.TAILPULSE_PEERS_FILE
    if (!$file) { $file = $env:TAILPULSE_PEERS_FILE }
    if (!$file) { $file = Join-Path $ConfDir 'peers.json' }
    $file = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($file)
    if (Test-Path -LiteralPath $file) {
        $config = Get-Content -LiteralPath $file -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($config -isnot [pscustomobject]) { throw "Expected a JSON object in $file." }
    } else {
        $config = [pscustomobject][ordered]@{
            auto_discover = $true
        }
    }
    $peers = @($config.peers | Where-Object { $null -ne $_ })
    $ignore = @($config.ignore | Where-Object { $null -ne $_ })
    switch ($action) {
        'list' {
            'The service is stopped or the devices API is unavailable. Configured peers:'
            $peers | Format-Table id, name, url -AutoSize
            "$($peers.Count) configured peer(s)"
            return
        }
        'add' {
            $url = Get-PeerUrl $value
            $peerHost = ([uri]$url).DnsSafeHost
            if (!$name) { $name = $peerHost }
            $id = ($name.ToLowerInvariant() -replace '[^a-z0-9]+', '-').Trim('-')
            if (!$id) { $id = ($peerHost.ToLowerInvariant() -replace '[^a-z0-9]+', '-').Trim('-') }
            if (!$id) { throw 'Use --name with at least one ASCII letter or digit.' }
            if ($id -eq 'local') { throw "Use --name to give this peer an ID other than 'local'." }
            $peers = @($peers | Where-Object { $_.id -ne $id -and $_.url.TrimEnd('/') -ne $url })
            $peers += [pscustomobject]@{ id = $id; name = $name; url = $url }
            $ignore = @($ignore | Where-Object { $_ -notin $peerHost, $id, $value })
        }
        'remove' {
            $trimmed = $value.TrimEnd('/')
            $peers = @($peers | Where-Object {
                $trimmed -notin $_.id, $_.name, ([uri]$_.url).DnsSafeHost, $_.url.TrimEnd('/')
            })
        }
        'hide' { if ($value -notin $ignore) { $ignore += $value } }
        'unhide' { $ignore = @($ignore | Where-Object { $_ -ne $value }) }
    }
    $config | Add-Member -NotePropertyName peers -NotePropertyValue $peers -Force
    $config | Add-Member -NotePropertyName ignore -NotePropertyValue $ignore -Force
    $parent = Split-Path -Parent $file
    [void][IO.Directory]::CreateDirectory($parent)
    $tempFile = Join-Path $parent ([IO.Path]::GetRandomFileName())
    try {
        [IO.File]::WriteAllText($tempFile, ($config | ConvertTo-Json -Depth 32) + [Environment]::NewLine)
        if ([IO.File]::Exists($file)) { [IO.File]::Replace($tempFile, $file, [NullString]::Value) }
        else { [IO.File]::Move($tempFile, $file) }
    } finally {
        if ([IO.File]::Exists($tempFile)) { [IO.File]::Delete($tempFile) }
    }
    Invoke-TailpulseApi '/api/devices?refresh=1' | Out-Null
}

function Get-LatestTailpulseRelease([string]$Repo = 'SandunRathsara/tailpulse') {
    try {
        $release = Invoke-RestMethod -UseBasicParsing -TimeoutSec 15 -Uri "https://api.github.com/repos/$Repo/releases/latest" -Headers @{
            'User-Agent' = 'tailpulse-cli'
            'Accept' = 'application/vnd.github+json'
        } -ErrorAction Stop
    } catch {
        $status = 0
        try { $status = [int]$_.Exception.Response.StatusCode } catch { }
        if ($status -eq 404) { return @{ Status = 'none'; Release = $null } }
        return @{ Status = 'error'; Release = $null }
    }
    if (!$release -or $release.draft -or $release.prerelease -or $release.tag_name -notmatch '^v\d+\.\d+\.\d+$') {
        return @{ Status = 'none'; Release = $null }
    }
    @{ Status = 'ok'; Release = $release }
}

function Get-TailpulseVersion {
    $python = Join-Path $AppDir '.venv\Scripts\python.exe'
    try {
        $output = & $python (Join-Path $AppDir 'app\server.py') --version 2>$null
        if ($LASTEXITCODE -eq 0 -and $output) {
            return ([string]($output | Select-Object -First 1)).Trim()
        }
    } catch { }
    return $null
}

function ConvertTo-TailpulseVersion([string]$Text) {
    if ($Text -match '(\d+)\.(\d+)\.(\d+)') {
        return [version]::new([int]$Matches[1], [int]$Matches[2], [int]$Matches[3])
    }
    return $null
}

function Invoke-Update {
    $check = $false
    $refArg = $null
    $index = 0
    while ($index -lt $args.Count) {
        $arg = [string]$args[$index]
        switch ($arg) {
            '--check' { $check = $true }
            '--ref' {
                if ($index + 1 -ge $args.Count -or !$args[$index + 1]) {
                    throw 'Usage: tailpulse update [--check | --ref REF]'
                }
                $index++
                $refArg = [string]$args[$index]
            }
            default { throw "Unknown option for update: $arg. Usage: tailpulse update [--check | --ref REF]" }
        }
        $index++
    }
    $repo = if ($env:TAILPULSE_REPO) { $env:TAILPULSE_REPO } elseif ($settings.TAILPULSE_REPO) { $settings.TAILPULSE_REPO } else { 'SandunRathsara/tailpulse' }
    if ($check) {
        if ($refArg) { throw 'Usage: tailpulse update [--check | --ref REF]' }
        $current = Get-TailpulseVersion
        $res = Get-LatestTailpulseRelease $repo
        if ($res.Status -eq 'error') { throw "Couldn't query GitHub Releases for $repo (network error or rate limit)." }
        if ($res.Status -ne 'ok') { throw "Couldn't find a stable GitHub Release for $repo." }
        $latest = [string]$res.Release.tag_name
        $currentVersion = if ($current) { ConvertTo-TailpulseVersion $current }
        $latestVersion = ConvertTo-TailpulseVersion $latest
        if (!$currentVersion) {
            "Installed version is unknown; latest stable release is $latest."
            "https://github.com/$repo/releases/tag/$latest"
            return
        }
        if ($latestVersion -gt $currentVersion) {
            "Update available: $current -> $latest"
            "https://github.com/$repo/releases/tag/$latest"
            "Run 'tailpulse update' to install it."
        } else {
            "tailpulse is up to date ($current)."
        }
        return
    }
    if ($refArg) {
        $targetRef = $refArg
    } elseif ($env:TAILPULSE_REF) {
        $targetRef = $env:TAILPULSE_REF
    } else {
        $res = Get-LatestTailpulseRelease $repo
        if ($res.Status -eq 'ok') {
            $targetRef = [string]$res.Release.tag_name
        } elseif ($res.Status -eq 'none') {
            Write-Warning "No stable GitHub Release found for $repo; falling back to main."
            $targetRef = 'main'
        } else {
            throw "Couldn't query GitHub Releases for $repo (network error or rate limit). Retry later, or pass --ref main."
        }
    }
    $encodedRef = [uri]::EscapeDataString($targetRef)
    $url = "https://raw.githubusercontent.com/$repo/$encodedRef/install.ps1"
    $tempInstaller = Join-Path ([IO.Path]::GetTempPath()) ('tailpulse-install-' + [IO.Path]::GetRandomFileName() + '.ps1')
    try {
        Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $tempInstaller
        $installArgs = @{ Ref = $targetRef }
        if ($settings.TAILPULSE_HUB -eq '1') { $installArgs.Hub = $true }
        else { $installArgs.Peer = $true }
        & $tempInstaller @installArgs
    } finally {
        if (Test-Path -LiteralPath $tempInstaller) { Remove-Item -LiteralPath $tempInstaller -Force }
    }
}

function Show-TailpulseHelp {
    @'
Usage: tailpulse <command>

  status            Show whether tailpulse is running
  url               Print the URL to open
  peers [list|add|remove|hide|unhide]  Manage peers
  restart           Restart the service
  logs              Follow the service logs
  update [--check | --ref REF]  Update to the latest stable release
  uninstall         Remove tailpulse completely
  version           Print the installed version
  help              Show this help
'@
}

if ($MyInvocation.InvocationName -eq '.') { return }

$ErrorActionPreference = 'Stop'
try {
    $settings = Read-TailpulseConfig
    $Port = $settings.TAILPULSE_PORT
    if (!$Port) { $Port = 61210 }
    $LocalTarget = "http://127.0.0.1:$Port"
    $command = 'help'
    if ($args.Count) { $command = $args[0] }
    switch ($command) {
        'status' {
            $task = Get-TailpulseTask
            if ($task.State -eq 'Running' -or (Get-TailpulseProcess)) { 'tailpulse is running' }
            else { Write-Warning "tailpulse is not running (see 'tailpulse logs')." }
            "  local:   $LocalTarget"
            $tsIP = if ($settings.TAILPULSE_BIND -eq 'tailscale') { Get-TailscaleIP }
            if ($tsIP) { "  tailnet: http://${tsIP}:$Port" }
        }
        'url' {
            $tsIP = if ($settings.TAILPULSE_BIND -eq 'tailscale') { Get-TailscaleIP }
            if ($tsIP) { "http://${tsIP}:$Port" } else { $LocalTarget }
        }
        'peers' {
            $peerArgs = @($args | Select-Object -Skip 1)
            Invoke-Peers @peerArgs
        }
        'restart' { Stop-TailpulseService; Start-TailpulseService; 'Restarted.' }
        'logs' { Get-Content -LiteralPath $LogFile -Tail 50 -Wait }
        'update' {
            $updateArgs = @($args | Select-Object -Skip 1)
            Invoke-Update @updateArgs
        }
        'uninstall' {
            Stop-TailpulseService
            if (Get-TailpulseTask) { Unregister-ScheduledTask -TaskName tailpulse -TaskPath '\' -Confirm:$false }
            if (Test-Path -LiteralPath $StartupLink) { Remove-Item -LiteralPath $StartupLink -Force }
            $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
            $entries = @($userPath -split ';' | Where-Object { $_.TrimEnd('\') -ne $BinDir })
            if (($entries -join ';') -ne [string]$userPath) {
                [Environment]::SetEnvironmentVariable('Path', ($entries -join ';'), 'User')
            }
            foreach ($path in $AppDir, $ConfDir) {
                if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Recurse -Force }
            }
            'tailpulse uninstalled.'
        }
        { $_ -in 'version', '--version', '-v' } {
            & (Join-Path $AppDir '.venv\Scripts\python.exe') (Join-Path $AppDir 'app\server.py') --version
            exit $LASTEXITCODE
        }
        { $_ -in 'help', '-h', '--help' } { Show-TailpulseHelp }
        default { Show-TailpulseHelp; exit 1 }
    }
} catch {
    Write-Error $_ -ErrorAction Continue
    exit 1
}
