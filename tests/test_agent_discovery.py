"""票 03 验收 + #91 收敛：Discovery 框架（协议/注册表/不支持数据行）+ 唯一循环 run_sync。

纪律：EngineAdapter.discover_agents 基类安全默认 []（FakeEngine 不 override）；
无公开清单 API 的引擎压成数据行（UNSUPPORTED_ENGINE_ASKS），通用
UnsupportedDiscoveryProvider 按行如实上报 discovery_unsupported，catalog 保留
内建种子；旧 discovery.discover() 循环已退役，upsert/missing 走唯一循环
sync.AgentSyncOrchestrator.run_sync。本机 pytest WinError-5：自建 tests/tmp_workspace/。
"""
from __future__ import annotations

import os
import shutil

from app.adapters.base import EngineAdapter
from app.adapters.jarvis import JarvisAdapter
from app.agents.catalog import AgentCatalog
from app.agents.discovery import (
    DISCOVERY_UNSUPPORTED,
    UNSUPPORTED_ENGINE_ASKS,
    DiscoveryResult,
    UnsupportedDiscoveryProvider,
)
from app.agents.sync import AgentSyncOrchestrator
from tests.fakes import FakeEngine

BASE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests", "tmp_workspace"
)


def _db(name: str) -> str:
    d = os.path.join(BASE, name)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    return os.path.join(d, "tasks.db")


def _desc(agent_id: str, *, scope: str = "user", hash_: str = "h1") -> dict:
    return {
        "agent_id": agent_id, "engine": "codex",
        "engine_profile_id": agent_id.split(":")[-1],
        "name": agent_id, "description": None, "source_scope": scope,
        "source_id": agent_id.split(":")[-1], "source_path": None, "capabilities": {},
        "invocation_mode": "delegated_only", "profile_version": "v1",
        "profile_hash": hash_, "metadata": {},
    }


class _FakeProvider:
    def __init__(self, engine: str, agents: list[dict] | None = None,
                 *, fail: bool = False) -> None:
        self.engine = engine
        self._agents = list(agents or [])
        self._fail = fail
        self.calls: list[str] = []

    async def discover(self, scope: str) -> DiscoveryResult:
        self.calls.append(scope)
        if self._fail:
            raise RuntimeError(f"{self.engine} boom")
        return DiscoveryResult(self.engine, "ok", self._agents)


async def test_base_default_discover_agents_and_fake_engine_untouched():
    # 基类安全默认 []，FakeEngine 不 override（tests/fakes.py 未改）
    assert FakeEngine.discover_agents is EngineAdapter.discover_agents
    assert await FakeEngine().discover_agents("user") == []
    assert await FakeEngine().discover_agents("project") == []
    # JarvisAdapter 亦不 override（无 profile API），构造不触盘
    j = JarvisAdapter(os.path.join(BASE, "jarvis_placeholder.db"))
    assert await j.discover_agents("user") == []


async def test_unsupported_provider_reports_its_data_row():
    """深面（#91）：通用 provider 按 (engine, ask) 数据行上报，catalog 零接触。"""
    assert set(UNSUPPORTED_ENGINE_ASKS) == {"jarvis", "opencode", "cline"}
    for engine, ask in UNSUPPORTED_ENGINE_ASKS.items():
        res = await UnsupportedDiscoveryProvider(engine, ask).discover("user")
        assert (res.engine, res.status, res.agents, res.detail) == (
            engine, DISCOVERY_UNSUPPORTED, [], ask,
        )


async def test_run_sync_upserts_metadata_and_initial_status():
    """#91：旧 discover() 循环退役——upsert/初态走唯一循环 run_sync。"""
    db = _db("disc_upsert")
    cat = AgentCatalog(db)
    await cat.open()
    prov = _FakeProvider("codex", [_desc("codex:alpha"), _desc("codex:beta")])
    report = await AgentSyncOrchestrator(cat, providers=[prov]).run_sync("user")
    assert report["discovered"] == 2 and report["errors"] == [] and report["unsupported"] == []
    assert prov.calls == ["user"]
    a = await cat.get_agent("codex:alpha")
    assert a["discovery_status"] == "pending_review"  # user scope 初态（auto 默认关）
    assert len(await cat.list_agents()) == 8  # 6 内建（#51）+ 2 新发现
    await cat.close()


async def test_run_sync_rerun_same_hash_keeps_status():
    db = _db("disc_rerun")
    cat = AgentCatalog(db)
    await cat.open()
    prov = _FakeProvider("codex", [_desc("codex:gamma")])
    await AgentSyncOrchestrator(cat, providers=[prov]).run_sync("user")
    await cat.transition_agent("codex:gamma", "available")
    await AgentSyncOrchestrator(cat, providers=[prov]).run_sync("user")  # 同 profile_hash、metadata-only → 不拉回 pending_review
    assert (await cat.get_agent("codex:gamma"))["discovery_status"] == "available"
    await cat.close()


async def test_unsupported_providers_keep_builtins_via_run_sync():
    """#51/#91：jarvis/opencode/cline 数据行如实上报 unsupported，内建种子不动。"""
    db = _db("disc_unsupported")
    cat = AgentCatalog(db)
    await cat.open()
    providers = [
        UnsupportedDiscoveryProvider(engine, ask)
        for engine, ask in UNSUPPORTED_ENGINE_ASKS.items()
    ]
    report = await AgentSyncOrchestrator(cat, providers=providers).run_sync("user")
    assert report["discovered"] == 0 and report["errors"] == []
    assert {(u["engine"], u["detail"]) for u in report["unsupported"]} == set(
        UNSUPPORTED_ENGINE_ASKS.items()
    )
    assert all(u["errors"] == [] for u in report["unsupported"])
    for aid in ("jarvis:default", "opencode:default", "cline:default"):
        a = await cat.get_agent(aid)
        assert a is not None and a["discovery_status"] == "available", aid
    await cat.close()


async def test_provider_error_isolated_from_other_providers():
    db = _db("disc_err")
    cat = AgentCatalog(db)
    await cat.open()
    report = await AgentSyncOrchestrator(
        cat,
        providers=[_FakeProvider("alpha", fail=True), _FakeProvider("codex", [_desc("codex:ok1")])],
    ).run_sync("user")
    assert report["discovered"] == 1
    assert report["status"] == "error"
    assert any("RuntimeError: alpha boom" in e for e in report["errors"])
    await cat.close()
