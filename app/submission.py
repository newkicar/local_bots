"""架构评审 B1：Task 提交序列收拢为唯一接缝——main/secretary 双调用方共用。

统一提交序列：router.resolve → agent 快照 → create_task → 默认 workspace 分配
→ routing_decision 回填。返回 (task 行, 生效引擎)。

Q4 修订：main HTTP 面保持 workspace 透传（test_submit_fields_roundtrip 锁定），
isdir 护栏留在 secretary LLM 工具包装层，本模块不做存在性校验。
engine 显式指定时归一（strip + lower）后传 router；省略时不传，由 router 缺省引擎兜底。
router=None 降级路径（B1 修订 2，恢复旧 secretary 契约）：仅允许纯引擎提交
（无 agent/project/decision 回填）；显式 agent_id/project_id 抛 TaskSubmissionError。

#86 工厂入口（submit_for_issue）：携带 issue 上下文的提交缝——身份缺省取
工厂身份配置（resolve_factory_engine → <engine>:captain），writes_authorized
缺省 True（captain/重试形态；reviewer/planner 显式传 False/agent_id）。
fail-closed engine-mounted 检查（scheduler 现行政策）移入本接缝：探针未命中
或抛错 → EngineNotMountedError，绝不建任务，外部调用方不可绕过。

#87 单一来源收编：scheduler 的重复探针层（_default_engine_probe/_engine_mounted）
已删除，工厂调用方（scheduler/intake/triage）一律经本接缝提交；派发前的
「引擎是否挂载」只读查询经 engine_mounted() 暴露（与接缝内部同一探针政策，
不新增第二来源）。submit_for_issue 的 workspace 放宽为 str | None（triage
无项目上下文时沿用 _submit_routed 既有缺省 workspace 分配，语义不变）。
"""
from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from app.adapters.registry import (
    DEFAULT_ENGINE_SPECS,
    EngineContext,
    EngineRegistry,
)
from app.agents.catalog import captain_agent_id, resolve_factory_engine
from app.agents.router import AgentRouter, freeze_snapshot
from app.settings import Settings
from app.task_manager import TaskManager


class TaskSubmissionError(Exception):
    """提交序列内部失败（create_task 等）：detail 直接给调用方呈现。"""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class EngineNotMountedError(TaskSubmissionError):
    """#86 fail-closed：工厂引擎未挂载（探针未命中或探测抛错）。

    继承 TaskSubmissionError——既有按基类捕获的调用方语义不变；
    工厂调用方（#87 迁移后的 scheduler）按本类型区分「引擎缺席」与
    「任务创建失败」，分别记账（dispatch_refused / 其他事件）。
    """


def _registry_engine_probe(settings: Settings) -> Callable[[str], bool]:
    """#86 fail-closed 缺省探针：registry 安装探测（与 scheduler 同政策）。

    未登记引擎名 / 探测抛错 → 视同未挂载（fail-closed，绝不向上抛）。
    单 SubmissionService 实例共享一个 EngineRegistry（探测结果单启动周期
    缓存）。#87 调用点迁移后 scheduler 的同形探针收编于此（单一来源）。
    """
    registry = EngineRegistry(DEFAULT_ENGINE_SPECS)
    ctx = EngineContext(
        codex_cli=settings.ld_codex_cli,
        checkpoints_db=settings.checkpoints_db_path,
        codex_home_root=settings.ld_data_dir / "codex-home",
    )

    def probe(engine: str) -> bool:
        try:
            return registry.probe(engine.strip().lower(), ctx)
        except Exception:  # noqa: BLE001 — KeyError（未登记）等 → 视同未挂载
            return False

    return probe


class SubmissionService:
    """Task 提交唯一接缝：引擎路由 → 快照 → 入库 → 默认 workspace → decision 回填。"""

    def __init__(
        self,
        tm: TaskManager,
        router: AgentRouter | None,
        settings: Settings,
        *,
        default_engine: str = "jarvis",
        cli_metadata: dict[str, str] | None = None,
        engine_probe: Callable[[str], bool] | None = None,
    ) -> None:
        self._tm = tm
        self._router = router
        self._settings = settings
        self._default_engine = default_engine
        # #22: CLI 钉选元数据持有者（lifespan 校验通过后由 main 填充; None = 不记录）。
        # 保留调用方传入 dict 的身份，使 lifespan 的填充对后续 submit 可见
        self._cli_metadata = cli_metadata if cli_metadata is not None else {}
        # #86: 工厂入口 fail-closed 探针缝（可注入；缺省 = registry 安装探测）
        self._engine_probe = engine_probe or _registry_engine_probe(settings)

    def _engine_mounted(self, eng: str) -> bool:
        """#86 派发前置检查（scheduler 现行政策移入接缝）：探针未命中/抛错 → False。"""
        try:
            return bool(self._engine_probe(eng))
        except Exception:  # noqa: BLE001 — 探测抛错 fail-closed（宁拒不建，不可派发不存在的引擎）
            return False

    def engine_mounted(self, eng: str) -> bool:
        """#87 只读查询：引擎是否挂载（公开缝，供调度器认领前预检复用）。

        与 submit_for_issue 内部 fail-closed 检查同一探针、同一政策——
        认领前预检只是把拒绝提前到认领/worktree 之前（issue 滞留原状态），
        不引入第二探针来源。
        """
        return self._engine_mounted(eng)

    async def submit(
        self,
        instruction: str,
        *,
        engine: str | None = None,
        workspace: str | None = None,
        parent_task_id: str | None = None,
        writes_authorized: bool = False,
        agent_id: str | None = None,
        project_id: str | None = None,
    ) -> tuple[dict[str, Any], str]:
        """提交一个 Task；RoutingError 原样透传（HTTP 422 / 工具 JSON 错误由调用方决定）。"""
        eng = (engine or self._default_engine).strip().lower()
        if self._router is None:
            # 降级路径：router 未接线时 agent/project 维度整体不可用，仅纯引擎提交
            if agent_id is not None or project_id is not None:
                raise TaskSubmissionError(
                    "agent 路由未接线（router 未接线），拒绝显式 agent/project 提交"
                )
            return await self._submit_plain(
                instruction,
                eng,
                workspace,
                parent_task_id,
                writes_authorized,
            )
        # 显式指定 → 归一后交叉校验；省略 → 不传，router 应用其缺省引擎
        cross_check = eng if engine is not None else None
        return await self._submit_routed(
            instruction,
            engine=eng,
            workspace=workspace,
            parent_task_id=parent_task_id,
            writes_authorized=writes_authorized,
            agent_id=agent_id,
            project_id=project_id,
            cross_check_engine=cross_check,
        )

    async def submit_for_issue(
        self,
        *,
        issue_id: str,
        instruction: str,
        workspace: str | None,
        sandbox_root: str | None = None,
        parent_task_id: str | None = None,
        engine: str | None = None,
        agent_id: str | None = None,
        writes_authorized: bool = True,
    ) -> tuple[dict[str, Any], str]:
        """#86 工厂入口：携带 issue 上下文的 Task 提交（scheduler 派发/评审/重试共用形态）。

        - 身份缺省取工厂身份配置：engine=resolve_factory_engine(engine)、
          agent_id=<engine>:captain；writes_authorized 缺省 True（captain/重试
          形态）——reviewer/planner/triage 调用时显式传 agent_id 与
          writes_authorized=False；
        - fail-closed 政策（不可绕过）：引擎探针未命中/抛错 → EngineNotMountedError，
          绝不创建任务；调用方按类型记账（如 dispatch_refused）；
        - 复用既有 submit 序列：router.resolve（引擎交叉校验钉死工厂引擎）→
          agent 快照 → create_task（含 sandbox_root 透传）→ routing_decision 回填。

        router 未接线时工厂入口不可用（快照与 decision 回填是本入口的存在意义），
        抛 TaskSubmissionError；RoutingError 原样透传由调用方记账。

        #87：workspace 放宽为 str | None——triage 无项目上下文（项目行缺失）时
        沿用 _submit_routed 既有缺省分配（ld_workspace_dir/<task_id>），与
        submit() 的 None 语义一致；#86 既有调用方全部传实际路径，行为不变。
        """
        if self._router is None:
            raise TaskSubmissionError(
                "agent 路由未接线（router 未接线），工厂入口不可用"
            )
        eng = resolve_factory_engine(engine)
        if not self._engine_mounted(eng):
            raise EngineNotMountedError(
                f"issue {issue_id}: engine {eng} 未挂载"
                "（探测未命中或探测抛错，拒绝创建任务）"
            )
        return await self._submit_routed(
            instruction,
            engine=eng,
            workspace=workspace,
            parent_task_id=parent_task_id,
            writes_authorized=writes_authorized,
            agent_id=agent_id or captain_agent_id(eng),
            project_id=None,
            cross_check_engine=eng,
            sandbox_root=sandbox_root,
        )

    async def _submit_routed(
        self,
        instruction: str,
        *,
        engine: str,
        workspace: str | None,
        parent_task_id: str | None,
        writes_authorized: bool,
        agent_id: str | None,
        project_id: str | None,
        cross_check_engine: str | None,
        sandbox_root: str | None = None,
    ) -> tuple[dict[str, Any], str]:
        """router 已接线的提交序列（submit 与 submit_for_issue 共用）。"""
        decision = await self._router.resolve(
            agent_id=agent_id, engine=cross_check_engine, project_id=project_id)
        selected = decision["selected_agent_id"]
        agent_row = await self._router.agent_row(selected) if selected else None
        task_project_id = (
            project_id or ((agent_row.get("metadata") or {}).get("project_id") if agent_row else None)
        )
        try:
            task = await self._tm.create_task(
                instruction=instruction,
                engine=decision["engine"] or engine,
                workspace=workspace,
                sandbox_root=sandbox_root,
                parent_task_id=parent_task_id,
                writes_authorized=writes_authorized,
                agent_id=selected,
                project_id=task_project_id,
                engine_profile_id=decision["engine_profile_id"],
                engine_profile_version=agent_row.get("profile_version") if agent_row else None,
                engine_profile_hash=agent_row.get("profile_hash") if agent_row else None,
                agent_snapshot=freeze_snapshot(agent_row) if agent_row else None,
                cli_path=self._cli_metadata.get("cli_path"),
                cli_version=self._cli_metadata.get("cli_version"),
            )
        except Exception as exc:
            raise TaskSubmissionError(f"任务创建失败: {exc}") from exc
        if task["workspace"] is None:
            ws = self._settings.ld_workspace_dir / task["task_id"]
            ws.mkdir(parents=True, exist_ok=True)
            await self._tm.set_task_workspace(task["task_id"], str(ws))
        await self._tm.transition_task(
            task["task_id"], "queued", from_states={"queued"},
            routing_decision_json=json.dumps(decision, ensure_ascii=False),
        )
        task = await self._tm.get_task(task["task_id"])
        assert task is not None
        return task, task["engine"]

    async def _submit_plain(
        self,
        instruction: str,
        eng: str,
        workspace: str | None,
        parent_task_id: str | None,
        writes_authorized: bool,
    ) -> tuple[dict[str, Any], str]:
        """router=None 降级路径：纯引擎提交，无 agent 快照与 decision 回填。"""
        try:
            task = await self._tm.create_task(
                instruction=instruction,
                engine=eng,
                workspace=workspace,
                parent_task_id=parent_task_id,
                writes_authorized=writes_authorized,
                cli_path=self._cli_metadata.get("cli_path"),
                cli_version=self._cli_metadata.get("cli_version"),
            )
        except Exception as exc:
            raise TaskSubmissionError(f"任务创建失败: {exc}") from exc
        if task["workspace"] is None:
            ws = self._settings.ld_workspace_dir / task["task_id"]
            ws.mkdir(parents=True, exist_ok=True)
            await self._tm.set_task_workspace(task["task_id"], str(ws))
        task = await self._tm.get_task(task["task_id"])
        assert task is not None
        return task, task["engine"]