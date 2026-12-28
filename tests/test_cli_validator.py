"""#22: CLI 钉选校验与任务元数据测试。"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.adapters.codex import CodexAdapter
from app.adapters.registry import EngineRegistry, EngineSpec
from app.cli_validator import CliValidationError, validate_cli
from app.main import create_app
from app.settings import Settings
from app.task_manager import TaskManager
from tests.fakes import make_fake_cli


@pytest.fixture
def fake_cli_dir() -> str:
    """在 tests/tmp_workspace 下创建 fake CLI 脚本（禁用 tmp_path）。"""
    base = Path(__file__).parent / "tmp_workspace" / "cli_validator_test"
    base.mkdir(parents=True, exist_ok=True)
    return str(base)


class TestValidateCli:
    def test_missing_path(self, fake_cli_dir: str):
        with pytest.raises(CliValidationError, match="不存在"):
            validate_cli(fake_cli_dir + "/nonexistent_cmd_xyz")

    def test_directory_not_file(self, fake_cli_dir: str):
        with pytest.raises(CliValidationError, match="不存在或不是文件"):
            validate_cli(fake_cli_dir)

    def test_success_with_noisy_output(self, fake_cli_dir: str):
        fake_cmd = make_fake_cli(fake_cli_dir, version="0.178.0")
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
    """#22 验收② + #47 降级：CLI 校验由 fail-fast 改为信息性元数据。

    校验仅在 codex 引擎实际注册（已安装）时于 lifespan 启动执行：
    - codex 未安装（探测未命中）→ 不注册 codex、不校验、不阻断启动（#47）；
    - 校验（--version 读取）失败 → warning + cli_metadata 保持空，不阻断启动
      （#47；原 fail-fast 契约废弃）；
    - 校验通过 → cli_path/cli_version 写入任务元数据持有者（照旧）。
    import / create_app 永不抛。"""

    @staticmethod
    def _settings(name: str, ld_codex_cli: str) -> Settings:
        d = Path(__file__).parent / "tmp_workspace" / f"cli_wiring_{name}"
        shutil.rmtree(d, ignore_errors=True)
        (d / "data").mkdir(parents=True, exist_ok=True)
        (d / "workspace").mkdir(parents=True, exist_ok=True)
        return Settings(
            ld_data_dir=d / "data",
            ld_workspace_dir=d / "workspace",
            ld_api_token="test-token",
            ld_codex_cli=ld_codex_cli,
            _env_file=None,
        )

    def test_create_app_no_raise_on_invalid_cli(self):
        """(a) LD_CODEX_CLI 无效: create_app 不抛, cli_metadata 保持空。"""
        settings = self._settings("invalid", "D:/nonexistent/path/to/codex.cmd")
        app = create_app(settings)
        assert app.state.cli_metadata == {}

    def test_lifespan_codex_absent_skips_validation(self):
        """(b) #47: codex 未安装（钉选路径不存在 → 探测未命中）→ 不注册 codex、
        不执行 #22 校验、正常启动（原 fail-fast 契约废弃）。"""
        settings = self._settings("absent", "D:/nonexistent/path/to/codex.cmd")
        app = create_app(settings)
        with TestClient(app) as c:
            assert c.get("/api/health",
                         headers={"Authorization": "Bearer test-token"}).status_code == 200
        assert app.state.cli_metadata == {}
        assert "codex" not in app.state.dispatcher._engines

    def test_lifespan_validation_failure_degrades_not_blocks(self, fake_cli_dir: str):
        """(c) #47: 探测"已安装"但 --version 读取失败（空文件）→ warning 降级，
        cli_metadata 保持空，启动不阻断。"""
        empty = Path(fake_cli_dir) / "empty_codex.cmd"
        empty.write_text("", encoding="utf-8")
        settings = self._settings("degrade", str(empty))
        # 注入探测缝：强制"已安装"，隔离验证校验本身失败时的降级路径
        reg = EngineRegistry(
            (EngineSpec("codex", "cli", lambda ctx: ctx.codex_cli,
                        lambda ctx: CodexAdapter(cli=ctx.codex_cli)),),
            which=lambda cmd: cmd,
        )
        app = create_app(settings, engine_registry=reg)
        with TestClient(app) as c:
            assert c.get("/api/health",
                         headers={"Authorization": "Bearer test-token"}).status_code == 200
        assert app.state.cli_metadata == {}
        assert set(app.state.dispatcher._engines) == {"codex"}

    def test_lifespan_success_fills_cli_metadata(self, fake_cli_dir: str):
        """(d) 校验通过 → cli_path/cli_version 写入任务元数据持有者。"""
        fake = make_fake_cli(fake_cli_dir, version="0.178.0")
        settings = self._settings("ok", fake)
        app = create_app(settings)
        with TestClient(app):
            pass
        assert app.state.cli_metadata == {"cli_path": fake, "cli_version": "0.178.0"}

    def test_validate_cli_missing_clear_error(self):
        with pytest.raises(CliValidationError) as exc_info:
            validate_cli("D:/nonexistent/path/to/codex.cmd")
        assert "不存在" in str(exc_info.value)
        assert "D:/nonexistent/path/to/codex.cmd" in str(exc_info.value)
