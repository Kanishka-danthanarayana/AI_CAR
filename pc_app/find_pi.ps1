param([string]$ExplicitIp = "")

$ErrorActionPreference = "SilentlyContinue"
$cacheFile = Join-Path $PSScriptRoot ".last_pi_ip"
$piMac = "D4-75-F4-69-03-F3"

function Test-PiPort([string]$HostOrIp, [int]$TimeoutMs = 450) {
    if ([string]::IsNullOrWhiteSpace($HostOrIp)) { return $false }
    foreach ($port in @(8765, 22)) {
        try {
            $client = New-Object System.Net.Sockets.TcpClient
            $ar = $client.BeginConnect($HostOrIp, $port, $null, $null)
            if ($ar.AsyncWaitHandle.WaitOne($TimeoutMs, $false)) {
                $client.EndConnect($ar)
                $client.Close()
                return $true
            }
            $client.Close()
        } catch {}
    }
    return $false
}

function Find-ViaUdpBeacon([int]$TimeoutMs = 1100) {
    $sockets = @()
    try {
        $magic = [System.Text.Encoding]::ASCII.GetBytes("CAR_AGENT_DISCOVER")
        $localIps = @(Get-NetIPAddress -AddressFamily IPv4 | Where-Object {
            $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*"
        } | Select-Object -ExpandProperty IPAddress)
        foreach ($lip in ($localIps + @("0.0.0.0") | Select-Object -Unique)) {
            try {
                $u = New-Object System.Net.Sockets.UdpClient
                $u.EnableBroadcast = $true
                $u.Client.Bind([System.Net.IPEndPoint]::new([System.Net.IPAddress]::Parse($lip), 0))
                $targets = @("255.255.255.255")
                if ($lip -ne "0.0.0.0") {
                    $p = $lip.Split(".")
                    if ($p.Length -eq 4) { $targets += "$($p[0]).$($p[1]).$($p[2]).255" }
                }
                foreach ($t in ($targets | Select-Object -Unique)) {
                    [void]$u.Send($magic, $magic.Length, $t, 8766)
                }
                $sockets += $u
            } catch {}
        }
        $deadline = (Get-Date).AddMilliseconds($TimeoutMs)
        while ($sockets.Count -gt 0 -and (Get-Date) -lt $deadline) {
            foreach ($u in $sockets) {
                if ($u.Available -gt 0) {
                    $ep = [System.Net.IPEndPoint]::new([System.Net.IPAddress]::Any, 0)
                    $bytes = $u.Receive([ref]$ep)
                    $txt = [System.Text.Encoding]::UTF8.GetString($bytes)
                    if ($txt -match '"app"\s*:\s*"car-agent"') {
                        return $ep.Address.IPAddressToString
                    }
                }
            }
            Start-Sleep -Milliseconds 40
        }
    } finally {
        foreach ($u in $sockets) { $u.Close() }
    }
    return $null
}

$candidates = New-Object System.Collections.Generic.List[string]
if ($ExplicitIp) { $candidates.Add($ExplicitIp) }
if (-not $ExplicitIp) {
    $udpIp = Find-ViaUdpBeacon
    if ($udpIp) { $candidates.Add($udpIp) }
}
if (Test-Path $cacheFile) {
    $cached = (Get-Content $cacheFile -TotalCount 1).Trim()
    if ($cached) { $candidates.Add($cached) }
}
$candidates.Add("orangepizero3w.local")

Get-NetNeighbor -AddressFamily IPv4 | Where-Object {
    $_.LinkLayerAddress -eq $piMac -and $_.State -ne "Incomplete"
} | ForEach-Object { $candidates.Add($_.IPAddress) }

foreach ($cand in ($candidates | Select-Object -Unique)) {
    if (Test-PiPort $cand) {
        $cand | Set-Content $cacheFile -Encoding Ascii
        Write-Output $cand
        exit 0
    }
}

# Fallback: async /24 subnet scan on active local adapters (Wi-Fi / Hotspot)
$localPrefixes = Get-NetIPAddress -AddressFamily IPv4 | Where-Object {
    $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*"
} | ForEach-Object {
    $parts = $_.IPAddress.Split(".")
    if ($parts.Length -eq 4) { "$($parts[0]).$($parts[1]).$($parts[2])" }
} | Select-Object -Unique

foreach ($prefix in $localPrefixes) {
    $probes = 1..254 | ForEach-Object {
        $ip = "$prefix.$_"
        $c = New-Object System.Net.Sockets.TcpClient
        [pscustomobject]@{ IP = $ip; Client = $c; Task = $c.ConnectAsync($ip, 22) }
    }
    Start-Sleep -Milliseconds 1000
    $openIps = @($probes | Where-Object { $_.Client.Connected } | ForEach-Object { $_.IP })
    $probes | ForEach-Object { $_.Client.Dispose() }

    if ($openIps.Count -gt 0) {
        $macHit = Get-NetNeighbor -AddressFamily IPv4 | Where-Object {
            $_.LinkLayerAddress -eq $piMac -and ($openIps -contains $_.IPAddress)
        } | Select-Object -First 1 -ExpandProperty IPAddress
        $chosen = if ($macHit) { $macHit } else { $openIps[0] }
        $chosen | Set-Content $cacheFile -Encoding Ascii
        Write-Output $chosen
        exit 0
    }
}

exit 1
