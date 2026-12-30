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
#   cf_quick.log       cloudflared log (fresh each run)
#   cf_quick_err.log   cloudflared stderr (fresh each run; quick-tunnel errors
#                      like "status 429" land ONLY here, never in cf_quick.log)
#   cf_quick_url.txt   the fresh URL, written when the tunnel is up
#   tailscale_url.txt  fallback URL (https://<machine>.<tailnet>.ts.net),
#                      written only when the Tailscale fallback publishes
#
# Fast-fail (#129): if our own cloudflared exits without giving a URL (e.g.
# Cloudflare's HTTP 429 quick-tunnel rate limit), the script skips the HTTP/2
# retry and the 600s watcher instead of waiting on a dead process, and dumps
# the stderr tail at the failure exit so the cause lands in cf_autostart.log.
#
# Tailscale fallback (#131, umbrella #128): every Cloudflare failure exit
# (cloudflared.exe missing, fast-fail, or the 600s watcher timeout) hands over
# to Start-TailscaleFallback, which serves 127.0.0.1:8000 to the tailnet via
# `tailscale serve --bg 8000` (idempotent; tailnet-only - public exposure is
# off the table per the security baseline), writes tailscale_url.txt and pushes
# it to the phone via ntfy (same topic; the message body says it came via
# Tailscale). The success path (quick-tunnel URL obtained) never touches
# Tailscale.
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
$ErrLog  = Join-Path $Repo "cf_quick_err.log"
$UrlFile = Join-Path $Repo "cf_quick_url.txt"
$TsUrlFile = Join-Path $Repo "tailscale_url.txt"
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

# Liveness check for OUR OWN quick-tunnel cloudflared - same enumeration as the
# targeted stop above (Win32_Process + cf_quick.log command-line marker), so
# foreign tunnels are never counted. Used to fast-fail (#129): when cloudflared
# already exited without giving a URL (e.g. the HTTP 429 quick-tunnel rate
# limit kills it within ~1s), the HTTP/2 retry and the 600s watcher would only
# wait on a dead process. Fail-safe (same philosophy as the targeted stop -
# rather miss than misjudge): a cloudflared whose command line cannot be read
# counts as ALIVE, so we never fast-fail on an instance we cannot identify.
function Test-OwnCloudflaredAlive {
    $procs = Get-CimInstance Win32_Process -Filter "Name='cloudflared.exe'" -ErrorAction SilentlyContinue
    if (-not $procs) { return $false }
    foreach ($p in $procs) {
        $cmd = [string]$p.CommandLine
        if ($null -eq $cmd -or $cmd -eq "") {
            Write-Host "[..] cloudflared PID $p.ProcessId command line unreadable - assumed ALIVE (fail-safe)"
            return $true
        }
        if ($cmd -like "*cf_quick.log*") {
            return $true
        }
    }
    return $false
}

# All argument values below are space-free on purpose (relative log name,
# loopback URL): Start-Process ArgumentList does not auto-quote spaces.
function Start-Cloudflared([string[]]$ExtraArgs) {
    $argList = @("tunnel", "--url", "http://127.0.0.1:8000", "--no-autoupdate", "--logfile", "cf_quick.log") + $ExtraArgs
    # cloudflared writes quick-tunnel errors (e.g. "provisioning failed with
    # status 429") to stderr ONLY - --logfile does not capture them. Redirect
    # stderr to cf_quick_err.log so the failure exits can dump a tail and the
    # real cause lands in cf_autostart.log via the bat redirection.
    Start-Process -FilePath $Cf -ArgumentList $argList -WorkingDirectory $Repo -WindowStyle Hidden `
        -RedirectStandardError $ErrLog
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
# $Message lets the caller label the URL source (quick tunnel vs Tailscale);
# the topic stays fixed (#128 decision 2). Empty message = quick tunnel default.
function Send-NtfyPush([string]$PushUrl, [string]$Message) {
    if ([string]::IsNullOrWhiteSpace($Message)) {
        $Message = "Local Dots quick tunnel is up: $PushUrl"
    }
    try {
        Invoke-RestMethod -Method Post -Uri "https://ntfy.sh/$NtfyTopic" `
            -Body $Message -TimeoutSec 10 -ErrorAction Stop | Out-Null
        Write-Host "[OK] pushed URL to phone (ntfy topic: $NtfyTopic)"
    } catch {
        Write-Host "[..] ntfy push failed (network issue?) - URL is still in the URL file"
    }
}

# Runs a tailscale subcommand with a hard per-call timeout, capturing
# stdout+stderr plus the exit code. Never throws: callers decide what a
# non-zero exit means. The return shape stays @{Output; ExitCode} (plus a
# Timeout flag); on timeout the reason is appended to Output so the callers'
# existing stderr-tail dumps leave the trace in cf_autostart.log.
#
# Why not `& $Exe @args 2>&1` anymore (#148, two defects):
# 1) No per-call timeout: the 12 x 5s BackendState budget only counts BETWEEN
#    calls, so a single hung CLI call (observed ~15 min on a real machine)
#    stalled the whole Tailscale fallback indefinitely - violating the #131
#    "never hang" acceptance. Every call now carries its own bounded budget
#    (default 30s: the serve / serve-status / status calls are sub-second in
#    practice, so 30s is a generous ceiling that still bounds the fallback to
#    ~90s worst case; the BackendState wait loop passes 10s explicitly so one
#    hung status call cannot stretch the 12 x 5s = 60s budget - worst case
#    there is 12 x (10s + 5s) = 180s). A hung call is Killed and reported as
#    failure: ExitCode 124 (the coreutils `timeout` convention) with the
#    timeout reason in Output.
# 2) The native stderr merge pipe (2>&1) is suspected of a pump deadlock under
#    `powershell -File` + stdout redirection (the CLI had produced its full
#    output but the process never exited - #148; root cause not fully pinned).
#    The CLI now runs via System.Diagnostics.ProcessStartInfo with redirected
#    pipes and ASYNC stream pumps (ReadToEndAsync started before waiting):
#    no PowerShell pipeline in the path, and no synchronous read that could
#    block on a full pipe buffer.
#
# Why not Start-Process -PassThru + temp-file redirection (first fix
# candidate): measured on PS 5.1.26100.7462 (2026-12-30), the Process object
# returned by Start-Process -PassThru has ExitCode = $null even after
# WaitForExit() returns True (with or without redirection) - callers branch on
# ExitCode, so a null would make every call look failed. ProcessStartInfo +
# Process.Start returns a fully functional Process object (ExitCode verified
# on the same host).
#
# PS 5.1 quoting note: ProcessStartInfo.Arguments is a single command-line
# string; the arguments are joined with spaces WITHOUT per-token quoting.
# Every TailscaleArgs value this script passes is a simple space-free token
# ("status", "--json", "serve", "--bg", "8000", "serve", "status", "--json"),
# so this assumption holds; do not pass space-bearing arguments here without
# adding quoting. The FileName (exe path, may contain spaces, e.g.
# "C:\Program Files\Tailscale\tailscale.exe") is handled by .NET itself.
#
# Bounded drain (#160): Kill() terminates the direct process only. If the CLI
# spawned a child that inherited the stdout/stderr pipe handles, the pipes
# stay open after the kill and ReadToEndAsync().Result would block until that
# child exits on its own - the return time became the child's lifetime (measured
# ~59.85s for a 60s child on PS 5.1, PR #159 verification). The timeout path
# now waits at most $GraceSec (default 2s) for the pipes to close after the
# kill and then returns the timeout result WITHOUT the partial output, so the
# call is bounded by TimeoutSec + GraceSec no matter what a child does.
# Single-process CLIs (tailscale.exe) close the pipes within milliseconds, so
# their output is still captured as before.
function Invoke-Tailscale([string]$Exe, [string[]]$TailscaleArgs, [int]$TimeoutSec = 30, [int]$GraceSec = 2) {
    $proc = $null
    try {
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $Exe
        $psi.Arguments = ($TailscaleArgs -join " ")
        $psi.UseShellExecute = $false
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.CreateNoWindow = $true
        $proc = [System.Diagnostics.Process]::Start($psi)
        # Start both async pumps BEFORE waiting: a synchronous read would
        # risk the pipe-full deadlock class this function exists to avoid.
        $stdoutTask = $proc.StandardOutput.ReadToEndAsync()
        $stderrTask = $proc.StandardError.ReadToEndAsync()
        if (-not $proc.WaitForExit($TimeoutSec * 1000)) {
            # Hung CLI: kill it. Kill() terminates the direct process only -
            # a child the CLI spawned may still hold inherited stdout/stderr
            # pipe handles, which keeps the pipes open and the async pumps
            # unfinished (#160: the old no-arg WaitForExit() + .Result then
            # stretched the return to the lifetime of that child).
            try { $proc.Kill() } catch { }
            # Bounded drain (#160): after the kill, give the pipes a fixed
            # grace window to close. Single-process CLIs (tailscale.exe) close
            # them within milliseconds, so their output is still captured.
            # If a child still holds a pipe the pumps never see EOF: wait at
            # most GraceSec more, then return the timeout result WITHOUT the
            # partial output - the call must never be stretched to the
            # lifetime of a child we did not kill.
            $drain = [System.Diagnostics.Stopwatch]::StartNew()
            if (-not $stdoutTask.IsCompleted) {
                $leftMs = ($GraceSec * 1000) - $drain.ElapsedMilliseconds
                if ($leftMs -gt 0) { [void]$stdoutTask.Wait([int]$leftMs) }
            }
            if (-not $stderrTask.IsCompleted) {
                $leftMs = ($GraceSec * 1000) - $drain.ElapsedMilliseconds
                if ($leftMs -gt 0) { [void]$stderrTask.Wait([int]$leftMs) }
            }
            $partial = ""
            if ($stdoutTask.IsCompleted -and $stderrTask.IsCompleted) {
                $partial = (@([string]$stdoutTask.Result, [string]$stderrTask.Result) -join "`n").Trim()
            }
            $reason = "[..] 'tailscale $($TailscaleArgs -join ' ')' timed out after ${TimeoutSec}s (pid $($proc.Id)) - process killed, exit code forced to 124"
            if ($partial) { $output = $partial + "`n" + $reason } else { $output = $reason }
            return [pscustomobject]@{
                Output   = $output
                ExitCode = 124
                Timeout  = $true
            }
        }
        $text = (@([string]$stdoutTask.Result, [string]$stderrTask.Result) -join "`n").Trim()
        return [pscustomobject]@{
            Output   = $text
            ExitCode = $proc.ExitCode
            Timeout  = $false
        }
    } catch {
        # Never throws: any start/wait/read surprise becomes a failed call
        # instead of an exception escaping into the autostart flow.
        return [pscustomobject]@{
            Output   = "tailscale call failed: $($_.Exception.Message)"
            ExitCode = 1
            Timeout  = $false
        }
    } finally {
        if ($proc) { $proc.Dispose() }
    }
}

# Prints the last N non-empty lines of captured command output (the stderr tail
# that lands in cf_autostart.log via the bat redirection).
function Write-OutputTail([string]$Text, [int]$Lines) {
    $parts = $Text -split "`n" | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne "" }
    foreach ($p in ($parts | Select-Object -Last $Lines)) { Write-Host $p }
}

# Tailscale fallback segment (#131, umbrella #128): runs ONLY when the
# Cloudflare segment failed (cloudflared.exe missing, fast-fail, or the 600s
# watcher timed out without a URL). Publishes the local service to the tailnet
# via `tailscale serve --bg 8000` - tailnet-only (WireGuard + account auth),
# never public - writes tailscale_url.txt and pushes it via ntfy (same topic,
# message body labels the source). Any failure logs the reason (with the
# tailscale stderr tail) and exits 1: the machine keeps 127.0.0.1:8000 only.
function Start-TailscaleFallback {
    # 1) Locate the binary: installed path first, then PATH.
    $exe = "C:\Program Files\Tailscale\tailscale.exe"
    if (-not (Test-Path $exe)) {
        $cmd = Get-Command tailscale -ErrorAction SilentlyContinue
        if ($cmd) { $exe = $cmd.Source } else { $exe = $null }
    }
    if (-not $exe) {
        Write-Host "[X] tailscale not installed - no Tailscale fallback possible"
        exit 1
    }

    # 2) Wait for BackendState=Running (bounded: 12 x 5s = 60s between calls,
    #    covers the service/network not being up yet at boot; each status call
    #    also carries its own 10s timeout so a hung CLI cannot stretch the
    #    budget indefinitely - worst case 12 x (10s + 5s) = 180s, #148).
    #    Stopped / NeedsLogin are terminal: log the actual state and the fix,
    #    then abandon.
    Write-Host "[..] Tailscale fallback: waiting for BackendState=Running (budget 60s) ..."
    $state = ""
    for ($i = 0; $i -lt 12; $i++) {
        $status = Invoke-Tailscale $exe @("status", "--json") -TimeoutSec 10
        if ($status.Timeout) {
            Write-Host "[..] 'tailscale status --json' timed out after 10s (hung CLI killed) - retrying"
        }
        if ($status.ExitCode -eq 0) {
            try {
                $state = [string](($status.Output | ConvertFrom-Json).BackendState)
            } catch {
                $state = ""
            }
        }
        if ($state -eq "Running") { break }
        if ($state -eq "Stopped") {
            Write-Host "[X] tailscale BackendState=Stopped - service not running; start Tailscale (tray icon / 'tailscale up') then retry; abandoning fallback"
            exit 1
        }
        if ($state -eq "NeedsLogin") {
            Write-Host "[X] tailscale BackendState=NeedsLogin - not logged in; run 'tailscale up' / log in to the tailnet; abandoning fallback"
            exit 1
        }
        Start-Sleep -Seconds 5
    }
    if ($state -ne "Running") {
        Write-Host "[X] tailscale not Running after 60s (last state: '$state') - check the Tailscale service and login, then retry; abandoning fallback"
        exit 1
    }

    # 3) Publish: serve 127.0.0.1:8000 to the tailnet (idempotent, safe to
    #    repeat). Serve-only is a hard requirement - the security baseline
    #    forbids public exposure of this machine.
    $serve = Invoke-Tailscale $exe @("serve", "--bg", "8000")
    if ($serve.ExitCode -ne 0) {
        Write-Host "[X] 'tailscale serve --bg 8000' failed (exit $($serve.ExitCode)) - stderr tail:"
        Write-OutputTail $serve.Output 10
        exit 1
    }

    # 4) Resolve the URL: the HTTPS entry of 'tailscale serve status --json'
    #    first (regex keeps it robust against JSON shape changes); if that
    #    yields nothing, build https:// + Self.DNSName (the trailing dot of
    #    the MagicDNS name is stripped).
    $url = $null
    $serveStatus = Invoke-Tailscale $exe @("serve", "status", "--json")
    if ($serveStatus.ExitCode -eq 0) {
        $m = [regex]::Match($serveStatus.Output, 'https://[a-zA-Z0-9\-.]+\.ts\.net')
        if ($m.Success) { $url = $m.Value }
    }
    if (-not $url) {
        $status = Invoke-Tailscale $exe @("status", "--json")
        if ($status.ExitCode -eq 0) {
            try {
                $dns = ([string](($status.Output | ConvertFrom-Json).Self.DNSName)).TrimEnd(".")
                if ($dns) { $url = "https://$dns" }
            } catch { }
        }
    }
    if (-not $url) {
        Write-Host "[X] no Tailscale URL available (serve status and Self.DNSName both empty) - abandoning fallback"
        exit 1
    }

    # 5) Success: write tailscale_url.txt (same treatment as cf_quick_url.txt)
    #    and push it via ntfy (same topic; message body says Tailscale so the
    #    two URL sources stay distinguishable on the phone).
    Set-Content -Path $TsUrlFile -Value $url -Encoding ASCII
    Write-Host "[OK] Tailscale serve URL: $url"
    Write-Host "[OK] saved to $TsUrlFile"
    Send-NtfyPush $url "Local Dots via Tailscale: $url"
    exit 0
}

# 1.5) Network-readiness probe: at boot Wi-Fi may not be up yet. Try the
# outbound TCP targets in order; ANY successful connect means "ready" (~4s
# budget per target). 1.1.1.1:443 works on most networks without DNS; ntfy.sh
# is this script's real dependency (the ntfy push below) and stays reachable
# on networks where 1.1.1.1:443 is blocked (observed 2026-12-30 - probing
# 1.1.1.1 alone false-reported "network down" at every boot).
function Test-NetworkReady {
    foreach ($target in @(@("1.1.1.1", 443), @("ntfy.sh", 443))) {
        try {
            $client = [System.Net.Sockets.TcpClient]::new()
            $arp = $client.BeginConnect($target[0], $target[1], $null, $null)
            if ($arp.AsyncWaitHandle.WaitOne(4000)) {
                $client.EndConnect($arp)
                $client.Close()
                return $true
            }
            $client.Close()
        } catch {
            # this target unreachable / DNS failure - try the next one
        }
    }
    return $false
}

Write-Host "[LocalDots] quick-tunnel autostart"

if (-not (Test-Path $Cf)) {
    Write-Host "[X] cloudflared.exe not found at $Cf"
    # Cloudflare segment cannot run at all - hand over to the Tailscale
    # fallback (#131); it exits 0 on success, 1 when it cannot publish.
    Start-TailscaleFallback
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

# 2) Stop our stale cloudflared (targeted) + wipe logs, then a fresh start (QUIC/UDP first).
Stop-Cloudflared
if (Test-Path $Log) { Remove-Item $Log -Force -ErrorAction SilentlyContinue }
if (Test-Path $ErrLog) { Remove-Item $ErrLog -Force -ErrorAction SilentlyContinue }
if (Test-Path $UrlFile) { Remove-Item $UrlFile -Force -ErrorAction SilentlyContinue }

Write-Host "[..] starting cloudflared (QUIC) ..."
Start-Cloudflared @()
$Url = Get-TunnelUrl 30

# 3) Still no URL after the QUIC attempt. Two distinct situations:
#    a) our own cloudflared already exited (e.g. Cloudflare's HTTP 429
#       quick-tunnel rate limit kills it within ~1s): an HTTP/2 retry would
#       get the same answer and the 600s watcher would guard a dead process
#       for ~11 minutes - fast-fail straight to the failure exit below;
#    b) process still alive (UDP blocked, cloudflared keeps retrying): keep
#       the HTTP/2 fallback and the watcher exactly as before.
$fastFail = $false
if (-not $Url) {
    if (-not (Test-OwnCloudflaredAlive)) {
        Write-Host "[X] cloudflared exited without URL - fast fail: skipping HTTP/2 retry and 600s watcher"
        $fastFail = $true
    } else {
        Write-Host "[..] no URL in 30s, retrying with --protocol http2 (TCP/443) ..."
        Stop-Cloudflared
        if (Test-Path $Log) { Remove-Item $Log -Force -ErrorAction SilentlyContinue }
        if (Test-Path $ErrLog) { Remove-Item $ErrLog -Force -ErrorAction SilentlyContinue }
        Start-Cloudflared @("--protocol", "http2")
        $Url = Get-TunnelUrl 30
    }
}

if ($Url) {
    Set-Content -Path $UrlFile -Value $Url -Encoding ASCII
    Write-Host "[OK] quick tunnel URL: $Url"
    Write-Host "[OK] saved to $UrlFile"
    Send-NtfyPush $Url
} else {
    if (-not $fastFail) {
        # Rescue: network may be down at boot (no Wi-Fi / airplane mode). The last
        # cloudflared (http2) is still running and auto-reconnects; keep watching
        # up to 600s more and save the URL file as soon as it re-registers.
        # Each round first checks liveness: once the process exits we stop
        # waiting on a dead log (#129 fast-fail inside the watcher).
        Write-Host "[..] no URL yet (network down?) - cloudflared keeps retrying; watching 600s ..."
        for ($i = 0; $i -lt 100; $i++) {
            if (-not (Test-OwnCloudflaredAlive)) {
                Write-Host "[X] cloudflared exited during the watch - stop waiting on a dead process"
                break
            }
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
    }
    # Failure exit (fast-fail or 600s timeout): dump the cloudflared stderr
    # tail first so the real cause (e.g. "status 429") lands in cf_autostart.log
    # via the bat redirection, then hand over to the Tailscale fallback (#131).
    # Start-TailscaleFallback exits 0 on success or 1 when it cannot publish -
    # the machine keeps 127.0.0.1:8000 only and the script exits non-zero.
    Write-Host "[X] Cloudflare segment failed - reason in the stderr tail below"
    Write-Host "[X] cloudflared stderr tail (cf_quick_err.log):"
    if (Test-Path $ErrLog) { Get-Content $ErrLog -Tail 20 }
    Write-Host "[X] cloudflared log tail (cf_quick.log):"
    if (Test-Path $Log) { Get-Content $Log -Tail 12 }
    Start-TailscaleFallback
    exit 1
}
