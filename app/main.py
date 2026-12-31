"""Local Dots V1.0 服务入口（FastAPI，仅监听 127.0.0.1）。

票 01 骨架：Bearer Token 认证 + 任务 API + SSE 状态推送。
票 02 起挂载 codex 真实引擎（默认 sandbox read-only + 粗粒度黑名单兜底）；票 05 挂载 jarvis（缺省引擎，ADR-0001）。
票 07 挂载 web/ 原生 Web UI（StaticFiles 于 /，API 鉴权不变）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from app.adapters.base import EngineAdapter
from app.adapters.codex_mcp import McpTiering, parse_required_servers
from app.adapters.registry import (
    KIND_CLI,
    EngineContext,
    EngineRegistry,
    resolve_default_engine,
)
from app.agents.catalog import (
    AgentCatalog,
    InvalidAgentTransition,
    ensure_captain_identity,
    ensure_planner_identity,
    ensure_reviewer_identity,
    ensure_triage_identity,
    resolve_factory_engine,
)
from app.agents.discovery import DiscoveryProvider
from app.agents.project_trust import ProjectTrustService
from app.agents.router import AgentRouter, RoutingError
from app.agents.sync import VALID_SYNC_SCOPES, AgentSyncOrchestrator
from app.approval import ApprovalGate
from app.auto_approve import MODES, AutoApprover
from app.cli_validator import CliValidationError, validate_cli
from app.conversations import ConversationStore
from app.dispatcher import Dispatcher
from app.factory.dashboard import FactoryDashboard
from app.factory.dependency import DependencyGate
from app.factory.external_agents import (
    EXTERNAL_AGENT_REPO_ID_MAX,
    EXTERNAL_AGENT_SESSION_ID_MAX,
    EXTERNAL_AGENT_SOURCES,
    EXTERNAL_AGENT_STATUSES,
    EXTERNAL_AGENT_TEXT_MAX,
    ExternalAgentReportError,
    ExternalAgentService,
)
from app.factory.gateway_probe import GatewayProbe
from app.factory.github import GhError, GitHubGateway, SubprocessGhRunner
from app.factory.intake import IntakeService
from app.factory.integration_breaker import IntegrationBreaker
from app.factory.janitor import Janitor
from app.factory.merge_controller import MergeController
from app.factory.rebase import RebaseController
from app.factory.recovery import RecoveryOrchestrator
from app.factory.repo_config import (
    RepoConfigService,
    RepoConflictError,
    RepoValidationError,
)
from app.factory.reporting import FactoryReporter
from app.factory.routing import BlockedIssueRouter
from app.factory.scheduler import (
    FactoryScheduler,
    SchedulerError,
)
from app.factory.store import FactoryStore
from app.factory.testing.campaign import CampaignError, CampaignOrchestrator
from app.factory.testing.identities import (
    ensure_coordinator_identity,
    ensure_tester_identities,
)
from app.factory.triage import EngineTriage
from app.factory.unblock import (
    UnblockConflictError,
    UnblockService,
)
from app.factory.worktrees import (
    GitRunner,
    SubprocessGitRunner,
    WorktreeManager,
)
from app.followup import handle_task_event
from app.memory import MemoryStore
from app.permissions import Blacklist, coarse_task_policy
from app.reconcile import reconcile_on_startup
from app.secretary import Secretary
from app.settings import Settings, get_settings
from app.submission import SubmissionService, TaskSubmissionError
from app.task_manager import InvalidTransition, ResultApplier, TaskManager
from app.vocabulary import vocabulary_manifest

logger = logging.getLogger(__name__)

# 启动步限时（防僵尸）：reconcile 超期→崩溃（DB 状态可重入）；agent sync 超期→跳过
RECONCILE_TIMEOUT_S: float = 120.0
AGENT_SYNC_TIMEOUT_S: float = 60.0
JANITOR_STARTUP_SCAN_TIMEOUT_S: float = 30.0
FACTORY_RECONCILE_TIMEOUT_S: float = 30.0

# #51：/api/engines CLI 版本 best-effort 读取——限时护栏 + 版本号正则
# （与 app.cli_validator._VERSION_RE 同口径；读不到 → null，绝不阻断请求）
CLI_VERSION_PROBE_TIMEOUT_S: float = 10.0
_CLI_VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:[-+][\w.]+)?")

class SSEHub:
    """把 TaskManager 通知事件广播给所有 SSE 订阅者（只推状态迁移，不逐字流式）。"""

    def __init__(self) -> None:
        self._subs: set[asyncio.Queue] = set()

    async def publish(self, event: dict[str, Any]) -> None:
        for q in list(self._subs):
            q.put_nowait(event)

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)


class SubmitTask(BaseModel):
    instruction: str
    engine: str | None = None
    workspace: str | None = None
    parent_task_id: str | None = None
    writes_authorized: bool = False
    agent_id: str | None = None
    project_id: str | None = None


class FollowupRequest(BaseModel):
    instruction: str


class RejectApproval(BaseModel):
    reason: str


class ApprovalModeRequest(BaseModel):
    mode: str


class ChatRequest(BaseModel):
    message: str
    history: list[dict[str, str]] = []
    conversation_id: str | None = None


class CreateConversationRequest(BaseModel):
    title: str | None = None
    messages: list[dict[str, str]] = []


class FactoryBreakerClear(BaseModel):
    repo_id: str


class FactoryRequiredChecks(BaseModel):
    repo_id: str
    pre_merge: list[str | dict[str, Any]] | None = None
    post_merge: list[str | dict[str, Any]] | None = None


class FactoryIntakeRequest(BaseModel):
    repo_id: str
    description: str
    conversation_id: str | None = None  # 票 22：可选来源对话（回推绑定）


async def janitor_cycle(janitor, store, repo_id: str) -> dict[str, Any]:
    """T21 janitor 周期循环单仓处理：按仓库 auto_clean flag 选实删或 dry-run。

    auto_clean=True -> clean(confirm=True, delete_branches=True)
    （9 项门禁原样保留，只删 clean-eligible）；否则 -> scan() dry-run。
    auto_clean 缺省 False（fail-closed）；启动扫描不经本函数，恒 dry-run。
    """
    flags = await store.get_feature_flags(repo_id)
    if flags.get("auto_clean") is True:
        report = await janitor.clean(repo_id, confirm=True,
                                     delete_branches=True)
        report["mode"] = "auto-clean"
    else:
        report = await janitor.scan(repo_id)
        report["mode"] = "dry-run"
    # #70 战役清理同周期跟进（campaign-done 门；与 auto_clean 同档实删/dry-run）
    report["campaigns"] = await janitor.clean_campaigns(
        repo_id, confirm=flags.get("auto_clean") is True,
        delete_branches=flags.get("auto_clean") is True)
    return report


class FactoryJanitorRequest(BaseModel):
    repo_id: str
    confirm: bool = False
    delete_branches: bool = False


class FactoryUnblockRequest(BaseModel):
    # 票 16：解除理由（必填，空 -> 400）；redispatch 时随解除走既有重试链
    reason: str = ""
    redispatch: bool = False


class FactoryRepoRegister(BaseModel):
    # #68：仓库接入（repo 全名必填；base_branch 留空 -> gh api 探测默认分支）
    repo: str
    base_branch: str | None = None


class FactoryRepoToggle(BaseModel):
    # #68：工厂跟进开关。关闭处置：A 只停新 / B 停新+暂停在飞（默认）/
    # C = B + 取消在飞任务（cancel_tasks 亦可在 A/B 下勾选全停）。
    # repo_id 走请求体（仓库全名含斜杠，不做路径段——同 breaker/clear 约定）
    repo_id: str
    enabled: bool
    disposition: str = "B"
    cancel_tasks: bool = False


class AgentSyncRequest(BaseModel):
    scope: str = "user"


class FactoryCampaignCreate(BaseModel):
    # #70：手动触发测试战役（repo_id 走请求体——仓库全名含斜杠约定）
    repo_id: str
    target_sha: str
    mode: str | None = None


class FactoryTestingConfigPatch(BaseModel):
    # #70：每仓库测试配置补丁（键校验在 store.set_testing_config）
    repo_id: str
    patch: dict[str, Any]


class FactoryRepoAutonomy(BaseModel):
    # #71：每仓库自治档位与并行度（None = 移除键回落全局默认；校验在
    # store.set_autonomy_config——非法档位 ValueError / 并行度 TypeError）
    repo_id: str
    tier: str | None = None
    max_parallel: int | None = None


class FactoryExternalAgentReport(BaseModel):
    """#170 外部代理上报体（POST /api/factory/external-agents/report）。

    严格校验纪律（Issue #170）：
    - extra="forbid"：未知字段一律拒绝（422）——token 塞 body 等形态同拒；
      token 传输纪律为 Authorization 头（文档示例一律不用 ?token= 形态）；
    - source/status 经 Literal 动态引用服务层常量（app/factory/
      external_agents.py 同源，防手抄漂移；漂移有专测钉住）；
    - StrictStr/StrictInt：bool 冒充 int、数字冒充 str 一律拒绝（不
      coercion）；session_id 非空幂等键（min_length + 非空白 pattern）；
    - 长度上限引用服务层常量（同源）；started_at 为客户端自报 ISO-8601
      字符串（可解析性由服务层校验，原样留存——服务端不以客户端时钟
      改判心跳，last_heartbeat_at 权威值在服务端）。
    """

    model_config = ConfigDict(extra="forbid")

    session_id: StrictStr = Field(min_length=1,
                                  max_length=EXTERNAL_AGENT_SESSION_ID_MAX,
                                  pattern=r"\S")
    source: Literal[EXTERNAL_AGENT_SOURCES]
    status: Literal[EXTERNAL_AGENT_STATUSES]
    name: StrictStr | None = Field(None, max_length=EXTERNAL_AGENT_TEXT_MAX)
    role: StrictStr | None = Field(None, max_length=EXTERNAL_AGENT_TEXT_MAX)
    repo_id: StrictStr | None = Field(None,
                                      max_length=EXTERNAL_AGENT_REPO_ID_MAX)
    issue_number: StrictInt | None = Field(None, gt=0)
    pr_number: StrictInt | None = Field(None, gt=0)
    current_action: StrictStr | None = Field(None,
                                             max_length=EXTERNAL_AGENT_TEXT_MAX)
    started_at: StrictStr | None = None


def _default_engines(ctx: EngineContext,
                     registry: EngineRegistry | None = None) -> dict[str, EngineAdapter]:
    """#47: 经引擎注册表探测驱动装配——装了 → 注册；没装 → warning、不注册（不抛）。

    #82: 探测输入改为外部构建的 EngineContext（create_app 单一来源，与
    /api/engines 探测共用，消除双处构建漂移）；探测结果在单次启动周期内
    缓存。测试经 engines 参数注入假引擎，或经 registry 注入自定义规格表 /
    探测缝（which / find_spec）。
    """
    reg = registry if registry is not None else EngineRegistry()
    return reg.assemble(ctx)


def create_app(  # noqa: C901  路由注册聚合体（实测 174>10；#82 已移出 status 聚合，余路由体拆分不归本单）
    settings: Settings | None = None,
    engines: dict[str, EngineAdapter] | None = None,
    engine_registry: EngineRegistry | None = None,
    secretary: Secretary | None = None,
    secretary_factory: Callable[[TaskManager, Dispatcher, Settings], Secretary] | None = None,
    agent_sync_providers: list[DiscoveryProvider] | None = None,
    factory_gateway: GitHubGateway | None = None,
    factory_git_runner: GitRunner | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    # #175 弱点 2：LD_API_TOKEN 空/纯空白 → 拒绝启动（fail-closed）。此前空 token
    # 让共享 _auth 静默放行所有无凭证请求（#170 审查实测 200 + 落库）；校验置于
    # create_app 最前（早于建库/建目录等副作用），uvicorn app.main:app 导入期即失败。
    if not settings.ld_api_token.strip():
        raise RuntimeError(
            "LD_API_TOKEN 为空或纯空白：拒绝启动（#175 fail-closed）。"
            "请在 .env 配置非空 LD_API_TOKEN 后重启。")
    settings.ld_data_dir.mkdir(parents=True, exist_ok=True)
    settings.ld_workspace_dir.mkdir(parents=True, exist_ok=True)
    # 粗粒度黑名单文件缺省初始化（[]）；运行期追加即时生效（permissions.Blacklist 每次重读）
    bl_path = settings.blacklist_path
    bl_path.parent.mkdir(parents=True, exist_ok=True)
    if not bl_path.exists():
        bl_path.write_text("[]", encoding="utf-8")

    hub = SSEHub()
    conv_store = ConversationStore(settings.conversations_db_path)

    async def _notify(event: dict[str, Any]) -> None:
        """票 14：任务状态事件 → SSE 广播 + 对话跟进报告（确定性闭环）。

        票 19：终态事件转发工厂调度器（非终态早退、无锁、无递归；
        嵌套 create_task 仅产生 queued 事件即终止）。
        票 20：终态事件转发 intake 服务（planner 任务 → 应用规划 / fail-closed）。
        #70：终态事件转发测试战役编排器（tester 任务 → run 收集 / 战役收尾）。
        """
        await hub.publish(event)
        await handle_task_event(event, tm, conv_store, hub)
        await scheduler.on_task_state(event)
        await intake.on_task_state(event)
        try:
            await testing.on_task_state(event)
        except Exception:
            logger.exception("#70 战役 run 终态路由失败（不阻断任务回调链）")

    tm = TaskManager(settings.tasks_db_path, notify=_notify)
    # #83：结果应用器——GET completed→reported 兜底的显式路径（主路径仍 followup）
    applier = ResultApplier(tm)
    catalog = AgentCatalog(settings.tasks_db_path,
                           auto_enable_user_profiles=settings.ld_agent_auto_enable_user_profiles,
                           auto_enable_project_profiles=settings.ld_agent_auto_enable_project_profiles)
    memory = MemoryStore(settings.memory_path)
    bl = Blacklist(settings.blacklist_path)
    factory_store = FactoryStore(settings.factory_db_path)
    # #20：MCP 依赖分级（required 名单来自 settings；空 = 全 optional ≈ 现状降级）
    mcp_tiering = McpTiering(parse_required_servers(settings.ld_mcp_required_servers))
    # #47：探测驱动装配——装了 → 注册；没装 → warning、不注册（全链路不抛错）
    # #51：registry 实例对 /api/engines 可见（与装配同一实例 → 共享探测缓存）
    reg = engine_registry if engine_registry is not None else EngineRegistry()
    # #82: EngineContext 单一来源——同一 Settings 构建一次，引擎装配与
    # /api/engines 探测共用（此前装配与路由各构建一次，存在漂移隐患）
    engine_ctx = EngineContext(
        codex_cli=settings.ld_codex_cli,
        checkpoints_db=settings.checkpoints_db_path,
        codex_home_root=settings.ld_data_dir / "codex-home",
        mcp_tiering=mcp_tiering,
    )
    resolved_engines = (
        _default_engines(engine_ctx, reg)
        if engines is None else engines
    )
    # #47：缺省路由兜底——缺省引擎（LD_DEFAULT_ENGINE，缺省 jarvis）未挂载时
    # 回退到优先级最高的已安装引擎；router / submission / secretary 消费同一结果
    default_engine = resolve_default_engine(settings.ld_default_engine, resolved_engines)
    trust = ProjectTrustService(catalog, trust_required=settings.ld_project_trust_required)
    router = AgentRouter(catalog, trust, available_engines=set(resolved_engines),
                         routing_mode=settings.ld_agent_routing_mode,
                         catalog_enabled=settings.ld_agent_catalog_enabled,
                         default_engine=default_engine)
    # #47：#22 校验由 fail-fast 降级为信息性元数据——仅当 codex 引擎实际注册
    # （已安装）才读版本元数据；读取失败只 warning，不阻断启动。
    # import / create_app 永不抛（CI 无 codex CLI 的环境也能安全 import 本模块）。
    # cli_metadata 为可变持有者：lifespan 校验通过后填充 cli_path/cli_version，
    # SubmissionService 引用同一 dict，submit 时即可写入任务元数据
    cli_metadata: dict[str, str] = {}
    cli_validation_required = engines is None and "codex" in resolved_engines
    submission = SubmissionService(
        tm, router, settings,
        default_engine=default_engine,
        cli_metadata=cli_metadata,
    )
    dispatcher = Dispatcher(
        tm,
        resolved_engines,
        max_concurrent=settings.ld_max_concurrent_runs,
        policy=coarse_task_policy(bl),
    )
    auto = AutoApprover(settings.ld_approval_mode)
    gate = ApprovalGate(
        tm,
        dispatcher,
        bl,
        timeout_min=settings.ld_approval_timeout_min,
        auto_approver=auto,
    )
    sec = secretary
    if sec is None:
        sec = (
            secretary_factory(tm, dispatcher, settings)
            if secretary_factory is not None
            else Secretary(tm, dispatcher, settings, memory=memory, router=router,
                           default_engine=default_engine)
        )

    # 票 19：工厂服务接线——调度器/网关/合并控制器随服务生命周期构造；
    # 测试经 factory_gateway / factory_git_runner 注入 fake（默认真实 gh 子进程网关
    # 与 git 子进程 runner；WorktreeManager 与调度器共享同一 git runner）
    git = factory_git_runner if factory_git_runner is not None else SubprocessGitRunner()
    # #94：gh 二进制钉位走 Settings（LD_FACTORY_GH_BIN 归位 .env.example 纪律单点）；
    # 空 = PATH 解析（SubprocessGhRunner 缺省 "gh"）
    gateway = factory_gateway if factory_gateway is not None else GitHubGateway(
        runner=SubprocessGhRunner(gh_bin=settings.ld_factory_gh_bin.strip() or None))
    wt = WorktreeManager(factory_store, git, holder="scheduler")
    # 票 22：终态结果回推来源对话（复用对话归档 + SSE 刷新通道；fail 隔离）
    reporter = FactoryReporter(factory_store, conv_store, hub)
    # T23b：rebase 预探测（maybe_rebase 成本闸门；与调度器共享同一 git runner）
    rc = RebaseController(factory_store, gateway, git)
    # #70：蜂群测试战役编排器（合并后审计 / 合并前门禁 / 手动触发；与调度器
    # 共享工厂台账、gh 网关、worktree 管理器与任务面；滚动额度独立）
    testing = CampaignOrchestrator(factory_store, gateway, wt, tm,
                                   git_runner=git)
    mc = MergeController(
        factory_store, gateway, rebase=rc, reporter=reporter,
        post_merge_hook=testing.maybe_start_post_merge,
        campaign_gate=testing)
    # T23：规划晋级闸门——T09 依赖 DAG 接入调度器；无闸门时 PLANNING
    # issue 永远滞留（fail-closed：planning_refused 记账，不做迁移）
    dep_gate = DependencyGate(factory_store)
    scheduler = FactoryScheduler(
        factory_store, gateway, wt, tm, git_runner=git,
        dependency_check=dep_gate.unresolved, merge_controller=mc,
        reporter=reporter, submission=submission,
        rolling_limit=settings.ld_factory_rolling_limit)
    # 票 16：解除 BLOCKED + 重新派发（人工决策通道，human_transition 留审计）
    # #89：重派路由表（BlockedIssueRouter）人工解阻与机器恢复共享——同一张
    # 表两个调用方，此处显式构建注入，避免两组件各持一份实例
    issue_router = BlockedIssueRouter(factory_store, scheduler)
    unblock = UnblockService(factory_store, scheduler, router=issue_router)
    # #36：恢复编排器（子单 B）：gateway 探测前置门 + 有界恢复循环
    gateway_probe = None
    if settings.ld_factory_gateway_probe_enabled:
        gateway_probe = GatewayProbe(
            probe_url=settings.factory_gateway_probe_url,
            timeout_s=settings.ld_factory_gateway_probe_timeout_s,
            interval_s=settings.ld_factory_gateway_probe_interval_s)
    # #71：AI 先判分诊客户端（与工厂开发任务同一 TaskManager 运行面；
    # 引擎跟随 LD_FACTORY_ENGINE；注入失败不影响主链——分诊缺失按低置信）
    # #99：引擎解析单点化——resolve_factory_engine 同一结果供分诊与启动 warning
    factory_engine = resolve_factory_engine(None)
    # #87：任务创建经提交接缝（triage 身份显式、只读；#99 对位——接缝异常在
    # EngineTriage 内折入 TriageUnavailable，recovery 审计分流不变）
    triage = EngineTriage(tm, submission=submission, engine=factory_engine)
    # #99：启动可见性——工厂引擎未注册进本进程装配引擎集（resolved_engines 由
    # 同一 EngineRegistry 实例 assemble 而来，#82 单实例形态，不重复探测）→
    # ai-first 分诊任务无法在该引擎运行，将降级人兜底；warning 留痕（运行期
    # 分诊设施失败另经审计显式标记 triage-unavailable，见 factory/triage.py）
    if factory_engine not in resolved_engines:
        logger.warning(
            "#99 工厂引擎 %r 未注册（LD_FACTORY_ENGINE 解析口径，当前装配：%s）"
            "——ai-first 分诊将降级人兜底",
            factory_engine, ", ".join(sorted(resolved_engines)) or "无")
    # #37：验证链接入网关（PR 身份/CI 复读）与合并控制器（归还合并锁）
    # #89：重派经注入的共享路由表（原 unblock= 私入参数退役）
    recovery = RecoveryOrchestrator(
        factory_store, scheduler, router=issue_router,
        gateway_probe=gateway_probe, reporter=reporter,
        gateway=gateway, merges=mc, triage=triage)
    scheduler.attach_recovery(recovery)
    # #169：引擎动作上报能力映射（capabilities 单点读取；dashboard 据此对
    # 不支持动作上报的引擎显示「暂无动作上报」，不伪造动作）
    action_reporting = {
        name: bool(engine.capabilities().get("action_reporting", False))
        for name, engine in resolved_engines.items()
    }
    dashboard = FactoryDashboard(factory_store, tm, gate, gateway,
                                 action_reporting=action_reporting)
    # #170：外部代理受鉴权上报服务——外部会话（OpenCode/Qwen 等）进入同一
    # 监控台的唯一写路径；只写 external_agent_sessions 台账（dashboard 只读
    # 消费），不触工厂状态机/调度器/合并/审批链。终态保留时长可配置。
    external_agents = ExternalAgentService(
        factory_store,
        retention_min=settings.ld_factory_external_agent_retention_min)
    # #82: janitor / 集成熔断器单实例接线——周期循环（lifespan）与 web 路由
    # 共用同一实例（此前 web 路由按请求重建第二个 Janitor（holder=
    # "janitor-web"）与 IntegrationBreaker）。janitor 租约 holder 归一
    # "janitor"：与调度器（holder="scheduler"）的租约互斥不变；清理幂等由
    # 九项门禁 + 非 force remove + 幂等事件键保证，web 手动清理与周期循环
    # 并发命中同一 issue 时不再经租约互斥（同名租约=续期），收敛语义不变。
    janitor = Janitor(factory_store, SubprocessGitRunner(),
                      task_manager=tm, holder="janitor")
    breaker = IntegrationBreaker(factory_store, None)
    # 票 20：intake 统一入口——Secretary 自然语言对话与 /api/factory/intake
    # 共用同一 IntakeService（工厂面板仅监控/控制，非唯一入口）
    intake = IntakeService(
        store=factory_store, gateway=gateway,
        task_manager=tm, dispatcher=dispatcher,
        submission=submission)
    # #68：网页端仓库接入与跟进开关（注册/克隆/停止处置/恢复；审计落事件流水）
    repo_config = RepoConfigService(
        factory_store, gateway=gateway,
        repos_root=settings.ld_data_dir / "repos",
        task_manager=tm, dispatcher=dispatcher)
    if hasattr(sec, "set_factory_intake"):
        sec.set_factory_intake(intake)
    # #46 子单 E：秘书工厂阻塞/恢复状态视图接线（复用 dashboard 只读聚合
    # 与 recovery_view 脱敏纪律；未注入状态的自定义 Secretary 自动跳过）
    if hasattr(sec, "set_factory_status"):
        sec.set_factory_status(dashboard)
    factory_stop = asyncio.Event()
    # 注意：FastAPI 实例 app 在下方 lifespan 定义后才创建，app.state.factory_*
    # 注入统一放在 create_app 尾部（见 app.state.factory_scheduler 段）

    @asynccontextmanager
    async def lifespan(app: FastAPI):  # noqa: C901  启停编排聚合体（实测 33>10；#82 仅移出 Janitor 构建，拆分归各重构单）
        # #47：#22 CLI 校验降级为信息性元数据（仅 codex 引擎已注册/安装时执行）：
        # 版本读取失败 → warning + cli_metadata 保持空，不再阻断启动（原 fail-fast）。
        if cli_validation_required:
            try:
                cli_path, cli_version = validate_cli(settings.ld_codex_cli)
                cli_metadata["cli_path"] = cli_path
                cli_metadata["cli_version"] = cli_version
                logger.info(
                    "lifespan codex CLI 校验通过: %s (%s)", cli_path, cli_version
                )
            except CliValidationError as exc:
                logger.warning(
                    "lifespan codex CLI 校验失败（#47 降级：任务元数据不记录 CLI 信息，"
                    "不阻断启动）: %s",
                    exc,
                )
        # 分步限时护栏（防僵尸）：uvicorn 先绑端口后跑 lifespan，任一环节挂起则端口
        # LISTENING 但所有请求永久挂起；自启 netstat-only 守卫见 LISTENING 跳过重启
        # → 僵尸状态持续到人工干预。故：挂起步骤必须限时。
        t0 = time.perf_counter()
        await tm.open()
        await catalog.open()
        await conv_store.open()
        await factory_store.init()
        logger.info("lifespan db-open 耗时 %.3fs", time.perf_counter() - t0)
        # 重启核对（票 04）：以持久化状态为输入，恢复或转等待核实，绝不盲目重试。
        # 限时超期 → 记 CRITICAL 直接崩（崩溃→launcher 重启，DB 状态可重入）
        t1 = time.perf_counter()
        try:
            await asyncio.wait_for(
                reconcile_on_startup(tm, resolved_engines, dispatcher),
                timeout=RECONCILE_TIMEOUT_S,
            )
        except TimeoutError:
            # #164：崩溃前把 reconcile 步耗时写入 app.state 供测试与观测（崩溃即终止，
            # 仅超期分支有值；与上方 CRITICAL 日志同口径）
            app.state.reconcile_elapsed_s = time.perf_counter() - t1
            logger.critical(
                "lifespan reconcile_on_startup 超限时 %.0fs，中止启动（崩溃→launcher 重启）",
                RECONCILE_TIMEOUT_S,
            )
            raise
        logger.info("lifespan reconcile 耗时 %.3fs", time.perf_counter() - t1)
        # 票 07：启动 agent sync（默认开；失败/超时不阻断启动，仅记日志）
        if settings.ld_agent_sync_on_startup:
            t2 = time.perf_counter()
            orch = AgentSyncOrchestrator(catalog, providers=agent_sync_providers)

            async def _sync_all() -> None:
                await orch.run_sync("user")
                await orch.run_sync("project")

            try:
                await asyncio.wait_for(_sync_all(), timeout=AGENT_SYNC_TIMEOUT_S)
            except TimeoutError:
                logger.error(
                    "lifespan agent sync 超限时 %.0fs，跳过本轮 sync（不阻断启动）",
                    AGENT_SYNC_TIMEOUT_S,
                )
            except Exception:
                logger.exception("agent 启动 sync 失败（不阻断启动）")
            else:
                logger.info("lifespan agent-sync 耗时 %.3fs", time.perf_counter() - t2)
            # #164：无论成功/超时/异常，把 sync 步耗时写入 app.state 供测试与观测——
            # 步级计时剥离 app 初始化开销（与上方日志同口径）
            app.state.agent_sync_elapsed_s = time.perf_counter() - t2
        dispatcher.start()
        gate.start()
        janitor_stop = asyncio.Event()
        app.state.janitor_stop = janitor_stop
        if settings.ld_factory_janitor_enabled:
            # #82: janitor 单实例（create_app 接线段已构建，web 路由共用）
            async def _janitor_loop() -> None:
                for project in await factory_store.list_projects():
                    if not (await factory_store.get_feature_flags(
                            project["repo_id"])).get("enabled", False):
                        continue
                    try:
                        await asyncio.wait_for(
                            janitor.scan(project["repo_id"]),
                            timeout=JANITOR_STARTUP_SCAN_TIMEOUT_S)
                    except Exception:
                        logger.exception(
                            "janitor startup scan failed for %s (skipped)",
                            project["repo_id"])
                while True:
                    try:
                        await asyncio.wait_for(
                            janitor_stop.wait(),
                            timeout=settings.ld_factory_janitor_interval_s)
                    except TimeoutError:
                        pass
                    if janitor_stop.is_set():
                        return
                    for project in await factory_store.list_projects():
                        if not (await factory_store.get_feature_flags(
                                project["repo_id"])).get("enabled", False):
                            continue
                        try:
                            report = await janitor_cycle(
                                janitor, factory_store, project["repo_id"])
                            logger.info(
                                "janitor %s: mode=%s would_clean=%s cleaned=%s "
                                "kept=%s external=%s",
                                project["repo_id"], report["mode"],
                                report.get("would_clean"),
                                report.get("cleaned"), report.get("kept"),
                                report.get("external"))
                        except Exception:
                            logger.exception(
                                "janitor periodic cycle failed for %s",
                                project["repo_id"])

            janitor_task = asyncio.create_task(_janitor_loop())
            app.state._bg_tasks.add(janitor_task)
            janitor_task.add_done_callback(app.state._bg_tasks.discard)
        # 票 19：工厂调度器服务接线——身份 ensure（幂等）+ 限时启动核对 + 周期循环。
        # 工厂是附加能力：身份/网关/核对失败只记日志，不阻断服务启动。
        try:
            await ensure_captain_identity(catalog)
            await ensure_reviewer_identity(catalog)
            await ensure_planner_identity(catalog)
            await ensure_triage_identity(catalog)
            await ensure_coordinator_identity(catalog)
            await ensure_tester_identities(catalog)
        except Exception:
            logger.exception(
                "工厂调度器：captain/reviewer/planner/triage/coordinator/tester "
                "身份登记失败（工厂派发保持 fail-closed）")
        # #70：测试战役重启核对（pending 重新泵送 / running 对账 / 幂等重收尾）
        asyncio.create_task(testing.recover_on_startup())
        if settings.ld_factory_scheduler_enabled:
            try:
                await gateway.ensure_ready()
            except (GhError, OSError):
                logger.warning(
                    "工厂调度器：gh 网关未就绪（周期循环继续运行，派发保持 fail-closed）")
            try:
                await asyncio.wait_for(
                    scheduler.reconcile_on_restart(),
                    timeout=FACTORY_RECONCILE_TIMEOUT_S)
                logger.info("lifespan factory reconcile_on_restart 完成")
            except Exception:
                logger.critical(
                    "工厂调度器：启动 reconcile_on_restart 失败或超限时 %.0fs"
                    "（不阻断启动，下轮循环再对账）",
                    FACTORY_RECONCILE_TIMEOUT_S, exc_info=True)

            async def _factory_loop() -> None:
                """票 19 周期循环：poll()（含在飞基线复核）→ auto_merge 仓库合并尝试。

                poll() 已含 _verify_bases_locked（T13 live trigger），故不重复调用
                verify_bases；单步异常记日志吞掉、不打断循环；与任务回调的竞争由
                调度器派发锁处理（嵌套回调仅产生 queued 事件即终止，无递归）。
                """
                while True:
                    try:
                        await scheduler.poll()
                        await scheduler.recovery_tick()
                        await intake.retry_pending()
                        for project in await factory_store.list_projects():
                            repo_id = project["repo_id"]
                            flags = await factory_store.get_feature_flags(
                                repo_id)
                            if not (flags.get("enabled")
                                    and flags.get("auto_merge")):
                                continue
                            for issue in await factory_store.list_issues(
                                    repo_id, state="WAITING_CI"):
                                # T23b：合并前 rebase 预探测（1..max_cost 才 rebase）
                                await mc.maybe_rebase(issue["issue_id"])
                                await mc.attempt_merge(issue["issue_id"])
                    except Exception:
                        logger.exception(
                            "工厂调度循环本轮失败（跳过，循环继续）")
                    try:
                        await asyncio.wait_for(
                            factory_stop.wait(),
                            timeout=settings.ld_factory_scheduler_interval_s)
                    except TimeoutError:
                        continue
                    return

            factory_task = asyncio.create_task(_factory_loop())
            app.state._bg_tasks.add(factory_task)
            factory_task.add_done_callback(app.state._bg_tasks.discard)
        # 票 20：intake 重启恢复（planner 任务核对；不受调度器开关约束，
        # 不阻断启动；周期补建由循环内 retry_pending 完成）
        try:
            await intake.recover()
        except Exception:
            logger.exception(
                "intake 重启恢复失败（调度循环将 retry_pending 补建未完成 issue）")
        try:
            yield
        finally:
            janitor_stop.set()
            factory_stop.set()
            # 先收尾后台摘要任务（强引用防 GC；不 await 丢失结果语义）
            bg = [t for t in app.state._bg_tasks if not t.done()]
            if bg:
                await asyncio.gather(*bg, return_exceptions=True)
            await gate.stop()
            await dispatcher.stop()
            await tm.close()
            await catalog.close()
            await conv_store.close()
            await factory_store.close()

    app = FastAPI(title="Local Dots V1.0", lifespan=lifespan)
    app.state.hub = hub
    app.state.tm = tm
    app.state.dispatcher = dispatcher
    app.state.gate = gate
    app.state.auto_approver = auto
    app.state.secretary = sec
    app.state.conv_store = conv_store
    app.state.factory_store = factory_store
    app.state.memory = memory
    app.state.catalog = catalog
    app.state.router = router
    app.state.submission = submission
    app.state.cli_metadata = cli_metadata
    app.state.trust = trust
    app.state._bg_tasks: set[asyncio.Task] = set()
    # #20：MCP 状态 registry 暴露给 /api/mcp/servers（last-observation，进程内）
    app.state.mcp_tiering = mcp_tiering
    # 票 19：工厂服务组件暴露（对象在上方已构造，此处 app 才存在）
    app.state.factory_gateway = gateway
    app.state.factory_worktrees = wt
    app.state.factory_merge_controller = mc
    app.state.factory_scheduler = scheduler
    app.state.factory_stop = factory_stop
    app.state.factory_intake = intake
    app.state.factory_unblock = unblock  # 票 16
    app.state.factory_repo_config = repo_config  # #68
    app.state.factory_testing = testing          # #70
    app.state.factory_recovery = recovery  # #36
    app.state.factory_dashboard = dashboard  # 票 14
    app.state.factory_external_agents = external_agents  # #170
    app.state.factory_janitor = janitor      # #82 单实例接线（lifespan 循环 + web 路由共用）
    app.state.factory_breaker = breaker      # #82 单实例接线（breaker-clear 路由）

    async def _auth(request: Request) -> None:
        """#175 弱点 1：只认 Authorization: Bearer 头，不再回退 ?token= 查询参数。

        token 进 URL 会留痕于 uvicorn 访问日志、反向代理日志、浏览器历史等
        渠道；查询参数回退仅 SSE 路由需要（EventSource 设不了请求头），
        由 _auth_sse 单独承载。"""
        header = request.headers.get("authorization", "")
        got = header[7:].strip() if header.lower().startswith("bearer ") else None
        if got is None or got != settings.ld_api_token:
            raise HTTPException(status_code=401, detail="missing or invalid token")

    async def _auth_sse(request: Request) -> None:
        """#175：SSE 路由（/api/events）专用——EventSource 不能设请求头，
        保留 ?token= 查询参数回退（头优先，无头时才读查询参数）；其余接口一律 _auth。"""
        header = request.headers.get("authorization", "")
        got = (
            header[7:].strip()
            if header.lower().startswith("bearer ")
            else request.query_params.get("token", "")
        )
        if got != settings.ld_api_token:
            raise HTTPException(status_code=401, detail="missing or invalid token")

    auth = Depends(_auth)
    auth_sse = Depends(_auth_sse)

    @app.post("/api/tasks", status_code=201, dependencies=[auth])
    async def submit_task(body: SubmitTask) -> dict[str, Any]:
        try:
            task, _engine = await submission.submit(
                body.instruction,
                engine=body.engine,
                workspace=body.workspace,
                parent_task_id=body.parent_task_id,
                writes_authorized=body.writes_authorized,
                agent_id=body.agent_id,
                project_id=body.project_id,
            )
        except RoutingError as exc:
            raise HTTPException(status_code=422, detail=exc.full_detail)
        except TaskSubmissionError as exc:
            raise HTTPException(status_code=500, detail=exc.detail)
        return task

    @app.get("/api/tasks", dependencies=[auth])
    async def list_tasks() -> list[dict[str, Any]]:
        return await tm.list_tasks()

    @app.get("/api/tasks/{task_id}", dependencies=[auth])
    async def get_task(task_id: str) -> dict[str, Any]:
        task = await tm.get_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="task not found")
        # #83：completed→reported 兜底搬入结果应用器（followup 推送失败时的安全网；
        # 主路径在 followup.handle_task_event）——路由只调用，不手搓状态迁移
        if task["status"] == "completed" and await applier.fallback_report(task_id):
            task["status"] = "reported"
        return task

    @app.post("/api/tasks/{task_id}/cancel", dependencies=[auth])
    async def cancel_task(task_id: str) -> dict[str, Any]:
        if await tm.get_task(task_id) is None:
            raise HTTPException(status_code=404, detail="task not found")
        try:
            ledger = await dispatcher.cancel_task(task_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="task not found")
        except InvalidTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return {"task_id": task_id, "status": "cancelled", "ledger": ledger}

    @app.post("/api/tasks/{task_id}/followup", dependencies=[auth])
    async def followup_task(task_id: str, body: FollowupRequest) -> dict[str, Any]:
        if await tm.get_task(task_id) is None:
            raise HTTPException(status_code=404, detail="task not found")
        try:
            return await tm.followup_task(task_id, body.instruction)
        except KeyError:
            raise HTTPException(status_code=404, detail="task not found")
        except InvalidTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.get("/api/runs/{run_id}", dependencies=[auth])
    async def get_run(run_id: str) -> dict[str, Any]:
        run = await tm.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="run not found")
        return run

    # ---------- Agent 目录管理（票 02）：列表 / 审批 / 拒绝 / 启停，挂既有 Bearer 鉴权 ----------

    @app.get("/api/agents", dependencies=[auth])
    async def list_agents() -> dict[str, Any]:
        return {"agents": await catalog.list_agents()}

    @app.get("/api/agents/{agent_id}", dependencies=[auth])
    async def get_agent(agent_id: str) -> dict[str, Any]:
        agent = await catalog.get_agent(agent_id)
        if agent is None:
            raise HTTPException(status_code=404, detail="agent not found")
        return agent

    @app.post("/api/agents/{agent_id}/approve", dependencies=[auth])
    async def approve_agent(agent_id: str) -> dict[str, Any]:
        try:
            return await catalog.transition_agent(agent_id, "available")
        except KeyError:
            raise HTTPException(status_code=404, detail="agent not found")
        except InvalidAgentTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/agents/{agent_id}/reject", dependencies=[auth])
    async def reject_agent(agent_id: str) -> dict[str, Any]:
        try:
            return await catalog.reject_agent(agent_id, trust_reject=True)
        except KeyError:
            raise HTTPException(status_code=404, detail="agent not found")
        except InvalidAgentTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/agents/{agent_id}/enable", dependencies=[auth])
    async def enable_agent(agent_id: str) -> dict[str, Any]:
        try:
            return await catalog.set_override(agent_id, enabled=True)
        except KeyError:
            raise HTTPException(status_code=404, detail="agent not found")

    @app.post("/api/agents/{agent_id}/disable", dependencies=[auth])
    async def disable_agent(agent_id: str) -> dict[str, Any]:
        try:
            return await catalog.set_override(agent_id, enabled=False)
        except KeyError:
            raise HTTPException(status_code=404, detail="agent not found")

    @app.post("/api/agents/sync", dependencies=[auth])
    async def sync_agents(body: AgentSyncRequest) -> dict[str, Any]:
        """票 07：手动 agent sync（与启动 sync 等价；只动快照，永不覆盖 override）。"""
        if body.scope not in VALID_SYNC_SCOPES:
            raise HTTPException(status_code=400, detail="scope 仅限 user / project")
        return await AgentSyncOrchestrator(catalog).run_sync(body.scope)

    @app.get("/api/approvals", dependencies=[auth])
    async def list_approvals() -> list[dict[str, Any]]:
        return await gate.list_pending()

    @app.get("/api/approval-mode", dependencies=[auth])
    async def get_approval_mode() -> dict[str, str | list[str]]:
        return {"mode": auto.current_mode(), "modes": list(MODES)}

    @app.post("/api/approval-mode", dependencies=[auth])
    async def set_approval_mode(body: ApprovalModeRequest) -> dict[str, str | list[str]]:
        try:
            auto.set_mode(body.mode)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        m = auto.current_mode()
        await hub.publish({"kind": "approval_mode_changed", "mode": m})
        return {"mode": m, "modes": list(MODES)}

    @app.post("/api/approvals/{run_id}/approve", dependencies=[auth])
    async def approve_run(run_id: str) -> dict[str, Any]:
        try:
            return await gate.approve(run_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="run not found")
        except InvalidTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/approvals/{run_id}/reject", dependencies=[auth])
    async def reject_run(run_id: str, body: RejectApproval) -> dict[str, Any]:
        try:
            return await gate.reject(run_id, body.reason)
        except KeyError:
            raise HTTPException(status_code=404, detail="run not found")
        except InvalidTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    async def _summarize_bg(cid: str) -> None:
        """首轮回复后后台生成对话摘要；SSE 推 conversation_updated；整体吞错。"""
        try:
            detail = await conv_store.get(cid)
            if detail is None:
                return
            s = await sec.summarize(detail["messages"])
            if s:
                await conv_store.set_summary(cid, s)
                await hub.publish({"type": "conversation_updated", "conversation_id": cid})
        except Exception as exc:
            logger.warning("对话摘要后台任务失败: cid=%s", cid, exc_info=exc)

    @app.post("/api/chat", dependencies=[auth])
    async def chat(body: ChatRequest) -> dict[str, Any]:
        """秘书聊天（票 06）：自然语言派活与任务汇总；委托后立即返回，不等待引擎。

        票 13：消息按 conversation_id 归档（缺省新建对话）；首轮回复后后台生成摘要。
        """
        cid = body.conversation_id
        existing = await conv_store.get(cid) if cid else None
        if existing is None:
            created = await conv_store.create()
            cid = created["conversation_id"]
            existing = created
        await conv_store.append_message(cid, "user", body.message)
        # 票 22：对话上下文透传秘书（factory_intake 回推绑定来源对话）
        res = await sec.chat(body.message, body.history or None,
                             conversation_id=cid)
        await conv_store.append_message(cid, "assistant", res["reply"])
        await conv_store.link_tasks(cid, res["task_ids"])
        title = existing.get("title")
        if not title:
            title = body.message[:20]
            await conv_store.set_title(cid, title)
        # 首轮判定：该对话刚满 2 条消息且无摘要 → 后台摘要（不 await）
        count = await conv_store.message_count(cid)
        detail = await conv_store.get(cid)
        if count == 2 and not detail["summary"]:
            task = asyncio.create_task(_summarize_bg(cid))
            app.state._bg_tasks.add(task)
            task.add_done_callback(app.state._bg_tasks.discard)
        return {**res, "conversation_id": cid, "title": title}

    # ---------- 对话与共享记忆（票 13） ----------

    @app.get("/api/conversations", dependencies=[auth])
    async def list_conversations() -> list[dict[str, Any]]:
        return await conv_store.list_conversations()

    @app.post("/api/conversations", status_code=201, dependencies=[auth])
    async def create_conversation(body: CreateConversationRequest) -> dict[str, Any]:
        conv = await conv_store.create(title=body.title)
        for m in body.messages:
            role, content = str(m.get("role", "")), str(m.get("content", ""))
            if role in ("user", "assistant") and content:
                await conv_store.append_message(conv["conversation_id"], role, content)
        detail = await conv_store.get(conv["conversation_id"])
        if detail["messages"] and not detail["title"]:
            await conv_store.set_title(conv["conversation_id"], detail["messages"][0]["content"][:20])
        return await conv_store.get(conv["conversation_id"])

    @app.get("/api/conversations/{conversation_id}", dependencies=[auth])
    async def get_conversation(conversation_id: str) -> dict[str, Any]:
        detail = await conv_store.get(conversation_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="conversation not found")
        return detail

    @app.delete("/api/conversations/{conversation_id}", dependencies=[auth])
    async def delete_conversation(conversation_id: str) -> None:
        if not await conv_store.delete(conversation_id):
            raise HTTPException(status_code=404, detail="conversation not found")
        await hub.publish({"type": "conversation_deleted", "conversation_id": conversation_id})

    @app.get("/api/memory", dependencies=[auth])
    async def list_memory() -> dict[str, list[dict[str, str]]]:
        return {"items": memory.list()}

    @app.delete("/api/memory/{index}", dependencies=[auth])
    async def delete_memory(index: int) -> None:
        if not memory.remove(index):
            raise HTTPException(status_code=404, detail="memory entry not found")

    @app.get("/api/notifications", dependencies=[auth])
    async def notifications(task_id: str = Query(...)) -> list[dict[str, Any]]:
        if await tm.get_task(task_id) is None:
            raise HTTPException(status_code=404, detail="task not found")
        return await tm.get_notifications(task_id)

    @app.get("/api/health", dependencies=[auth])
    async def health() -> dict[str, Any]:
        return {
            "queued": await tm.queued_count(),
            "active": len(await tm.active_task_ids()),
        }

    @app.get("/api/vocabulary", dependencies=[auth])
    async def get_vocabulary() -> dict[str, Any]:
        """#92：状态词表清单（只读）——后端拥有分类表的唯一发布点，JS 只渲染。"""
        return vocabulary_manifest()

    # #51：CLI 版本 best-effort 读取缓存（单启动周期；None 结果同缓存，不反复重试）
    _cli_version_cache: dict[str, str | None] = {}

    async def _cli_version_best_effort(target: str) -> str | None:
        """运行 <target> --version 抽取版本号；超时/失败/无版本号 → None（绝不抛）。

        子进程经 asyncio.to_thread 跑（不阻塞事件循环）；限时 CLI_VERSION_PROBE_TIMEOUT_S。
        """
        if target in _cli_version_cache:
            return _cli_version_cache[target]

        def _run() -> str:
            p = subprocess.run(
                [target, "--version"], check=False,
                capture_output=True, timeout=CLI_VERSION_PROBE_TIMEOUT_S,
            )
            return (p.stdout or b"").decode("utf-8", errors="replace") + (
                p.stderr or b""
            ).decode("utf-8", errors="replace")

        version: str | None = None
        try:
            m = _CLI_VERSION_RE.search(await asyncio.to_thread(_run))
            version = m.group(0) if m else None
        except Exception:  # noqa: BLE001 — 可见性信息 best-effort，绝不阻断请求
            logger.warning("引擎 %s --version 读取失败（#51 降级：cli_version=null）", target)
        _cli_version_cache[target] = version
        return version

    @app.get("/api/engines", dependencies=[auth])
    async def list_engines() -> dict[str, Any]:
        """#51：引擎可见性——逐引擎 installed / mounted / CLI 路径 / 版本。

        - installed：registry 安装探测（与装配同源，复用单启动周期缓存）；
        - mounted：当前实际注册进派发（resolved_engines）；
        - cli_path / cli_version：仅 CLI 型引擎——codex 优先取 lifespan 已校验
          的路径/版本；其余 best-effort 读 --version（限时 + 单启动周期缓存）；
          任何失败 → null（绝不阻断、绝不抛错）；
        - jarvis（Python 包型）→ cli_path / cli_version 恒 null。
        """
        # #82: 复用 create_app 单一 EngineContext（与装配同源，不再按请求重建）
        items: list[dict[str, Any]] = []
        for spec in reg.specs:
            installed = reg.probe(spec.name, engine_ctx)
            cli_path: str | None = None
            cli_version: str | None = None
            if installed and spec.kind == KIND_CLI:
                if spec.name == "codex" and cli_metadata.get("cli_path"):
                    # lifespan 已校验通过：用解析后全路径与版本（不再起子进程）
                    cli_path = cli_metadata["cli_path"]
                    cli_version = cli_metadata.get("cli_version") or None
                else:
                    cli_path = spec.target(engine_ctx)
                    cli_version = await _cli_version_best_effort(cli_path)
            items.append({
                "name": spec.name,
                "installed": installed,
                "mounted": spec.name in resolved_engines,
                "cli_path": cli_path,
                "cli_version": cli_version,
            })
        return {"engines": items}

    @app.get("/api/mcp/servers", dependencies=[auth])
    async def mcp_server_status() -> dict[str, Any]:
        """#20：MCP server 启动/可用状态（last-observation；required 名单来自配置）。"""
        return app.state.mcp_tiering.snapshot()

    @app.get("/api/factory/status", dependencies=[auth])
    async def factory_status(
            conversation_id: str | None = None) -> dict[str, Any]:
        """工厂面板状态（#82：聚合移入 FactoryDashboard.status，路由为薄壳）。

        可选 conversation_id 将 issue 统计圈定到该对话；对话视图圈定语义与
        全量视图统计口径见该方法 docstring。
        """
        return await dashboard.status(
            rolling_limit=scheduler.rolling_limit,
            conversation_id=conversation_id)

    @app.get("/api/factory/dashboard", dependencies=[auth])
    async def factory_dashboard(
            conversation_id: str | None = None) -> dict[str, Any]:
        """端到端执行监控台（票 14）：只读聚合，
        不推进状态机；对话视图把台账圈定到该对话。"""
        return await app.state.factory_dashboard.snapshot(
            conversation_id=conversation_id)

    @app.get("/api/factory/dashboard/issues/{issue_id}",
            dependencies=[auth])
    async def factory_dashboard_issue(
            issue_id: str) -> dict[str, Any]:
        """单 issue 全貌：简报 + 项目 + worktree + 最近事件。"""
        detail = await app.state.factory_dashboard.issue_detail(issue_id)
        if detail is None:
            raise HTTPException(status_code=404,
                                detail=f"issue not found: {issue_id}")
        return detail

    @app.get("/api/factory/dashboard/timeline", dependencies=[auth])
    async def factory_dashboard_timeline(
            issue_id: str | None = None,
            repo_id: str | None = None,
            conversation_id: str | None = None,
            before: int | None = None,
            limit: int = 50) -> dict[str, Any]:
        """事件流水游标分页（event_id 降序；过滤为
        issue / repo / conversation 交集）。"""
        return await app.state.factory_dashboard.timeline(
            issue_id=issue_id, repo_id=repo_id,
            conversation_id=conversation_id, before=before, limit=limit)

    @app.post("/api/factory/external-agents/report", dependencies=[auth])
    async def factory_external_agent_report(
            body: FactoryExternalAgentReport) -> dict[str, Any]:
        """#170 外部代理受鉴权上报（OpenCode/Qwen 等进入同一监控台）。

        复用既有 Bearer 鉴权（未鉴权/错误 token → 401，不新增免鉴权入口；
        token 只经 Authorization 头传输——#175 起 ?token= 查询参数回退仅限
        SSE 路由 /api/events，本接口拒绝）；字段校验失败 → 422 且不落库
        （未知字段同拒——token 塞 body 等形态一律拒绝）；响应只回
        session_id/status/last_heartbeat_at/expires_at，不回显敏感输入；
        last_heartbeat_at 以服务端时间为权威值（不信任客户端时钟）。
        同一 session_id 重复上报 = 更新（幂等）；终态保留可配置时长后
        过期清理。外部上报只写外部会话台账：不推进工厂 Issue 状态机、
        不触发合并/审批/命令执行。
        """
        try:
            return await external_agents.report(body.model_dump())
        except ExternalAgentReportError as exc:
            # 服务层纵深防御（pydantic 已先行拦截）：口径一致 → 422
            raise HTTPException(status_code=422, detail=str(exc))

    @app.post("/api/factory/breaker/clear", dependencies=[auth])
    async def factory_breaker_clear(body: FactoryBreakerClear) -> dict[str, Any]:
        if await factory_store.get_project(body.repo_id) is None:
            raise HTTPException(status_code=404, detail="project not registered")
        # #82: 复用 create_app 接线的单实例（不再按请求重建）
        cleared = await breaker.clear_breaker(body.repo_id, actor="web-ui")
        return {
            "repo_id": body.repo_id,
            "cleared": cleared,
            "integration_breaker":
                await factory_store.is_integration_breaker_active(
                    body.repo_id),
        }

    @app.post("/api/factory/required-checks", dependencies=[auth])
    async def factory_required_checks(
            body: FactoryRequiredChecks) -> dict[str, Any]:
        """#7 Part 2：声明/修改判绿必需检查集合（str 或 {name, app_id} 形态）。"""
        if await factory_store.get_project(body.repo_id) is None:
            raise HTTPException(status_code=404, detail="project not registered")
        try:
            checks = await factory_store.set_required_checks(
                body.repo_id, pre_merge=body.pre_merge,
                post_merge=body.post_merge)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        return {"repo_id": body.repo_id, "required_checks": checks}

    @app.post("/api/factory/intake", status_code=202, dependencies=[auth])
    async def factory_intake_submit(body: FactoryIntakeRequest) -> dict[str, Any]:
        """票 20：intake 统一入口（与 Secretary 对话入口共用同一 IntakeService）。"""
        return await app.state.factory_intake.submit(
            body.repo_id, body.description,
            conversation_id=body.conversation_id)

    @app.post("/api/factory/janitor", dependencies=[auth])
    async def factory_janitor(body: FactoryJanitorRequest) -> dict[str, Any]:
        if await factory_store.get_project(body.repo_id) is None:
            raise HTTPException(status_code=404, detail="project not registered")
        # #82: 复用 create_app 接线的单实例（不再按请求重建；holder 归一
        # "janitor"，与周期循环共用——取舍见接线段注释）
        return await janitor.clean(body.repo_id, confirm=body.confirm,
                                   delete_branches=body.delete_branches)

    @app.post("/api/factory/issues/{issue_id}/unblock", dependencies=[auth])
    async def factory_issue_unblock(
            body: FactoryUnblockRequest, issue_id: str) -> dict[str, Any]:
        """票 16：解除 BLOCKED issue 至前阻塞状态（可随既有链重新派发）。"""
        svc = app.state.factory_unblock
        try:
            return await svc.unblock(
                issue_id, reason=body.reason, redispatch=body.redispatch)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except KeyError:
            raise HTTPException(status_code=404,
                                detail=f"issue not found: {issue_id}")
        except UnblockConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except SchedulerError as exc:
            raise HTTPException(status_code=502, detail=str(exc))

    @app.post("/api/factory/repos", dependencies=[auth])
    async def factory_repo_register(
            body: FactoryRepoRegister) -> dict[str, Any]:
        """#68：网页接入仓库——校验/探测默认分支/克隆/写台账（缺省关闭）。

        克隆或探测失败 → 502（可读原因），台账不写入；重复登记 → 409。
        """
        try:
            return await repo_config.register(
                body.repo, base_branch=body.base_branch)
        except RepoValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        except RepoConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except (GhError, OSError) as exc:
            raise HTTPException(status_code=502, detail=str(exc))

    @app.get("/api/factory/repo/issues", dependencies=[auth])
    async def factory_repo_issues(
            repo_id: str, state: str | None = None) -> dict[str, Any]:
        """#68：仓库 issue 清单（停止/开启确认框数据源；只读）。

        repo_id 走查询参数（仓库全名含斜杠，不做路径段）；
        state 可选过滤（开启确认框只取 PAUSED）。
        """
        try:
            issues = await repo_config.list_repo_issues(repo_id, state=state)
        except KeyError:
            raise HTTPException(status_code=404,
                                detail="project not registered")
        return {"repo_id": repo_id, "issues": issues}

    @app.post("/api/factory/repo/toggle", dependencies=[auth])
    async def factory_repo_toggle(
            body: FactoryRepoToggle) -> dict[str, Any]:
        """#68：工厂跟进开关（即时生效，不重启）。

        关闭：disposition A 只停新 / B（默认）停新+暂停在飞 issue /
        C = B + 取消在飞任务；开启：PAUSED issue 按 prior_state 恢复。
        """
        try:
            return await repo_config.set_enabled(
                body.repo_id, body.enabled, disposition=body.disposition,
                cancel_tasks=body.cancel_tasks)
        except KeyError:
            raise HTTPException(status_code=404,
                                detail="project not registered")
        except RepoValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

    @app.post("/api/factory/campaigns", dependencies=[auth])
    async def factory_campaign_create(
            body: FactoryCampaignCreate) -> dict[str, Any]:
        """#70：手动触发测试战役（目标 SHA 钉死；同 repo+sha 活动战役去重）。

        仓库未注册 → 404；SHA/模式/维度配置非法 → 422。
        """
        try:
            return await testing.start_campaign(
                body.repo_id, body.target_sha, mode=body.mode)
        except KeyError:
            raise HTTPException(status_code=404,
                                detail="project not registered")
        except CampaignError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

    @app.get("/api/factory/campaigns", dependencies=[auth])
    async def factory_campaign_list(
            repo_id: str | None = None,
            limit: int = 20) -> dict[str, Any]:
        """#70：测试战役列表面板视图（run 摘要 + 缺陷计数 + 结论）。"""
        rows = await testing.panel(repo_id, limit=limit)
        return {"campaigns": rows}

    @app.get("/api/factory/campaigns/{campaign_id}", dependencies=[auth])
    async def factory_campaign_detail(campaign_id: str) -> dict[str, Any]:
        """#70：战役详情（campaign + runs + defects + summary）。"""
        detail = await testing.detail(campaign_id)
        if detail is None:
            raise HTTPException(status_code=404,
                                detail=f"campaign not found: {campaign_id}")
        return detail

    @app.get("/api/factory/testing/config", dependencies=[auth])
    async def factory_testing_config_get(repo_id: str) -> dict[str, Any]:
        """#70：每仓库测试配置读取（缺省合并后热生效视图）。"""
        try:
            config = await factory_store.get_testing_config(repo_id)
        except KeyError:
            raise HTTPException(status_code=404,
                                detail="project not registered")
        return {"repo_id": repo_id, "config": config}

    @app.post("/api/factory/testing/config", dependencies=[auth])
    async def factory_testing_config_set(
            body: FactoryTestingConfigPatch) -> dict[str, Any]:
        """#70：每仓库测试配置写入（合并补丁；未知键/非法值 → 422）。"""
        try:
            config = await factory_store.set_testing_config(
                body.repo_id, body.patch)
        except KeyError:
            raise HTTPException(status_code=404,
                                detail="project not registered")
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        return {"repo_id": body.repo_id, "config": config}

    @app.get("/api/factory/repo/autonomy", dependencies=[auth])
    async def factory_repo_autonomy_get(
            repo_id: str) -> dict[str, Any]:
        """#71：每仓库自治档位与并行度读取（缺省合并后热生效视图）。"""
        try:
            config = await factory_store.get_autonomy_config(repo_id)
        except KeyError:
            raise HTTPException(status_code=404,
                                detail="project not registered")
        return {"repo_id": repo_id, "config": config}

    @app.post("/api/factory/repo/autonomy", dependencies=[auth])
    async def factory_repo_autonomy_set(
            body: FactoryRepoAutonomy) -> dict[str, Any]:
        """#71：自治档位/并行度写入（None=移除键回落全局默认；非法 → 422）。

        仓库未注册 → 404；非法档位 ValueError / 并行度 TypeError → 422。
        """
        try:
            config = await factory_store.set_autonomy_config(
                body.repo_id, tier=body.tier,
                max_parallel=body.max_parallel)
        except KeyError:
            raise HTTPException(status_code=404,
                                detail="project not registered")
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        return {"repo_id": body.repo_id, "config": config}

    @app.get("/api/factory/audit", dependencies=[auth])
    async def factory_audit(
            repo_id: str | None = None,
            kinds: str | None = None,
            limit: int = 50) -> dict[str, Any]:
        """#71：自主处置审计查看（页面只承载查看，不设操作门）。

        repo_id 可选：给定时仓库级（issue 事件 + 仓库级事件），缺省全量。
        kinds 逗号分隔过滤（如 autonomy_audit,delivery_report）。
        """
        kind_list = [k.strip() for k in kinds.split(",") if k.strip()] \
            if kinds else None
        if repo_id:
            rows = await factory_store.list_repo_audit(
                repo_id, kinds=kind_list, limit=limit)
            return {"repo_id": repo_id, "events": rows}
        rows = await factory_store.list_events(
            kinds=kind_list, limit=limit)
        return {"events": rows}

    @app.get("/api/events", dependencies=[auth_sse])  # #175：SSE 专用，保留 ?token= 回退
    async def events() -> StreamingResponse:
        q = hub.subscribe()

        async def gen():
            yield "retry: 3000\n\n"
            try:
                while True:
                    try:
                        event = await asyncio.wait_for(q.get(), timeout=15.0)
                        yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                    except TimeoutError:
                        yield ": keep-alive\n\n"
            finally:
                hub.unsubscribe(q)

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # 票 07：原生 Web UI（无框架）。静态页仅承载登录与 API 调用，
    # 自身不含密钥；鉴权一律在 /api（Bearer Token，SSE 走 ?token= 查询参数）。
    web_dir = Path(__file__).resolve().parent.parent / "web"
    if web_dir.is_dir():
        app.mount("/", StaticFiles(directory=str(web_dir), html=True), name="web")

    # 前端静态资源 no-cache：手机浏览器每次重新协商，避免“端上攥着旧 app.js 导致修复不生效”。
    # 纯 ASGI 包装（非 BaseHTTPMiddleware，不缓冲 SSE/流式响应）；仅命中三个静态路径，/api 直通。
    no_cache_paths = {"/", "/style.css", "/app.js"}

    class _StaticNoCache:
        def __init__(self, target):
            self._target = target

        def __getattr__(self, name):
            # 前向到内层 FastAPI（app.state 等测试缝矛仍需可用）
            return getattr(self._target, name)

        async def __call__(self, scope, receive, send):
            if scope.get("type") != "http" or scope.get("path") not in no_cache_paths:
                await self._target(scope, receive, send)
                return

            async def send_with_cache(message):
                if message.get("type") == "http.response.start":
                    headers = {k: v for k, v in message.get("headers", [])}
                    headers.setdefault(b"cache-control", b"no-cache")
                    message["headers"] = list(headers.items())
                await send(message)

            await self._target(scope, receive, send_with_cache)

    return _StaticNoCache(app)


app = create_app()
