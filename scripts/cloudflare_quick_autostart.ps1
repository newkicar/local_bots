# Local Dots - Cloudflare QUICK tunnel autostart (ticket-less / credential-free).
#
# Pattern follows the proven scan-puzzle launcher (kill stale -> wipe log ->
# fresh hidden start -> poll for URL, with a single HTTP/2 fallback):
#   D:\uida0712\Downloads\MES二期\扫描拼图游戏\一键启动隧道.ps1
#
# It does NOT touch the Local Dots service or its code. The service is
# started by localdots_autostart.bat (separate Startup entry).
#
# Outputs (repo root):
#   cf_quick.log      cloudflared log (fresh each run)
#   cf_quick_url.txt  the fresh URL, written when the tunnel is up
#
# The URL is also pushed to the phone via ntfy (topic local_dots-thomas8717);
# the push is best-effort - on failure the URL file remains the fallback.
#
# NOTE: quick-tunnel URL rotates on EVERY start; the URL is valid only until
# the next boot / manual start. No Cloudflare account needed.

$ErrorActionPreference = "Continue"

$Repo    = "D:\Python Project\local_dots"
$Cf      = Join-Path $Repo "cloudflared.exe"
$Log     = Join-Path $Repo "cf_quick.log"
$UrlFile = Join-Path $Repo "cf_quick_url.txt"
$NtfyTopic = "local_dots-thomas8717"

# Targeted stop (NOT a blanket kill): only our own quick-tunnel cloudflared
# instances are stopped, identified by the cf_quick.log logfile marker in
# their command line. Tunnels started by other projects (e.g. the MES
# scan-puzzle launcher) keep running. Fail-safe: a cloudflared whose
# command line cannot be read is never stopped (miss a stale one rather
# than stop a foreign one).
function Stop-Cloudflared {
    $procs = Get-CimInstance Win32_Process -Filter "Name='cloudflared.exe'" -ErrorAction SilentlyContinue
    if ($procs) {
        foreach ($p in $procs) {
            $cmd = [string]$p.CommandLine
            if ($null -eq $cmd -or $cmd -eq "") {
                Write-Host "[..] cloudflared PID $p.ProcessId command line unreadable - NOT stopped (fail-safe)"
                continue
            }
            if ($cmd -like "*cf_quick.log*") {
                Write-Host "[..] stopping our stale cloudflared PID $p.ProcessId"
                Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
            } else {
                Write-Host "[..] keeping foreign cloudflared PID $p.ProcessId ($cmd)"
            }
        }
        Start-Sleep -Seconds 2
    }
}

# All argument values below are space-free on purpose (relative log name,
# loopback URL): Start-Process ArgumentList does not auto-quote spaces.
function Start-Cloudflared([string[]]$ExtraArgs) {
    $argList = @("tunnel", "--url", "http://127.0.0.1:8000", "--no-autoupdate", "--logfile", "cf_quick.log") + $ExtraArgs
    Start-Process -FilePath $Cf -ArgumentList $argList -WorkingDirectory $Repo -WindowStyle Hidden
}

function Get-TunnelUrl([int]$Seconds) {
    for ($i = 0; $i -lt $Seconds; $i++) {
        Start-Sleep -Seconds 1
        if (Test-Path $Log) {
            $lines = Get-Content $Log -ErrorAction SilentlyContinue
            if ($null -ne $lines) {
                $hit = $lines | Where-Object { $_ -match "https://[a-z0-9\-]+\.trycloudflare\.com" } | Select-Object -First 1
                if ($hit) {
                    $m = [regex]::Match($hit, "https://[a-z0-9\-]+\.trycloudflare\.com")
                    if ($m.Success) { return $m.Value }
                }
            }
        }
    }
    return $null
}

# 5) Best-effort push of the fresh URL to the phone via ntfy: the phone side
# subscribes to https://ntfy.sh/local_dots-thomas8717 in the ntfy app; a
# failed push never blocks the autostart flow (the URL file stays the fallback).
function Send-NtfyPush([string]$PushUrl) {
    try {
        Invoke-RestMethod -Method Post -Uri "https://ntfy.sh/$NtfyTopic" `
            -Body "Local Dots quick tunnel is up: $PushUrl" -TimeoutSec 10 -ErrorAction Stop | Out-Null
        Write-Host "[OK] pushed URL to phone (ntfy topic: $NtfyTopic)"
    } catch {
        Write-Host "[..] ntfy push failed (network issue?) - URL is still in $UrlFile"
    }
}

# 1.5) Network-readiness probe: at boot Wi-Fi may not be up yet. One
# outbound TCP connect to 1.1.1.1:443 (no DNS involved), 8s budget.
function Test-NetworkReady {
    try {
        $client = [System.Net.Sockets.TcpClient]::new()
        $arp = $client.BeginConnect("1.1.1.1", 443, $null, $null)
        if ($arp.AsyncWaitHandle.WaitOne(8000)) {
            $client.EndConnect($arp)
            $client.Close()
            return $true
        }
        $client.Close()
        return $false
    } catch {
        return $false
    }
}

Write-Host "[LocalDots] quick-tunnel autostart"

if (-not (Test-Path $Cf)) {
    Write-Host "[X] cloudflared.exe not found at $Cf"
    exit 1
}

# 1) Soft-wait (max 30s) for the local service so the URL is usable sooner.
#    The tunnel is created anyway if the service is still down.
$svcUp = $false
for ($i = 0; $i -lt 30; $i++) {
    try {
        $r = Invoke-WebRequest "http://127.0.0.1:8000/" -UseBasicParsing -TimeoutSec 2 -ErrorAction Stop
        if ($r.StatusCode) { $svcUp = $true; break }
    } catch { }
    Start-Sleep -Seconds 1
}
if (-not $svcUp) { Write-Host "[..] service 127.0.0.1:8000 not up yet - starting tunnel anyway" }

# 1.5) At boot the network may still be down: wait up to 60s (12 x 5s
#      probes) for outbound TCP before pulling the tunnel. If it is still
#      down, start anyway - the 600s rescue watcher below keeps
#      cloudflared auto-reconnecting until the network comes back.
$netUp = Test-NetworkReady
if (-not $netUp) {
    Write-Host "[..] network not ready - waiting up to 60s ..."
    for ($i = 0; $i -lt 12; $i++) {
        Start-Sleep -Seconds 5
        $netUp = Test-NetworkReady
        if ($netUp) { break }
    }
    if ($netUp) {
        Write-Host "[..] network is up - proceeding"
    } else {
        Write-Host "[X] network still down after 60s - starting tunnel anyway; the 600s rescue watcher will recover it"
    }
}

# 2) Stop our stale cloudflared (targeted) + wipe log, then a fresh start (QUIC/UDP first).
Stop-Cloudflared
if (Test-Path $Log) { Remove-Item $Log -Force -ErrorAction SilentlyContinue }
if (Test-Path $UrlFile) { Remove-Item $UrlFile -Force -ErrorAction SilentlyContinue }

Write-Host "[..] starting cloudflared (QUIC) ..."
Start-Cloudflared @()
$Url = Get-TunnelUrl 30

# 3) Still no URL -> likely UDP blocked; retry once over HTTP/2 (TCP/443).
if (-not $Url) {
    Write-Host "[..] no URL in 30s, retrying with --protocol http2 (TCP/443) ..."
    Stop-Cloudflared
    if (Test-Path $Log) { Remove-Item $Log -Force -ErrorAction SilentlyContinue }
    Start-Cloudflared @("--protocol", "http2")
    $Url = Get-TunnelUrl 30
}

if ($Url) {
    Set-Content -Path $UrlFile -Value $Url -Encoding ASCII
    Write-Host "[OK] quick tunnel URL: $Url"
    Write-Host "[OK] saved to $UrlFile"
    Send-NtfyPush $Url
} else {
    # Rescue: network may be down at boot (no Wi-Fi / airplane mode). The last
    # cloudflared (http2) is still running and auto-reconnects; keep watching
    # up to 600s more and save the URL file as soon as it re-registers.
    Write-Host "[..] no URL yet (network down?) - cloudflared keeps retrying; watching 600s ..."
    for ($i = 0; $i -lt 100; $i++) {
        $Url = Get-TunnelUrl 1
        if ($Url) { break }
        Start-Sleep -Seconds 5
    }
    if ($Url) {
        Set-Content -Path $UrlFile -Value $Url -Encoding ASCII
        Write-Host "[OK] quick tunnel URL: $Url (recovered after network came back)"
        Write-Host "[OK] saved to $UrlFile"
        Send-NtfyPush $Url
        exit 0
    }
    Write-Host "[X] still no URL after 600s watching. Network likely still down - re-run the startup bat when the network is back. Last log lines:"
    if (Test-Path $Log) { Get-Content $Log -Tail 12 }
    exit 1
}
