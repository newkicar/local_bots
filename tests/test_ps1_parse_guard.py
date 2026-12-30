"""PowerShell 静态解析门禁：scripts/ 下每个 .ps1 必须 0 解析错误。

Issue #149 防复发：localdots_autostart.ps1 的 param 块缺逗号，整个文件
无法解析（PS 5.1 / pwsh 7 均报 2 错），任何直调都会失败，而仓库此前
没有任何检查能拦截这类错误。门禁用系统自带 PowerShell 的 Parser 对
每个 .ps1 做静态解析（只解析不执行，无任何真机副作用）并断言 0 错误。

两个已踩实的坑（Issue #149 实测）：
- PS 5.1 默认按 gb2312 解码 UTF-8 无 BOM 文件，会产生幻影解析错误
  （cloudflare_tunnel.ps1 报 28 个、pilot_bootstrap.ps1 报 8 个）；
  必须 [System.IO.File]::ReadAllText 显式 UTF-8 读取 + ParseInput，
  否则门禁会误报存量文件；
- CI 为 ubuntu 无 PowerShell，非 Windows 平台 skip（与
  test_tunnel_config 的 cloudflared 断言同一惯例）。

解析脚本在运行时写入 tests/tmp_workspace/（gitignored，conftest 会话级
清理）再以 -File 调用，避免内联 -Command 的引号转义地狱。
"""
from __future__ import annotations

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

pytestmark = pytest.mark.skipif(
    sys.platform != "win32",
    reason="PowerShell 静态解析门禁仅 Windows 生效（CI ubuntu 无 PowerShell）",
)

PS1_FILES = sorted(SCRIPTS_DIR.glob("*.ps1"))


def _find_powershell() -> str:
    """优先 Windows PowerShell 5.1（powershell），缺省回落 pwsh 7。"""
    for name in ("powershell", "pwsh"):
        found = shutil.which(name)
        if found:
            return found
    pytest.skip("未找到 powershell/pwsh（Windows 系统组件，Windows runner 上不应发生）")


@pytest.fixture(scope="module")
def parser_script() -> Path:
    """把解析脚本写入 tests/tmp_workspace/（gitignored）并返回路径。"""
    TMP_WORKSPACE.mkdir(parents=True, exist_ok=True)
    path = TMP_WORKSPACE / "parse_ps1_guard.ps1"
    path.write_text(PARSER_PS1, encoding="utf-8")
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
