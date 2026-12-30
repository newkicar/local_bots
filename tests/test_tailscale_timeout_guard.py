"""Invoke-Tailscale 单次调用超时守卫（#148，总单 #128 / C2 #131）。

背景（2026-12-30 真机 E2E）：`tailscale serve --bg 8000` 在自启脚本内挂死
~15 分钟——12 x 5s 的 BackendState 预算只在调用之间计数，单次挂死调用使
Tailscale 兜底整体无限期卡住，违反 #131「不挂死」验收；且旧实现的裸
`& $Exe @args 2>&1` 原生 stderr 合并管道疑似在 `powershell -File` + stdout
重定向下泵送死锁（CLI 已产生完整输出但进程不退出，根因未完全定位）。

本文件锁定修复（scripts/cloudflare_quick_autostart.ps1）：

- Invoke-Tailscale 有单次调用超时参数且默认预算显式写入代码（默认 30s；
  BackendState 等待循环的 status 调用显式传更小的 10s，单次挂死不能把
  12 x 5s = 60s 预算拖长——最坏 12 x (10s + 5s) = 180s 有界）；
- CLI 经 System.Diagnostics.ProcessStartInfo 拉起（重定向管道 + 异步泵
  ReadToEndAsync 先于等待启动），绕开 2>&1 管道与同步读管道满死锁；
  不用 Start-Process -PassThru（实测 PS 5.1.26100.7462 其 ExitCode 恒
  为 null，调用方按 ExitCode 分支会全判失败）；
- 超时路径：Kill 进程 → 超时原因写入返回 Output（调用方现有 stderr-tail
  打印天然留痕 cf_autostart.log）→ 返回非零 ExitCode=124（timeout 惯例）；
- never-throws 契约保持：返回结构仍为 @{Output; ExitCode}（新增 Timeout
  字段），并有 catch 兜底；
- 全部四个调用路径（BackendState 等待循环、serve、serve status、status）
  都受超时约束（调用路径清单锁定）。

风格与 test_tunnel_autostart_guard.py 一致：读脚本源码做文本不变量，
不做任何真机执行（无 tailscale/cloudflared 依赖）。
"""
from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PS1 = REPO_ROOT / "scripts" / "cloudflare_quick_autostart.ps1"


def _ps1_src() -> str:
    return PS1.read_text(encoding="utf-8")


def _function_body(src: str, name: str) -> str:
    """粗粒度截取函数体：从 function 定义起到下一个顶层 function 定义为止。"""
    start = src.find(f"function {name}")
    assert start != -1, f"缺少函数 {name}"
    nxt = src.find("\nfunction ", start + 1)
    return src[start:nxt if nxt != -1 else len(src)]


def _call_lines(src: str) -> list[str]:
    """全部 Invoke-Tailscale 调用行（排除函数定义行与注释行）。"""
    return [
        line for line in src.splitlines()
        if "Invoke-Tailscale" in line
        and not line.strip().startswith("#")
        and "function Invoke-Tailscale" not in line
    ]


def test_invoke_tailscale_has_timeout_parameter_with_default_budget():
    """单次调用超时参数存在且默认预算显式写入代码（#148 验收 1）。"""
    body = _function_body(_ps1_src(), "Invoke-Tailscale")
    assert "[int]$TimeoutSec = 30" in body, (
        "Invoke-Tailscale 必须有 [int]$TimeoutSec = 30 默认预算参数"
        "（单次挂死调用不得再无限期卡住兜底，#148）"
    )


def test_bounded_wait_and_kill_on_timeout():
    """等待带毫秒超时实参；超时路径 Kill 进程并返回 ExitCode=124。"""
    body = _function_body(_ps1_src(), "Invoke-Tailscale")
    assert "WaitForExit($TimeoutSec * 1000)" in body, (
        "等待必须带单次调用超时（WaitForExit(毫秒实参)；"
        "12 x 5s 预算只在调用之间计数，挂死调用靠它兜住）"
    )
    assert "$proc.Kill()" in body, "超时路径必须 Kill 挂死进程（再等退出后读输出）"
    assert "ExitCode = 124" in body, (
        "超时必须返回非零 ExitCode=124（coreutils timeout 惯例；"
        "调用方按非零走失败出口）"
    )


def test_timeout_reason_lands_in_output():
    """超时原因写入返回 Output（调用方现有 stderr-tail 打印天然留痕）。"""
    body = _function_body(_ps1_src(), "Invoke-Tailscale")
    assert "timed out" in body, (
        "超时返回必须携带人类可读的超时原因（写入 Output，经调用方 "
        "Write-OutputTail / 失败消息落入 cf_autostart.log）"
    )


def test_no_bare_native_stderr_merge_pipe():
    """旧实现的裸 `& $Exe @args 2>&1` 不得回归（#148 疑似泵送死锁）。"""
    body = _function_body(_ps1_src(), "Invoke-Tailscale")
    assert "2>&1" not in body, (
        "原生 stderr 合并管道 2>&1 疑似在 powershell -File + stdout 重定向下"
        "泵送死锁（CLI 已出全输出但进程不退出）；必须走 ProcessStartInfo "
        "管道重定向 + 异步泵"
    )
    assert "& $Exe" not in body, "裸调用操作符形式不得回归（无超时约束的旧路径）"


def test_process_startinfo_with_async_pumps():
    """CLI 经 ProcessStartInfo 拉起：重定向管道 + 异步泵，绕开 PowerShell 管道。"""
    body = _function_body(_ps1_src(), "Invoke-Tailscale")
    assert "System.Diagnostics.ProcessStartInfo" in body, (
        "必须用 ProcessStartInfo + Process.Start 拉起 CLI"
        "（实测 PS 5.1.26100.7462：Start-Process -PassThru 返回对象的 "
        "ExitCode 恒为 null，调用方按 ExitCode 分支会全判失败，#148）"
    )
    assert "UseShellExecute = $false" in body, "管道重定向要求 UseShellExecute=$false"
    assert "RedirectStandardOutput = $true" in body and "RedirectStandardError = $true" in body, (
        "stdout/stderr 必须分别重定向到管道（分开捕获，不做 2>&1 管道合并）"
    )
    assert "ReadToEndAsync" in body, (
        "流读取必须是异步泵且先于等待启动（同步读有管道满阻塞死锁风险，"
        "正是本函数要消灭的死锁类）"
    )
    assert "CreateNoWindow = $true" in body, (
        "子进程不得弹控制台窗口（自启脚本运行于 bat/重定向上下文）"
    )


def test_never_throws_contract_preserved():
    """never-throws 契约：返回结构保持 @{Output; ExitCode}（可加 Timeout）+ catch 兜底。"""
    body = _function_body(_ps1_src(), "Invoke-Tailscale")
    assert "catch" in body, (
        "必须有 catch 兜底：启动/等待的任何意外都按失败调用返回，"
        "不得让异常逃逸进自启流程（#131 契约保持）"
    )
    for field in ("Output", "ExitCode"):
        assert field in body, f"返回结构必须保留 {field} 字段（调用方契约不变）"
    assert "Timeout" in body, (
        "应加 Timeout 字段供调用方区分超时与普通失败（等待循环据此留痕）"
    )


def test_all_call_paths_bounded():
    """全部四个调用路径受超时约束：清单锁定 + 等待循环调用显式传小超时。"""
    src = _ps1_src()
    calls = _call_lines(src)
    assert len(calls) == 4, (
        "Invoke-Tailscale 调用路径应锁定为四个（BackendState 等待循环 status / "
        f"serve / serve status / status，#148 验收 2）：{calls}"
    )
    # 等待循环内的 status 调用：显式 -TimeoutSec 10（小于默认 30s，
    # 单次挂死不能把 12 x 5s = 60s 预算拖长；最坏 12 x (10+5)s 有界）
    body = _function_body(src, "Start-TailscaleFallback")
    loop_start = body.find("for ($i = 0; $i -lt 12; $i++)")
    assert loop_start != -1, "缺少 BackendState 等待循环"
    call = body.find("Invoke-Tailscale", loop_start)
    assert call != -1, "等待循环必须调用 Invoke-Tailscale"
    line = body[body.rfind("\n", 0, call) + 1: body.find("\n", call)]
    assert "-TimeoutSec 10" in line, (
        "等待循环的 status 调用必须显式传更小超时 -TimeoutSec 10"
        "（12 x 5s 预算只在调用之间计数，挂死调用不得拖长预算，#148）"
    )


def test_invoke_tailscale_region_stays_ascii():
    """#148 触碰的代码区域（Invoke-Tailscale 函数体）保持 ASCII-only。

    PS 5.1 按系统代码页解码无 BOM 的 .ps1：新增非 ASCII 代码/字符串会被
    解码成乱码（日志留痕失真）。注：文件头部第 5 行的中文路径注释
    （MES二期\\扫描拼图游戏）为 e53b970 存量内容、仅存在于注释且解析门禁
    以显式 UTF-8 读取不受影响，不在本单范围；本约束锁定的是新增代码。
    """
    body = _function_body(_ps1_src(), "Invoke-Tailscale")
    offenders = [(i, b) for i, b in enumerate(body.encode("utf-8")) if b > 127]
    assert not offenders, (
        "Invoke-Tailscale 函数体必须 ASCII-only（PS 5.1 解码风险，#148 实现约束）："
        f"发现非 ASCII 字节 {offenders[:5]}"
    )

