"""Invoke-Tailscale 真机执行回归（#160：子进程持有输出管道不得拖长超时返回）。

背景（Issue #160，PR #159 独立验证发现，理论残余风险，不阻塞已合并修复）：
Invoke-Tailscale 超时强杀只终止脚本直接启动的进程；若该进程又启动了子进程，
且子进程继承了 stdout/stderr 管道写端，则强杀后管道无 EOF，实现里
ReadToEndAsync().Result 一直等到子进程自行退出——返回时间 = 子进程寿命。

修复方向（Issue 原文二选一，本单选 ①有界等待）：
- ①有界等待：强杀后再等一个固定宽限（$GraceSec，默认 2s）等管道关闭；管道
  仍未结束则放弃完整输出、直接返回超时结果。
- ②进程树终止：强杀前枚举进程树（父+子）一并终止。
选 ① 的理由（详述见 evidence/pr-160/assertions.json）：
- 硬性上界：返回时间 ≤ 超时预算 + 宽限，与子进程寿命无关（验收 1 的字面
  保证）；②在 PS 5.1 下需 Win32_Process 递归枚举，存在竞态（超时瞬间子进程
  可能尚未 spawn 完、枚举有延迟、孙进程不在直接子树内），给不出硬上界；
- 真实场景 tailscale.exe 为单进程 CLI（Issue 影响评估），子进程持管道属合成
  场景；有界等待对单进程零成本（Kill 后管道毫秒级关闭，输出照常捕获）。

测试形态（真机执行，PS 5.1）：
- 不能 dot-source 整个 cloudflare_quick_autostart.ps1（顶层有自启流程真跑、
  有副作用）；故把 Invoke-Tailscale 函数体从脚本中切片提取（与
  tests/test_tailscale_timeout_guard.py 的 _function_body 同口径），写入
  tests/tmp_workspace/ 临时 .ps1，由 PS 5.1 真身加载执行。
- 引擎钉死 Windows PowerShell 5.1（_find_powershell_51，刻意不用
  shutil.which——本机 PATH 有 C:\\Tools\\powershell.bat 垫片转发 pwsh 7，
  见 docs/agent-mistakes.md 2026-12-30 与 tests/test_ps1_parse_guard.py）。
- stub 形态（参考 PR #159 验证）：单进程挂死 = ping.exe -n 60（System32 单
  进程 CLI，形态与 tailscale.exe 一致）；子进程持管道挂死 = python stub 父
  进程挂死 + 子进程继承 stdout/stderr 句柄睡 60s（cmd /c ping 60s 同形态，
  但 python stub 可写 pidfile 精确回收孤儿）。
- 5 类冒烟行为真机落测：正常退出 / 非零退出码透传 / stderr 捕获 / 单进程
  挂死强杀 124 / 缺失 exe 不抛异常。
- 时序断言：预算(3s)+宽限(2s)=5s 之上加 1.5s 容差（进程启动、CreateProcess、
  调度抖动）；子进程寿命 60s ≫ 返回时间，破损实现（返回 ~59s）必然失败。
- pytest 纪律：禁用 tmp_path/tempfile.mkdtemp（本机 WinError 5 中毒），临时
  产物一律写 tests/tmp_workspace/（gitignored，conftest 会话级清理）；非
  Windows 平台 skip（CI ubuntu 无 PowerShell）。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PS1 = REPO_ROOT / "scripts" / "cloudflare_quick_autostart.ps1"
TMP_WORKSPACE = Path(__file__).resolve().parent / "tmp_workspace"

pytestmark = pytest.mark.skipif(
    sys.platform != "win32",
    reason="Invoke-Tailscale 真机执行回归仅 Windows 生效（CI ubuntu 无 PowerShell）",
)

#: 时序断言容差（ms）：进程启动 + CreateProcess + 调度抖动
TIMING_TOLERANCE_MS = 1500
#: 单进程挂死 stub 寿命（s）：ping -n 60 ≈ 59s；被函数强杀后无残留，
#: 仅当测试中途失败才可能留孤儿（自愈上限 ~59s）
SINGLE_HANG_LIFETIME_S = 60
#: 子进程持管道 stub：子进程寿命 60s（Issue 实测形态），父 stub 挂死寿命
#: 仅作兜底（正常路径被函数在 3s 强杀）
CHILD_LIFETIME_S = 60
PARENT_STUB_LIFETIME_S = 600
#: 驱动 subprocess 超时（s）：破损实现返回 ~59s 也必须落在此内以便断言失败
HARNESS_TIMEOUT_S = 120


def _find_powershell_51() -> str:
    """定位真正的 Windows PowerShell 5.1（同 test_ps1_parse_guard.py 口径）。

    刻意不用 shutil.which("powershell")：本机 PATH 里 C:\\Tools\\powershell.bat
    排在 System32 之前且转发 pwsh 7（实测确认），pwsh 7 与 5.1 在解码、
    .NET 版本上均有差异，本回归必须以 5.1 真身执行（Issue #160 任务约束）。
    """
    windir = os.environ.get("WINDIR") or r"C:\Windows"
    exe = Path(windir) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if exe.exists():
        return str(exe)
    pytest.skip(f"未找到 Windows PowerShell 5.1（{exe}）；本回归禁止回落垫片/pwsh 7")


def _extract_function() -> str:
    """从真实脚本切片提取 Invoke-Tailscale 函数体。

    口径与 tests/test_tailscale_timeout_guard.py::_function_body 一致：从
    `function Invoke-Tailscale` 起，到下一个顶层 `function` 止。提取物直接
    来自仓库脚本（而非复制粘贴），保证测的就是发布的实现。
    """
    src = PS1.read_text(encoding="utf-8")
    start = src.find("function Invoke-Tailscale")
    assert start != -1, "缺少函数 Invoke-Tailscale"
    nxt = src.find("\nfunction ", start + 1)
    body = src[start:nxt if nxt != -1 else len(src)]
    assert body.isascii(), (
        "提取的函数体必须 ASCII-only（PS 5.1 解码风险，#148/#160 实现约束）"
    )
    return body


def _decode(data: bytes) -> str:
    """解码子进程输出：驱动结果走 JSON 文件不受影响；驱动自身报错可能
    携带中文系统码页（GBK）文本，按 utf-8 → gb18030 → latin-1 兜底。"""
    for enc in ("utf-8", "gb18030", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _ps_single_quoted(text: str) -> str:
    """PowerShell 单引号字符串字面量（内部单引号按 PS 规则翻倍转义）。"""
    return "'" + text.replace("'", "''") + "'"


def _ps_array(tokens: list[str]) -> str:
    """PowerShell 数组字面量：每个元素单引号包裹（Invoke-Tailscale 的
    $TailscaleArgs 逐元素 join 空格，元素本身可含预引号，见 _run_case）。"""
    return "@(" + ", ".join(_ps_single_quoted(t) for t in tokens) + ")"


def _run_case(exe: str, args: list[str], timeout: int,
              grace: int | None = None, case: str = "case") -> dict:
    """提取函数 → 生成驱动 → PS 5.1 真机执行 → 返回结果 dict。

    驱动在 PS 内计时（围绕 Invoke-Tailscale 调用）并把结果写入 JSON 文件
    （ExitCode/Timeout/Output/ElapsedMs），避免 stdout 编码与管道问题。
    参数以「预引号 token」形式传递：Invoke-Tailscale 的 $TailscaleArgs
    按空格 join 且不逐 token 引号化（函数注释明示的契约），路径含空格的
    stub 文件由调用方自行加引号（与生产调用约定一致）。
    """
    powershell = _find_powershell_51()
    TMP_WORKSPACE.mkdir(parents=True, exist_ok=True)

    func_path = TMP_WORKSPACE / "invoke_tailscale_extract.ps1"
    func_path.write_text(_extract_function() + "\n", encoding="utf-8")

    result_path = TMP_WORKSPACE / f"invoke_tailscale_result_{case}.json"
    if result_path.exists():
        result_path.unlink()

    driver_path = TMP_WORKSPACE / f"invoke_tailscale_driver_{case}.ps1"
    grace_arg = f" -GraceSec {grace}" if grace is not None else ""
    driver_path.write_text(
        "$ErrorActionPreference = \"Stop\"\n"
        ". (Join-Path $PSScriptRoot \"invoke_tailscale_extract.ps1\")\n"
        "$sw = [System.Diagnostics.Stopwatch]::StartNew()\n"
        f"$r = Invoke-Tailscale {_ps_single_quoted(exe)} {_ps_array(args)}"
        f" -TimeoutSec {timeout}{grace_arg}\n"
        "$sw.Stop()\n"
        "$obj = [pscustomobject]@{\n"
        "    ExitCode = [int]$r.ExitCode\n"
        "    Timeout = [bool]$r.Timeout\n"
        "    Output = [string]$r.Output\n"
        "    ElapsedMs = [long]$sw.ElapsedMilliseconds\n"
        "}\n"
        "$utf8NoBom = New-Object System.Text.UTF8Encoding($false)\n"
        f"[System.IO.File]::WriteAllText({_ps_single_quoted(str(result_path))},"
        " ($obj | ConvertTo-Json -Depth 3), $utf8NoBom)\n",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", str(driver_path)],
        capture_output=True, timeout=HARNESS_TIMEOUT_S, check=False,
    )
    if not result_path.is_file():
        raise AssertionError(
            f"驱动未产出结果（rc={proc.returncode}）：{_decode(proc.stderr)}"
        )
    return json.loads(result_path.read_text(encoding="utf-8-sig"))


def _kill_pid(pidfile: Path) -> None:
    """按 pidfile 终止进程（测试孤儿回收兜底；进程已退出则忽略错误）。"""
    try:
        pid = int(pidfile.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return
    subprocess.run(["taskkill", "/f", "/pid", str(pid)],
                   capture_output=True, timeout=30, check=False)


def _cleanup_pid_from_output(result: dict) -> None:
    """超时路径 Output 含 `(pid N)`（被强杀的进程）：兜底终止残留。"""
    match = re.search(r"pid (\d+)", result.get("Output", ""))
    if match:
        subprocess.run(["taskkill", "/f", "/pid", match.group(1)],
                       capture_output=True, timeout=30, check=False)


def _make_child_holder_stub(parent_pidfile: Path, child_pidfile: Path) -> Path:
    """生成「子进程持有管道」挂死 stub（#160 验收 1 的测试夹具）。

    形态（Issue 实测同型：cmd 启动 ping 持续 60s）：父进程（直接进程，被
    Invoke-Tailscale 在超时后强杀）写自身 PID 后挂死；子进程继承父进程的
    stdout/stderr 管道句柄（Popen 不传 stdout/stderr → 继承），睡
    CHILD_LIFETIME_S 秒并写自身 PID——管道写端被子进程持有 → 无 EOF →
    破损实现的 ReadToEndAsync().Result 会一直等到子进程退出。
    pidfile 供测试精确回收孤儿（ping 形态无法写 pidfile，故用 python stub）。
    """
    child_code = (
        "import os,sys,time\n"
        "with open(sys.argv[1],'w') as f:\n"
        "    f.write(str(os.getpid()))\n"
        "    f.flush()\n"
        f"time.sleep({CHILD_LIFETIME_S})\n"
    )
    stub = TMP_WORKSPACE / "stub160_child_holder.py"
    stub.write_text(
        "import os, subprocess, sys, time\n"
        f"PARENT_PIDFILE = {str(parent_pidfile)!r}\n"
        f"CHILD_PIDFILE = {str(child_pidfile)!r}\n"
        "with open(PARENT_PIDFILE, 'w') as f:\n"
        "    f.write(str(os.getpid()))\n"
        "    f.flush()\n"
        f"child_code = {child_code!r}\n"
        "subprocess.Popen([sys.executable, '-c', child_code, CHILD_PIDFILE])\n"
        f"time.sleep({PARENT_STUB_LIFETIME_S})\n",
        encoding="utf-8",
    )
    return stub


def test_normal_exit_contract():
    """冒烟 1：正常退出——ExitCode 透传 0、Timeout=False、stdout 捕获。"""
    result = _run_case(r"C:\Windows\System32\cmd.exe", ["/c", "echo", "hello"],
                       timeout=5, case="normal")
    assert result["ExitCode"] == 0 and result["Timeout"] is False
    assert "hello" in result["Output"]


def test_nonzero_exit_passthrough():
    """冒烟 2：非零退出码透传（调用方按非零走失败出口）。"""
    result = _run_case(r"C:\Windows\System32\cmd.exe", ["/c", "exit", "/b", "3"],
                       timeout=5, case="nonzero")
    assert result["ExitCode"] == 3 and result["Timeout"] is False


def test_stderr_capture():
    """冒烟 3：stderr 捕获（与 stdout 一并进入 Output）。"""
    result = _run_case(r"C:\Windows\System32\cmd.exe",
                       ["/c", "echo", "oops", "1>&2"], timeout=5, case="stderr")
    assert result["ExitCode"] == 0 and result["Timeout"] is False
    assert "oops" in result["Output"]


def test_missing_exe_never_throws():
    """冒烟 4：缺失 exe 不抛异常——catch 兜底返回 ExitCode=1。"""
    result = _run_case(r"C:\nonexistent-160.exe", [], timeout=5, case="missing")
    assert result["ExitCode"] == 1 and result["Timeout"] is False
    assert "failed" in result["Output"].lower()


def test_single_process_hang_killed_with_124():
    """冒烟 5 + #148 回归：单进程挂死强杀 124，返回时间 ≈ 超时预算。"""
    result = _run_case(r"C:\Windows\System32\ping.exe",
                       ["-n", str(SINGLE_HANG_LIFETIME_S), "127.0.0.1"],
                       timeout=3, case="hang")
    try:
        assert result["ExitCode"] == 124 and result["Timeout"] is True
        assert "timed out" in result["Output"]
        assert result["ElapsedMs"] <= 3 * 1000 + TIMING_TOLERANCE_MS
    finally:
        _cleanup_pid_from_output(result)


def test_child_holding_pipes_does_not_stretch_return():
    """#160 验收 1：子进程持有管道时，返回时间 ≤ 超时预算 + 宽限，
    不随子进程寿命（60s）延长。"""
    parent_pidfile = TMP_WORKSPACE / "stub160_parent_pid.txt"
    child_pidfile = TMP_WORKSPACE / "stub160_child_pid.txt"
    for path in (parent_pidfile, child_pidfile):
        if path.exists():
            path.unlink()
    stub = _make_child_holder_stub(parent_pidfile, child_pidfile)
    try:
        result = _run_case(sys.executable, [f'"{stub}"'], timeout=3,
                           case="childpipe")
        assert result["ExitCode"] == 124 and result["Timeout"] is True
        assert "timed out" in result["Output"]
        # 验收 1：≤ 超时预算(3s) + 固定宽限(默认 2s) + 容差
        assert result["ElapsedMs"] <= (3 + 2) * 1000 + TIMING_TOLERANCE_MS
        # 明确远小于子进程寿命 60s：破损实现（等子进程退出 ~59s）必然失败
        assert result["ElapsedMs"] < 30 * 1000
        # 子进程确实活着（pidfile 已写、进程在跑）——排除空转假通过
        assert child_pidfile.is_file(), "子进程未写 pidfile（stub 未启动，测试空转）"
    finally:
        _kill_pid(child_pidfile)
        _kill_pid(parent_pidfile)