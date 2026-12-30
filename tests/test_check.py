"""scripts/check.py 单元测试（#139：本地与 CI 架构门禁同口径）。

锁死三件事：
1. planned_checks() 接线——architecture-gate 恒在（缺环境也不摘除，防止
   静默跳过造成「本地绿 ≠ CI 绿」复发），且紧跟 ruff、先于 pytest；
2. architecture_gate_cmd() 解析顺序——当前环境 sysconfig scripts 目录的
   lint-imports 控制台脚本 → PATH 上的 lint-imports（与 CI 裸命令一致）→ None；
3. run() 对 None 命令打印 import-linter==2.15 安装指引并非零退出。

被测模块经 importlib 按路径加载：scripts/ 不是包（.gitignore 的 scripts/_*
连 __init__.py 一并忽略，仓库刻意不在 scripts/ 放包标记），且本机 pywin32
会把 win32/scripts 并入 `scripts` 命名空间——按路径加载消除全部路径假设。

临时目录一律用 tests/tmp_workspace/（gitignored；会话级 fixture 已收口清理），
不用 tmp_path / tempfile（本机 WinError 5 中毒，见 AGENTS.md）。
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_CHECK_PATH = ROOT / "scripts" / "check.py"
_spec = importlib.util.spec_from_file_location("check_under_test", _CHECK_PATH)
assert _spec is not None and _spec.loader is not None
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

#: scratch 根（tests/tmp_workspace/，gitignored + norecursedirs）
TMP = Path(__file__).resolve().parent / "tmp_workspace"

#: 当前平台下 import-linter 控制台脚本名（与 check.architecture_gate_cmd 同口径）
SCRIPT_NAME = "lint-imports.exe" if os.name == "nt" else "lint-imports"


def _fake_scripts_dir(name: str, with_script: bool) -> Path:
    """在 tests/tmp_workspace/ 下造一个假「当前环境 scripts 目录」。"""
    scripts_dir = TMP / f"check-gate-{name}"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    if with_script:
        (scripts_dir / SCRIPT_NAME).write_text("", encoding="utf-8")
    return scripts_dir


def test_planned_checks_fast_has_architecture_gate_after_ruff(monkeypatch):
    """--fast 无定向测试：ruff 后紧跟 architecture-gate，且不挂任何 pytest。"""
    monkeypatch.setattr(check, "architecture_gate_cmd", lambda: ["lint-imports"])
    items = check.planned_checks(full=False, tests=[])
    labels = [label for label, _ in items]
    assert labels.index("architecture-gate") == labels.index("ruff") + 1
    assert dict(items)["architecture-gate"] == ["lint-imports"]
    assert "pytest-full" not in labels
    assert "pytest-targeted" not in labels


def test_planned_checks_full_lists_gate_even_when_missing(monkeypatch):
    """import-linter 缺失时门禁项仍在清单里（值为 None），由 run() 大声失败。"""
    monkeypatch.setattr(check, "architecture_gate_cmd", lambda: None)
    items = check.planned_checks(full=True, tests=[])
    labels = [label for label, _ in items]
    assert ("architecture-gate", None) in items
    assert "pytest-full" in labels
    assert "pytest-targeted" not in labels


def test_planned_checks_targeted_appends_pytest_targeted(monkeypatch):
    """--fast --tests X：挂 pytest-targeted 且测试路径原样进命令。"""
    monkeypatch.setattr(check, "architecture_gate_cmd", lambda: ["lint-imports"])
    items = check.planned_checks(full=False, tests=["tests/test_check.py"])
    labels = [label for label, _ in items]
    assert "pytest-targeted" in labels
    assert "pytest-full" not in labels
    assert dict(items)["pytest-targeted"][-2:] == ["tests/test_check.py", "-q"]


def _never_which(_name):
    raise AssertionError("当前环境脚本存在时不应回查 PATH")


def test_architecture_gate_prefers_current_env_script(monkeypatch):
    """当前环境 scripts 目录有 lint-imports 控制台脚本 → 用绝对路径（优先于 PATH）。"""
    scripts_dir = _fake_scripts_dir("hit", with_script=True)
    monkeypatch.setattr(check.sysconfig, "get_path", lambda _name: str(scripts_dir))
    monkeypatch.setattr(check.shutil, "which", _never_which)
    assert check.architecture_gate_cmd() == [str(scripts_dir / SCRIPT_NAME)]


def test_architecture_gate_falls_back_to_path(monkeypatch):
    """当前环境无控制台脚本 → 回退 PATH 的裸 lint-imports（CI 同款命令）。"""
    scripts_dir = _fake_scripts_dir("no-local", with_script=False)
    monkeypatch.setattr(check.sysconfig, "get_path", lambda _name: str(scripts_dir))
    monkeypatch.setattr(check.shutil, "which", lambda _name: r"C:\elsewhere\lint-imports.exe")
    assert check.architecture_gate_cmd() == ["lint-imports"]


def test_architecture_gate_missing_returns_none(monkeypatch):
    """两条路径都无 → None（调用方必须失败退出，不许静默跳过）。"""
    scripts_dir = _fake_scripts_dir("missing", with_script=False)
    monkeypatch.setattr(check.sysconfig, "get_path", lambda _name: str(scripts_dir))
    monkeypatch.setattr(check.shutil, "which", lambda _name: None)
    assert check.architecture_gate_cmd() is None


def test_run_missing_gate_prints_guidance_and_fails(capsys):
    """缺环境模拟（单元面）：run(None) 打印 CI 同版本安装指引并 exit 1。"""
    assert check.run("architecture-gate", None) == 1
    out = capsys.readouterr().out
    assert "import-linter==2.15" in out
    assert "pip install" in out
