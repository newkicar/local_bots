"""#87 测试helper：提交接缝 + 回声路由器（工厂侧测试共用注入点）。

工厂侧测试给 FactoryScheduler / IntakeService / EngineTriage 注入提交接缝的
唯一入口：make_submission(tm) 返回已接 EchoRouter 的 SubmissionService——
任意 <engine>:<role> agent_id → 真实 catalog builtin 描述符
（build_*_descriptor 同源，快照字段与生产一致）+ router 同形 decision；
探针缺省恒 True（CI 不装引擎；fail-closed 语义由显式注入不可用探针的
用例验证，见 test_factory_engine / test_submission_factory）。

纪律：不 import 任何真实引擎模块；临时 workspace 落 tests/tmp_workspace/
（禁 tmp_path / tempfile.mkdtemp，WinError 5）。
"""
from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from app.agents.catalog import (
    build_captain_descriptor,
    build_planner_descriptor,
    build_reviewer_descriptor,
    build_triage_descriptor,
)
from app.agents.router import RoutingError
from app.settings import Settings
from app.submission import SubmissionService
from app.task_manager import TaskManager

#: 角色 → builtin 描述符构造器（catalog 单一来源；campaign tester 等
#: 非工厂入口角色不在其列——#87 迁移面只有 captain/reviewer/planner/triage）
_BUILDERS = {
    "captain": build_captain_descriptor,
    "reviewer": build_reviewer_descriptor,
    "planner": build_planner_descriptor,
    "triage": build_triage_descriptor,
}


def descriptor_for(agent_id: str) -> dict[str, Any] | None:
    """<engine>:<role> → builtin 描述符；未知角色 / 畸形 ID → None。"""
    engine, _, role = agent_id.rpartition(":")
    builder = _BUILDERS.get(role)
    if not engine or builder is None:
        return None
    return builder(engine)


def _probe_always(engine: str) -> bool:
    """缺省探针：恒视为已挂载（不依赖宿主机安装态）。"""
    return True


class EchoRouter:
    """回声路由器：agent_id → 描述符 + router 同形 decision（记录入参供断言）。

    校验语义对齐 AgentRouter 显式 agent 路径的关键两条：存在性（未知角色
    → RoutingError）与引擎交叉校验（seam 钉死工厂引擎，不符 → RoutingError）；
    目录信任门 / available_engines 挂载门不在回声范围（挂载门由接缝探针
    fail-closed 覆盖，信任门属 router 自身测试面）。
    """

    def __init__(self) -> None:
        self.resolve_args: list[dict[str, Any]] = []

    async def resolve(
        self,
        *,
        agent_id: str | None = None,
        engine: str | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        self.resolve_args.append(
            {"agent_id": agent_id, "engine": engine, "project_id": project_id})
        if agent_id is None:
            raise RoutingError(
                "echo 路由要求显式 agent_id（工厂入口必带身份）")
        row = descriptor_for(agent_id)
        if row is None:
            raise RoutingError(f"agent not found: {agent_id}")
        if engine is not None and engine != row["engine"]:
            raise RoutingError(
                f"agent {agent_id} 属于 {row['engine']!r} 引擎，"
                f"与请求 engine={engine!r} 不匹配")
        return {
            "selected_agent_id": agent_id,
            "engine": row["engine"],
            "engine_profile_id": row["engine_profile_id"],
            "routing_mode": "explicit",
            "reason": f"显式 agent → {agent_id}",
            "alternatives": [],
            "user_explicit_choice": True,
        }

    async def agent_row(self, agent_id: str | None) -> dict[str, Any] | None:
        if agent_id is None:
            return None
        return descriptor_for(agent_id)


def make_submission(tm: TaskManager, *,
                    engine_probe: Any = None,
                    router: Any = None) -> SubmissionService:
    """构造测试用 SubmissionService（探针缺省恒 True；workspace 兜底落 scratch）。

    settings 指向 tests/tmp_workspace/factory_seam/<uuid>/（不预创建——接缝
    的缺省 workspace 分配自带 mkdir(parents=True)；探针已注入时 data 目录
    不触盘）。需要断言路由入参的用例自持 EchoRouter 经 router= 传入。
    """
    if router is None:
        router = EchoRouter()
    base = (Path(__file__).resolve().parent / "tmp_workspace"
            / "factory_seam" / uuid.uuid4().hex[:8])
    settings = Settings(
        ld_data_dir=str(base / "data"),
        ld_workspace_dir=str(base / "workspace"),
        ld_api_token="test-token",
        _env_file=None,
    )
    return SubmissionService(
        tm, router, settings,
        engine_probe=engine_probe if engine_probe is not None else _probe_always,
    )
