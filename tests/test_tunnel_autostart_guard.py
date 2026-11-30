"""quick-tunnel 自启守卫：定点停 cloudflared + 拉隧道前等网络就绪。

背景（MES 扫描拼图隧道冲突，.scratch/mes-tunnel-conflict-report.md）：
自启脚本原先杀掉本机全部 cloudflared 进程，误杀了兄弟项目（MES 扫描拼图）
的隧道。本文件用与 test_tunnel_config.py 相同的"读脚本源码做文本不变量"
风格守卫修复：

- 全杀模式 Get-Process -Name "cloudflared" 不得回归；
- 定点停机制：Win32_Process 逐进程读命令行，仅停 cf_quick.log 标记的自家
  实例；命令行读不到的进程一律不停（fail-safe）；
- 网络就绪门：Test-NetworkReady 有定义、在主流程首次 Start-Cloudflared
  之前被调用、等待预算 12 x 5s = 60s；
- bat 头部注释同步（保持 ASCII-only，写明定点停标记与 60s 等待）。
"""
from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PS1 = REPO_ROOT / "scripts" / "cloudflare_quick_autostart.ps1"
BAT = REPO_ROOT / "scripts" / "cloudflare_quick_autostart.bat"

WHOLESALE_KILL = 'Get-Process -Name "cloudflared"'
TARGETED_MARKER = '-like "*cf_quick.log*"'


def _ps1_src() -> str:
    return PS1.read_text(encoding="utf-8")


def test_ps1_has_no_wholesale_cloudflared_stop():
    """全杀模式（曾误杀 MES 隧道）不得回归。"""
    src = _ps1_src()
    assert WHOLESALE_KILL not in src, "回归为杀全部 cloudflared（会再误杀他项目隧道）"
    assert "| Stop-Process" not in src, "回归为管道全杀模式"


def test_targeted_stop_mechanism_present():
    """定点停：仅停命令行带 cf_quick.log 标记的自家实例。"""
    src = _ps1_src()
    assert "Win32_Process" in src, "定点停必须用 Win32_Process 枚举命令行"
    assert "$p.CommandLine" in src, "定点停必须逐进程读命令行"
    assert TARGETED_MARKER in src, "缺少自家实例标记匹配（cf_quick.log）"


def test_fail_safe_never_stops_unreadable_command_line():
    """fail-safe：命令行读不到的一律不停（宁漏停不误停）。"""
    src = _ps1_src()
    assert "NOT stopped" in src, "缺少「命令行不可读则不停」的 fail-safe 守卫"


def test_network_ready_gate_bounded_and_before_tunnel_start():
    """网络就绪门：有定义、先于首次 Start-Cloudflared、预算 60s。"""
    src = _ps1_src()
    assert "function Test-NetworkReady" in src, "缺少网络就绪探测函数"
    assert "TcpClient" in src, "探测应为直接出站 TCP 连接（不依赖 DNS）"
    assert "$i -lt 12" in src, "等待预算应为 12 x 5s = 60s"
    first_call = src.find("Test-NetworkReady", src.find("function Test-NetworkReady") + 1)
    assert first_call != -1, "主流程必须调用 Test-NetworkReady"
    start = src.find("Start-Cloudflared @()")
    assert start != -1, "主流程必须启动隧道"
    assert first_call < start, "网络等待必须先于首次 Start-Cloudflared 调用"


def test_existing_flow_survives():
    """既有流程保留：HTTP/2 回退、600s rescue watcher、ntfy 推送。"""
    src = _ps1_src()
    assert 'Start-Cloudflared @("--protocol", "http2")' in src, "缺少 HTTP/2 回退"
    assert "600s" in src, "缺少 600s rescue watcher"
    assert "Send-NtfyPush" in src, "缺少 ntfy 推送"


def test_bat_header_stays_in_sync():
    """bat 头部注释同步：定点停标记 + 60s 等待；且保持 ASCII-only。"""
    raw = BAT.read_bytes()
    text = raw.decode("ascii")  # bat 由 cmd 按系统代码页读取：必须 ASCII-only
    assert "kills any stale" not in text, "bat 头部注释未同步（仍描述全杀行为）"
    assert "cf_quick.log" in text, "bat 头部注释须写明定点停标记"
    assert "60s" in text, "bat 头部注释须写明 60s 网络等待"
