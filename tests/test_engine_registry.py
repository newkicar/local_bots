"""#47 验收：引擎注册表与安装探测优雅降级（未安装不报错、不调用）。

探测注入（which / find_spec 缝）+ 自定义规格表模拟任意引擎子集缺席，
不依赖宿主机真实安装状态（CI 无 jarvis、本机有）；端到端走 TestClient 真 lifespan。

验收对照：
- ① 任意子集缺席 → 服务正常启动 + warning 日志 + engines 只含已安装引擎；
- ② 四个全装 → codex + jarvis + opencode + cline 注册（#49 / #48 已接线）、#22 校验通过；
- ③ 缺省引擎缺席且提交不指定 engine → 路由到优先级最高的已安装引擎并执行成功；
- ④ 显式指定未挂载引擎 → 422（现有行为不变，绝不静默回退）；
- ⑤ LD_DEFAULT_ENGINE 覆盖 + settings/.env.example 同步。
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import time
from pathlib import Path

from fastapi.testclient import TestClient

from app.adapters.registry import (
    DEFAULT_ENGINE_SPECS,
    ENGINE_PRIORITY,
    EngineContext,
    EngineRegistry,
    EngineSpec,
    resolve_default_engine,
)
from app.dispatcher import Dispatcher
from app.main import create_app
from app.secretary import Secretary
from app.settings import Settings
from app.task_manager import TaskManager
from tests.fakes import FakeEngine, make_fake_cli

BASE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests", "tmp_workspace")
TERMINAL = ("reported", "failed", "cancelled", "rejected")
REGISTRY_LOGGER = "app.adapters.registry"


def _settings(name: str, **kw) -> Settings:
    d = os.path.join(BASE, name)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    return Settings(
        ld_data_dir=os.path.join(d, "data"),
        ld_workspace_dir=os.path.join(d, "workspace"),
        ld_api_token="test-token",
        # codex 探测/校验锚点用 fake CLI（同 test_api_skeleton 纪律：CI 无 codex 也绿）
        ld_codex_cli=make_fake_cli(os.path.join(BASE, "fake_codex_cli")),
        ld_agent_sync_on_startup=False,
        _env_file=None,
        **kw,
    )


def _headers() -> dict[str, str]:
    return {"Authorization": "Bearer test-token"}


def _wait_terminal(c: TestClient, tid: str, timeout: float = 20.0) -> dict:
    deadline = time.time() + timeout
    t: dict = {}
    while time.time() < deadline:
        t = c.get(f"/api/tasks/{tid}", headers=_headers()).json()
        if t["status"] in TERMINAL:
            return t
        time.sleep(0.1)
    raise AssertionError(f"task {tid} 未在 {timeout}s 内到达 {TERMINAL}: {t['status']}")


class _ProbeSpy:
    """可注入探测缝：present 集合 = "已安装" 的探测目标；记录每次探测目标。"""

    def __init__(self, present: set[str]) -> None:
        self._present = set(present)
        self.which_calls: list[str] = []
        self.find_spec_calls: list[str] = []

    def which(self, cmd: str) -> str | None:
        self.which_calls.append(cmd)
        return cmd if cmd in self._present else None

    def find_spec(self, name: str):
        self.find_spec_calls.append(name)
        return object() if name in self._present else None

    def registry(self, specs=None) -> EngineRegistry:
        return EngineRegistry(specs, which=self.which, find_spec=self.find_spec)


def _spy_for(settings: Settings, installed: set[str]) -> _ProbeSpy:
    """按引擎名集合生成探测 spy：codex 目标 = settings 钉选 CLI 路径（LD_CODEX_CLI）。"""
    targets = {"codex": settings.ld_codex_cli, "jarvis": "jarvis",
               "opencode": "opencode", "cline": "cline"}
    return _ProbeSpy({targets[n] for n in installed})


def _fake_specs() -> tuple[EngineSpec, ...]:
    """测试规格表：与默认表同形（codex/jarvis 有构造器；opencode/cline 无）。"""
    return (
        EngineSpec("codex", "cli", lambda ctx: ctx.codex_cli, lambda ctx: FakeEngine()),
        EngineSpec("jarvis", "python", lambda ctx: "jarvis", lambda ctx: FakeEngine()),
        EngineSpec("opencode", "cli", lambda ctx: "opencode", None),
        EngineSpec("cline", "cli", lambda ctx: "cline", None),
    )


# ---------- 规格表与探测 ----------

class TestProbe:
    def test_cli_probe_uses_which(self):
        spy = _ProbeSpy({"codex", "opencode"})
        reg = spy.registry(_fake_specs())
        ctx = EngineContext(codex_cli="codex")
        assert reg.probe("codex", ctx) is True        # CLI 命中
        assert reg.probe("opencode", ctx) is True
        assert reg.probe("cline", ctx) is False       # CLI 未命中
        assert reg.probe("jarvis", ctx) is False      # Python 包未命中（find_spec→None）
        assert spy.which_calls == ["codex", "opencode", "cline"]
        assert spy.find_spec_calls == ["jarvis"]

    def test_python_probe_uses_find_spec(self):
        spy = _ProbeSpy({"jarvis"})
        reg = spy.registry(_fake_specs())
        assert reg.probe("jarvis", EngineContext()) is True
        assert spy.find_spec_calls == ["jarvis"]
        assert spy.which_calls == []

    def test_probe_cached_within_startup_cycle(self):
        """探测结果在单次启动周期内缓存：重复 probe / assemble 不反复探测。"""
        spy = _ProbeSpy({"codex", "jarvis"})
        reg = spy.registry(_fake_specs())
        ctx = EngineContext(codex_cli="codex")
        for _ in range(3):
            assert reg.probe("codex", ctx) is True
        assert set(reg.assemble(ctx)) == {"codex", "jarvis"}  # 装配复用缓存
        assert spy.which_calls.count("codex") == 1
        assert spy.find_spec_calls.count("jarvis") == 1

    def test_probe_exception_treated_as_absent(self):
        """探测本身抛错（如包元数据损坏）→ 视同未安装，全链路不抛。"""
        def _boom(name: str):
            raise ValueError("broken package metadata")

        reg = EngineRegistry(_fake_specs(), which=_boom, find_spec=_boom)
        ctx = EngineContext(codex_cli="codex")
        assert reg.probe("codex", ctx) is False
        assert reg.probe("jarvis", ctx) is False
        assert reg.assemble(ctx) == {}  # 装配也不抛 → 空 dict


# ---------- 装配 ----------

class TestAssemble:
    def test_only_installed_engines_registered(self, caplog):
        """验收①（单元面）：codex/opencode/cline 缺席 → 只注册 jarvis + warning 日志。"""
        spy = _ProbeSpy({"jarvis"})
        reg = spy.registry(_fake_specs())
        with caplog.at_level(logging.WARNING, logger=REGISTRY_LOGGER):
            engines = reg.assemble(EngineContext(codex_cli="codex"))
        assert set(engines) == {"jarvis"}
        warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        for name in ("codex", "opencode", "cline"):
            assert any(name in m and "未安装" in m for m in warnings), name

    def test_all_installed_registers_codex_and_jarvis_only(self, caplog):
        """验收②（单元面）：四个全装 → 只注册有适配器的 codex + jarvis。"""
        spy = _ProbeSpy({"codex", "jarvis", "opencode", "cline"})
        reg = spy.registry(_fake_specs())
        with caplog.at_level(logging.INFO, logger=REGISTRY_LOGGER):
            engines = reg.assemble(EngineContext(codex_cli="codex"))
        assert set(engines) == {"codex", "jarvis"}
        infos = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
        assert any("opencode" in m for m in infos)  # 已安装但无适配器 → 记日志不注册

    def test_default_specs_cline_absent_not_registered_no_raise(self, caplog):
        """#48 验收：默认规格表 cline 缺席 → 不注册、warning 不抛错
        （#47 优雅降级纪律对已接入构造器的 cline 同样成立；opencode 在位
        → #49 接线后照常注册）。"""
        spy = _ProbeSpy({"codex", "jarvis", "opencode"})
        reg = spy.registry(DEFAULT_ENGINE_SPECS)
        ctx = EngineContext(
            codex_cli="codex",
            checkpoints_db=(Path(__file__).parent / "tmp_workspace"
                            / "reg_cline_absent" / "checkpoints.db"),
        )
        with caplog.at_level(logging.WARNING, logger=REGISTRY_LOGGER):
            engines = reg.assemble(ctx)
        assert set(engines) == {"codex", "jarvis", "opencode"}
        warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("cline" in m and "未安装" in m for m in warnings)

    def test_no_engine_installed_no_raise(self, caplog):
        """全部缺席 → 空 dict + 逐引擎 warning，绝不抛错。"""
        spy = _ProbeSpy(set())
        reg = spy.registry(_fake_specs())
        with caplog.at_level(logging.WARNING, logger=REGISTRY_LOGGER):
            engines = reg.assemble(EngineContext(codex_cli="codex"))
        assert engines == {}
        warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert sum(1 for m in warnings if "未安装" in m) == 4

    def test_default_specs_shape(self):
        """默认规格表：四引擎齐备；codex/jarvis/opencode/cline 均有构造器
        （opencode #49、cline #48 接线）。"""
        specs = {s.name: s for s in DEFAULT_ENGINE_SPECS}
        assert ENGINE_PRIORITY == ("jarvis", "codex", "opencode", "cline")
        assert specs["codex"].kind == "cli" and specs["codex"].build is not None
        assert specs["jarvis"].kind == "python" and specs["jarvis"].build is not None
        assert specs["opencode"].kind == "cli" and specs["opencode"].build is not None  # #49 接线
        assert specs["cline"].kind == "cli" and specs["cline"].build is not None  # #48 接线


# ---------- 缺省路由兜底 ----------

class TestResolveDefaultEngine:
    def test_priority_fallback_and_override(self):
        # 缺省 jarvis：已挂载 → jarvis
        assert resolve_default_engine("jarvis", {"jarvis", "codex"}) == "jarvis"
        # jarvis 缺席 → 按优先级回退 codex → opencode → cline
        assert resolve_default_engine("jarvis", {"codex", "opencode", "cline"}) == "codex"
        assert resolve_default_engine("jarvis", {"opencode", "cline"}) == "opencode"
        assert resolve_default_engine("jarvis", {"cline"}) == "cline"
        # LD_DEFAULT_ENGINE 覆盖：排首位优先；自身未挂载时仍按优先级回退
        assert resolve_default_engine("codex", {"codex", "jarvis"}) == "codex"
        assert resolve_default_engine("codex", {"jarvis"}) == "jarvis"
        assert resolve_default_engine("fake", {"fake", "jarvis"}) == "fake"
        # 无任何优先级引擎挂载 → 保持配置缺省（dispatcher 照旧报 engine unavailable）
        assert resolve_default_engine("jarvis", {"fake"}) == "jarvis"
        assert resolve_default_engine("", set()) == "jarvis"


# ---------- 应用装配（真 lifespan 端到端） ----------

class TestAppAssembly:
    def test_subset_absent_starts_with_warning(self, caplog):
        """验收①：模拟 codex/opencode/cline 缺席 → 正常启动 + warning + engines 只含 jarvis。"""
        settings = _settings("reg_subset")
        spy = _spy_for(settings, {"jarvis"})
        with caplog.at_level(logging.WARNING, logger=REGISTRY_LOGGER):
            app = create_app(settings, engine_registry=spy.registry(_fake_specs()))
            with TestClient(app) as c:
                assert c.get("/api/health", headers=_headers()).status_code == 200
        assert set(app.state.router.available_engines) == {"jarvis"}
        assert set(app.state.dispatcher._engines) == {"jarvis"}
        warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("codex" in m and "未安装" in m for m in warnings)

    def test_default_engine_fallback_routes_and_executes(self):
        """验收③：jarvis 缺席且提交不指定 engine → 路由到 codex 并执行成功。"""
        settings = _settings("reg_fallback")
        spy = _spy_for(settings, {"codex"})
        app = create_app(settings, engine_registry=spy.registry(_fake_specs()))
        with TestClient(app) as c:
            r = c.post("/api/tasks", json={"instruction": "no engine given"}, headers=_headers())
            assert r.status_code == 201, r.text
            body = r.json()
            assert body["engine"] == "codex"
            assert body["agent_id"] == "codex:default"
            assert "缺省路由" in body["routing_decision"]["reason"]
            t = _wait_terminal(c, body["task_id"])
            assert t["status"] == "reported", t

    def test_explicit_unmounted_engine_422_unchanged(self):
        """验收④：显式指定未挂载引擎 → 422 + 可用引擎建议（现有行为不变，不静默回退）。"""
        settings = _settings("reg_422")
        spy = _spy_for(settings, {"jarvis"})
        app = create_app(settings, engine_registry=spy.registry(_fake_specs()))
        with TestClient(app) as c:
            r = c.post("/api/tasks", json={"instruction": "x", "engine": "codex"}, headers=_headers())
            assert r.status_code == 422
            detail = r.json()["detail"]
            assert "未挂载" in detail
            assert "jarvis" in detail  # 可用引擎随 detail 建议

    def test_ld_default_engine_override(self):
        """LD_DEFAULT_ENGINE=codex → 缺省提交路由 codex（即使 jarvis 已挂载）。"""
        settings = _settings("reg_override", ld_default_engine="codex")
        spy = _spy_for(settings, {"codex", "jarvis"})
        app = create_app(settings, engine_registry=spy.registry(_fake_specs()))
        with TestClient(app) as c:
            r = c.post("/api/tasks", json={"instruction": "x"}, headers=_headers())
            assert r.status_code == 201, r.text
            assert r.json()["engine"] == "codex"

    def test_all_four_installed_behavior_unchanged(self):
        """验收②：四个全装 → codex + jarvis + opencode + cline 注册（真实适配器；
        构造均延迟、不触 CLI），#22 校验通过写元数据。"""
        settings = _settings("reg_all4")
        spy = _spy_for(settings, {"codex", "jarvis", "opencode", "cline"})
        app = create_app(settings, engine_registry=spy.registry(DEFAULT_ENGINE_SPECS))
        with TestClient(app) as c:
            assert c.get("/api/health", headers=_headers()).status_code == 200
        assert set(app.state.dispatcher._engines) == {"codex", "jarvis", "opencode", "cline"}
        # #22 校验通过（fake CLI）→ cli_metadata 照旧写入
        assert app.state.cli_metadata == {
            "cli_path": settings.ld_codex_cli, "cli_version": "0.178.0",
        }


# ---------- 秘书缺省引擎一致性（同一兜底结果） ----------

class TestSecretaryDefaultEngine:
    async def test_secretary_default_engine_uses_fallback(self):
        """缺省引擎兜底后，秘书提交路径在 jarvis 缺席时不报"未知引擎"。"""
        settings = _settings("reg_sec")
        d = os.path.join(BASE, "reg_sec")
        tm = TaskManager(os.path.join(d, "tm.db"))
        await tm.open()
        try:
            dispatcher = Dispatcher(tm, {"codex": FakeEngine()})
            sec = Secretary(tm, dispatcher, settings, default_engine="codex")
            out = await sec._submit("x", None, None, False, session=False)
            assert "error" not in out, out
            row = await tm.get_task(json.loads(out)["task_id"])
            assert row["engine"] == "codex"
        finally:
            await tm.close()

    async def test_secretary_without_override_keeps_jarvis_default(self):
        """不注入 default_engine 时行为不变：缺省 jarvis 未挂载 → 未知引擎错误。"""
        settings = _settings("reg_sec2")
        d = os.path.join(BASE, "reg_sec2")
        tm = TaskManager(os.path.join(d, "tm.db"))
        await tm.open()
        try:
            dispatcher = Dispatcher(tm, {"codex": FakeEngine()})
            sec = Secretary(tm, dispatcher, settings)
            out = await sec._submit("x", None, None, False, session=False)
            assert "未知引擎" in out, out
        finally:
            await tm.close()


# ---------- 配置同步 ----------

def test_settings_default_and_env_example_sync():
    """验收⑤：LD_DEFAULT_ENGINE 进 settings（缺省 jarvis）与 .env.example。"""
    s = Settings(_env_file=None)
    assert s.ld_default_engine == "jarvis"
    lines = (Path(__file__).resolve().parents[1] / ".env.example").read_text(
        encoding="utf-8").splitlines()
    assert "LD_DEFAULT_ENGINE=jarvis" in lines