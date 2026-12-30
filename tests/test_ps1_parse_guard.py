"""PowerShell 静态解析门禁：scripts/ 下每个 .ps1 必须 0 解析错误。

Issue #149 防复发：localdots_autostart.ps1 的 param 块缺逗号，整个文件
无法解析（PS 5.1 / pwsh 7 均报 2 错），任何直调都会失败，而仓库此前
没有任何检查能拦截这类错误。门禁用系统自带 PowerShell 的 Parser 对
每个 .ps1 做静态解析（只解析不执行，无任何真机副作用）并断言 0 错误。

两个已踩实的坑（Issue #149 实测）：
- PS 5.1 默认按 gb2312 解码 UTF-8 无 BOM 文件，会产生幻影解析错误；
  初期必须 [System.IO.File]::ReadAllText 显式 UTF-8 读取 + ParseInput
  才能避免误报（该绕行写法保留至今，定位见下）；
- CI 为 ubuntu 无 PowerShell，非 Windows 平台 skip（与
  test_tunnel_config 的 cloudflared 断言同一惯例）。

Issue #157 补口：显式 UTF-8 读取 + ParseInput 守卫 catch 不住「PS 5.1
原生解码下破坏语法」这一类——UTF-8 多字节序列被 5.1 按系统 ANSI
（CP936/GBK）双字节解码时会吞掉后续 ASCII 定界符。本单对
localdots_autostart.ps1 加两道守卫：① 必须以 UTF-8 BOM 开头（BOM 强制
5.1/pwsh 按 UTF-8 解码）；② Parser::ParseFile 原生解码（与 -File 同路径）
必须 0 错误；并钉死真 Windows PowerShell 5.1 引擎 + 断言宿主版本（本机
PATH 垫片 C:\\Tools\\powershell.bat 转发 pwsh 7，无 BOM 默认按 UTF-8
解码，守卫会静默失效——见 _find_powershell_51）。

Issue #161 治理与扩展：#149 记录为「幻影错误」的 cloudflare_tunnel.ps1
28 错 / pilot_bootstrap.ps1 8 错，经 #161 实测证实不是幻影——README/蓝图
文档化的 `powershell -File scripts\\cloudflare_tunnel.ps1 status` 在 5.1
下真实解析失败（quick/setup/run/status 四个子命令全部不可用）。修复 =
两文件前置 UTF-8 BOM（EF BB BF，内容语义零变化）；守卫同步扩展：
① 原生解码守卫从单文件参数化到 scripts/ 全部 .ps1（含无 BOM 的
cloudflare_quick_autostart.ps1——其非 ASCII 仅一条存量路径注释，实测
5.1 原生解码 0 错）；② BOM 断言覆盖三个已治理文件（localdots_autostart /
cloudflare_tunnel / pilot_bootstrap）。#157 的两道单文件守卫等价合并进
参数化守卫（localdots_autostart.ps1 仍被两道覆盖）；显式 UTF-8 读取 +
ParseInput 守卫保留——它查纯语法（不依赖宿主解码），与原生解码守卫
（查 -File 同路径解码）互补，二者不可互相替代。

解析脚本在运行时写入 tests/tmp_workspace/（gitignored，conftest 会话级
清理）再以 -File 调用，避免内联 -Command 的引号转义地狱。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
TMP_WORKSPACE = Path(__file__).resolve().parent / "tmp_workspace"

#: 解析脚本（纯 ASCII）：显式 UTF-8 读取 + ParseInput，只解析不执行目标
#: 脚本。输出协议：首行 "ERRORS=<数量>"，随后每个错误一行
#: "ERR|行号|列号|消息"。
PARSER_PS1 = r"""param([Parameter(Mandatory = $true)][string]$Path)
$ErrorActionPreference = "Stop"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$text = [System.IO.File]::ReadAllText($Path, $utf8NoBom)
$tokens = $null
$parseErrors = $null
[void][System.Management.Automation.Language.Parser]::ParseInput($text, [ref]$tokens, [ref]$parseErrors)
if ($null -eq $parseErrors) { $parseErrors = @() }
Write-Output ("ERRORS=" + $parseErrors.Count)
foreach ($err in $parseErrors) {
  $msg = [string]$err.Message
  $msg = $msg.Replace("`r", " ").Replace("`n", " ")
  Write-Output ("ERR|" + $err.Extent.StartLineNumber + "|" + $err.Extent.StartColumnNumber + "|" + $msg)
}
exit 0
"""

#: 原生解码解析脚本（纯 ASCII，Issue #157）：Parser::ParseFile 让 PowerShell
#: 按自身默认编码解码目标文件（PS 5.1 对无 BOM 文件按系统 ANSI/GBK），与
#: -File 执行时同一条解码路径。输出协议与 PARSER_PS1 相同，另加首行
#: "PSVERSION=<版本>"（调用方断言宿主确为 Windows PowerShell 5.x，
#: 防 PATH 垫片把守卫静默换成 pwsh 7——pwsh 7 无 BOM 默认按 UTF-8 解码，
#: 永远测不出 5.1 的 ANSI 解码问题；本机实测 C:\Tools\powershell.bat
#: 即转发 pwsh 7 的垫片，见 _find_powershell_51）。
NATIVE_PARSER_PS1 = r"""param([Parameter(Mandatory = $true)][string]$Path)
$ErrorActionPreference = "Stop"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
Write-Output ("PSVERSION=" + $PSVersionTable.PSVersion.ToString())
$tokens = $null
$parseErrors = $null
[void][System.Management.Automation.Language.Parser]::ParseFile($Path, [ref]$tokens, [ref]$parseErrors)
if ($null -eq $parseErrors) { $parseErrors = @() }
Write-Output ("ERRORS=" + $parseErrors.Count)
foreach ($err in $parseErrors) {
  $msg = [string]$err.Message
  $msg = $msg.Replace("`r", " ").Replace("`n", " ")
  Write-Output ("ERR|" + $err.Extent.StartLineNumber + "|" + $err.Extent.StartColumnNumber + "|" + $msg)
}
exit 0
"""

pytestmark = pytest.mark.skipif(
    sys.platform != "win32",
    reason="PowerShell 静态解析门禁仅 Windows 生效（CI ubuntu 无 PowerShell）",
)

PS1_FILES = sorted(SCRIPTS_DIR.glob("*.ps1"))

#: Issue #161：BOM 断言必须覆盖的文件清单（= 已治理加 BOM 的三个文件）。
#: cloudflare_quick_autostart.ps1 不在清单内：无 BOM（#161 治理范围之外），
#: 但其非 ASCII 内容仅一条存量路径注释，实测 5.1 原生解码 0 错，由原生
#: 解码守卫（PS1_FILES 参数化）覆盖。
BOM_REQUIRED_PS1 = [SCRIPTS_DIR / name for name in (
    "localdots_autostart.ps1",  # #157 加 BOM
    "cloudflare_tunnel.ps1",    # #161 加 BOM
    "pilot_bootstrap.ps1",      # #161 加 BOM
)]


def _find_powershell() -> str:
    """优先 Windows PowerShell 5.1（powershell），缺省回落 pwsh 7。"""
    for name in ("powershell", "pwsh"):
        found = shutil.which(name)
        if found:
            return found
    pytest.skip("未找到 powershell/pwsh（Windows 系统组件，Windows runner 上不应发生）")


def _find_powershell_51() -> str:
    """定位真正的 Windows PowerShell 5.1 可执行文件（Issue #157）。

    刻意不用 shutil.which("powershell")：本机 PATH 里 C:\\Tools\\powershell.bat
    排在 System32 之前，而该垫片转发 pwsh 7——pwsh 7 对无 BOM 文件默认按
    UTF-8 解码，永远测不出「5.1 按系统 ANSI/GBK 解码破坏语法」的问题，
    守卫会静默失效（#157 开发实测：同一坏文件 which 路径 0 错、5.1 真身 1 错）。
    5.1 是 Windows 系统组件，路径固定：%WINDIR%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe。
    """
    windir = os.environ.get("WINDIR") or r"C:\Windows"
    exe = Path(windir) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if exe.exists():
        return str(exe)
    found = shutil.which("powershell")
    if found:
        return found
    pytest.skip(f"未找到 Windows PowerShell 5.1（{exe}）且 PATH 无 powershell")


@pytest.fixture(scope="module")
def parser_script() -> Path:
    """把解析脚本写入 tests/tmp_workspace/（gitignored）并返回路径。"""
    TMP_WORKSPACE.mkdir(parents=True, exist_ok=True)
    path = TMP_WORKSPACE / "parse_ps1_guard.ps1"
    path.write_text(PARSER_PS1, encoding="utf-8")
    return path


@pytest.fixture(scope="module")
def native_parser_script() -> Path:
    """把原生解码解析脚本写入 tests/tmp_workspace/（gitignored）并返回路径。"""
    TMP_WORKSPACE.mkdir(parents=True, exist_ok=True)
    path = TMP_WORKSPACE / "parse_ps1_native_guard.ps1"
    path.write_text(NATIVE_PARSER_PS1, encoding="utf-8")
    return path


def _decode(data: bytes) -> str:
    """解码子进程输出：解析脚本已把控制台输出设为 UTF-8；
    若仍失败则按中文系统 OEM 码页（gb18030）与 latin-1 兜底。"""
    for enc in ("utf-8", "gb18030", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _parse_output(stdout: str) -> tuple[int, list[str]]:
    """解析输出协议，返回 (错误数量, 错误清单)；数量缺失返回 -1。"""
    count = -1
    errors: list[str] = []
    for line in stdout.splitlines():
        if line.startswith("ERRORS="):
            count = int(line[len("ERRORS="):])
        elif line.startswith("ERR|"):
            errors.append(line)
    return count, errors


def test_scripts_dir_has_ps1_files():
    """门禁前提：scripts/ 下必须存在 .ps1（空集合意味着门禁静默失效）。"""
    assert PS1_FILES, f"{SCRIPTS_DIR} 下未发现任何 .ps1 文件"


@pytest.mark.parametrize("ps1", PS1_FILES, ids=lambda p: p.name)
def test_ps1_parses_with_zero_errors(ps1: Path, parser_script: Path):
    """对单个 .ps1 做静态解析：必须 0 错误（解析错误 = 整个文件不可执行）。"""
    powershell = _find_powershell()
    proc = subprocess.run(
        [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", str(parser_script), "-Path", str(ps1)],
        capture_output=True, timeout=120, check=False,
    )
    stdout = _decode(proc.stdout)
    stderr = _decode(proc.stderr)
    assert proc.returncode == 0, (
        f"解析脚本执行失败（{ps1.name}）：exit={proc.returncode}\nstderr: {stderr}"
    )
    count, errors = _parse_output(stdout)
    assert count != -1, f"解析脚本未输出错误计数（{ps1.name}）：stdout={stdout!r}"
    assert count == 0, (
        f"{ps1.name} 存在 {count} 个 PowerShell 解析错误（必须为 0，"
        f"解析错误意味着整个脚本无法执行）：\n" + "\n".join(errors)
    )


@pytest.mark.parametrize("ps1", BOM_REQUIRED_PS1, ids=lambda p: p.name)
def test_ps1_starts_with_utf8_bom(ps1: Path):
    """已治理文件必须以 UTF-8 BOM（EF BB BF）开头（#157/#161）。

    PS 5.1 -File 对无 BOM 文件按系统 ANSI（本机 CP936/GBK）解码，中文注释
    会乱码；当前乱码即使不破坏语法，也是日后编辑随时引爆的隐患——#161
    实测证实 cloudflare_tunnel.ps1 28 错 / pilot_bootstrap.ps1 8 错不是
    幻影：README 文档化的 powershell -File 命令在 5.1 下真实解析失败。
    BOM 强制 5.1 与 pwsh 一律按 UTF-8 解码。
    """
    assert ps1.is_file(), (
        f"{ps1} 不存在：BOM_REQUIRED_PS1 与 scripts/ 实际文件不同步"
    )
    data = ps1.read_bytes()
    assert data.startswith(b"\xef\xbb\xbf"), (
        f"{ps1.name} 未以 UTF-8 BOM（EF BB BF）开头："
        f"前 3 字节为 {data[:3].hex(' ').upper()}，PS 5.1 -File 将按系统 "
        "ANSI 解码、中文注释乱码（#157/#161）"
    )


@pytest.mark.parametrize("ps1", PS1_FILES, ids=lambda p: p.name)
def test_ps1_parses_with_zero_errors_under_native_decode(
    ps1: Path,
    native_parser_script: Path,
):
    """Parser::ParseFile 原生解码（与 -File 同路径）解析必须 0 错误。

    #157 引入（当时仅钉 localdots_autostart.ps1 单文件），#161 在
    cloudflare_tunnel.ps1 / pilot_bootstrap.ps1 治理加 BOM 后扩展到
    scripts/ 全部 .ps1——含无 BOM 的 cloudflare_quick_autostart.ps1
    （实测原生解码 0 错）。

    既有守卫显式 UTF-8 读取 + ParseInput，catch 不住「5.1 原生解码下破坏
    语法」：UTF-8 多字节序列被按 GBK 双字节解码时可能吞掉后续 ASCII 定界符
    （如 { } | 等 0x40–0x7E 字节），整文件随之不可解析（cloudflare_tunnel.ps1
    #161 实测 28 错即此类）。前提 = 含中文文件必须带 BOM（由
    test_ps1_starts_with_utf8_bom 保证），两道守卫缺一不可。

    引擎刻意钉死 Windows PowerShell 5.1（_find_powershell_51）并断言宿主
    版本：PATH 垫片可能把 powershell 换成 pwsh 7（本机 C:\\Tools\\powershell.bat
    实测如此），而 pwsh 7 无 BOM 默认按 UTF-8 解码，测不出本守卫要防的问题。
    """
    powershell = _find_powershell_51()
    proc = subprocess.run(
        [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", str(native_parser_script), "-Path", str(ps1)],
        capture_output=True, timeout=120, check=False,
    )
    stdout = _decode(proc.stdout)
    stderr = _decode(proc.stderr)
    assert proc.returncode == 0, (
        f"原生解码解析脚本执行失败（{ps1.name}）："
        f"exit={proc.returncode}\nstderr: {stderr}"
    )
    version = next(
        (line[len("PSVERSION="):] for line in stdout.splitlines()
         if line.startswith("PSVERSION=")),
        "",
    )
    assert version.split(".")[0] == "5", (
        f"原生解码守卫必须由 Windows PowerShell 5.x 执行（实际 {version or '未报告'}，"
        f"引擎路径 {powershell}）：pwsh 7 无 BOM 默认按 UTF-8 解码，"
        "测不出 5.1 的 ANSI 解码问题，守卫将静默失效（#157）"
    )
    count, errors = _parse_output(stdout)
    assert count != -1, (
        f"原生解码解析脚本未输出错误计数（{ps1.name}）：stdout={stdout!r}"
    )
    assert count == 0, (
        f"{ps1.name} 在 PS 原生解码下有 {count} 个解析错误（必须为 0；"
        "常见根因 = BOM 被去掉后中文内容按 GBK 误解码破坏语法）：\n"
        + "\n".join(errors)
    )
