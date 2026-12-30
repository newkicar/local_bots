"""启动分步限时护栏（防僵尸）：挂起的启动步骤不得拖死整个 lifespan。

背景（根因链）：uvicorn 先绑端口后跑 lifespan，lifespan 任一环节挂起 →
端口 LISTENING 但所有请求永久挂起；开机自启的 netstat-only 守卫看到
LISTENING 会跳过重启 → 僵尸状态永久持续到人工干预。

两类行为：
- agent sync provider 挂起 → 该步限时跳过（记日志继续启动），health 可达；
- 重启核对挂起 → 限时超期直接崩（崩溃→launcher 重启；DB 状态是持久化
  输入可重入），绝不变成"端口听着但全挂"的僵尸。

#164：guard 断言收窄到被 guard 的启动步本身（lifespan 把步级耗时写入
app.state），不再断言"整个 lifespan 进入 < 3s"——总进入耗时混入 app 初始化、
db-open 等与 guard 无关的开销，负载高时偶发越界（flaky）；步级耗时由
wait_for 限时支配，与启动开销解耦。30s 挂死回归下步级耗时 ≈30s，仍远超
阈值必红，guard 意图不削弱。
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.main as app_main
from app.agents.discovery import DiscoveryResult
from app.main import create_app
from tests.fakes import FakeEngine
from tests.test_api_skeleton import _headers, _settings, _submit
from tests.test_reconcile import _restart_settings, _seed_running, _wait_running

# #164：guard 步级上限——两处限时均 monkeypatch 到 0.5s，取 4 倍余量；
# 30s 挂死回归下步级耗时 ≈30s ≫ 2.0 必红，负载波动不影响步级计时。
_MAX_STEP_S = 2.0


class _HangProvider:
    """永远挂起的发现 provider：驱动 agent sync 步的限时（修前红灯源）。"""

    engine = "hang-engine"

    async def discover(self, scope: str) -> DiscoveryResult:
        await asyncio.sleep(30)
        return DiscoveryResult(engine=self.engine, status="ok")


def test_agent_sync_hang_bounded_not_blocking(monkeypatch):
    """provider 挂起 → agent sync 限时内跳过（不阻断启动），lifespan 进入且 health 可达。"""
    monkeypatch.setattr(app_main, "AGENT_SYNC_TIMEOUT_S", 0.5)
    settings = _settings("lifespan-sync-hang")
    app = create_app(settings, {"fake": FakeEngine()}, agent_sync_providers=[_HangProvider()])
    with TestClient(app) as c:
        # health 可达 = lifespan 已完整进入（sync 步限时跳过未阻断启动）
        assert c.get("/api/health", headers=_headers()).status_code == 200
    # #164：断言只反映被 guard 的 sync 步（app.state 记录，成功/超时/异常分支均写）：
    # 限时 0.5s 跳过 → ≈0.5s；30s 挂死回归 → ≈30s ≫ 2.0 必红
    assert app.state.agent_sync_elapsed_s < _MAX_STEP_S


class _HangReconcileEngine(FakeEngine):
    """reconcile 永远挂起：模拟引擎侧核对卡死（驱动 reconcile 步的限时）。"""

    async def reconcile_running(self, task, run, thread) -> dict[str, Any]:
        await asyncio.sleep(30)
        return {"safe": False, "result": None, "detail": "hang"}


def test_reconcile_hang_times_out_crash(monkeypatch):
    """reconcile 挂起 → 启动限时超期崩溃（不僵尸化）。"""
    settings = _settings("lifespan-reconcile-hang")
    with TestClient(create_app(settings, {"hang": FakeEngine(delay=30)})) as c:
        t = _submit(c, "hang reconcile", "hang")
        _wait_running(c, t["task_id"])
    # 阶段 A 关闭 = 杀掉服务；再模拟 kill -9 残留（running 行停在库里）
    _seed_running(settings, t["task_id"], t["runs"][0]["run_id"])

    monkeypatch.setattr(app_main, "RECONCILE_TIMEOUT_S", 0.5)
    app = create_app(_restart_settings(settings), {"hang": _HangReconcileEngine()})
    with pytest.raises(TimeoutError), TestClient(app):
        pass
    # #164：断言只反映被 guard 的 reconcile 步（崩溃前 app.state 记录）：
    # 限时 0.5s 崩 → ≈0.5s；30s 挂死回归下无 TimeoutError，pytest.raises 已红
    assert app.state.reconcile_elapsed_s < _MAX_STEP_S
