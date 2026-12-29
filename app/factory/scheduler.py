"""T08 单 issue 垂直切片调度器：ready 判定 → 派发 → 独立 PR。

把平台四个冻结模块（FactoryStore / GitHubGateway / WorktreeManager /
TaskManager）拼成"一 issue 一 PR"垂直切片（工单 08 验收框 1–5）。
本模块是唯一创建工厂开发任务的地方（验收框 5/6：写任务显式
writes_authorized=True，非写任务走 TaskManager 默认）。#50 工厂多引擎：
任务引擎跟随 LD_FACTORY_ENGINE（缺省 codex，行为不变）；引擎未挂载 →
派发前置检查 fail-closed（issue 滞留原状态并记原因，不自动回退其它
引擎）；resume 判断读引擎能力声明 capabilities()["thread_resume"]
（base 抽象接口，保守缺省 False），不再硬编码引擎名；适配器调用方式
零差异纪律不变（能力读取走 base 抽象，不改适配器行为逻辑）。

流程：evaluate_readiness（state/flag/breaker/deps/base_ci 五项）→ dispatch
（claim → worktree → task_created 事件 → DEVELOPING）→ 任务 completed →
finish_dev_task（push → 一 issue 一 PR → PR_OPEN）；任务 failed /
push 或 PR 失败 → BLOCKED。所有状态迁移 CAS + 事件幂等键；重启后
_recover_task_issue 从 task_created 事件流水回填 task→issue 映射
（reconcile_on_restart 做完整在途核对）。
T10 滚动并发 ≤ rolling_limit（默认 2）：任务终态后 poll 自动补位 +
容量门（工厂在飞额度只数工厂 issue，独立于平台 Dispatcher 任务池上限）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import ntpath
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from app.adapters.registry import (
    DEFAULT_ENGINE_SPECS,
    EngineContext,
    EngineRegistry,
)
from app.factory import autonomy
from app.factory.dependency import DependencyError
from app.factory.failure_classify import (
    DEFAULT_RETRY_BACKOFF_S,
    classify_failure,
    reconcile_action,
)
from app.factory.github import GhError, GitHubGateway, redact_secrets
from app.factory.integration_breaker import IntegrationBreaker
from app.factory.pr_verify import verify_pr_identity
from app.factory.retry_snapshot import (
    build_worktree_snapshot,
    render_retry_instruction,
    snapshot_status,
)
from app.factory.store import (
    DEFAULT_AUTONOMY_TIER,
    RECOVERY_FATAL_CAUSES,
    ConcurrentModificationError,
    FactoryStore,
    IllegalTransition,
)
from app.factory.worktrees import (
    GitRunner,
    SubprocessGitRunner,
    WorktreeError,
    WorktreeManager,
)
from app.settings import get_settings
from app.task_manager import InvalidTransition, TaskManager, _now

logger = logging.getLogger(__name__)

# ---------- #50 引擎可配置与身份泛化 ----------


def _norm_engine(value: str | None) -> str:
    """引擎名规范化：strip + lower；None/空 → ""。"""
    return (value or "").strip().lower()


_ENGINE_DISPLAY: dict[str, str] = {
    "codex": "Codex",
    "jarvis": "Jarvis",
    "opencode": "OpenCode",
    "cline": "Cline",
}


def _engine_display(engine: str) -> str:
    """身份显示名前缀（未登记引擎按 capitalize 兜底）。"""
    return _ENGINE_DISPLAY.get(engine, engine.capitalize())


def resolve_factory_engine(configured: str | None = None) -> str:
    """#50 工厂引擎解析：显式入参 > LD_FACTORY_ENGINE 配置 > "codex"。

    缺省 codex（验收①：缺省行为与现状一致）；配置不可读同样回落 codex
    （fail-safe，绝不因配置读取失败抛错）。
    """
    explicit = _norm_engine(configured)
    if explicit:
        return explicit
    try:
        configured = get_settings().ld_factory_engine
    except Exception:  # noqa: BLE001 — 配置不可读回落缺省（fail-safe）
        configured = ""
    return _norm_engine(configured) or "codex"


def _factory_engine_context() -> EngineContext:
    """#50：与 main.py 接线一致的装配上下文（settings 驱动；不可读回落缺省）。"""
    try:
        s = get_settings()
        return EngineContext(
            codex_cli=s.ld_codex_cli,
            checkpoints_db=s.checkpoints_db_path,
            codex_home_root=s.ld_data_dir / "codex-home",
        )
    except Exception:  # noqa: BLE001 — settings 不可读回落缺省上下文（fail-safe，绝不抛错）
        return EngineContext()


def _default_engine_probe() -> Callable[[str], bool]:
    """#50 派发前置检查缺省探测：registry 安装探测（挂载 = 已安装且有适配器构造器）。

    单调度器实例共享一个 EngineRegistry（探测结果单启动周期缓存）；
    未登记引擎名 / 探测抛错 → 视同未挂载（fail-closed，绝不向上抛）。
    """
    registry = EngineRegistry(DEFAULT_ENGINE_SPECS)
    ctx = _factory_engine_context()

    def probe(engine: str) -> bool:
        try:
            return registry.probe(_norm_engine(engine), ctx)
        except Exception:  # noqa: BLE001 — KeyError（未登记）等 → 视同未挂载（fail-closed）
            return False

    return probe


def _default_engine_capabilities() -> Callable[[str], dict[str, Any]]:
    """#50 能力读取缺省：经 registry 规格惰性构造适配器并读 capabilities()。

    构造器轻量（无 I/O、无副作用；registry 纪律：延迟导入真实适配器，
    模块加载不依赖引擎安装状态）。构造失败 / 未登记 → 空 dict；
    读取方（can_resume）按 .get("thread_resume", False) 保守缺省为假——
    回退新建任务，绝不盲目 resume。结果按引擎缓存。
    """
    cache: dict[str, dict[str, Any]] = {}

    def caps(engine: str) -> dict[str, Any]:
        eng = _norm_engine(engine)
        if eng in cache:
            return cache[eng]
        result: dict[str, Any] = {}
        try:
            spec = next((s for s in DEFAULT_ENGINE_SPECS if s.name == eng), None)
            if spec is not None and spec.build is not None:
                result = spec.build(_factory_engine_context()).capabilities() or {}
        except Exception:  # noqa: BLE001 — 能力读取失败 → 保守缺省（不 resume）
            result = {}
        cache[eng] = result
        return result

    return caps


def _identity_descriptor(engine: str, *, role: str, name: str,
                         description: str) -> dict[str, Any]:
    """#50 内建身份描述符（engine 字段跟随工厂引擎；agent_id = <engine>:<role>）。

    除 engine / agent_id / name 外与 #50 前 codex 内建描述符逐字段一致
    （builtin → trusted+available 语义不变）。
    """
    return {
        "agent_id": f"{engine}:{role}",
        "engine": engine,
        "engine_profile_id": "default",
        "name": name,
        "description": description,
        "source_scope": "builtin",
        "source_id": role,
        "invocation_mode": "direct",
        "profile_version": "builtin",
        "profile_hash": "builtin",
        "capabilities": {},
        "metadata": {"role": role},
        "source_path": None,
    }


CAPTAIN_DESCRIPTION = ("软件工厂 Captain：在 issue worktree 内实现并本地 commit"
                       "（不 push、不开 PR）")

#: T11 内置 Reviewer 描述（与开发者/Captain 不同身份，合并不信任作者自评）
REVIEWER_DESCRIPTION = ("软件工厂独立评审：只读评审 PR 分支 diff，"
                        "不 push / 不合并 / 不修改；产出结构化 verdict"
                        "（pass/fail + 理由 + head SHA）")

#: T20 内置 Planner 描述（只读规划任务；规划侧永不写文件）
PLANNER_DESCRIPTION = ("软件工厂 Planner：只读分析 intake 请求，按任务复杂度选用 "
                       "Matt Pocock skills（to-spec/to-tickets/ask-matt/prototype），"
                       "产出结构化 issue 规划 JSON；不写文件、不 push、不建 issue")


def captain_agent_id(engine: str) -> str:
    """Captain 身份 ID（#50：<engine>:captain；空值回落 codex）。"""
    return f"{_norm_engine(engine) or 'codex'}:captain"


def reviewer_agent_id(engine: str) -> str:
    """Reviewer 身份 ID（#50：<engine>:reviewer；空值回落 codex）。"""
    return f"{_norm_engine(engine) or 'codex'}:reviewer"


def planner_agent_id(engine: str) -> str:
    """Planner 身份 ID（#50：<engine>:planner；空值回落 codex）。"""
    return f"{_norm_engine(engine) or 'codex'}:planner"


def build_captain_descriptor(engine: str) -> dict[str, Any]:
    """构造 Captain 身份描述符（engine 跟随入参；#50 身份泛化）。"""
    eng = _norm_engine(engine) or "codex"
    return _identity_descriptor(eng, role="captain",
                                name=f"{_engine_display(eng)} Captain",
                                description=CAPTAIN_DESCRIPTION)


def build_reviewer_descriptor(engine: str) -> dict[str, Any]:
    """构造 Reviewer 身份描述符（engine 跟随入参；#50 身份泛化）。"""
    eng = _norm_engine(engine) or "codex"
    return _identity_descriptor(eng, role="reviewer",
                                name=f"{_engine_display(eng)} Reviewer",
                                description=REVIEWER_DESCRIPTION)


def build_planner_descriptor(engine: str) -> dict[str, Any]:
    """构造 Planner 身份描述符（engine 跟随入参；#50 身份泛化）。"""
    eng = _norm_engine(engine) or "codex"
    return _identity_descriptor(eng, role="planner",
                                name=f"{_engine_display(eng)} Planner",
                                description=PLANNER_DESCRIPTION)


#: 内置 Captain 身份（source_scope=builtin → 初始 trusted+available，幂等登记；
#: #50 前缺省 codex:*，保留向后兼容；动态引擎见 captain_agent_id() /
#: build_captain_descriptor()）
CAPTAIN_AGENT_ID = "codex:captain"
CAPTAIN_DESCRIPTOR: dict[str, Any] = build_captain_descriptor("codex")

#: T11 内置 Reviewer 身份（与开发者/ Captain 不同身份，合并不信任作者自评）
REVIEWER_AGENT_ID = "codex:reviewer"
REVIEWER_DESCRIPTOR: dict[str, Any] = build_reviewer_descriptor("codex")

#: T20 内置 Planner 身份（只读规划任务；与 captain/reviewer 不同身份，
#: 规划侧永不写文件——引擎沙箱 read-only）
PLANNER_AGENT_ID = "codex:planner"
PLANNER_DESCRIPTOR: dict[str, Any] = build_planner_descriptor("codex")

#: 五项就绪检查的顺序（reason 取第一个失败项的 evidence）
CHECK_ORDER = ("state", "flag", "breaker", "dependencies", "base_ci")

#: task_created 事件 result 字段中的 task_id（T + 12 位小写 hex，与 TaskManager 生成格式一致）
_TASK_CREATED_RESULT = re.compile(r"task_id=(T[0-9a-f]{12})")

#: T10 滚动并发：在飞状态集合（容量只数工厂 issue，不数 Dispatcher 任务池）
_INFLIGHT_STATES = ("CLAIMED", "DEVELOPING")


#: T15 重启核对：开发任务自动重试上限（超限 BLOCKED + 事件）
_MAX_DEV_RETRIES = 3

#: T24 重启核对：孤儿任务状态（属主进程已消失、任务级核对已落挂起态）。
#: queued 排除——任务池归 dispatcher pump 所有，工厂核对不动。
_ORPHAN_TASK_STATES = ("running", "waiting-approval", "interrupted")

#: T15 重启核对：在途状态集合（开发侧 + 评审侧）
_RECONCILE_STATES = ("CLAIMED", "DEVELOPING", "PR_OPEN", "REVIEWING")

#: T15 重启核对：事件 result 字段正则（评审任务 ID + PR 号 / PR 号）
_REVIEW_CREATED_RESULT = re.compile(r"review_task_id=(T[0-9a-f]{12});pr_number=(\d+)")
_PR_OPEN_NUMBER = re.compile(r"number=(\d+)")

# T23b stale-head 重评：从评审事件 result 提取 head_sha 前缀
_REVIEW_HEAD_SHA_RE = re.compile(r"head_sha=([0-9a-fA-F]+)")

#: 依赖解析回调（DependencyGate.unresolved；None = 未接，deps 检查直接放行）
DependencyCheck = Callable[[str, int], Awaitable[list[int]]]


#: #35 重启核对：恢复预算判定（total None = 无限预算，未耗尽）
def _recovery_budget_exhausted(attempts_used: int | None,
                              attempts_total: int | None) -> bool:
    return (attempts_total is not None
            and (attempts_used or 0) >= attempts_total)


def blocked_recovery_action(
        recovery_state: str | None, task_status: str | None,
        *, attempts_used: int | None = None, attempts_total: int | None = None,
        last_root_cause: str | None = None) -> str:
    """#35 纯判定：BLOCKED issue 恢复子态核对动作（fail-closed 优先级）。

    1. 无子态 → recovery-none（非恢复现场，核对不动作）
    2. WAITING_HUMAN → recovery-waiting-human（终态子态，先于 fatal 检查）
    3. last_root_cause ∈ RECOVERY_FATAL_CAUSES → recovery-fatal-frozen
       （先于 verifying，ADR-0007 fail-closed）
    4. RECOVERY_VERIFYING → recovery-verifying-wait（验证在途）
    5. 其余非 RECOVERING → recovery-none（防御，理论不可达）
    6. RECOVERING + 开发任务 completed → recovery-verify-advanced
       （推进验证，预算不阻验证）
    7. RECOVERING + 任务 failed/缺失：预算耗尽 → recovery-orphan-exhausted，
       否则 → recovery-orphan-recorded（只记台账，重派归工单 #36）
    8. 其余在途任务 → recovery-inflight-wait
    """
    if recovery_state is None:
        return "recovery-none"
    if recovery_state == "WAITING_HUMAN":
        return "recovery-waiting-human"
    if last_root_cause in RECOVERY_FATAL_CAUSES:
        return "recovery-fatal-frozen"
    if recovery_state == "RECOVERY_VERIFYING":
        return "recovery-verifying-wait"
    if recovery_state != "RECOVERING":
        return "recovery-none"
    if task_status == "completed":
        return "recovery-verify-advanced"
    if task_status in ("failed", None):
        if _recovery_budget_exhausted(attempts_used, attempts_total):
            return "recovery-orphan-exhausted"
        return "recovery-orphan-recorded"
    return "recovery-inflight-wait"


async def ensure_captain_identity(catalog: Any,
                                  engine: str | None = None) -> dict[str, Any]:
    """幂等把内置 Captain 登记进 AgentCatalog（builtin → trusted+available）。

    #50：engine 跟随工厂引擎（显式入参 > LD_FACTORY_ENGINE > codex）；
    main.py 既有调用不传参 → 行为不变（缺省 codex:captain）。
    """
    return await catalog.upsert_agent(
        build_captain_descriptor(resolve_factory_engine(engine)),
        change_kind="metadata")


async def ensure_reviewer_identity(catalog: Any,
                                   engine: str | None = None) -> dict[str, Any]:
    """T11 幂等把内置 Reviewer 登记进 AgentCatalog（builtin → trusted+available）。

    #50：engine 跟随工厂引擎（显式入参 > LD_FACTORY_ENGINE > codex）。
    """
    return await catalog.upsert_agent(
        build_reviewer_descriptor(resolve_factory_engine(engine)),
        change_kind="metadata")


async def ensure_planner_identity(catalog: Any,
                                  engine: str | None = None) -> dict[str, Any]:
    """T20 幂等把内置 Planner 登记进 AgentCatalog（builtin → trusted+available）。

    #50：engine 跟随工厂引擎（显式入参 > LD_FACTORY_ENGINE > codex）。
    """
    return await catalog.upsert_agent(
        build_planner_descriptor(resolve_factory_engine(engine)),
        change_kind="metadata")


def captain_instruction(*, repo_id: str, gh_issue_number: int,
                        branch: str, worktree_path: str) -> str:
    """Captain 任务的工作单提示词（执行面严格限定在 issue worktree 内）。"""
    return "\n".join([
        f"实现 {repo_id}#{gh_issue_number}（软件工厂 Captain 工作单）：",
        f"1. 在 {worktree_path} 中阅读并实现 {repo_id} 的 issue #{gh_issue_number}。",
        (f"2. 只在 {worktree_path}（分支 {branch}）内工作：不 push、不开 PR、"
        "不改其它分支、不碰凭据 / .env / CI 配置。"),
        ("3. 完成后本地 commit：Conventional Commits + 中文描述"
        "（例：feat(factory): T08 单 issue 垂直切片——ready 判定 → 派发 → 独立 PR）。"),
    ])


def review_instruction(*, repo_id: str, gh_issue_number: int, pr_number: int,
                      head_sha: str, branch: str,
                      worktree_path: str) -> str:
    """T11 独立评审任务工作单提示词（严格只读，verdict 绑定 head SHA）。"""
    return "\n".join([
        (f"独立评审 {repo_id}#{gh_issue_number} 的 PR #{pr_number}"
        "（软件工厂 Reviewer 工作单）："),
        (f"1. 在 {worktree_path} 中只读评审分支 {branch} 的 diff："
        "不写文件、不 push、不合并、不做任何修改。"),
        f"2. 评审基于当前 head {head_sha}；若 head 移动，结论作废需重评。",
        ("3. 回复末尾给出一行 JSON verdict（四要素必填）："
        f'{{"verdict": "pass|fail", "reason": "<非空理由>", '
        f'"head_sha": "{head_sha}"}}'),
    ])


def planner_instruction(*, repo_id: str, request_id: str,
                        description: str, clone_path: str,
                        existing_issues: list[dict] | None = None) -> str:
    """T20 Planner 只读规划任务工作单（Matt Pocock skills 按复杂度分流）。

    产出契约：回复末尾一个 JSON 对象（schema 见下），由 IntakeService.parse_plan
    校验；schema 不合 → 请求转 plan_failed（fail-closed）。

    T23：planner 在只读沙箱运行，无法调用 gh 或任何网络命令；
    existing_issues 非 None 时在工作单末尾追加预取 open issues 快照（intake 时刻取值）；
    为 None 时不追加（向后兼容既有测试）。
    """
    lines = [
        f"规划 {repo_id} 的 intake 请求 {request_id}（软件工厂 Planner 工作单）：",
        (f"1. 在 {clone_path} 中只读沙箱里分析需求（无法调用 gh 或任何网络命令；已有 issue 以本工作单末尾的预取快照为准，勿自行查询）："
         "不写文件、不改代码、不 push、不创建 issue / PR。"),
        f"2. 需求描述：{description}",
        ("3. 按任务复杂度选用 skills：简单 bug 修复 → 直接产出单 issue 方案；"
         "复杂功能 → to-spec / to-tickets（推荐粒度拆分）；拿不准 → ask-matt；"
         "需要原型验证 → prototype。只记录实际调用的 skill。"),
        ("4. 回复末尾给出一个 JSON 对象（整段合法 JSON，不要包裹在代码块外再写说明）："),
        ("{\"issues\":[{\"title\": \"...（唯一、≤120字）\",\n"
         "  \"body\": \"...（非空）\",\n"
         "  \"depends_on\": [ \"issue 标题\" 或正整数 gh 号 ]}],\n"
         " \"plan_summary\": \"...\",\n"
         " \"skills_used\": [\"实际调用的 skill 名\"]},"),
        ("   规则：issues 1..12 条；title 在批次内唯一；body 非空；"
         "depends_on 可省略（无依赖），字符串必须是本批内其它 issue 的 title，"
         "整数必须是仓库已存在的 gh issue 号；skills_used 可省略。"),
    ]
    if existing_issues is not None:
        lines.append(
            f"## 预取 open issues 快照（{repo_id}，intake 时刻取值；"
            "引用已有 issue 时 depends_on 直接写下列 gh 号，勿自行查询）：")
        if existing_issues:
            for it in existing_issues:
                lines.append(f"#{it.get('number')} {it.get('title')}")
        else:
            lines.append("（当前无 open issues）")
    return "\n".join(lines)


def parse_verdict(text: str | None) -> dict[str, str] | None:
    """T11 从评审任务结果文本提取结构化 verdict。

    四要素必填：verdict ∈ {pass, fail}、reason 非空、head_sha 非空；
    缺任一要素 → None（verdict 无效，fail-closed，issue 留在 REVIEWING）。
    """
    if not text:
        return None
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(text[idx:])
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        verdict = obj.get("verdict")
        reason = obj.get("reason")
        head = obj.get("head_sha")
        if (verdict in ("pass", "fail")
                and isinstance(reason, str) and reason.strip()
                and isinstance(head, str) and head.strip()):
            return {"verdict": verdict, "reason": reason, "head_sha": head}
    return None


def compute_sandbox_root(clone_path: str, worktree_root: str) -> str:
    """T18：子代理会话单一可写根（clone 与 worktree_root 的 LCA，大小写不敏感）。

    Windows 非提权沙箱要求 -C 可写根唯一：需同时覆盖主 clone 的共享 .git
    与任务 worktree（布局 B）。LCA 退化到仅剩盘符时退回 worktree_root
    （exec 受阻但 fail-closed，不放宽安全基线）。路径恒在 ntpath 规范域内计算，
    宿主 OS 为 Linux 时结果同样确定（CI 可测），Windows 行为不变。
    """
    a = [seg for seg in ntpath.normpath(clone_path).split(ntpath.sep) if seg]
    b = [seg for seg in ntpath.normpath(worktree_root).split(ntpath.sep) if seg]
    common: list[str] = []
    for pa, pb in zip(a, b):
        if pa.lower() == pb.lower():
            common.append(pa)
        else:
            break
    if len(common) <= 1:
        return worktree_root
    head, *rest = common
    # ntpath.join 对裸盘符段（"C:"）按 drive-relative 拼接（产出 "C:x" 形，
    # 非 rooted）；手构保证结果恒为 ntpath 域内 rooted 绝对形
    if head.endswith(":"):
        return head + ntpath.sep + ntpath.sep.join(rest)
    return ntpath.sep + ntpath.sep.join(common)


def _prev_error_tail(task: dict[str, Any], limit: int = 200) -> str:
    """#18：上一 run 错误尾部（failed task 的 error 字段，脱敏）。"""
    return redact_secrets(str(task.get("error") or "")).strip()[-limit:]


class SchedulerError(RuntimeError):
    """工厂调度器领域错误（项目/issue 配置缺失）。"""


class FactoryScheduler:
    """单 issue 垂直切片调度器：检查 → 认领 → worktree → 工厂引擎任务 → PR。"""

    def __init__(self, store: FactoryStore, gateway: GitHubGateway,
                 worktrees: WorktreeManager, task_manager: TaskManager, *,
                 git_runner: GitRunner | None = None, agent_id: str | None = None,
                 dependency_check: DependencyCheck | None = None,
                 rolling_limit: int = 2,
                 merge_controller: Any = None,
                 reporter: Any = None,
                 retry_cap: int | None = None,
                 retry_backoff_s: tuple[int, ...] | None = None,
                 recovery: Any = None,
                 engine: str | None = None,
                 engine_probe: Callable[[str], bool] | None = None,
                 engine_capabilities: Callable[[str], dict[str, Any]] | None = None,
                 ) -> None:
        self._store = store
        self._gateway = gateway
        self._worktrees = worktrees
        self._task_manager = task_manager
        self._git = git_runner or SubprocessGitRunner()
        # #50 工厂多引擎：引擎跟随 LD_FACTORY_ENGINE（缺省 codex，行为不变）；
        # captain 身份缺省 <engine>:captain（显式 agent_id 入参优先）
        self._engine = resolve_factory_engine(engine)
        self._agent_id = agent_id or captain_agent_id(self._engine)
        # #50 派发前置检查 / 能力读取缝（注入优先；缺省走 registry 探测 + 适配器能力面）
        self._engine_probe = engine_probe or _default_engine_probe()
        self._engine_capabilities = engine_capabilities or _default_engine_capabilities()
        self._dependency_check = dependency_check
        self._task_issue: dict[str, str] = {}
        # T11 独立评审：dev_task→review_task 映射 + 评审任务上下文
        # （评审走既有 TaskManager/Dispatcher，不造新运行时）
        self._review_tasks: dict[str, str] = {}
        self._review_context: dict[str, dict[str, Any]] = {}
        self._rolling_limit = max(1, int(rolling_limit))
        # T13 修复：合并控制器（可选）透传给熔断器，绿 CI 时归还合并锁
        self._merge_controller = merge_controller
        # 票 22：终态报告 reporter（透传给冷断器）
        self._reporter = reporter
        self._poll_lock = asyncio.Lock()

        # #19 失败三分类：run 级有界重试（瞬时）上限与 backoff 秒序列（可配置，
        # 默认 3 次 / 30s,2m,10m）；_pending_retries 存未触发的瞬时重试计时器
        self._retry_cap = int(retry_cap) if retry_cap is not None \
            else _MAX_DEV_RETRIES
        self._backoff_s = tuple(
            int(v) for v in (
                retry_backoff_s
                if retry_backoff_s is not None
                else DEFAULT_RETRY_BACKOFF_S))
        self._pending_retries: dict[str, dict[str, Any]] = {}
        # #36：恢复编排器（构造参数注入；main.py 走 attach_recovery 后构造注入）
        self._recovery = recovery

    @property
    def rolling_limit(self) -> int:
        """生效的在飞并发上限（构造入参 0 被钳制为 1；票 21 status API 暴露）。"""
        return self._rolling_limit

    # ---------- 就绪判定 ----------

    async def evaluate_readiness(self, issue_id: str) -> dict[str, Any]:
        """五项检查 state/flag/breaker/deps/base_ci；reason 为第一个失败项的 evidence。"""
        issue = await self._store.get_issue(issue_id)
        if issue is None:
            return {"ready": False, "issue_id": issue_id,
                    "checks": {}, "reason": "issue not found"}
        repo = issue["repo_id"]
        proj = await self._store.get_project(repo)
        if proj is None:
            raise SchedulerError(f"project {repo} 未登记")

        checks: dict[str, dict[str, Any]] = {}
        state_ok = issue["state"] == "READY"
        checks["state"] = {"pass": state_ok,
                          "evidence": f"issue state={issue['state']}"}

        flag = await self._store.is_factory_enabled(repo)
        checks["flag"] = {"pass": flag,
                          "evidence": f"factory flag enabled={flag} for {repo}"}

        # T13 熔断闸门：仓库级 CI 熔断激活时阻断新派发
        breaker_active = await self._store.is_integration_breaker_active(repo)
        checks["breaker"] = {
            "pass": not breaker_active,
            "evidence": f"integration breaker active={breaker_active} for {repo}",
        }

        if self._dependency_check is None:
            checks["dependencies"] = {"pass": True, "evidence": "T09 依赖 DAG 未接"}
        else:
            try:
                open_deps = await self._dependency_check(repo, issue["gh_issue_number"])
            except DependencyError as exc:
                checks["dependencies"] = {
                    "pass": False,
                    "evidence": (f"dependency validation failed ({exc.reason}): "
                                 f"{exc.detail}"),
                }
            else:
                checks["dependencies"] = {
                    "pass": not open_deps,
                    "evidence": (f"unresolved dependencies: {open_deps}" if open_deps
                                 else "no unresolved dependencies"),
                }

        runs = await self._gateway.read_checks(repo, proj["base_ref"])
        failed = [r for r in runs if r.get("conclusion") == "failure"]
        # stale=检查结论失效 并入 pending（保守闸门）；neutral=跑过非失败 不拦
        pending = [r for r in runs if r.get("conclusion") in (None, "stale")]
        ci_ok = not failed and not pending
        checks["base_ci"] = {
            "pass": ci_ok,
            "evidence": (f"base_ref={proj['base_ref']} checks total={len(runs)} "
                         f"failure={len(failed)} pending={len(pending)}"),
        }

        reason = None
        for name in CHECK_ORDER:
            if not checks[name]["pass"]:
                reason = checks[name]["evidence"]
                break
        return {"ready": reason is None, "issue_id": issue_id,
                "checks": checks, "reason": reason}

    # ---------- 派发 ----------

    async def _rolling_gate(self, issue_id: str) -> dict[str, Any] | None:
        """T10 容量门：在飞 ≥ 上限 → 记 dispatch_refused 记账事件并返回拒绝结果；None=放行。

        #71 每仓库并行度：limit 优先仓库级 max_parallel（feature_flags 热生效），
        未配置回落全局 rolling_limit；在飞计数按 issue 归属仓库过滤。
        """
        cur = await self._store.get_issue(issue_id)
        repo = cur["repo_id"] if cur else None
        limit = self._rolling_limit
        if repo is not None:
            try:
                cfg = await self._store.get_autonomy_config(repo)
            except KeyError:
                cfg = None
            if cfg and cfg.get("max_parallel"):
                limit = cfg["max_parallel"]
        inflight = await self.inflight_count(repo)
        if inflight < limit:
            return None
        cur_state = cur["state"] if cur else "missing"
        reason = (f"rolling limit {limit} reached "
                  f"(in-flight={inflight})")
        await self._store.append_event(
            "dispatch_refused", issue_id, cur_state, cur_state,
            idem_key=f"dispatch-refused:{issue_id}:rolling-limit",
            result=reason)
        return {"dispatched": False, "issue_id": issue_id, "reason": reason}

    def _engine_mounted(self) -> bool:
        """#50 派发前置检查：工厂引擎是否挂载（探测缝可注入；探测抛错 → 视同未挂载）。"""
        try:
            return bool(self._engine_probe(self._engine))
        except Exception:  # noqa: BLE001 — 探测抛错 fail-closed（宁可滞留，不可派发不存在的引擎）
            return False

    def _thread_resume(self, engine: str | None) -> bool:
        """#50：引擎能否在既有线程上续行（能力面 thread_resume；保守缺省 False）。"""
        try:
            return bool(
                self._engine_capabilities(engine or "").get("thread_resume", False))
        except Exception:  # noqa: BLE001 — 能力读取抛错 → 不 resume（回退新建任务）
            return False

    async def dispatch(self, issue_id: str) -> dict[str, Any]:
        """公开派发入口：滚动并发锁下串行，委托 _dispatch_locked。"""
        async with self._poll_lock:
            return await self._dispatch_locked(issue_id)

    async def _dispatch_locked(self, issue_id: str) -> dict[str, Any]:
        """容量门先于 ready 判定；非 ready 仅记 dispatch_refused 记账事件（不迁移）；
        ready 走 认领→worktree→工厂引擎任务→DEVELOPING。

        #50 派发前置检查（容量门之前）：工厂引擎未挂载 → fail-closed——issue
        滞留原状态、dispatch_refused 记原因、不创建任务、不抛错、绝不静默
        回退其它引擎。
        """
        if not self._engine_mounted():
            cur_issue = await self._store.get_issue(issue_id)
            cur_state = cur_issue["state"] if cur_issue else "missing"
            reason = (f"engine unavailable: {self._engine}"
                      "（LD_FACTORY_ENGINE 未挂载，拒绝派发）")
            await self._store.append_event(
                "dispatch_refused", issue_id, cur_state, cur_state,
                idem_key=f"dispatch-refused:{issue_id}:engine-unavailable",
                result=reason)
            return {"dispatched": False, "issue_id": issue_id, "reason": reason}
        gated = await self._rolling_gate(issue_id)
        if gated is not None:
            return gated
        ev = await self.evaluate_readiness(issue_id)
        if not ev["ready"]:
            first_fail = next(
                (n for n in CHECK_ORDER if not ev["checks"].get(n, {}).get("pass")),
                "state")
            cur = await self._store.get_issue(issue_id)
            cur_state = cur["state"] if cur else "missing"
            # 记账事件（不迁移状态）：from/to 记 issue 当前状态
            await self._store.append_event(
                "dispatch_refused", issue_id, cur_state, cur_state,
                idem_key=f"dispatch-refused:{issue_id}:{first_fail}",
                result=ev["reason"])
            return {"dispatched": False, "issue_id": issue_id,
                    "reason": ev["reason"]}

        issue = await self._store.get_issue(issue_id)
        if issue is None:
            raise SchedulerError(f"issue {issue_id} 不存在")
        repo = issue["repo_id"]
        gh_no = issue["gh_issue_number"]
        proj = await self._store.get_project(repo)
        if proj is None:
            raise SchedulerError(f"project {repo} 未登记")

        try:
            await self._store.transition_issue(
                issue_id, "CLAIMED", idem_key=f"dispatch:{issue_id}")
        except IllegalTransition:
            return {"dispatched": False, "issue_id": issue_id,
                    "reason": f"issue {issue_id} 已认领/派发，拒绝重复"}

        branch = f"factory/issue-{gh_no}"
        path = str(Path(proj["worktree_root"]) / f"issue-{gh_no}")
        try:
            rec = await self._worktrees.create(
                issue_id, branch, path, proj["base_ref"],
                proj["local_clone_path"])
        except WorktreeError as exc:
            await self._store.transition_issue(
                issue_id, "BLOCKED", idem_key=f"worktree-failed:{issue_id}")
            await self._store.append_event(
                "worktree_failed", issue_id, "CLAIMED", "BLOCKED",
                idem_key=f"worktree-failed:{issue_id}",
                result=redact_secrets(str(exc))[-120:])
            return {"dispatched": False, "issue_id": issue_id,
                    "reason": f"worktree: {redact_secrets(str(exc))[-120:]}"}

        task = await self._task_manager.create_task(
            instruction=captain_instruction(
                repo_id=repo, gh_issue_number=gh_no,
                branch=branch, worktree_path=rec["path"]),
            engine=self._engine,
            workspace=rec["path"],
            sandbox_root=compute_sandbox_root(
                proj["local_clone_path"], proj["worktree_root"]),
            writes_authorized=True,
            agent_id=self._agent_id,
        )
        task_id = task["task_id"]
        run_id = task["runs"][0]["run_id"]
        await self._store.append_event(
            "task_created", issue_id, "CLAIMED", "DEVELOPING",
            idem_key=f"task-created:{issue_id}",
            result=(f"task_id={task_id};run_id={run_id};"
                    f"branch={branch};worktree={rec['path']}"),
            task_id=task_id, run_id=run_id)
        await self._store.transition_issue(
            issue_id, "DEVELOPING", idem_key=f"dispatch-developing:{issue_id}")
        self._task_issue[task_id] = issue_id
        return {"dispatched": True, "issue_id": issue_id, "task_id": task_id,
                "run_id": run_id, "branch": branch, "worktree_path": rec["path"]}

    # ---------- 滚动并发（T10） ----------

    async def inflight_count(self, repo_id: str | None = None) -> int:
        """在飞工厂 issue 数（CLAIMED + DEVELOPING），与 Dispatcher 任务池独立。

        #71：repo_id 给定时按仓库过滤（每仓库容量门用）；None = 全仓库。

        显式 for 循环（不用 sum + 含 await 的生成器表达式）：后者会被 CPython
        编译为 async 生成器表达式，sum() 无法同步迭代而报
        'async_generator' object is not iterable。
        """
        total = 0
        for st in _INFLIGHT_STATES:
            total += len(await self._store.list_issues(repo_id, state=st))
        return total

    async def poll(self) -> list[dict[str, Any]]:
        """稳定顺序扫描 + 容量门补位派发（唯一自动补位入口）。

        按 enabled 仓库 × READY issue（gh_issue_number 升序）扫描；任务终态
        （on_task_state）后调用，工厂任务结束释放额度即补位下一个。
        """
        async with self._poll_lock:
            # T13 修复：锁内先复核在飞 VERIFYING_BASE（live trigger），再派发
            await self._verify_bases_locked()
            # 远端 issue 发现：把该仓库尚未入台账的 open issue 登记为 PLANNING；
            # 后续晋级交给下方 _promote_planning_locked 既有逻辑
            await self._discover_remote_issues()
            # T23：规划晋级——PLANNING/WAITING_DEPENDENCY issue 过依赖闸门
            # 晋级 READY/WAITING_DEPENDENCY；闸门未接或校验失败 fail-closed
            # （仅记账事件，不做状态迁移）
            await self._promote_planning_locked()
            # T23b：stale-head 重评——WAITING_CI head 移动则重派独立评审
            # （fail-closed；与 poll 同锁，串行于主循环）
            await self._redispatch_stale_reviews_locked()
            results: list[dict[str, Any]] = []
            for project in await self._store.list_projects():
                repo_id = project["repo_id"]
                if not await self._store.is_factory_enabled(repo_id):
                    continue
                # T15 暂停标志门——暂停仓库跳过派发
                if await self._store.is_repo_paused(repo_id):
                    continue
                for issue in await self._store.list_issues(
                        repo_id, state="READY"):
                    r = await self._dispatch_locked(issue["issue_id"])
                    results.append(r)
                    if not r["dispatched"] and "rolling limit" in r.get("reason", ""):
                        break
                # #58：NEEDS_FIX 修复环（设计 §6.3 NEEDS_FIX → DEVELOPING）——
                # 评审失败后回修复链，READY 派发后的剩余容量内消费
                for issue in await self._store.list_issues(
                        repo_id, state="NEEDS_FIX"):
                    r = await self._fix_cycle_locked(issue["issue_id"])
                    results.append(r)
                    if not r["dispatched"] and "rolling limit" in r.get("reason", ""):
                        break
            return results

    async def _fix_cycle_locked(self, issue_id: str) -> dict[str, Any]:
        """#58：单 issue NEEDS_FIX 修复环（poll 锁内调用）。

        设计 §6.3：REVIEWING/WAITING_CI → NEEDS_FIX → DEVELOPING。闸门语义：
        重试耗尽 → BLOCKED + task_retry_exhausted（有界，监控可见）；仓库
        熔断激活 → 跳过（同 paused，不记事件）；容量门满 → rolling-limit
        拒绝（记账事件）；无任务史 → BLOCKED（NEEDS_FIX 必follow dev，缺失
        异常，fail-closed）；最新 dev 任务在途 → 跳过（防重复做功）。
        """
        row = await self._store.get_issue(issue_id)
        if row is None or row["state"] != "NEEDS_FIX":
            return {"dispatched": False, "issue_id": issue_id,
                    "reason": "not-needs-fix"}
        retries = len(await self._store.events("task_retry", issue_id))
        if retries >= self._retry_cap:
            await self._block_issue(
                row, "fix-retry-exhausted", "task_retry_exhausted",
                f"retry-exhausted: 修复环自动重试 {retries} 次耗尽"
                f"（上限 {self._retry_cap}），BLOCKED")
            return {"dispatched": False, "issue_id": issue_id,
                    "reason": "retry-exhausted"}
        if await self._store.is_integration_breaker_active(row["repo_id"]):
            return {"dispatched": False, "issue_id": issue_id,
                    "reason": "breaker-active"}
        gated = await self._rolling_gate(issue_id)
        if gated is not None:
            return gated
        task = await self._last_dev_task(issue_id)
        if task is None:
            return await self._block_issue(
                row, "fix-no-task-history", "task_missing",
                "NEEDS_FIX 无开发任务史（评审必follow开发，缺失异常），BLOCKED")
        if task.get("status") in ("queued", "running"):
            return {"dispatched": False, "issue_id": issue_id,
                    "reason": "dev-inflight"}
        out = await self._retry_dev_task(row, task, class_tag="review-fix")
        return {"dispatched": True, "issue_id": issue_id, "result": out}

    def attach_recovery(self, recovery: Any) -> None:
        """#36 恢复编排器注入（duck typing；后构造注入避免 scheduler↔recovery 环）。"""
        self._recovery = recovery

    async def recovery_tick(self) -> list[dict[str, Any]]:
        """#36 恢复编排入口（poll 锁外调用；持锁调用会自死锁）。"""
        if self._recovery is None:
            return []
        return await self._recovery.run_cycle()

    # ---------- remote issue discovery (PLANNING) ----------

    async def _discover_remote_issues(self) -> None:
        """Register remote open issues missing from the local ledger.

        Lock-internal; switch: repo-level flag issue_discovery (default True,
        off-able per repo).  gh api failure only warns, does not break poll;
        dedup via register_issue (repo, gh_no) uniqueness; first registration
        writes the None->PLANNING event (same idem key not rewritten); the
        same-poll promotion is handed to _promote_planning_locked.
        """
        for project in await self._store.list_projects():
            repo_id = project["repo_id"]
            if not await self._store.is_factory_enabled(repo_id):
                continue
            if await self._store.is_repo_paused(repo_id):
                continue
            flags = await self._store.get_feature_flags(repo_id)
            if not flags.get("issue_discovery", True):
                continue
            try:
                open_issues = await self._gateway.list_open_issues(repo_id, 100)
            except GhError as e:
                logger.warning(
                    "remote issue discovery failed (skip round) %s: %s",
                    repo_id, e)
                continue
            known = {i["gh_issue_number"]
                     for i in await self._store.list_issues(repo_id)}
            for item in open_issues:
                gh_no = item.get("number")
                if not isinstance(gh_no, int) or gh_no in known:
                    continue
                await self._store.register_issue(
                    repo_id, None, gh_no,
                    idem_key=f"issue-discover:{repo_id}:{gh_no}")
                logger.info(
                    "remote issue registered to ledger %s#%s",
                    repo_id, gh_no)


    # ---------- T23：规划晋级（PLANNING → 闸门判定 → READY） ----------

    async def promote_planning(self) -> None:
        """规划晋级公开入口（持派发锁；poll / 测试直调共用路径）。"""
        async with self._poll_lock:
            await self._promote_planning_locked()

    async def _promote_planning_locked(self) -> None:
        """按仓库晋级 PLANNING/WAITING_DEPENDENCY（锁内；poll / 公开入口共用）。

        依赖闸门判定：无未交付依赖 → READY；有未交付依赖 → WAITING_DEPENDENCY。
        fail-closed：闸门未接（dependency_check=None）或校验失败只写
        planning_refused 记账事件、不做状态迁移；事件幂等键防逐 tick 重复；
        迁移走 CAS（transition_issue 幂等键），重入/并发无副作用。
        """
        for project in await self._store.list_projects():
            repo_id = project["repo_id"]
            if not await self._store.is_factory_enabled(repo_id):
                continue
            # T15 暂停标志门——暂停仓库跳过规划晋级
            if await self._store.is_repo_paused(repo_id):
                continue
            pending = (await self._store.list_issues(repo_id, state="PLANNING")
                       + await self._store.list_issues(
                           repo_id, state="WAITING_DEPENDENCY"))
            for issue in pending:
                await self._promote_one_locked(issue["issue_id"])

    async def _promote_one_locked(self, issue_id: str) -> None:
        """单 issue 晋级（锁内）：闸门判定 → 迁移 → planning_promoted 记账。"""
        issue = await self._store.get_issue(issue_id)
        if issue is None or issue["state"] not in (
                "PLANNING", "WAITING_DEPENDENCY"):
            return
        repo = issue["repo_id"]
        gh_no = issue["gh_issue_number"]
        cur_state = issue["state"]
        if self._dependency_check is None:
            await self._store.append_event(
                "planning_refused", issue_id, cur_state, cur_state,
                idem_key=f"plan-promote-refused:{issue_id}:{cur_state}",
                result="dependency gate unconnected (fail-closed)")
            return
        try:
            unresolved = await self._dependency_check(repo, gh_no)
        except DependencyError as exc:
            await self._store.append_event(
                "planning_refused", issue_id, cur_state, cur_state,
                idem_key=f"plan-promote-refused:{issue_id}:{cur_state}",
                result=(f"dependency validation failed ({exc.reason}): "
                        f"{exc.detail}"))
            return
        target = "WAITING_DEPENDENCY" if unresolved else "READY"
        if cur_state == target:
            return
        try:
            await self._store.transition_issue(
                issue_id, target,
                idem_key=f"plan-promote:{issue_id}:{cur_state}")
        except IllegalTransition:
            return
        await self._store.append_event(
            "planning_promoted", issue_id, cur_state, target,
            idem_key=f"plan-promote:{issue_id}:{cur_state}",
            result=(f"unresolved dependencies: {unresolved}"
                    if unresolved else "no unresolved dependencies"))

    # ---------- T13 修复：在飞基线 CI 复核 ----------

    async def verify_bases(self) -> list[dict[str, Any]]:
        """T17 编排入口：复核在飞 VERIFYING_BASE issue（持派发锁）。"""
        async with self._poll_lock:
            return await self._verify_bases_locked()

    async def _verify_bases_locked(self) -> list[dict[str, Any]]:
        """复核在飞 VERIFYING_BASE（锁内调用；poll / verify_bases 共用路径）。

        绿 CI -> DONE + 释放合并锁；红 CI -> INTEGRATION_FAILED
        + 仓库级熔断（不自动恢复）；幂等稳定键。
        """
        breaker = IntegrationBreaker(
            self._store, self._gateway, self._merge_controller,
            reporter=self._reporter)
        out: list[dict[str, Any]] = []
        for project in await self._store.list_projects():
            repo_id = project["repo_id"]
            if not await self._store.is_factory_enabled(repo_id):
                continue
            # T15 暂停标志门——暂停仓库跳过基线复核
            if await self._store.is_repo_paused(repo_id):
                continue
            for issue in await self._store.list_issues(
                    repo_id, state="VERIFYING_BASE"):
                res = await breaker.verify_base_ci(issue["issue_id"])
                out.append({"issue_id": issue["issue_id"], **res})
        return out

    # ---------- 收尾（一 issue 一 PR） ----------

    async def _verify_pr_identity(
        self, issue_id: str, cycle_token: str, repo: str, branch: str,
        base_ref: str, pr: dict[str, Any],
    ) -> dict[str, Any] | None:
        """#7 Part 1：find/create_pr 后复读 6 项身份；全过返回 None。

        任一失败（含复读 GhError/404）fail-closed：issue 转 BLOCKED、记
        pr_identity_rejected 阻塞事件（写明原因）并返回失败结果；不写
        pr_open、不派发 reviewer、不进 CI/合并。
        cycle_token：#60 周期令牌（最新 run_id），幂等键按周期作用域。
        """
        try:
            reread = await self._gateway.read_pr(repo, pr["number"])
        except GhError as exc:
            identity_reasons = [f"PR 复读失败: {redact_secrets(str(exc))[-120:]}"]
        else:
            identity_reasons = verify_pr_identity(
                reread, repo=repo, head_ref=branch, base_ref=base_ref)
        if identity_reasons:
            identity_tail = redact_secrets(";".join(identity_reasons))[-120:]
            await self._store.transition_issue(
                issue_id, "BLOCKED",
                idem_key=f"pr-identity:{issue_id}:{cycle_token}")
            await self._store.append_event(
                "pr_identity_rejected", issue_id, "PR_OPEN", "BLOCKED",
                idem_key=f"pr-identity:{issue_id}:{cycle_token}",
                result=identity_tail)
            return {"finished": False, "issue_id": issue_id,
                    "task_id": cycle_token,
                    "reason": f"PR 身份复读失败: {identity_tail}"}
        return None

    async def _cycle_token(self, task_id: str) -> str:
        """#60：周期令牌 = 任务最新 run_id（每次 followup/重试新增 Run，
        即一个新开发周期）。

        T24 周期级幂等键原按 task_id 作用域，前提是「新周期 = 新 task」；
        #58 修复环的 resume 路径复用同一 task_id（新增 Run），任务作用域
        键跨周期碰撞：第二周期的 pr-open / reviewing 迁移被幂等重放跳过，
        issue 卡 DEVELOPING、评审 verdict 被 finish_review_task 状态门丢弃。
        改按 Run 作用域后：同周期重复调用仍去重（同 Run 同键），新周期
        放行（新 Run 新键）。任务无 run 史（异常）回退 task_id（旧行为）。
        """
        try:
            runs = await self._task_manager.get_runs(task_id)
        except Exception as exc:  # noqa: BLE001  fail-soft：run 史不可读回退旧键形
            logger.warning("周期令牌读取失败（回退 task_id）: %s %s",
                           task_id, exc)
            return task_id
        return runs[-1]["run_id"] if runs else task_id

    async def _finish_reentry_guard(self, issue_id: str, task_id: str
                                    ) -> tuple[dict[str, Any] | None,
                                               dict[str, Any] | None, bool]:
        """#55：finish_dev_task 入口守卫，返回 (no-op 结果, issue, 重入标记)。

        no-op 结果非 None → 调用方零副作用直接返回；重入标记 True =
        state==PR_OPEN 且无 pr_open 事件（上次收尾停在 PR 创建之前：
        pr_failed / pr_identity_rejected），允许重入收尾链——push 幂等、
        find/create/verify 续走；已有 pr_open 事件则评审侧链自有归属，
        保持零副作用 no-op。否则此类 issue 一旦解除就被评审重派弹回
        pr-number-missing，无法经既定通道恢复。
        """
        issue = await self._store.get_issue(issue_id)
        if issue is None:
            return ({"finished": False, "issue_id": issue_id,
                     "task_id": task_id,
                     "reason": "issue state=missing，跳过"}, None, False)
        reentry = (issue["state"] == "PR_OPEN"
                   and not await self._store.events("pr_open", issue_id))
        if not reentry and issue["state"] != "DEVELOPING":
            return ({"finished": False, "issue_id": issue_id,
                     "task_id": task_id,
                     "reason": f"issue state={issue['state']}，跳过"},
                    issue, False)
        return (None, issue, reentry)

    async def finish_dev_task(self, issue_id: str, task_id: str) -> dict[str, Any]:
        """DEVELOPING 的 issue：push 分支 + 开 PR；非 DEVELOPING 零副作用 no-op。

        T24：周期级幂等键按开发周期作用域（#60：周期令牌=最新 run_id，
        resume 路径复用 task_id 时键仍按周期翻新）——重试/修复/重启后的
        新开发周期可再次走完整条收尾链；同 head 分支已有 PR 时复用
        （find_open_pr），不重复创建。

        #55 例外见 _finish_reentry_guard：PR_OPEN 无 pr_open 事件时重入。
        """
        noop, issue, reentry = await self._finish_reentry_guard(
            issue_id, task_id)
        if noop is not None:
            return noop
        repo = issue["repo_id"]
        gh_no = issue["gh_issue_number"]
        proj = await self._store.get_project(repo)
        if proj is None:
            raise SchedulerError(f"project {repo} 未登记")
        branch = f"factory/issue-{gh_no}"
        # #60：周期令牌 = 最新 run_id——resume 路径复用 task_id，
        # 任务作用域幂等键会跨周期碰撞（第二周期迁移被跳过）
        token = await self._cycle_token(task_id)

        push = await self._git.run(
            ["-C", proj["local_clone_path"], "push", "-u", "origin", branch])
        if not push.ok:
            tail = redact_secrets(((push.stderr or push.stdout) or "").strip())[-120:]
            await self._store.transition_issue(
                issue_id, "BLOCKED",
                idem_key=f"push-failed:{issue_id}:{token}")
            await self._store.append_event(
                "push_failed", issue_id, "DEVELOPING", "BLOCKED",
                idem_key=f"push-failed:{issue_id}:{token}", result=tail)
            return {"finished": False, "issue_id": issue_id, "task_id": task_id,
                    "reason": f"push 失败: {tail}"}

        if not reentry:
            try:
                await self._store.transition_issue(
                    issue_id, "PR_OPEN",
                    idem_key=f"pr-open:{issue_id}:{token}")
            except IllegalTransition:
                return {"finished": False, "issue_id": issue_id, "task_id": task_id,
                        "reason": "issue 非 DEVELOPING，跳过"}
        try:
            # T24 re-entry：同 head 分支已有 PR（重试/修复/重启后重入）
            # 则复用，避免 gh pr create 重复创建失败（fail-closed 不变）
            pr = await self._gateway.find_open_pr(repo, branch)
            if pr is None:
                pr = await self._gateway.create_pr(
                    repo, title=f"[factory] #{gh_no} ({repo})",
                    head=branch, base=proj["base_ref"],
                    body=(f"软件工厂 Captain 自动工作单（一 issue 一 PR）。\n\n"
                          f"Closes #{gh_no}"))
        except GhError as exc:
            await self._store.transition_issue(
                issue_id, "BLOCKED",
                idem_key=f"pr-failed:{issue_id}:{token}")
            await self._store.append_event(
                "pr_failed", issue_id, "PR_OPEN", "BLOCKED",
                idem_key=f"pr-failed:{issue_id}:{token}",
                result=redact_secrets(str(exc))[-120:])
            pr_tail = redact_secrets(str(exc))[-120:]
            return {"finished": False, "issue_id": issue_id, "task_id": task_id,
                    "reason": f"PR 失败: {pr_tail}"}
        # #7 Part 1：PR 身份复读门禁——find/create 后复读 6 项身份（仓库归属、
        # state=open、head.ref=factory/issue-N、拒 fork、base.ref=项目 base_ref、
        # head.sha 非空），全过才写 pr_open 事件并派发 reviewer；任一失败
        # fail-closed：记 pr_identity_rejected 阻塞事件，不派发、不进 CI/合并
        rejected = await self._verify_pr_identity(
            issue_id, token, repo, branch, proj["base_ref"], pr)
        if rejected is not None:
            return rejected
        await self._store.append_event(
            "pr_open", issue_id, "PR_OPEN", "PR_OPEN",
            idem_key=f"pr-opened:{issue_id}:{token}",
            result=f"pr={pr['url']};number={pr['number']}",
            pr_number=pr["number"])
        # T11：PR head 稳定后自动派发独立评审任务
        try:
            review = await self._dispatch_review(issue_id, task_id, pr["number"])
        except GhError as exc:
            await self._store.append_event(
                "review_dispatch_read_failed", issue_id, "PR_OPEN", "PR_OPEN",
                idem_key=(f"review-dispatch-read-failed:{issue_id}"
                         f":{pr['number']}"),
                result=redact_secrets(str(exc))[-120:])
            review = {"review_task_id": None,
                     "reason": "PR head 读取失败，评审未派发"}
        return {"finished": True, "issue_id": issue_id, "task_id": task_id,
                "pr_url": pr["url"], "pr_number": pr["number"],
                "review_task_id": review["review_task_id"]}

    # ---------- T11 独立评审 ----------

    async def _dispatch_review(self, issue_id: str, dev_task_id: str,
                              pr_number: int,
                              *, stale_head: str | None = None
                              ) -> dict[str, Any]:
        """T11 PR head 稳定后派发独立评审任务（fail-closed）。

        评审任务走既有 TaskManager/Dispatcher（不造新运行时）：评审者身份与
        开发者不同、不授权写、verdict 绑定当前 head SHA。head 读不到时不派发、
        记 review_unboundable 事件（issue 留在 PR_OPEN，合入门 T12 fail-closed）。
        重复调用（重评）时 issue 已处 REVIEWING，迁移 CAS 被拒属预期路径。
        """
        issue = await self._store.get_issue(issue_id)
        if issue is None:
            return {"review_task_id": None, "reason": f"issue {issue_id} 不存在"}
        repo = issue["repo_id"]
        gh_no = issue["gh_issue_number"]
        proj = await self._store.get_project(repo)
        if proj is None:
            raise SchedulerError(f"project {repo} 未登记")
        pr = await self._gateway.read_pr(repo, pr_number)
        head_sha = (pr or {}).get("head", {}).get("sha")
        if not head_sha:
            await self._store.append_event(
                "review_unboundable", issue_id, issue["state"], issue["state"],
                idem_key=f"review-unboundable:{issue_id}:{pr_number}",
                result=f"无法读取 PR #{pr_number} head SHA，评审未派发")
            return {"review_task_id": None,
                    "reason": "PR head 不可读，评审未派发"}

        from_state = issue["state"]
        # T23b：stale 重评按 head 幂等键（同 head 去重；新 head 放行）；
        # T24：首评键按 dev task 作用域（重试/新开发周期可再派发评审，
        # 同周期重复调用仍去重）；#60：dev-task 分支改周期令牌（最新
        # run_id）——resume 路径复用 task_id，任务作用域键跨周期碰撞会
        # 跳过 REVIEWING 迁移（issue 卡 DEVELOPING）
        if stale_head:
            idem = f"reviewing:{issue_id}:{stale_head}"
        else:
            idem = (f"reviewing:{issue_id}:"
                    f"{await self._cycle_token(dev_task_id)}")
        try:
            await self._store.transition_issue(
                issue_id, "REVIEWING", idem_key=idem)
        except (IllegalTransition, ConcurrentModificationError):
            cur = await self._store.get_issue(issue_id)
            if cur is None or cur["state"] != "REVIEWING":
                state = cur["state"] if cur else "missing"
                await self._store.append_event(
                    "review_dispatch_skipped", issue_id, state, state,
                    idem_key=f"review-skip:{issue_id}:{pr_number}",
                    result=f"issue state={state}，评审派发跳过")
                return {"review_task_id": None,
                        "reason": f"issue state={state}，评审派发跳过"}
        branch = f"factory/issue-{gh_no}"
        worktree = str(Path(proj["worktree_root"]) / f"issue-{gh_no}")
        task = await self._task_manager.create_task(
            instruction=review_instruction(
                repo_id=repo, gh_issue_number=gh_no, pr_number=pr_number,
                head_sha=head_sha, branch=branch, worktree_path=worktree),
            engine=self._engine,
            workspace=worktree,
            sandbox_root=compute_sandbox_root(
                proj["local_clone_path"], proj["worktree_root"]),
            writes_authorized=False,
            agent_id=reviewer_agent_id(self._engine),
        )
        review_task_id = task["task_id"]
        self._review_tasks[dev_task_id] = review_task_id
        self._review_context[review_task_id] = {
            "issue_id": issue_id, "dev_task": dev_task_id,
            "pr_number": pr_number, "worktree": worktree, "branch": branch,
        }
        await self._store.append_event(
            "review_task_created", issue_id, from_state, "REVIEWING",
            idem_key=f"review-created:{issue_id}:{review_task_id}",
            result=(f"review_task_id={review_task_id};pr_number={pr_number};"
                    f"head_sha={head_sha}"),
            # #76：评审任务 ID 落类型化列（prose 字节不变）；task_map()
            # 已按 kind 排除本事件，评审任务不会泄漏进开发路由表
            task_id=review_task_id,
            pr_number=pr_number, head_sha=head_sha)
        return {"review_task_id": review_task_id}

    async def finish_review_task(self, review_task_id: str) -> dict[str, Any] | None:
        """T11 评审任务 completed：verdict 四要素校验 + head SHA 绑定。

        pass → WAITING_CI；fail → NEEDS_FIX；verdict 无效或 head 已移动 →
        旧 verdict 作废（issue 留 REVIEWING）并自动重评。
        T23b：双门（REVIEWING/WAITING_CI）——stale 重评任务在途时前序
        verdict 可能已把 issue 推到 WAITING_CI；按 head 幂等键重入。
        """
        ctx = self._review_context.get(review_task_id)
        if ctx is None:
            return None
        issue_id = ctx["issue_id"]
        issue = await self._store.get_issue(issue_id)
        if (issue is None
                or issue["state"] not in ("REVIEWING", "WAITING_CI")):
            return None
        from_state = issue["state"]
        task = await self._task_manager.get_task(review_task_id)
        verdict = parse_verdict((task or {}).get("result"))
        try:
            pr = await self._gateway.read_pr(issue["repo_id"], ctx["pr_number"])
        except GhError as exc:
            await self._store.append_event(
                "review_read_failed", issue_id, from_state, from_state,
                idem_key=f"review-read-failed:{issue_id}:{review_task_id}",
                result=redact_secrets(str(exc))[-120:])
            return {"finished": False, "issue_id": issue_id,
                    "reason": "PR 复读失败，verdict 未接受"}
        current_head = (pr or {}).get("head", {}).get("sha")
        if not current_head:
            try:
                await self._store.transition_issue(
                    issue_id, "BLOCKED", idem_key=f"pr-missing:{issue_id}")
            except (IllegalTransition, ConcurrentModificationError):
                pass  # 并发已推进：事件仍记账（幂等键去重）
            await self._store.append_event(
                "pr_missing", issue_id, from_state, "BLOCKED",
                idem_key=f"pr-missing:{issue_id}",
                result=f"PR #{ctx['pr_number']} 不存在，评审受阻")
            return {"finished": False, "issue_id": issue_id,
                    "reason": "PR 不存在"}
        if verdict is None or verdict["head_sha"] != current_head:
            await self._store.append_event(
                "review_verdict_stale", issue_id, from_state, from_state,
                idem_key=f"review-stale:{issue_id}:{review_task_id}",
                result=(f"verdict_invalid={verdict is None};"
                       f"verdict_head={verdict['head_sha'] if verdict else '-'};"
                       f"current_head={current_head}"))
            re_review = await self._dispatch_review(
                issue_id, ctx["dev_task"], ctx["pr_number"],
                stale_head=current_head)
            if re_review.get("review_task_id") is None:
                return {"finished": False, "issue_id": issue_id,
                        "reason": "verdict 无效或 head 已移动，"
                                  "重评未派发（head 不可读）"}
            return {"finished": False, "issue_id": issue_id,
                    "reason": "verdict 无效或 head 已移动，已派发重评"}
        to_state = "WAITING_CI" if verdict["verdict"] == "pass" else "NEEDS_FIX"
        # T23b：verdict 事件按 head 幂等键；新 head 放行
        idem = f"review-{verdict['verdict']}:{issue_id}:{current_head}"
        try:
            await self._store.transition_issue(
                issue_id, to_state, idem_key=idem)
        except (IllegalTransition, ConcurrentModificationError):
            pass  # 并发已推进：事件仍记账（幂等键去重）
        prefix = f"head_sha={current_head};"
        # head_sha 前缀保留为 prose 证据契约（面板展示 / 契约测试；
        # #76 起控制器已改读类型化 head_sha 列）；reason 超长仅截尾，总长 ≤120
        result = prefix + redact_secrets(verdict["reason"])[: 120 - len(prefix)]
        await self._store.append_event(
            "review_passed" if to_state == "WAITING_CI" else "review_failed",
            issue_id, from_state, to_state,
            idem_key=idem,
            result=result,
            pr_number=ctx["pr_number"], head_sha=current_head)
        return {"finished": True, "issue_id": issue_id,
                "task_id": review_task_id, "to_state": to_state}

    async def on_review_task_failed(self, review_task_id: str,
                                    error: str) -> None:
        """T11/T23b 评审任务失败：REVIEWING/WAITING_CI → BLOCKED（fail-closed）。

        T23b：双门——stale 重评任务在途时 issue 可能已处 WAITING_CI；
        按实际 from_state 记账，事件幂等键不变（同任务失败只记一次）。
        """
        ctx = self._review_context.get(review_task_id)
        if ctx is None:
            return
        issue_id = ctx["issue_id"]
        issue = await self._store.get_issue(issue_id)
        if issue is None or issue["state"] not in ("REVIEWING", "WAITING_CI"):
            return
        from_state = issue["state"]
        try:
            await self._store.transition_issue(
                issue_id, "BLOCKED", idem_key=f"review-task-failed:{issue_id}")
        except (IllegalTransition, ConcurrentModificationError):
            return
        await self._store.append_event(
            "review_task_failed", issue_id, from_state, "BLOCKED",
            idem_key=f"review-task-failed:{issue_id}",
            result=redact_secrets(error)[-120:])

    # ---------- T23b stale-head 重评 ----------

    async def redispatch_stale_reviews(self) -> list[dict[str, Any]]:
        """T23b 入口：WAITING_CI issue head 移动则重派独立评审。

        由主调度循环调用（与 poll 同锁）；fail-closed——单个 issue 异常
        仅记账不阻塞循环。
        """
        async with self._poll_lock:
            return await self._redispatch_stale_reviews_locked()

    async def _redispatch_stale_reviews_locked(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for project in await self._store.list_projects():
            repo_id = project["repo_id"]
            if not await self._store.is_factory_enabled(repo_id):
                continue
            if await self._store.is_repo_paused(repo_id):
                continue
            for issue in await self._store.list_issues(
                    repo_id, state="WAITING_CI"):
                try:
                    res = await self._redispatch_stale_review_one(issue)
                except Exception:
                    logger.exception(
                        "T23b stale 重评处理 %s 失败（仅记账）",
                        issue["issue_id"])
                    res = {"issue_id": issue["issue_id"],
                           "redispatched": False, "reason": "exception"}
                results.append(res)
        return results

    async def _redispatch_stale_review_one(
            self, issue: dict[str, Any]) -> dict[str, Any]:
        """单 issue：head 移动则重派独立评审（head 幂等键去重，fail-closed）。"""
        issue_id = issue["issue_id"]
        # #76：PR 号 / 评审 head 经事实快照读取（pr_number=最新 pr_open；
        # review_head=最新带 head 的评审事件——WAITING_CI 可达态下与
        # 「最新 review_passed head」等价：created/failed 事件必然伴随
        # 迁出 WAITING_CI，详见 PR 说明）
        facts = await self._store.facts_for(issue_id)
        pr_number = facts["pr_number"]
        if pr_number is None:
            return {"issue_id": issue_id, "redispatched": False,
                    "reason": "pr-number-missing"}
        last_head = facts["review_head"]
        try:
            pr = await self._gateway.read_pr(issue["repo_id"], pr_number)
        except GhError as exc:
            await self._store.append_event(
                "review_read_failed", issue_id, "WAITING_CI", "WAITING_CI",
                idem_key=f"review-read-failed:{issue_id}:{pr_number}",
                result=redact_secrets(str(exc))[-120:])
            return {"issue_id": issue_id, "redispatched": False,
                    "reason": "pr-read-failed"}
        cur_head = (pr or {}).get("head", {}).get("sha")
        if (not cur_head or (last_head is not None and cur_head == last_head)
                or await self._review_inflight(issue_id)):
            return {"issue_id": issue_id, "redispatched": False,
                    "reason": "head-unmoved-or-inflight"}
        dev_task = await self._last_review_dev_task(issue_id)
        review = await self._dispatch_review(
            issue_id, dev_task, pr_number, stale_head=cur_head)
        if review.get("review_task_id") is None:
            return {"issue_id": issue_id, "redispatched": False,
                    "reason": review.get("reason", "dispatch-failed")}
        await self._store.append_event(
            "review_redispatched", issue_id, "WAITING_CI", "REVIEWING",
            idem_key=f"review-redispatched:{issue_id}:{pr_number}:{cur_head}",
            result=f"head moved {last_head or '-'} -> {cur_head}")
        return {"issue_id": issue_id, "redispatched": True,
                "review_task_id": review["review_task_id"]}

    async def _pr_number(self, issue_id: str) -> int | None:
        """最新 pr_open 事件 → PR 号（无记录返回 None）。

        .. deprecated::
           #76 起无调用方（调用点经 facts_for["pr_number"]）；
           死代码待 #77 删除。
        """
        for ev in reversed(await self._store.events("pr_open", issue_id)):
            m = _PR_OPEN_NUMBER.search(ev.get("result") or "")
            if m:
                return int(m.group(1))
        return None

    async def _last_review_head(self, issue_id: str) -> str | None:
        """最近一次被接受 verdict 的 head（review_passed 事件倒扫）。

        .. deprecated::
           #76 起无调用方（调用点经 facts_for["review_head"]）；
           死代码待 #77 删除。
        """
        for ev in reversed(await self._store.events("review_passed", issue_id)):
            m = _REVIEW_HEAD_SHA_RE.search(ev.get("result") or "")
            if m:
                return m.group(1)
        return None

    async def _last_review_dev_task(self, issue_id: str) -> str:
        """issue 最新开发任务 ID（兜底 "-"；评审上下文 dev_task 键）。"""
        task = await self._last_dev_task(issue_id)
        return (task or {}).get("task_id") or "-"

    async def _review_inflight(self, issue_id: str) -> bool:
        """该 issue 是否还有在途评审任务（fail-closed，防重复派发）。

        评审上下文条目对应任务未终态 → 在途；任务不可读 → 视为在途
        （宁跳过不重派）。无匹配评审上下文 → 不在途。
        """
        terminal = ("completed", "failed", "cancelled", "rejected",
                    "reported")
        for rid, ctx in self._review_context.items():
            if ctx.get("issue_id") != issue_id:
                continue
            task = await self._task_manager.get_task(rid)
            if task is None or task.get("status") not in terminal:
                return True
        return False

    # ---------- 失败与通知 ----------

    async def on_task_failed(self, issue_id: str, task_id: str, error: str) -> None:
        """开发任务失败：#19 三分类路由——瞬时 → run 级有界重试（不消耗
        issue 级 BLOCKED）；致命/未知 → BLOCKED + 审计事件（幂等键去重）。"""
        issue = await self._store.get_issue(issue_id)
        if issue is None or issue["state"] != "DEVELOPING":
            return
        cls = classify_failure(error)
        if cls == "transient":
            await self._transient_failed(issue, task_id, error)
            return
        try:
            await self._store.transition_issue(
                issue_id, "BLOCKED",
                idem_key=f"task-failed:{issue_id}:{task_id}")
        except IllegalTransition:
            return
        await self._store.append_event(
            "task_failed", issue_id, "DEVELOPING", "BLOCKED",
            idem_key=f"task-failed:{issue_id}:{task_id}",
            result=(f"class={cls};{redact_secrets(error)[-120:]}"))

    # ---------- #19 瞬时失败：run 级有界重试（backoff 后自动 resume） ----------

    async def _transient_failed(self, issue: dict[str, Any], task_id: str,
                                error: str) -> None:
        """#19 瞬时失败（断流/网关抖动/可选 MCP）：run 级有界重试。

        重试次数 = task_retry 流水计数；未达 cap 记 task_failed +
        task_retry_scheduled 事件并排程 backoff 自动重试；达到 cap 降级
        BLOCKED（原因 retry-exhausted，监控可见）。
        """
        issue_id = issue["issue_id"]
        retries = len(await self._store.events("task_retry", issue_id))
        if retries >= self._retry_cap:
            await self._block_retry_exhausted(issue, task_id, retries)
            return
        retry_no = retries + 1
        backoff = self._backoff_seconds(retry_no)
        await self._store.append_event(
            "task_failed", issue_id, "DEVELOPING", "DEVELOPING",
            idem_key=f"task-failed:{issue_id}:{task_id}",
            result=(f"class=transient;retry={retry_no};backoff={backoff}s;"
                    f"error={redact_secrets(error)[-120:]}"))
        await self._schedule_transient_retry(issue, task_id, retry_no, backoff)

    async def _block_retry_exhausted(self, issue: dict[str, Any],
                                     task_id: str, retries: int) -> None:
        """#19 瞬时重试耗尽：BLOCKED + task_retry_exhausted 事件（retry-exhausted）。"""
        await self._block_issue(
            issue, "task-retry-exhausted", "task_retry_exhausted",
            (f"retry-exhausted: 瞬时自动重试 {retries} 次耗尽"
             f"（上限 {self._retry_cap}），BLOCKED"))

    async def _schedule_transient_retry(self, issue: dict[str, Any],
                                        task_id: str, retry_no: int,
                                        backoff: int) -> None:
        """#19 排程瞬时重试：task_retry_scheduled 事件 + backoff 后自动走
        run 级 resume/快照链（#18 兼容：同线程 resume 优先、快照兜底）。"""
        issue_id = issue["issue_id"]
        await self._store.append_event(
            "task_retry_scheduled", issue_id, "DEVELOPING", "DEVELOPING",
            idem_key=f"task-retry-scheduled:{issue_id}:{retry_no}",
            result=(f"class=transient;retry={retry_no};backoff={backoff}s;"
                    f"task_id={task_id}"))
        rec: dict[str, Any] = {
            "task_id": task_id, "retry_no": retry_no,
            "backoff_s": backoff, "timer": None,
        }
        self._pending_retries[issue_id] = rec
        rec["timer"] = asyncio.create_task(self._fire_scheduled_retry(issue_id))

    async def _fire_scheduled_retry(self, issue_id: str) -> None:
        """#19 backoff 到期触发瞬时重试：重读 issue/任务状态防重复触发。

        记录被更新的排程取代（is 检查）则不触发；异常只记日志（孤儿通道
        兜底），不阻断进程。
        """
        rec = self._pending_retries.get(issue_id)
        if rec is None:
            return
        try:
            await asyncio.sleep(rec["backoff_s"])
            if self._pending_retries.get(issue_id) is not rec:
                return  # 休眠期间被更新的排程取代，不重复触发
            row = await self._store.get_issue(issue_id)
            if row is None or row["state"] not in ("DEVELOPING", "CLAIMED"):
                return
            task = await self._last_dev_task(issue_id)
            if (task is None or task.get("task_id") != rec["task_id"]
                    or task.get("status") != "failed"):
                return  # 任务已被更新任务取代或状态已消费
            retries = len(await self._store.events("task_retry", issue_id))
            if retries >= self._retry_cap:
                await self._block_retry_exhausted(row, rec["task_id"], retries)
                return
            await self._retry_dev_task(
                row, task, class_tag="transient", backoff_s=rec["backoff_s"])
        except Exception:
            logger.exception(
                "瞬时重试触发异常（有界重试中断，孤儿通道兜底）: %s", issue_id)
        finally:
            if self._pending_retries.get(issue_id) is rec:
                self._pending_retries.pop(issue_id, None)

    async def cancel_pending_retries(self) -> int:
        """#19 收尾取消全部未触发的瞬时重试计时器（返回数量；孤儿通道接管）。

        计数在取消前完成：被取消的计时器 finally 会自弹记录，await 之后
        再计数恒为 0。
        """
        count = len(self._pending_retries)
        for issue_id, rec in list(self._pending_retries.items()):
            timer = rec.get("timer")
            if isinstance(timer, asyncio.Task) and not timer.done():
                timer.cancel()
        for issue_id, rec in list(self._pending_retries.items()):
            timer = rec.get("timer")
            if isinstance(timer, asyncio.Task):
                try:
                    await timer
                except asyncio.CancelledError:
                    # 计时器由本方法取消：其 finally 已自弹记录，
                    # 吞掉外抛的取消信号并留 debug 日志（S110/BLE001）
                    logger.debug("瞬时重试计时器取消未触发: issue=%s", issue_id)
        self._pending_retries.clear()
        return count

    def _backoff_seconds(self, retry_no: int) -> int:
        """#19 第 n 次重试 backoff 秒：索引越界截到末项（序列可配置）。"""
        if not self._backoff_s:
            return 0
        return int(self._backoff_s[min(retry_no, len(self._backoff_s)) - 1])

    async def on_task_state(self, event: dict[str, Any]) -> None:
        """TaskManager notify 生产入口；工厂侧异常不阻断任务状态机。"""
        task_id = event.get("task_id")
        try:
            to = event.get("to")
            if to not in ("completed", "failed") or not task_id:
                return
            # T11：独立评审任务终态（与开发任务分开路由，评审不释放滚动额度）
            if task_id in self._review_context:
                if to == "completed":
                    await self.finish_review_task(task_id)
                else:
                    await self.on_review_task_failed(task_id,
                                                    event.get("error", ""))
                return
            issue_id = self._task_issue.get(task_id)
            if issue_id is None:
                # #76：缓存未命中经 task_map() 类型化映射兜底（task_map
                # 喂薄缓存；旧 _recover_task_issue 正则扫描退役 → #77）
                issue_id = (await self._store.task_map()).get(task_id)
                if issue_id is not None:
                    self._task_issue[task_id] = issue_id
            if issue_id is None:
                logger.warning("任务 %s 无工厂 issue 对应，忽略 %s", task_id, to)
                return
            if to == "completed":
                await self.finish_dev_task(issue_id, task_id)
            else:
                await self.on_task_failed(issue_id, task_id,
                                          event.get("error", ""))
            # T10：终态释放额度 → 自动补位（持锁期无再入：嵌套 notify 均为非终态早退）
            await self.poll()
        except Exception:
            logger.exception("factory 调度器处理任务状态失败 task_id=%s", task_id)

    # ---------- 重启核对 ----------

    async def _recover_task_issue(self, task_id: str) -> None:
        """从 task_created 事件流水回填 task→issue 映射（reconcile_on_restart 复用）。

        .. deprecated::
           #76 起无调用方（on_task_state 改经 task_map() 兜底）；
           死代码待 #77 删除。
        """
        if self._task_issue.get(task_id):
            return
        for row in await self._store.list_issues():
            for ev in await self._store.events("task_created", row["issue_id"]):
                match = _TASK_CREATED_RESULT.search(ev.get("result") or "")
                if match and match.group(1) == task_id:
                    self._task_issue[task_id] = row["issue_id"]
                    return


    # ---------- 重启核对（T15） ----------

    async def reconcile_on_restart(self) -> dict[str, Any]:
        """T15 重启核对：不恢复易失执行线程，按事件流水把在途 issue 对账到一致状态。

        开发侧：任务 completed → 收尾（push+PR+评审）；failed → 自动重试 ≤3 次，
        耗尽 BLOCKED + 事件；仍在跑 → 不动（无幽灵运行）。
        评审侧：PR_OPEN → 重新派发评审；REVIEWING → 按评审任务状态推进。
        每 issue 记 restart_reconciled 事件（幂等键去重，重复调用仅留 1 行）。
        恢复侧（#35）：BLOCKED 且带恢复子态的 issue 按 blocked_recovery_action 三分处置（推进/冻结/记台账/在途不动）。
        """
        await self._rebuild_task_maps()
        actions: dict[str, int] = {}
        total = 0
        for st in _RECONCILE_STATES:
            for row in await self._store.list_issues(state=st):
                action = await self._reconcile_issue(row)
                actions[action] = actions.get(action, 0) + 1
                total += 1
                cur = await self._store.get_issue(row["issue_id"])
                await self._store.append_event(
                    "restart_reconciled", row["issue_id"], row["state"],
                    cur["state"] if cur else "missing",
                    idem_key=f"restart-reconciled:{row['issue_id']}",
                    result=f"action={action}")
        for row in await self._store.list_issues(state="BLOCKED"):
            if row["recovery_state"] is None:
                continue
            action = await self._reconcile_blocked_recovery(row)
            actions[action] = actions.get(action, 0) + 1
            total += 1
            cur = await self._store.get_issue(row["issue_id"])
            await self._store.append_event(
                "restart_reconciled", row["issue_id"], row["state"],
                cur["state"] if cur else "missing",
                idem_key=f"restart-reconciled:{row['issue_id']}",
                result=f"action={action}")
        return {"issues": total, "actions": actions}

    async def _reconcile_issue(self, row: dict[str, Any]) -> str:
        """单 issue 核对路由：PR_OPEN/REVIEWING 走评审侧，其余走开发侧。"""
        if row["state"] in ("PR_OPEN", "REVIEWING"):
            return await self._reconcile_review_side(row)
        return await self._reconcile_dev_task(row)

    async def _reconcile_dev_task(self, row: dict[str, Any]) -> str:
        """开发侧核对：completed 收尾 / failed 重试或阻断 / 在途不动。"""
        issue_id = row["issue_id"]
        task = await self._last_dev_task(issue_id)
        if task is None:
            return await self._block_issue(
                row, "task-missing", "task_missing", "开发任务不可读，BLOCKED")
        status = task.get("status")
        if status == "completed":
            if row["state"] == "CLAIMED":
                try:
                    await self._store.transition_issue(
                        issue_id, "DEVELOPING",
                        idem_key=f"dispatch-developing:{issue_id}")
                except IllegalTransition:
                    pass
            await self.finish_dev_task(issue_id, task["task_id"])
            return "completed-finished"
        if status == "failed":
            prev_cls = classify_failure(str(task.get("error") or ""))
            if reconcile_action(prev_cls) == "block":
                return await self._block_issue(
                    row, "task-reconcile-fatal", "task_reconcile_fatal",
                    ("前置失败为致命类（class=fatal），核对时直接 BLOCKED："
                     + redact_secrets(str(task.get("error") or ""))[:120]))
            retries = len(await self._store.events("task_retry", issue_id))
            if retries < _MAX_DEV_RETRIES:
                return await self._retry_dev_task(row, task)
            return await self._block_issue(
                row, "task-retry-exhausted", "task_retry_exhausted",
                (f"开发任务失败且 {_MAX_DEV_RETRIES} 次自动重试耗尽，BLOCKED"))
        if status in _ORPHAN_TASK_STATES:
            # T24：重启孤儿——任务与其活动 run 落 failed，走既有自动重试链
            # （复用 task_retry 流水；重试耗尽/阻断为安全门，不绕过）。
            return await self._reconcile_orphan_dev_task(row, task)
        return "inflight-no-action"

    async def _reconcile_orphan_dev_task(self, row: dict[str, Any],
                                         task: dict[str, Any]) -> str:
        """T24：孤儿开发任务核对——落 failed 后走既有自动重试链。

        重试耗尽则保持/落 BLOCKED（安全门，不绕过）。
        """
        await self._mark_dev_orphaned(row, task)
        task2 = await self._task_manager.get_task(task["task_id"])
        if task2 is not None and task2.get("status") in _ORPHAN_TASK_STATES:
            # CAS 失败或任务已被激活，不动作
            return "inflight-no-action"
        cur = await self._store.get_issue(row["issue_id"])
        if cur is None:
            return "orphaned"
        retries = len(await self._store.events("task_retry", cur["issue_id"]))
        if retries >= _MAX_DEV_RETRIES:
            return await self._block_issue(
                cur, "task-retry-exhausted", "task_retry_exhausted",
                (f"开发任务孤儿化（重启）且 {_MAX_DEV_RETRIES} "
                 "次自动重试耗尽，BLOCKED"))
        if cur["state"] not in ("DEVELOPING", "CLAIMED"):
            return "orphan-blocked"
        fresh = task2 if task2 is not None else task
        return await self._retry_dev_task(cur, fresh)

    async def _mark_dev_orphaned(self, row: dict[str, Any],
                                  task: dict[str, Any]) -> bool:
        """T24：把孤儿任务的最后活动 run 与任务本体 CAS 落 failed（可重放）。

        返回任务是否真的落了 failed（False = CAS 失败/已被并发激活，不动作）。
        落 failed 仅写 1 条 task_failed 审计事件（幂等键 restart-orphaned:*）。
        """
        issue_id = row["issue_id"]
        task_id = task["task_id"]
        detail = ("restart-reconcile: 孤儿任务（属主进程已消失，"
                  "落 failed 走自动重试链）")
        run_id = None
        for r in reversed(await self._task_manager.get_runs(task_id)):
            if r.get("state") in _ORPHAN_TASK_STATES:
                run_id = r["run_id"]
                break
        if run_id is not None:
            await self._task_manager.transition_run(
                run_id, "failed", from_states=set(_ORPHAN_TASK_STATES),
                error=detail, finished_at=_now())
        changed = await self._task_manager.transition_task(
            task_id, "failed", from_states=set(_ORPHAN_TASK_STATES),
            error=detail)
        if changed:
            cur = await self._store.get_issue(issue_id)
            cur_state = cur["state"] if cur else row["state"]
            await self._store.append_event(
                "task_failed", issue_id, row["state"], cur_state,
                idem_key=f"restart-orphaned:{issue_id}:{task_id}",
                result=(f"restart-orphaned: 孤儿任务 {task_id} 落 failed，"
                        "走自动重试链"))
        return changed

    async def _autonomy_tier(self, repo_id: str) -> str:
        """#71 仓库自治档位（每轮重读热生效；未注册仓库回落全局默认档）。"""
        try:
            cfg = await self._store.get_autonomy_config(repo_id)
        except KeyError:
            return DEFAULT_AUTONOMY_TIER
        return cfg["tier"]

    async def _reconcile_blocked_recovery(self, row: dict[str, Any]) -> str:
        """#35 恢复侧核对：恢复子态 + 开发任务状态三分处置，不超预算。

        verify-advanced → 机器推进 RECOVERY_VERIFYING（recover-verify）；
        fatal-frozen / orphan-exhausted → 机器升级 WAITING_HUMAN；
        orphan-recorded → 只记 restart_recovery_orphan 台账（重派归工单 #36）；
        其余标签（waiting-human / verifying-wait / inflight-wait）零动作。
        并发守卫：CAS 失败 / 子态已被推进 → recovery-concurrent-skip。

        #71 档位扩展：全托管档 fatal-frozen / orphan-exhausted → 自主终止
        （machine_cancel + 自主关闭 + 审计 + 交付报告，不停全仓库），不升级
        WAITING_HUMAN；终止异常 fail-closed 回落 WAITING_HUMAN 升级。
        """
        task = await self._last_dev_task(row["issue_id"])
        action = blocked_recovery_action(
            row.get("recovery_state"), (task or {}).get("status"),
            attempts_used=row.get("attempts_used"),
            attempts_total=row.get("attempts_total"),
            last_root_cause=row.get("last_root_cause"))
        issue_id = row["issue_id"]
        try:
            if action == "recovery-verify-advanced":
                await self._store.machine_transition(
                    issue_id, recovery_state="RECOVERY_VERIFYING",
                    reason_rule="recover-verify",
                    idem_key=f"restart-recover-verify:{issue_id}")
            elif action in ("recovery-fatal-frozen", "recovery-orphan-exhausted"):
                if (await self._autonomy_tier(row["repo_id"])) == "full":
                    try:
                        await autonomy.terminate_issue(
                            self._store, self._gateway, row,
                            reason=(
                                "restart-recovery-fatal"
                                if action == "recovery-fatal-frozen"
                                else "restart-recovery-budget-exhausted"))
                        return "autonomy-terminated"
                    except Exception:
                        logger.exception(
                            "全托管档自主终止失败（fail-closed 回落升级）: "
                            "issue=%s", issue_id)
                await self._store.machine_transition(
                    issue_id, recovery_state="WAITING_HUMAN",
                    reason_rule=("root-cause-fatal"
                                 if action == "recovery-fatal-frozen"
                                 else "restart-orphan-exhausted"),
                    idem_key=(f"restart-root-cause-fatal:{issue_id}"
                              if action == "recovery-fatal-frozen"
                              else f"restart-orphan-exhausted:{issue_id}"))
            elif action == "recovery-orphan-recorded":
                used = row.get("attempts_used") or 0
                await self._store.append_event(
                    "restart_recovery_orphan", issue_id, "BLOCKED", "BLOCKED",
                    idem_key=f"restart-recovery-orphan:{issue_id}:{used}",
                    result=f"attempts_used={used};reschedule=#36")
        except (ValueError, IllegalTransition):
            return "recovery-concurrent-skip"
        return action

    async def _last_dev_task(self, issue_id: str) -> dict[str, Any] | None:
        """issue 最新开发任务（#76：facts_for 类型化 task_id + 任务只读）。

        语义说明：旧实现按 kind 优先（task_retry → task_created）取首个
        可读任务；task_retry 恒晚于 task_created，latest-wins 与 kind
        优先同序。差异仅在最新任务行缺失（任务库不可读）时：旧实现回退
        更老任务，新实现返回 None（调用方按「无任务」fail-closed，
        不把陈旧任务当最新）。
        """
        facts = await self._store.facts_for(issue_id)
        task_id = facts["task_id"]
        if task_id is None:
            return None
        return await self._task_manager.get_task(task_id)

    async def _retry_pr_state(self, issue_id: str, repo: str) -> str:
        """#18：重试快照 PR 状态（none/open/merged/unknown）；读失败 fail-soft。"""
        facts = await self._store.facts_for(issue_id)
        pr_number = facts["pr_number"]
        if pr_number is None:
            return "none"
        try:
            pr = await self._gateway.read_pr(repo, pr_number)
        except GhError as exc:
            logger.warning("重试快照 PR 读取失败（fail-soft）: %s",
                           redact_secrets(str(exc)))
            return "unknown"
        if pr is None:
            return "unknown"
        return "merged" if pr.get("merged") else str(pr.get("state") or "unknown")

    async def _retry_prev_error(self, issue_id: str,
                                task: dict[str, Any]) -> str:
        """#18/#58：重试上下文错误尾部——dev 任务 error 优先；无 error
        （评审失败修复环）回退最新 review_failed 事件尾部（脱敏）。"""
        prev_error = _prev_error_tail(task)
        if prev_error:
            return prev_error
        for ev in reversed(await self._store.events(
                "review_failed", issue_id)):
            text = redact_secrets(str(ev.get("result") or "")).strip()
            if text:
                return text[-200:]
        return ""

    async def _retry_dev_task(self, row: dict[str, Any],
                              task: dict[str, Any],
                              class_tag: str | None = None,
                              backoff_s: int | None = None) -> str:
        """自动重试：复用既有 worktree，记 task_retry 事件。

        #18：重试前生成只读 worktree 进度快照并按「接着做」框架注入指令；
        线程可 resume 时优先 resume（followup，快照作内容层兜底）；快照
        全失败降级普通重试（fail-soft，原因入事件/台账）。
        """
        issue_id = row["issue_id"]
        gh_no = row["gh_issue_number"]
        repo = row["repo_id"]
        retries = len(await self._store.events("task_retry", issue_id)) + 1
        if row["state"] in ("CLAIMED", "NEEDS_FIX"):
            # #58：NEEDS_FIX 修复环同样须迁 DEVELOPING——否则任务 completed
            # 后 finish_dev_task 零副作用 no-op，修复工作被静默丢弃（也修复
            # unblock 路由 pre=NEEDS_FIX 的同源缺陷）。幂等键分开：
            # dispatch-developing 已被首次派发消费，重放会跳过迁移。
            idem = (f"dispatch-developing:{issue_id}"
                    if row["state"] == "CLAIMED"
                    else f"fix-cycle:{issue_id}:{retries}")
            try:
                await self._store.transition_issue(
                    issue_id, "DEVELOPING", idem_key=idem)
            except IllegalTransition:
                pass
        proj = await self._store.get_project(repo)
        base_ref = proj["base_ref"] if proj else "main"
        if proj:
            worktree = str(Path(proj["worktree_root"]) / f"issue-{gh_no}")
            sandbox_root = compute_sandbox_root(
                proj["local_clone_path"], proj["worktree_root"])
        else:
            worktree = f"issue-{gh_no}"
            sandbox_root = None
        base_instruction = captain_instruction(
            repo_id=repo, gh_issue_number=gh_no,
            branch=f"factory/issue-{gh_no}", worktree_path=worktree)
        # #18：只读进度快照（fail-soft：三节 git 全失败 -> None -> 降级普通重试）
        pr_state = await self._retry_pr_state(issue_id, repo)
        prev_error = await self._retry_prev_error(issue_id, task)
        snapshot = await build_worktree_snapshot(
            git=self._git, worktree_path=worktree, base_ref=base_ref,
            pr_state=pr_state, prev_error=prev_error or None)
        instruction = render_retry_instruction(
            snapshot, base_instruction=base_instruction)
        # #17/#18：engine_thread_id 创建即写库——线程可 resume 优先
        # followup（同任务新 Run，引擎侧沿同一会话/线程续行）；
        # #50：可 resume 性读引擎能力面 capabilities()["thread_resume"]
        # （base 抽象，保守缺省 False），不再硬编码引擎名；
        # 快照注入为内容层兜底；resume 不可用回退新建任务
        path = "new-task"
        new_task: dict[str, Any] | None = None
        can_resume = bool(task.get("engine_thread_id")) and self._thread_resume(
            task.get("engine"))
        if can_resume:
            try:
                new_task = await self._task_manager.followup_task(
                    task["task_id"], instruction)
                path = "resume"
            except (InvalidTransition, KeyError):
                new_task = None
        if new_task is None:
            new_task = await self._task_manager.create_task(
                instruction=instruction,
                engine=self._engine,
                workspace=worktree,
                sandbox_root=sandbox_root,
                writes_authorized=True,
                agent_id=self._agent_id,
            )
        self._task_issue[new_task["task_id"]] = issue_id
        # #18：快照状态写新 run 的 side_effects 台账（run 元数据可验证）
        await self._task_manager.append_side_effect(
            new_task["runs"][-1]["run_id"],
            {"kind": "retry_snapshot", "retry": retries,
             "path": path, "snapshot": snapshot_status(snapshot)})
        extra = ""
        if class_tag is not None:
            extra += f";class={class_tag}"
        if backoff_s is not None:
            extra += f";backoff={backoff_s}s"
        await self._store.append_event(
            "task_retry", issue_id, row["state"], row["state"],
            idem_key=f"task-retry:{issue_id}:{retries}",
            result=(f"task_id={new_task['task_id']};retry={retries};"
                    f"prev_error={redact_secrets(str(task.get('error') or 'unknown'))[:80]};"
                    f"path={path};snapshot={snapshot_status(snapshot)}"
                    f"{extra}"),
            task_id=new_task["task_id"],
            run_id=new_task["runs"][-1]["run_id"])
        return f"retry-{retries}"

    async def _reconcile_review_side(self, row: dict[str, Any]) -> str:
        """评审侧核对：PR_OPEN 重新派发评审；REVIEWING 按评审任务状态推进。"""
        issue_id = row["issue_id"]
        if row["state"] == "PR_OPEN":
            return await self._redispatch_review(row)
        review_id = await self._last_review_task(issue_id)
        if review_id is None:
            return await self._redispatch_review(row)
        task = await self._task_manager.get_task(review_id)
        if task is None:
            return await self._block_issue(
                row, "review-task-missing", "task_missing", "评审任务不可读，BLOCKED")
        status = task.get("status")
        if status == "failed":
            await self.on_review_task_failed(
                review_id, task.get("error") or "unknown")
            return "review-failed-blocked"
        if status == "completed":
            await self.finish_review_task(review_id)
            return "review-finished"
        return "inflight-no-action"

    async def _last_review_task(self, issue_id: str) -> str | None:
        """issue 最新评审任务 ID（#76：review_task_created 类型化 task_id
        列逆读；旧 result prose 正则退役 → #77）。"""
        for ev in reversed(await self._store.events(
                "review_task_created", issue_id)):
            if ev.get("task_id"):
                return ev["task_id"]
        return None

    async def _redispatch_review(self, row: dict[str, Any]) -> str:
        """按 pr_open 流水重新派发评审；PR 号缺失或读取失败 fail-closed。"""
        issue_id = row["issue_id"]
        # #76：PR 号经事实快照读取（最新 pr_open 类型化列）
        facts = await self._store.facts_for(issue_id)
        pr_number: int | None = facts["pr_number"]
        if pr_number is None:
            # #55：PR_OPEN 且无 pr_open 事件（上次收尾停在 PR 创建之前）
            # 且最新 dev 任务已完成 → 重入收尾链（push 幂等、find/create/
            # verify 续走），不进 pr-number-missing 死路；无任务史或任务
            # 非 completed 仍 fail-closed 阻塞（语义不变）。
            last = await self._last_dev_task(issue_id)
            if (row["state"] == "PR_OPEN" and last is not None
                    and last.get("status") == "completed"):
                res = await self.finish_dev_task(issue_id, last["task_id"])
                return ("finish-reentered" if res.get("finished")
                        else "finish-reentry-skipped")
            return await self._block_issue(
                row, "pr-number-missing", "task_missing", "无法读取 PR 编号，BLOCKED")
        last = await self._last_dev_task(issue_id)
        dev_task = last["task_id"] if last else "-"
        try:
            review = await self._dispatch_review(issue_id, dev_task, pr_number)
        except GhError:
            await self._store.append_event(
                "review_dispatch_read_failed", issue_id, row["state"], row["state"],
                idem_key=f"restart-reconciled:{issue_id}:read",
                result=f"PR #{pr_number} 读取失败，评审重派暂缓")
            return "review-redispatch-failed"
        if review.get("review_task_id"):
            return "review-redispatched"
        return "review-unboundable"

    async def _block_issue(self, row: dict[str, Any], idem: str,
                           kind: str, result: str) -> str:
        """fail-closed：issue → BLOCKED + 独立审计事件（各自幂等键去重）。"""
        issue_id = row["issue_id"]
        try:
            await self._store.transition_issue(
                issue_id, "BLOCKED", idem_key=f"{idem}:{issue_id}")
        except IllegalTransition:
            pass
        cur = await self._store.get_issue(issue_id)
        await self._store.append_event(
            kind, issue_id, row["state"], cur["state"] if cur else "BLOCKED",
            idem_key=f"{idem}:{issue_id}", result=result)
        return "blocked"

    async def _rebuild_task_maps(self) -> None:
        """重启核对入口：task_map() 类型化映射喂 _task_issue 薄缓存，
        评审映射按 review_task_created 类型化列重建（#76：正则扫描退役；
        本方法存续为重启入口，子 helper _rebuild_issue_task_map 退役
        → #77 删除）。"""
        for task_id, issue_id in (await self._store.task_map()).items():
            self._task_issue[task_id] = issue_id
        for row in await self._store.list_issues():
            await self._rebuild_review_maps(row)

    async def _rebuild_issue_task_map(self, row: dict[str, Any]) -> str | None:
        """回填单 issue 的 task_created + task_retry 流水到 _task_issue。

        .. deprecated::
           #76 起无调用方（task_map() 全量供给取代）；死代码待 #77 删除。
        """
        last_dev: str | None = None
        for kind in ("task_created", "task_retry"):
            for ev in await self._store.events(kind, row["issue_id"]):
                match = _TASK_CREATED_RESULT.search(ev.get("result") or "")
                if not match:
                    continue
                self._task_issue[match.group(1)] = row["issue_id"]
                last_dev = match.group(1)
        return last_dev

    async def _rebuild_review_maps(self, row: dict[str, Any]) -> None:
        """回填 review_task_created 流水到 _review_tasks / _review_context。

        #76：rid / pr_number 经类型化列读取（events() 行自带）；旧行未
        回填时 rid 为 NULL → 跳过（fail-safe：评审重派经 reconcile 兜底）。
        """
        issue_id = row["issue_id"]
        gh_no = row["gh_issue_number"]
        proj = await self._store.get_project(row["repo_id"])
        facts = await self._store.facts_for(issue_id)
        last_dev = facts["task_id"]
        worktree = (str(Path(proj["worktree_root"]) / f"issue-{gh_no}")
                    if proj else f"issue-{gh_no}")
        for ev in await self._store.events("review_task_created", issue_id):
            rid, pr = ev.get("task_id"), ev.get("pr_number")
            if not rid or pr is None:
                continue
            if last_dev:
                self._review_tasks[last_dev] = rid
            self._review_context[rid] = {
                "issue_id": issue_id, "dev_task": last_dev or "-",
                "pr_number": int(pr), "worktree": worktree,
                "branch": f"factory/issue-{gh_no}"}

    # ---------- 票 16：解除 BLOCKED 重新派发薄入口（复用既有重试链） ----------

    async def last_dev_task(self, issue_id: str) -> dict[str, Any] | None:
        """票 16 公开入口：issue 最新开发任务（无任务史返回 None）。"""
        return await self._last_dev_task(issue_id)

    async def retry_dev_task(self, issue_id: str) -> dict[str, Any]:
        """票 16 公开入口：开发任务经既有重试链重新派发。

        幂等键 task-retry:{issue_id}:{n} 去重（retries 为 task_retry 事件
        计数 + 1）；无任务史 -> 不重派并返回 reason（调用方回退 READY+dispatch）。
        """
        async with self._poll_lock:
            row = await self._store.get_issue(issue_id)
            if row is None:
                raise SchedulerError(f"issue {issue_id} 不存在")
            task = await self._last_dev_task(issue_id)
            if task is None:
                return {"redispatched": False,
                        "reason": "no-dev-task-history"}
            result = await self._retry_dev_task(row, task)
            return {"redispatched": True, "result": result}

    async def redispatch_review(self, issue_id: str) -> dict[str, Any]:
        """票 16 公开入口：评审经既有重派链重新派发（fail-closed）。"""
        async with self._poll_lock:
            row = await self._store.get_issue(issue_id)
            if row is None:
                raise SchedulerError(f"issue {issue_id} 不存在")
            return {"issue_id": issue_id,
                    "result": await self._redispatch_review(row)}
    # ---------- 暂停/恢复（T15） ----------

    async def pause_repo(self, repo_id: str) -> dict[str, Any]:
        """暂停仓库：在途 issue → PAUSED + 置暂停标志（poll 跳过该仓库）。

        已运行任务不打断（执行属平台层）；终态 issue 不可暂停，跳过。
        """
        async with self._poll_lock:
            return await self._pause_repo_locked(repo_id)

    async def _pause_repo_locked(self, repo_id: str) -> dict[str, Any]:
        proj = await self._store.get_project(repo_id)
        if proj is None:
            raise SchedulerError(f"project {repo_id} 未登记")
        moved: list[str] = []
        for row in await self._store.list_issues(repo_id):
            if row["state"] == "PAUSED":
                continue
            try:
                await self._store.transition_issue(row["issue_id"], "PAUSED")
                moved.append(row["issue_id"])
            except IllegalTransition:
                continue  # 终态（DONE/BLOCKED 等）不可暂停
        await self._store.set_repo_paused(repo_id, True)
        await self._store.append_event(
            "repo_paused", repo_id, None, "paused",
            result=f"issues={len(moved)}")
        return {"paused": True, "repo_id": repo_id, "issues": moved}

    async def resume_repo(self, repo_id: str) -> dict[str, Any]:
        """恢复仓库：PAUSED issue 按 prior_state 回原位 + 清暂停标志。"""
        async with self._poll_lock:
            return await self._resume_repo_locked(repo_id)

    async def _resume_repo_locked(self, repo_id: str) -> dict[str, Any]:
        proj = await self._store.get_project(repo_id)
        if proj is None:
            raise SchedulerError(f"project {repo_id} 未登记")
        moved: list[dict[str, Any]] = []
        for row in await self._store.list_issues(repo_id, state="PAUSED"):
            prior = row.get("prior_state")
            if not prior:
                continue
            try:
                await self._store.transition_issue(row["issue_id"], prior)
                moved.append({"issue_id": row["issue_id"], "to": prior})
            except IllegalTransition:
                continue
        await self._store.set_repo_paused(repo_id, False)
        await self._store.append_event(
            "repo_resumed", repo_id, "paused", "resumed",
            result=f"issues={len(moved)}")
        return {"resumed": True, "repo_id": repo_id, "issues": moved}

