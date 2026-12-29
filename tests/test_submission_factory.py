"""#86 验收：SubmissionService 工厂入口 submit_for_issue——issue 上下文 + fail-closed 政策。

覆盖（票面三断言 + 形态锁定）：
- agent_snapshot：工厂入口产出的 Task 带 agent 快照与 engine_profile 回填；
- routing_decision 回填：decision JSON 落到任务行，router 收到工厂引擎交叉校验；
- fail-closed：探针未命中 / 探针抛错 / 缺省探针遇未登记引擎 → EngineNotMountedError，
  绝不创建任务（调用方不可绕过）；
- 身份缺省 = 工厂身份配置（<engine>:captain、writes_authorized=True），
  reviewer/planner 形态显式只读；router 未接线时工厂入口不可用。

纪律：不 import 任何真实引擎模块；探针一律显式注入（缺省探针用例只走
未登记引擎的确定性 KeyError 路径，不依赖本机 CLI 安装态）。
"""
from __future__ import annotations

import os
import shutil
from types import SimpleNamespace
from typing import Any

import pytest

from app.settings import Settings
from app.submission import (
    EngineNotMountedError,
    SubmissionService,
    TaskSubmissionError,
)
from app.task_manager import TaskManager

BASE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "tests", "tmp_workspace", "submission_factory")

_CAPTAIN_ROW: dict[str, Any] = {
    "agent_id": "codex:captain",
    "engine": "codex",
    "engine_profile_id": "default",
    "profile_version": "builtin",
    "profile_hash": "builtin",
    "name": "Codex Captain",
    "invocation_mode": "direct",
    "source_scope": "builtin",
    "metadata": {"role": "captain"},
}

_CAPTAIN_DECISION: dict[str, Any] = {
    "selected_agent_id": "codex:captain",
    "engine": "codex",
    "engine_profile_id": "default",
    "routing_mode": "agent",
    "reason": "显式 agent → codex:captain",
    "alternatives": [],
    "user_explicit_choice": True,
}


class FakeRouter:
    """记录 resolve/agent_row 调用；decision / agent_row_value 按用例注入。"""

    def __init__(self, decision: dict[str, Any], agent_row: dict[str, Any]) -> None:
        self.resolve_args: dict[str, Any] = {}
        self.decision = decision
        self.agent_row_value = agent_row

    async def resolve(
        self,
        *,
        agent_id: str | None = None,
        engine: str | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        self.resolve_args = {"agent_id": agent_id, "engine": engine, "project_id": project_id}
        return self.decision

    async def agent_row(self, agent_id: str | None) -> dict[str, Any] | None:
        if agent_id is None:
            return None
        return self.agent_row_value


class _CountingTM(TaskManager):
    """create_task 调用计数：fail-closed 拒绝路径必须零调用。"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.create_calls = 0

    async def create_task(self, **kwargs: Any) -> dict[str, Any]:
        self.create_calls += 1
        return await super().create_task(**kwargs)


def _settings(name: str) -> Settings:
    d = os.path.join(BASE, name)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(os.path.join(d, "data"))
    return Settings(
        ld_data_dir=os.path.join(d, "data"),
        ld_workspace_dir=os.path.join(d, "workspace"),
        ld_api_token="test-token",
        _env_file=None,
    )


def _probe(value: bool):
    return lambda engine: value


def _boom(engine: str) -> bool:
    raise RuntimeError("probe exploded")


# ============================================================
# 断言①：agent_snapshot 回填
# ============================================================

async def test_86_01_工厂入口产出任务带agent快照() -> None:
    settings = _settings("86_01_")
    fake = FakeRouter(_CAPTAIN_DECISION, _CAPTAIN_ROW)
    tm = _CountingTM(settings.tasks_db_path)
    await tm.open()
    try:
        svc = SubmissionService(tm, fake, settings, engine_probe=_probe(True))
        task, engine = await svc.submit_for_issue(
            issue_id="I-1",
            instruction="implement issue",
            workspace=r"Z:\wt\issue-1",
            sandbox_root=r"Z:\clone",
            engine="codex",
        )
        assert engine == "codex"
        assert task["agent_id"] == "codex:captain"
        # 快照断言：任务行携带冻结的 captain 身份快照 + engine_profile 回填
        # （freeze_snapshot 契约字段：descriptor + hash，不含 metadata）
        assert task["agent_snapshot"]["agent_id"] == "codex:captain"
        assert task["agent_snapshot"]["source_scope"] == "builtin"
        assert task["agent_snapshot"]["invocation_mode"] == "direct"
        assert task["engine_profile_id"] == "default"
        assert task["engine_profile_version"] == "builtin"
        # issue 上下文：任务级 workspace / sandbox_root 原样透传
        assert task["workspace"] == r"Z:\wt\issue-1"
        assert task["sandbox_root"] == r"Z:\clone"
    finally:
        await tm.close()


# ============================================================
# 断言②：routing_decision 回填
# ============================================================

async def test_86_02_工厂入口回填routing_decision() -> None:
    settings = _settings("86_02_")
    fake = FakeRouter(_CAPTAIN_DECISION, _CAPTAIN_ROW)
    tm = _CountingTM(settings.tasks_db_path)
    await tm.open()
    try:
        svc = SubmissionService(tm, fake, settings, engine_probe=_probe(True))
        task, _ = await svc.submit_for_issue(
            issue_id="I-2", instruction="implement", workspace=r"Z:\wt\issue-2",
            engine="codex")
        # decision 断言：路由决策 JSON 回填任务行
        assert task["routing_decision"]["selected_agent_id"] == "codex:captain"
        assert task["routing_decision"]["engine"] == "codex"
        # 工厂引擎交叉校验：router 收到钉死的工厂引擎 + captain 身份
        assert fake.resolve_args["engine"] == "codex"
        assert fake.resolve_args["agent_id"] == "codex:captain"
    finally:
        await tm.close()


# ============================================================
# 断言③：fail-closed engine-mounted 检查（政策在接缝，不可绕过）
# ============================================================

async def test_86_03_探针未命中拒绝建任务() -> None:
    settings = _settings("86_03_")
    fake = FakeRouter(_CAPTAIN_DECISION, _CAPTAIN_ROW)
    tm = _CountingTM(settings.tasks_db_path)
    await tm.open()
    try:
        svc = SubmissionService(tm, fake, settings, engine_probe=_probe(False))
        with pytest.raises(EngineNotMountedError) as exc_info:
            await svc.submit_for_issue(
                issue_id="I-3", instruction="x", workspace=r"Z:\wt", engine="codex")
        assert "I-3" in exc_info.value.detail  # issue 上下文进错误文案（调用方记账用）
        assert tm.create_calls == 0  # 绝不创建任务
        assert fake.resolve_args == {}  # 探针先于路由，拒绝时不触 router
    finally:
        await tm.close()


async def test_86_04_探针抛错视同未挂载() -> None:
    settings = _settings("86_04_")
    fake = FakeRouter(_CAPTAIN_DECISION, _CAPTAIN_ROW)
    tm = _CountingTM(settings.tasks_db_path)
    await tm.open()
    try:
        svc = SubmissionService(tm, fake, settings, engine_probe=_boom)
        with pytest.raises(EngineNotMountedError):
            await svc.submit_for_issue(
                issue_id="I-4", instruction="x", workspace=r"Z:\wt", engine="codex")
        assert tm.create_calls == 0
    finally:
        await tm.close()


async def test_86_05_缺省探针未登记引擎拒绝建任务(real_default_engine_probe) -> None:
    # 缺省探针 = registry 安装探测（未登记引擎 → KeyError → False）。
    # 确定性路径：不依赖本机 CLI 安装态。
    # #87：探针政策单点化于接缝后，conftest 恒 True patch 只覆盖「未注入」
    # 缺省路径的测试环境基线；本用例显式注入真实 registry 探针（与缺省
    # 同一函数），政策断言不受环境基线影响。
    settings = _settings("86_05_")
    fake = FakeRouter(_CAPTAIN_DECISION, _CAPTAIN_ROW)
    tm = _CountingTM(settings.tasks_db_path)
    await tm.open()
    try:
        svc = SubmissionService(tm, fake, settings,
                                engine_probe=real_default_engine_probe(settings))
        with pytest.raises(EngineNotMountedError):
            await svc.submit_for_issue(
                issue_id="I-5", instruction="x", workspace=r"Z:\wt",
                engine="no-such-engine")
        assert tm.create_calls == 0
    finally:
        await tm.close()


async def test_86_06_engine未挂载异常是提交异常子类() -> None:
    # 兼容性锁：既有按 TaskSubmissionError 捕获的调用方语义不变
    assert issubclass(EngineNotMountedError, TaskSubmissionError)


# ============================================================
# 身份缺省与调用形态（#87 迁移的契约面）
# ============================================================

async def test_86_07_身份缺省工厂captain且可写() -> None:
    settings = _settings("86_07_")
    fake = FakeRouter(_CAPTAIN_DECISION, _CAPTAIN_ROW)
    tm = _CountingTM(settings.tasks_db_path)
    await tm.open()
    try:
        svc = SubmissionService(tm, fake, settings, engine_probe=_probe(True))
        task, _ = await svc.submit_for_issue(
            issue_id="I-7", instruction="x", workspace=r"Z:\wt",
            parent_task_id="T-parent", engine="codex")
        # captain/重试形态缺省：身份 = <engine>:captain，可写
        assert fake.resolve_args["agent_id"] == "codex:captain"
        assert task["writes_authorized"] is True
        assert task["parent_task_id"] == "T-parent"
    finally:
        await tm.close()


async def test_86_08_reviewer形态显式只读() -> None:
    settings = _settings("86_08_")
    reviewer_row = {**_CAPTAIN_ROW, "agent_id": "codex:reviewer",
                    "name": "Codex Reviewer", "metadata": {"role": "reviewer"}}
    decision = {**_CAPTAIN_DECISION, "selected_agent_id": "codex:reviewer"}
    fake = FakeRouter(decision, reviewer_row)
    tm = _CountingTM(settings.tasks_db_path)
    await tm.open()
    try:
        svc = SubmissionService(tm, fake, settings, engine_probe=_probe(True))
        task, _ = await svc.submit_for_issue(
            issue_id="I-8", instruction="review", workspace=r"Z:\wt",
            engine="codex", agent_id="codex:reviewer", writes_authorized=False)
        assert fake.resolve_args["agent_id"] == "codex:reviewer"
        assert task["writes_authorized"] is False
        assert task["agent_snapshot"]["agent_id"] == "codex:reviewer"
        assert task["agent_snapshot"]["name"] == "Codex Reviewer"
    finally:
        await tm.close()


async def test_86_09_router未接线工厂入口不可用() -> None:
    settings = _settings("86_09_")
    tm = _CountingTM(settings.tasks_db_path)
    await tm.open()
    try:
        svc = SubmissionService(tm, None, settings, engine_probe=_probe(True))
        with pytest.raises(TaskSubmissionError) as exc_info:
            await svc.submit_for_issue(
                issue_id="I-9", instruction="x", workspace=r"Z:\wt", engine="codex")
        assert "工厂入口不可用" in exc_info.value.detail
        assert tm.create_calls == 0
    finally:
        await tm.close()


async def test_86_10_引擎缺省跟随工厂配置(monkeypatch) -> None:
    # 无显式 engine → resolve_factory_engine 跟随 LD_FACTORY_ENGINE（catalog 单一来源）
    settings = _settings("86_10_")
    fake = FakeRouter(_CAPTAIN_DECISION, _CAPTAIN_ROW)
    tm = _CountingTM(settings.tasks_db_path)
    await tm.open()
    seen: list[str] = []
    monkeypatch.setattr(
        "app.agents.catalog.get_settings",
        lambda: SimpleNamespace(ld_factory_engine="opencode"))

    def _record(engine: str) -> bool:
        seen.append(engine)
        return True

    try:
        svc = SubmissionService(tm, fake, settings, engine_probe=_record)
        await svc.submit_for_issue(
            issue_id="I-10", instruction="x", workspace=r"Z:\wt")
        assert seen == ["opencode"]  # 探针与身份都钉在工厂配置引擎上
        assert fake.resolve_args["agent_id"] == "opencode:captain"
        assert fake.resolve_args["engine"] == "opencode"
    finally:
        await tm.close()


async def test_86_11_路由错误透传工厂入口() -> None:
    # RoutingError（如 captain 身份未播种/引擎不符）原样上抛，由调用方记账
    from app.agents.router import RoutingError

    settings = _settings("86_11_")

    class _RoutingErrorRouter(FakeRouter):
        async def resolve(self, **kwargs: Any) -> dict[str, Any]:
            self.resolve_args = kwargs
            raise RoutingError("agent 不可用", ["codex:captain"])

    fake = _RoutingErrorRouter(_CAPTAIN_DECISION, _CAPTAIN_ROW)
    tm = _CountingTM(settings.tasks_db_path)
    await tm.open()
    try:
        svc = SubmissionService(tm, fake, settings, engine_probe=_probe(True))
        with pytest.raises(RoutingError):
            await svc.submit_for_issue(
                issue_id="I-11", instruction="x", workspace=r"Z:\wt", engine="codex")
        assert tm.create_calls == 0
    finally:
        await tm.close()
