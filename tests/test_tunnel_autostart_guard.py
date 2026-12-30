"""quick-tunnel 自启守卫：定点停 cloudflared + 拉隧道前等网络就绪 + 快速失败与失败留痕 + Tailscale 兜底段。

背景（MES 扫描拼图隧道冲突，.scratch/mes-tunnel-conflict-report.md）：
自启脚本原先杀掉本机全部 cloudflared 进程，误杀了兄弟项目（MES 扫描拼图）
的隧道。本文件用与 test_tunnel_config.py 相同的"读脚本源码做文本不变量"
风格守卫修复：

- 全杀模式 Get-Process -Name "cloudflared" 不得回归；
- 定点停机制：Win32_Process 逐进程读命令行，仅停 cf_quick.log 标记的自家
  实例；命令行读不到的进程一律不停（fail-safe）；
- 网络就绪门：Test-NetworkReady 有定义、在主流程首次 Start-Cloudflared
  之前被调用、等待预算 12 x 5s = 60s；探测为多目标按序（1.1.1.1:443 免 DNS
  + ntfy.sh:443 本脚本真实依赖），任一 TCP 连通即就绪（#129：消 1.1.1.1
  被封导致的"network down"误报）；
- 快速失败与失败留痕（#129）：存活检测 helper Test-OwnCloudflaredAlive
  （与定点停同源枚举、命令行不可读按存活 fail-safe）存在，且被 QUIC 后
  决策点与 600s watcher 调用——自家 cloudflared 已死且无 URL 时跳过
  HTTP/2 重试与空等（429 场景）；stderr 重定向到 cf_quick_err.log，
  每次 fresh start 前 wipe，失败出口打印其尾部（429 等原因落入
  cf_autostart.log）；失败出口保持 exit 1（#131 起改接 Tailscale 兜底，
  兜底失败后仍为非零退出）；
- Tailscale 兜底段（#131）：Cloudflare 段所有失败出口（cloudflared.exe
  缺失、快速失败、600s 超时）统一接 Start-TailscaleFallback——定位二进制
  （安装路径优先，其次 PATH）→ 有界等待 BackendState=Running（12 x 5s）→
  tailscale serve --bg 8000（幂等；严禁 funnel，tailnet-only）→ 取 URL
  （serve status --json 的 https 条目，不可得时 https:// + Self.DNSName 去
  末尾点拼装）→ 成功写 tailscale_url.txt + ntfy 推送（消息体标注来源，
  主题不变）→ exit 0；任一步失败写原因（含 tailscale stderr 尾部）→
  exit 1；成功路径（拿到 CF URL）不触碰 Tailscale；
- bat 头部注释同步（保持 ASCII-only，写明定点停标记、60s 等待与 Tailscale
  兜底说明）；
- bat 不得预检 cloudflared.exe 后直接退出（#144）：缺失场景由 ps1 接管
  （日志留痕 + Tailscale 兜底），bat 只作启动入口，任何提前退出都会再次
  挡住兜底链。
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


def _function_body(src: str, name: str) -> str:
    """粗粒度截取函数体：从 function 定义起到下一个顶层 function 定义为止。"""
    start = src.find(f"function {name}")
    assert start != -1, f"缺少函数 {name}"
    nxt = src.find("\nfunction ", start + 1)
    return src[start:nxt if nxt != -1 else len(src)]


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
    assert "TcpClient" in src, (
        "探测应为直接出站 TCP 连接风格"
        "（多目标：1.1.1.1 免 DNS + ntfy.sh 域名目标，任一连通即就绪）"
    )
    assert "$i -lt 12" in src, "等待预算应为 12 x 5s = 60s"
    first_call = src.find("Test-NetworkReady", src.find("function Test-NetworkReady") + 1)
    assert first_call != -1, "主流程必须调用 Test-NetworkReady"
    start = src.find("Start-Cloudflared @()")
    assert start != -1, "主流程必须启动隧道"
    assert first_call < start, "网络等待必须先于首次 Start-Cloudflared 调用"


def test_network_probe_covers_ntfy_dependency():
    """探测不再单吊 1.1.1.1：含 ntfy.sh:443（#129 实测本网络 1.1.1.1 被封）。"""
    src = _ps1_src()
    assert "1.1.1.1" in src, "保留 1.1.1.1:443 目标（多数网络可用、免 DNS）"
    assert "ntfy.sh" in src, (
        "探测必须含 ntfy.sh:443 目标（本脚本真实依赖 ntfy 推送；"
        "2026-12-30 实测 1.1.1.1:443 被封时仅此目标可达）"
    )


def test_liveness_helper_defined_and_wired():
    """存活检测 helper：与定点停同源枚举，且被 QUIC 后决策点与 watcher 调用。"""
    src = _ps1_src()
    body = _function_body(src, "Test-OwnCloudflaredAlive")
    assert "Win32_Process" in body, "存活检测必须复用定点停同源枚举（Win32_Process）"
    assert TARGETED_MARKER in body, "存活检测必须用与定点停同源的 cf_quick.log 标记"
    assert "return $true" in body, (
        "fail-safe：命令行读不到按存活处理（宁可不快速失败，不误判自家已死）"
    )

    # 调用点 1：QUIC 30s 后决策点（首次 Get-TunnelUrl 30 之后、HTTP/2 重试之前）
    quic_start = src.find("Start-Cloudflared @()")
    first_poll = src.find("Get-TunnelUrl 30", quic_start)
    call1 = src.find("Test-OwnCloudflaredAlive", first_poll)
    http2_start = src.find('Start-Cloudflared @("--protocol", "http2")')
    assert -1 not in (quic_start, first_poll, call1, http2_start), (
        "QUIC 后决策点必须调用存活检测（自家已死 → 跳过 HTTP/2 重试直接失败出口）"
    )
    assert quic_start < first_poll < call1 < http2_start, (
        "存活检测调用必须位于 QUIC URL 轮询与 HTTP/2 重试之间"
    )

    # 调用点 2：600s watcher 循环内（每轮先查存活，进程已死提前 break）
    watcher = src.find("for ($i = 0; $i -lt 100; $i++)")
    call2 = src.find("Test-OwnCloudflaredAlive", watcher)
    assert watcher != -1 and call2 != -1, (
        "600s watcher 必须每轮查存活（进程已死不再空等 ~11 分钟）"
    )


def test_fast_fail_message_and_failure_exit():
    """快速失败语义：日志写明 cloudflared exited without URL；失败出口保持 exit 1。"""
    src = _ps1_src()
    assert "cloudflared exited without URL" in src, (
        "快速失败日志必须写明 cloudflared exited without URL"
    )
    assert "exit 1" in src, "失败出口必须保持 exit 1（#131 兜底失败后仍为非零退出）"


def test_stderr_capture_for_failure_trail():
    """失败留痕：stderr 重定向 cf_quick_err.log、fresh start 前 wipe、失败出口打尾部。"""
    src = _ps1_src()
    assert "cf_quick_err.log" in src, "缺少 stderr 捕获文件 cf_quick_err.log"
    assert "-RedirectStandardError" in src, (
        "Start-Cloudflared 必须重定向 stderr 到 cf_quick_err.log"
        "（429 等 quick tunnel 错误只打 stderr，--logfile 不捕获）"
    )
    assert src.count("Remove-Item $ErrLog") >= 2, (
        "cf_quick_err.log 必须像 cf_quick.log 一样每次 fresh start 前 wipe"
        "（QUIC 首启与 HTTP/2 重启两处）"
    )
    assert "Get-Content $ErrLog -Tail" in src, (
        "失败出口必须打印 cf_quick_err.log 尾部（经 bat 重定向落入 cf_autostart.log）"
    )


def test_tailscale_fallback_wired_at_cf_failure_exits():
    """统一兜底入口（#131）：CF 段失败出口全部接 Start-TailscaleFallback。"""
    src = _ps1_src()
    # 出口 1：cloudflared.exe 缺失 → 兜底
    missing = src.find("not found at $Cf")
    call1 = src.find("Start-TailscaleFallback", missing)
    assert missing != -1 and call1 != -1, "cloudflared.exe 缺失出口必须接 Tailscale 兜底"
    # 出口 2/3：快速失败与 600s 超时共用失败出口（stderr 尾部留痕之后）→ 兜底
    fastfail = src.find("cloudflared exited without URL")
    call2 = src.find("Start-TailscaleFallback", fastfail)
    assert fastfail != -1 and call2 != -1, "快速失败/600s 超时失败出口必须接 Tailscale 兜底"
    # 成功路径（拿到 CF URL）不触碰 Tailscale：主流程仅两个失败出口各调用一次
    # （注释中提及函数名不算调用；按独立调用行精确统计）
    main_flow = src[src.find("[LocalDots] quick-tunnel autostart"):]
    call_sites = [
        line for line in main_flow.splitlines()
        if line.strip() == "Start-TailscaleFallback"
    ]
    assert len(call_sites) == 2, (
        "主流程 Start-TailscaleFallback 调用应恰好为两个失败出口各一次"
        "（成功路径拿到 CF URL 不得触碰 Tailscale）"
    )


def test_tailscale_serve_call_present():
    """兜底发布：tailscale serve --bg 8000（幂等；tailnet-only）。"""
    src = _ps1_src()
    body = _function_body(src, "Start-TailscaleFallback")
    assert "serve" in body, "兜底必须用 tailscale serve 发布到 tailnet（安全基线）"
    assert '"--bg"' in body, "serve 必须带 --bg（后台运行；重复执行幂等）"
    assert '"8000"' in body, "serve 目标端口必须是 8000（服务绑定 127.0.0.1:8000 不变）"


def test_no_funnel_anywhere():
    """安全不变量：严禁 funnel（公网暴露）；ps1 与 bat 源码均不得出现。"""
    ps1 = _ps1_src()
    bat = BAT.read_bytes().decode("ascii")
    assert "funnel" not in ps1.lower(), "严禁 funnel：公网暴露违反安全基线，只允许 serve"
    assert "funnel" not in bat.lower(), "bat 头部注释同样不得出现 funnel"


def test_tailscale_url_file_written():
    """成功兜底：写 tailscale_url.txt（ASCII，与 cf_quick_url.txt 同款）。"""
    src = _ps1_src()
    assert "tailscale_url.txt" in src, (
        "缺少 tailscale_url.txt 输出定义（.gitignore 亦须收录该文件）"
    )
    body = _function_body(src, "Start-TailscaleFallback")
    assert "Set-Content -Path $TsUrlFile" in body, "成功路径必须写 tailscale_url.txt"
    assert "-Encoding ASCII" in body, "tailscale_url.txt 必须 ASCII 编码（与 cf_quick_url.txt 同款）"


def test_tailscale_success_pushes_ntfy():
    """成功兜底：ntfy 推送（主题不变；消息体参数化区分来源）。"""
    src = _ps1_src()
    body = _function_body(src, "Start-TailscaleFallback")
    assert "Send-NtfyPush" in body, "Tailscale 成功路径必须推 ntfy（#128 决策 2）"
    assert "Local Dots via Tailscale" in body, (
        "推送消息体须标注来源 Tailscale（与 quick tunnel 区分）"
    )
    assert "exit 0" in body, "成功路径必须 exit 0"
    assert "local_dots-thomas8717" in src, "ntfy 主题必须保持不变"


def test_tailscale_backend_state_bounded_wait():
    """就绪等待：BackendState 轮询有界（12 x 5s = 60s 量级）。"""
    src = _ps1_src()
    body = _function_body(src, "Start-TailscaleFallback")
    assert "BackendState" in body, "必须轮询 tailscale status --json 的 BackendState"
    assert "$i -lt 12" in body, "等待预算应为 12 x 5s = 60s（覆盖开机网络/服务未起）"
    assert "Start-Sleep -Seconds 5" in body, "轮询间隔 5s"
    assert "Stopped" in body and "NeedsLogin" in body, (
        "Stopped/NeedsLogin 属终态：日志写明实际状态与处置建议后放弃"
    )


def test_tailscale_failure_exit_one():
    """兜底失败出口：任一步失败 exit 1，且原因含 tailscale stderr 尾部。"""
    src = _ps1_src()
    body = _function_body(src, "Start-TailscaleFallback")
    assert "exit 1" in body, "兜底失败出口必须 exit 1（放弃段：仅保留本机 127.0.0.1:8000）"
    assert "Write-OutputTail" in body, (
        "失败原因须含 tailscale 命令 stderr 输出尾部（Write-OutputTail）"
    )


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


def test_bat_does_not_precheck_cloudflared_binary():
    r"""#144 回归：bat 不得预检 cloudflared.exe 缺失后直接退出。

    旧预检 `if not exist "%REPO%\cloudflared.exe" exit /b 1` 使启动文件夹
    bat 链路在 cloudflared.exe 缺失时于 bat 层直接退出，到不了 ps1 的
    「缺失 → Start-TailscaleFallback」出口（#131 设计行为，由本文件
    test_tailscale_fallback_wired_at_cf_failure_exits 锁定）。修复后缺失
    场景由 ps1 接管（日志留痕 + Tailscale 兜底）；bat 只作启动入口，
    不得再有任何提前退出挡住兜底链。
    """
    text = BAT.read_bytes().decode("ascii")
    offenders = [
        line for line in text.splitlines()
        if "if not exist" in line.lower() and "cloudflared" in line.lower()
    ]
    assert not offenders, (
        "bat 不得预检 cloudflared.exe 存在性后直接退出"
        f"（会挡住 ps1 的 Tailscale 兜底，#144）：{offenders}"
    )
    assert "exit /b 1" not in text, (
        "bat 不得含提前退出 exit /b 1（bat 应始终放行进入 ps1；"
        "任何提前退出都会挡住兜底链，#144）"
    )