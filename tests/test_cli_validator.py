"""#22: CLI 钉选校验与任务元数据测试。"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.cli_validator import CliValidationError, validate_cli
from app.task_manager import TaskManager


@pytest.fixture
def fake_cli_dir() -> str:
    """在 tests/tmp_workspace 下创建 fake CLI 脚本（禁用 tmp_path）。"""
    base = Path(__file__).parent / "tmp_workspace" / "cli_validator_test"
    base.mkdir(parents=True, exist_ok=True)
    return str(base)


def _make_fake_cli(dir_path: str, version: str = "0.178.0") -> str:
    """创建 fake CLI 脚本（Python shim）并返回其 .cmd 路径。"""
    p = Path(dir_path) / "fake_cli.py"
    lines = [
        "import sys",
        "print('WARNING: some noise line', file=sys.stderr)",
        "print('WARNING: another noise', file=sys.stderr)",
        f"print('codex-cli {version}')",
        "sys.exit(0)",
    ]
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    cmd = p.with_suffix(".cmd")
    cmd.write_text(f'python "{p!s}" %*\n', encoding="utf-8")
    return str(cmd)


class TestValidateCli:
    def test_missing_path(self, fake_cli_dir: str):
        with pytest.raises(CliValidationError, match="不存在"):
            validate_cli(fake_cli_dir + "/nonexistent_cmd_xyz")

    def test_directory_not_file(self, fake_cli_dir: str):
        with pytest.raises(CliValidationError, match="不存在或不是文件"):
            validate_cli(fake_cli_dir)

    def test_success_with_noisy_output(self, fake_cli_dir: str):
        fake_cmd = _make_fake_cli(fake_cli_dir, version="0.178.0")
        path, version = validate_cli(fake_cmd, timeout_s=10.0)
        assert version == "0.178.0"
        assert path == fake_cmd

    def test_unexecutable_empty_file(self, fake_cli_dir: str):
        empty = Path(fake_cli_dir) / "empty_file"
        empty.write_text("", encoding="utf-8")
        with pytest.raises(CliValidationError, match="空文件"):
            validate_cli(str(empty))


class TestTaskCliMetadata:
    """#22 验收①: 任务创建时 cli_path + cli_version 写入并可查询。"""

    async def test_create_task_stores_cli_metadata(self):
        db_dir = Path(__file__).parent / "tmp_workspace" / "cli_meta_test"
        db_dir.mkdir(parents=True, exist_ok=True)
        db_path = db_dir / "tasks.db"
        if db_path.exists():
            db_path.unlink()

        tm = TaskManager(str(db_path))
        await tm.open()
        try:
            task = await tm.create_task(
                instruction="test cli metadata",
                engine="codex",
                cli_path="D:\\tools\\codex.cmd",
                cli_version="0.178.0",
            )
            assert task["cli_path"] == "D:\\tools\\codex.cmd"
            assert task["cli_version"] == "0.178.0"

            got = await tm.get_task(task["task_id"])
            assert got["cli_path"] == "D:\\tools\\codex.cmd"
            assert got["cli_version"] == "0.178.0"

            tasks = await tm.list_tasks()
            assert len(tasks) >= 1
            assert tasks[0]["cli_path"] == "D:\\tools\\codex.cmd"
        finally:
            await tm.close()

    async def test_create_task_null_cli_metadata(self):
        db_dir = Path(__file__).parent / "tmp_workspace" / "cli_meta_test"
        db_dir.mkdir(parents=True, exist_ok=True)
        db_path = db_dir / "tasks_null.db"
        if db_path.exists():
            db_path.unlink()

        tm = TaskManager(str(db_path))
        await tm.open()
        try:
            task = await tm.create_task(
                instruction="no cli meta",
                engine="jarvis",
            )
            assert task["cli_path"] is None
            assert task["cli_version"] is None
        finally:
            await tm.close()


class TestStartupValidationWiring:
    """#22 验收②: 路径缺失/不可执行 → 服务启动报明确错误。"""

    def test_validate_cli_missing_clear_error(self):
        with pytest.raises(CliValidationError) as exc_info:
            validate_cli("D:/nonexistent/path/to/codex.cmd")
        assert "不存在" in str(exc_info.value)
        assert "D:/nonexistent/path/to/codex.cmd" in str(exc_info.value)
