"""#22: Codex CLI 路径钉选校验与版本读取。

#47 修订：校验由启动门槛（fail-fast）降级为信息性元数据——app.main 仅在
codex 引擎已注册（安装探测命中）时调用本模块；抛 CliValidationError 时
main 记 warning 降级（cli_path/cli_version 不写入任务元数据），不阻断启动。

校验 LD_CODEX_CLI 配置值:
1. 解析出可执行文件（全路径直接采用; 裸名经 PATH 解析）
2. 路径存在、为文件且非空
3. 运行 cli --version 并解析版本号

校验失败抛 CliValidationError（含具体原因与配置路径）。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path


class CliValidationError(Exception):
    """CLI 路径钉选校验失败（#47：调用方 main 记 warning 降级，不再阻断启动）。"""


_VERSION_RE = re.compile(r"(\d+\.\d+\.\d+(?:[-+][\w.]+)?)")


def _resolve(cli_value: str) -> str:
    """把配置值解析为可执行文件路径。

    含路径分隔符 → 视为钉选全路径，原样采用；
    裸可执行名 → 经 PATH 解析（shutil.which，Windows 下含 PATHEXT 匹配
    .CMD/.PS1 等 shim）；未命中报明确错误（提示钉全路径）。
    """
    separators = [c for c in (os.sep, os.altsep) if c]
    if any(c in cli_value for c in separators):
        return cli_value
    resolved = shutil.which(cli_value)
    if resolved is None:
        raise CliValidationError(
            f"LD_CODEX_CLI 未找到可执行文件: {cli_value!r}"
            "（PATH 解析未命中；请钉全路径，如 D:\\...\\codex.cmd）"
        )
    return resolved


def validate_cli(cli_path: str, *, timeout_s: float = 10.0) -> tuple[str, str]:
    """校验 CLI 配置可执行并读取版本; 返回 (cli_path, cli_version)。

    cli_path 为解析后的全路径（裸名经 PATH 解析; 全路径原样返回）。

    Raises:
        CliValidationError: 路径不存在 / 不可执行 / 版本读取失败。
    """
    resolved = _resolve(cli_path)
    p = Path(resolved)
    if not p.is_file():
        raise CliValidationError(
            f"LD_CODEX_CLI 路径不存在或不是文件: {resolved!r}"
        )
    if p.stat().st_size == 0:
        raise CliValidationError(
            f"LD_CODEX_CLI 路径 {resolved!r} 为空文件，不可执行"
        )

    version = _read_version(resolved, timeout_s)
    return resolved, version


def _read_version(cli_path: str, timeout_s: float) -> str:
    """运行 cli --version 并解析版本号（容错 WARNING 噪声行）。"""
    try:
        proc = subprocess.run(
            [cli_path, "--version"],
            check=False,
            capture_output=True,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        raise CliValidationError(
            f"LD_CODEX_CLI {cli_path!r} --version 超时（{timeout_s:.0f}s）"
        ) from None
    except OSError as exc:
        raise CliValidationError(
            f"LD_CODEX_CLI {cli_path!r} 不可执行: {exc}"
        ) from exc

    combined = (proc.stdout or b"").decode("utf-8", errors="replace")
    combined += (proc.stderr or b"").decode("utf-8", errors="replace")
    m = _VERSION_RE.search(combined)
    if m is None:
        raise CliValidationError(
            f"LD_CODEX_CLI {cli_path!r} --version 输出中未找到版本号"
            f"（输出: {combined.strip()[:200]!r}）"
        )
    return m.group(1)
