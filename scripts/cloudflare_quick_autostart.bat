@echo off
rem Local Dots - Cloudflare QUICK tunnel autostart (ticket-less / credential-free).
rem Startup entry. Runs the small PowerShell driver hidden: it stops only our
rem own cloudflared (command line marked cf_quick.log - tunnels of other
rem projects keep running), wipes cf_quick.log, waits up to 60s for the
rem network at boot, then starts a fresh hidden tunnel to 127.0.0.1:8000,
rem polls for the fresh URL (QUIC first, HTTP/2 fallback) and writes it to
rem cf_quick_url.txt. Progress: cf_autostart.log. ASCII-only.
rem On Cloudflare failure the ps1 falls back to tailscale serve (tailnet-only,
rem no public exposure) and pushes the ts.net URL via ntfy (#131).
rem A missing cloudflared.exe is handled by the ps1 too (#144): it logs the
rem reason to cf_autostart.log and runs that fallback - the bat no longer
rem pre-checks the binary, so the fallback is reachable via this entry.
setlocal
set "REPO=D:\Python Project\local_dots"
powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%REPO%\scripts\cloudflare_quick_autostart.ps1" > "%REPO%\cf_autostart.log" 2>&1
endlocal
