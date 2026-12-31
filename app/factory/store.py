"""Factory 状态层：独立 SQLite 库（aiosqlite），工厂全部状态的事实来源。

十三张表：
- factory_project  仓库注册 + 功能开关（默认关闭：关闭时不发生任何派发/合并行为）
- factory_request  批次请求（幂等键去重）
- factory_issue    issue 状态机；每次迁移写事件流水
- factory_issue_dependency 显式依赖边（T09 DAG 校验；(repo, issue, depends_on) 唯一）
- factory_worktree worktree 台账（path 唯一）
- factory_merge    合并台账（(repo, pr_number, head_sha) 唯一；#75 Q8：
                   issue_id / merged_sha 列，merge 结果唯一 owner）
- factory_event    事件流水（幂等键 + ts + 前后状态 + 结果/重试时间，可回放可审计；
                   #75：task_id / run_id / pr_number / head_sha 类型化 Fact 列，
                   result prose 保留为人读证据、解析行为退役）
- factory_lease    资源租约（仅持租者可释放/续期；超时可抢）
- factory_testing_config #70 每仓库测试战役配置（JSON；缺省合并后热生效）
- factory_campaign #70 测试战役（目标 SHA 钉死；trigger_source 记录触发来源）
- factory_campaign_run   #70 战役维度 run（独立 worktree/分支/任务/报告/判定）
- factory_defect   #70 缺陷台账（三分类；(campaign, dedup_key) 唯一防重）
- external_agent_sessions #170 外部代理会话台账（受鉴权上报接口写入；
                   session_id 幂等；只读 dashboard 聚合消费——不参与工厂
                   Issue 状态机，不触发合并/审批/命令执行）

issue 状态机（交接文档 §6.3）：
PLANNING → WAITING_DEPENDENCY / READY
READY → CLAIMED → DEVELOPING → PR_OPEN → REVIEWING / WAITING_CI
REVIEWING / WAITING_CI → NEEDS_FIX → DEVELOPING
WAITING_CI → MERGE_READY → NEEDS_REBASE → WAITING_CI
WAITING_CI → REVIEWING（T23b stale-head 重评，fail-closed）
MERGE_READY → MERGING → VERIFYING_BASE → DONE
任意非终态 → BLOCKED / PAUSED / CANCELLED（保留现场）
VERIFYING_BASE 失败 → INTEGRATION_FAILED（终态：分支熔断，禁止继续合并）
DONE → CLEANUP_ELIGIBLE → CLEANED

纪律：
- 幂等键是去重第一手段：同键重复写不产生重复行/重复事件。
- 每次状态迁移必须写事件流水；PAUSED 在 prior_state 保留现场，恢复时仅可回到该现场态。
- 租约：仅持租者可释放/续期；超时可被抢占；(repo, base) 串行合并锁依赖它。
- CAS：状态迁移与台账更新带 WHERE 旧状态守本，并发失败抛 IllegalTransition / ConcurrentModificationError（原子状态转换）。
"""
from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite

from app.factory.checks_gate import _coerce_app_id
from app.factory.external_agents import (
    EXTERNAL_AGENT_DEFAULT_RETENTION_MIN,
    EXTERNAL_AGENT_SOURCES,
    EXTERNAL_AGENT_STATUSES,
    EXTERNAL_AGENT_TERMINAL_STATES,
)
from app.factory.testing.models import (
    default_testing_config,
    merge_testing_config,
    validate_config_patch,
)
from app.timeutil import now_iso

DEFAULT_FLAGS: dict[str, Any] = {"enabled": False, "auto_merge": False,
                                 "auto_clean": False, "issue_discovery": True}

# #71 自治档位（三选）：full=全托管 / ai-first=AI先判人兜底 / human=人决策
AUTONOMY_TIERS: tuple[str, ...] = ("full", "ai-first", "human")

# #71 全局默认档 = 全托管（共识 2：AI 干完整个工作流；新接入仓库默认
# enabled=false，开启动作本身带确认框，是全链唯一的人为闸）
DEFAULT_AUTONOMY_TIER = "full"

# #71 每仓库并行度防御钳制（None/缺失 = 继承全局滚动上限）
MAX_PARALLEL_LIMIT = 16

# #70 测试战役状态集合（campaign / 维度 run / 缺陷三分类）
CAMPAIGN_STATES: frozenset[str] = frozenset(
    {"running", "summarizing", "done", "failed"})
CAMPAIGN_ACTIVE_STATES: frozenset[str] = frozenset({"running", "summarizing"})
CAMPAIGN_RUN_STATES: frozenset[str] = frozenset(
    {"pending", "running", "reported", "invalid", "failed"})
CAMPAIGN_RUN_TERMINAL_STATES: frozenset[str] = frozenset(
    {"reported", "invalid", "failed"})

#: set_campaign_state / update_campaign_run 的「未提供」哨兵（区分 None 显式清空）
_UNSET: Any = object()

# #2 P0：必需检查集合（显式声明判绿依据；未配置 → 判绿门禁拒绝，不靠猜）
DEFAULT_REQUIRED_CHECKS: dict[str, list[str | dict[str, Any]]] = (
    {"pre_merge": [], "post_merge": []}
)


def _parse_required_checks(
    raw: str | dict | None,
) -> dict[str, list[str | dict[str, Any]]]:
    """解析 factory_project.required_checks；缺失/损坏 → 全空默认（新 dict）。

    接受 DB 原值（JSON 串）或 get_project 已解析的 dict（部分更新路径复用）。
    """
    checks = dict(DEFAULT_REQUIRED_CHECKS)
    data = raw
    if isinstance(raw, (str, bytes)):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = None
    if isinstance(data, dict):
        for key in checks:
            val = data.get(key)
            if isinstance(val, list):
                checks[key] = [_normalize_required_entry(x) for x in val]
    return checks


def _normalize_required_entry(entry: Any) -> str | dict[str, Any]:
    """读路径归一（fail-soft，永不抛）：str 原样；dict 归一为 {name, app_id}。

    #7 Part 2：旧 JSON 可能含纯 str 条目或 {"name", "app_id"} dict 条目；
    读路径统一归一为两种形态，app_id 归一为 int 或 None（不可表示 →
    None，fail-closed，不猜）。
    """
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        name = entry.get("name")
        return {
            "name": name if isinstance(name, str) else "",
            "app_id": _coerce_app_id(entry.get("app_id")),
        }
    return str(entry)


def _validate_required_entry(entry: Any) -> str | dict[str, Any]:
    """写路径校验必需检查条目；非法条目抛 ValueError（不落库）。

    - str：须非空，原样返回（旧式形态）；
    - dict：name 须非空 str；app_id 可缺省/None（存为
      {"name": ..., "app_id": None} = 来源身份未声明，fail-closed），
      否则须可归一为 int（bool/float/非数字串拒收）；
    - 其他类型 → ValueError。
    """
    if isinstance(entry, str):
        if not entry:
            raise ValueError("required-check entry name must be non-empty")
        return entry
    if isinstance(entry, dict):
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError("required-check entry needs a non-empty 'name'")
        if "app_id" not in entry or entry.get("app_id") is None:
            return {"name": name, "app_id": None}
        app_id = _coerce_app_id(entry.get("app_id"))
        if app_id is None:
            raise ValueError(
                f"required-check '{name}': app_id not representable: "
                f"{entry.get('app_id')!r}")
        return {"name": name, "app_id": app_id}
    raise ValueError(
        f"required-check entry must be str or dict, got {type(entry).__name__}")


# §6.3 合法迁移集合。PAUSED 额外 +1：可回到 prior_state 记录的现场态。
_ISSUE_TRANSITIONS: dict[str, frozenset[str]] = {
    "PLANNING": frozenset({"WAITING_DEPENDENCY", "READY", "BLOCKED", "PAUSED", "CANCELLED"}),
    "WAITING_DEPENDENCY": frozenset({"READY", "BLOCKED", "PAUSED", "CANCELLED"}),
    "READY": frozenset({"CLAIMED", "BLOCKED", "PAUSED", "CANCELLED"}),
    "CLAIMED": frozenset({"DEVELOPING", "BLOCKED", "PAUSED", "CANCELLED"}),
    "DEVELOPING": frozenset({"PR_OPEN", "BLOCKED", "PAUSED", "CANCELLED"}),
    "PR_OPEN": frozenset({"REVIEWING", "WAITING_CI", "BLOCKED", "PAUSED", "CANCELLED"}),
    "REVIEWING": frozenset({"WAITING_CI", "NEEDS_FIX", "BLOCKED", "PAUSED", "CANCELLED"}),
    "WAITING_CI": frozenset({"NEEDS_FIX", "MERGE_READY", "BLOCKED", "PAUSED", "CANCELLED", "REVIEWING"}),
    "NEEDS_FIX": frozenset({"DEVELOPING", "BLOCKED", "PAUSED", "CANCELLED"}),
    "MERGE_READY": frozenset({"MERGING", "NEEDS_REBASE", "BLOCKED", "PAUSED", "CANCELLED"}),
    "NEEDS_REBASE": frozenset({"WAITING_CI", "BLOCKED", "PAUSED", "CANCELLED"}),
    "MERGING": frozenset({"VERIFYING_BASE", "BLOCKED", "PAUSED", "CANCELLED"}),
    "VERIFYING_BASE": frozenset({"DONE", "INTEGRATION_FAILED", "BLOCKED", "PAUSED", "CANCELLED"}),
    "DONE": frozenset({"CLEANUP_ELIGIBLE"}),
    "CLEANUP_ELIGIBLE": frozenset({"CLEANED"}),
    "PAUSED": frozenset({"BLOCKED", "CANCELLED"}),
    "BLOCKED": frozenset(),
    "CANCELLED": frozenset(),
    "INTEGRATION_FAILED": frozenset(),
    "CLEANED": frozenset(),
}

# 终态：不再允许任何迁出（PAUSED 保留现场不算终态，可恢复/取消/阻塞）
ISSUE_TERMINAL_STATES: frozenset[str] = frozenset(
    {"BLOCKED", "CANCELLED", "INTEGRATION_FAILED", "CLEANED"}
)

# 已知 issue 状态词表（状态机键 ∪ 终态）——#89 公共化：跨模块状态校验
# （blocked-issue 路由的前态回退判定，app/factory/routing.py）读此常量，
# 不再私入 _ISSUE_TRANSITIONS 迁移表本体。
KNOWN_ISSUE_STATES: frozenset[str] = frozenset(
    set(_ISSUE_TRANSITIONS) | ISSUE_TERMINAL_STATES
)


# ---------- 机器恢复子状态（#35，BLOCKED 场内分区，ADR-0008） ----------
# 子状态只在主态 BLOCKED 场内流转；机器不开 BLOCKED → 主态迁出。
RECOVERY_STATES: frozenset[str] = frozenset(
    {"RECOVERING", "RECOVERY_VERIFYING", "WAITING_HUMAN"})

# 子态迁移图（§5 三分支；None = 未进入恢复流程）。
# 设计扩展（须 PR 体注明）：NULL → WAITING_HUMAN 直接升级——根因 fatal
# （fatal-security / unknown）fail-closed，永不做机器恢复（ADR-0007）。
_RECOVERY_TRANSITIONS: dict[str | None, frozenset[str]] = {
    None: frozenset({"RECOVERING", "WAITING_HUMAN"}),
    "RECOVERING": frozenset({"RECOVERY_VERIFYING", "WAITING_HUMAN"}),
    "RECOVERY_VERIFYING": frozenset({"RECOVERING", "WAITING_HUMAN"}),
    "WAITING_HUMAN": frozenset(),
}

# 机器规则表：rule → 唯一允许的迁移目标；理由由规则表生成（不靠 prompt）。
MACHINE_RULES: dict[str, frozenset[str]] = {
    "enter-recovering": frozenset({"RECOVERING"}),
    "recover-verify": frozenset({"RECOVERY_VERIFYING"}),
    "verify-rerun": frozenset({"RECOVERING"}),
    "budget-exhausted": frozenset({"WAITING_HUMAN"}),
    "root-cause-fatal": frozenset({"WAITING_HUMAN"}),
    "verify-failed": frozenset({"WAITING_HUMAN"}),
    "restart-orphan-exhausted": frozenset({"WAITING_HUMAN"}),
}

# machine_release 放行白名单（#37 设计扩展，ADR-0008 修订）：verify-passed → 允许迁出的
# 主态目标。排除 PLANNING/WAITING_DEPENDENCY/PAUSED 与在途/收尾态（MERGING、
# VERIFYING_BASE）及全部终态——放行目标必须是常规链可继续推进的主态。
RELEASE_RULES: dict[str, frozenset[str]] = {
    "verify-passed": frozenset({
        "READY", "CLAIMED", "DEVELOPING", "PR_OPEN", "REVIEWING",
        "WAITING_CI", "NEEDS_FIX", "MERGE_READY", "NEEDS_REBASE",
    }),
}

# #71 自主终止受控通道白名单：全托管/AI先判档失败语义（共识 3：重试耗尽 /
# fatal / unknown → 记录 + 终止该 issue，不升级 WAITING_HUMAN）。目标固定
# CANCELLED（终态）；与 machine_release 同范式（规则表 + CAS 守本 + 独立台账）。
CANCEL_RULES: dict[str, frozenset[str]] = {
    "autonomy-terminate": frozenset({"CANCELLED"}),
}

# 根因 fail-closed 集合：命中即升级 WAITING_HUMAN，永不机器恢复（ADR-0007）。
RECOVERY_FATAL_CAUSES: frozenset[str] = frozenset({"fatal-security", "unknown"})

# machine_transition 台账字段白名单（工厂库 recovery 列）
_RECOVERY_BUDGET_KEYS: tuple[str, ...] = (
    "attempts_used", "attempts_total", "last_attempt_ts", "last_root_cause")


class IllegalTransition(Exception):
    """非法 issue 状态迁移（from → to 不在 §6.3 合法集合内）。"""

class ConcurrentModificationError(RuntimeError):
    """CAS 被拒：行状态已被并发写入改变（worktree/合并台账）。"""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS factory_project(
    repo_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    default_branch TEXT NOT NULL,
    local_clone_path TEXT NOT NULL,
    worktree_root TEXT NOT NULL,
    base_ref TEXT NOT NULL,
    feature_flags TEXT NOT NULL,
    required_checks TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS factory_request(
    request_id TEXT PRIMARY KEY,
    repo_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    spec_ref TEXT,
    idem_key TEXT,
    state TEXT NOT NULL DEFAULT 'created',
    planner_task_id TEXT,
    plan_json TEXT,
    issues_created TEXT,
    conversation_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(repo_id, idem_key)
);
CREATE TABLE IF NOT EXISTS factory_issue(
    issue_id TEXT PRIMARY KEY,
    repo_id TEXT NOT NULL,
    request_id TEXT,
    gh_issue_number INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'PLANNING',
    prior_state TEXT,
    recovery_state TEXT,
    attempts_used INTEGER,
    attempts_total INTEGER,
    last_attempt_ts TEXT,
    last_root_cause TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(repo_id, gh_issue_number)
);
CREATE TABLE IF NOT EXISTS factory_issue_dependency(
    repo_id TEXT NOT NULL,
    gh_issue_number INTEGER NOT NULL,
    depends_on INTEGER NOT NULL,
    PRIMARY KEY(repo_id, gh_issue_number, depends_on)
);
CREATE TABLE IF NOT EXISTS factory_worktree(
    worktree_id TEXT PRIMARY KEY,
    issue_id TEXT NOT NULL,
    path TEXT NOT NULL UNIQUE,
    branch TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'created',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS factory_merge(
    merge_id TEXT PRIMARY KEY,
    repo_id TEXT NOT NULL,
    base_ref TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'created',
    issue_id TEXT,
    merged_sha TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(repo_id, pr_number, head_sha)
);
-- 注意：idx_factory_merge_issue 不在此处建——旧库 factory_merge 尚无
-- issue_id 列（ALTER 迁移在 executescript 之后），索引创建随
-- _migrate_typed_fact_columns 在补列后进行（新库亦经该助手补齐）。
CREATE TABLE IF NOT EXISTS factory_event(
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    object_id TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT NOT NULL,
    result TEXT,
    retry_at TEXT,
    idem_key TEXT,
    ts TEXT NOT NULL,
    task_id TEXT,
    run_id TEXT,
    pr_number INTEGER,
    head_sha TEXT,
    episode_id INTEGER,
    attempt_no INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_factory_event_idem
    ON factory_event(kind, object_id, idem_key);
CREATE INDEX IF NOT EXISTS idx_factory_event_kind
    ON factory_event(kind, object_id, event_id);
CREATE TABLE IF NOT EXISTS factory_lease(
    resource TEXT PRIMARY KEY,
    holder TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS factory_testing_config(
    repo_id TEXT PRIMARY KEY,
    config_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS factory_campaign(
    campaign_id TEXT PRIMARY KEY,
    repo_id TEXT NOT NULL,
    target_sha TEXT NOT NULL,
    mode TEXT NOT NULL,
    trigger_source TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'running',
    summary_json TEXT,
    pr_number INTEGER,
    pr_url TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_factory_campaign_repo
    ON factory_campaign(repo_id, created_at);
CREATE TABLE IF NOT EXISTS factory_campaign_run(
    run_id TEXT PRIMARY KEY,
    campaign_id TEXT NOT NULL,
    repo_id TEXT NOT NULL,
    dimension TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    verdict TEXT,
    task_id TEXT,
    branch TEXT,
    worktree_path TEXT,
    report_json TEXT,
    test_files TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_factory_campaign_run_campaign
    ON factory_campaign_run(campaign_id);
CREATE INDEX IF NOT EXISTS idx_factory_campaign_run_repo
    ON factory_campaign_run(repo_id);
CREATE TABLE IF NOT EXISTS factory_defect(
    defect_id TEXT PRIMARY KEY,
    campaign_id TEXT NOT NULL,
    repo_id TEXT NOT NULL,
    run_id TEXT,
    dimension TEXT,
    severity TEXT NOT NULL,
    classification TEXT NOT NULL,
    title TEXT NOT NULL,
    root_cause TEXT,
    dedup_key TEXT,
    gh_issue_number INTEGER,
    gh_issue_url TEXT,
    detail_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(campaign_id, dedup_key)
);
CREATE INDEX IF NOT EXISTS idx_factory_defect_repo
    ON factory_defect(repo_id, dedup_key);
-- #170 外部代理会话台账：受鉴权上报接口（/api/factory/external-agents/report）
-- 写入，dashboard 只读聚合消费。session_id 幂等键（同会话重复上报 UPSERT）；
-- last_heartbeat_at 为服务端时间权威值；expires_at 仅终态行有值（保留期满
-- 后 list 读时惰性清理）。不参与工厂 Issue 状态机。
CREATE TABLE IF NOT EXISTS external_agent_sessions(
    session_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    name TEXT,
    role TEXT,
    repo_id TEXT,
    issue_number INTEGER,
    pr_number INTEGER,
    status TEXT NOT NULL,
    current_action TEXT,
    started_at TEXT,
    last_heartbeat_at TEXT NOT NULL,
    finished_at TEXT,
    expires_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_external_agent_heartbeat
    ON external_agent_sessions(status, last_heartbeat_at);
"""

# ---------- #75 Event Ledger 类型化 Fact ----------

#: Fact 词表：facts_for 返回的固定键集（代码化，非开放字典；ADR-0009）。
#: 四族事实——任务（task_id/run_id/retry_count）、PR（pr_number）、
#: 评审（review_head）、合并（merge_id/merge_state/merged_sha/merge_head_sha，
#: 经 factory_merge 连接读取——存储归属仍是台账，读路径统一经 store）。
FACT_KEYS: tuple[str, ...] = (
    "task_id", "run_id", "retry_count",
    "pr_number", "review_head",
    "merge_id", "merge_state", "merged_sha", "merge_head_sha",
)


class FactoryStore:
    """工厂状态层：全部状态在此库；事件流水可回放、可审计。"""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)
        self._db: aiosqlite.Connection | None = None

    # ---------- 生命周期 ----------
    async def init(self) -> None:
        """建库建表；幂等（重复执行无副作用）。"""
        if self._db is not None:
            return
        self._db = await aiosqlite.connect(self._db_path)
        await self._db.executescript(_SCHEMA)
        await self._db.commit()
        # 轻量迁移：旧库补齐 factory_event 的 result / retry_at 列（幂等）
        async with self._db.execute("PRAGMA table_info(factory_event)") as cur:
            cols = {r[1] for r in await cur.fetchall()}
        for col in ("result", "retry_at"):
            if col not in cols:
                await self._db.execute(f"ALTER TABLE factory_event ADD COLUMN {col} TEXT")
                await self._db.commit()
        # 票 20/22：旧库补齐 factory_request 扩展列（幂等）
        async with self._db.execute("PRAGMA table_info(factory_request)") as cur:
            req_cols = {r[1] for r in await cur.fetchall()}
        for col in ("planner_task_id", "plan_json", "issues_created",
                    "conversation_id"):
            if col not in req_cols:
                await self._db.execute(
                    f"ALTER TABLE factory_request ADD COLUMN {col} TEXT")
                await self._db.commit()
        # #2 P0：旧库补齐 factory_project.required_checks 列（幂等）
        async with self._db.execute("PRAGMA table_info(factory_project)") as cur:
            proj_cols = {r[1] for r in await cur.fetchall()}
        if "required_checks" not in proj_cols:
            await self._db.execute(
                "ALTER TABLE factory_project ADD COLUMN required_checks TEXT")
            await self._db.commit()
        # #35：旧库补齐 factory_issue 机器恢复子状态列（幂等）
        async with self._db.execute("PRAGMA table_info(factory_issue)") as cur:
            issue_cols = {r[1] for r in await cur.fetchall()}
        for col, col_type in (("recovery_state", "TEXT"),
                               ("attempts_used", "INTEGER"),
                               ("attempts_total", "INTEGER"),
                               ("last_attempt_ts", "TEXT"),
                               ("last_root_cause", "TEXT")):
            if col not in issue_cols:
                await self._db.execute(
                    f"ALTER TABLE factory_issue ADD COLUMN {col} {col_type}")
                await self._db.commit()
        # #75 Event Ledger 类型化 Fact：旧库补齐 Fact 列 + 索引（幂等）
        await self._migrate_typed_fact_columns()

    async def _migrate_typed_fact_columns(self) -> None:
        """#75：旧库补齐 factory_event Fact 列 / factory_merge 归属列 + 索引。

        沿用 init() 既有 PRAGMA table_info + ALTER TABLE ADD COLUMN 幂等
        模式；新库由 _SCHEMA 直接建全列，此处守卫不触发（ADR-0009 Q4）。

        #89：补 episode_id / attempt_no 类型化列（恢复 episode/attempt 语义
        的事实源，dashboard 读列不解析幂等键），并对历史恢复事件做一次性
        回填（键面遗留格式 → 列；解析器归 app.factory.routing 所有，函数内
        惰性 import 避免 store→routing 顶层循环）。回填幂等：仅处理
        episode_id IS NULL 且键面命中遗留格式的行。
        """
        async with self._db.execute("PRAGMA table_info(factory_event)") as cur:
            ev_cols = {r[1] for r in await cur.fetchall()}
        for col, col_type in (("task_id", "TEXT"), ("run_id", "TEXT"),
                               ("pr_number", "INTEGER"), ("head_sha", "TEXT"),
                               ("episode_id", "INTEGER"),
                               ("attempt_no", "INTEGER")):
            if col not in ev_cols:
                await self._db.execute(
                    f"ALTER TABLE factory_event ADD COLUMN {col} {col_type}")
                await self._db.commit()
        # #75 Q8：merge 结果唯一 owner（issue_id 归属 + 合并提交 sha）
        async with self._db.execute("PRAGMA table_info(factory_merge)") as cur:
            merge_cols = {r[1] for r in await cur.fetchall()}
        for col in ("issue_id", "merged_sha"):
            if col not in merge_cols:
                await self._db.execute(
                    f"ALTER TABLE factory_merge ADD COLUMN {col} TEXT")
                await self._db.commit()
        await self._db.execute(
            "CREATE INDEX IF NOT EXISTS idx_factory_merge_issue "
            "ON factory_merge(issue_id)")
        await self._db.commit()
        await self._backfill_recovery_episode_columns()

    async def _backfill_recovery_episode_columns(self) -> None:
        """#89：历史恢复事件的 episode_id / attempt_no 一次性回填。

        遗留幂等键格式（recovery-attempt:{iid}:ev{eid}:n{n} 等）曾由
        dashboard 正则解析承载呈现语义；#89 起读路径一律走类型化列，历史
        行在此迁移回填（解析语义与原 dashboard 正则字节一致——见
        routing.parse_legacy_recovery_idem docstring）。键面不含 :ev 段的
        事件（如调度器核对 restart-recover-verify:{iid}）历史上即按 orphan
        并入当前 episode，回填后保持 NULL、呈现语义不变。
        """
        from app.factory.routing import parse_legacy_recovery_idem
        async with self.db.execute(
            "SELECT event_id, idem_key FROM factory_event "
            "WHERE episode_id IS NULL AND idem_key IS NOT NULL "
            "AND kind IN ('machine_transition', 'recovery_attempt', "
            "'machine_release', 'recovery_verify_failed')"
        ) as cur:
            rows = await cur.fetchall()
        for event_id, idem_key in rows:
            episode, attempt = parse_legacy_recovery_idem(idem_key)
            if episode is None:
                continue
            await self.db.execute(
                "UPDATE factory_event SET episode_id=?, attempt_no=? "
                "WHERE event_id=?", (episode, attempt, event_id))
        await self.db.commit()

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("FactoryStore 尚未 init()")
        return self._db

    async def table_names(self) -> list[str]:
        async with self.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'factory%' "
            "ORDER BY name"
        ) as cur:
            rows = await cur.fetchall()
        return [r[0] for r in rows]

    # ---------- 项目与功能开关 ----------
    _PROJECT_COLS = (
        "repo_id", "name", "default_branch", "local_clone_path",
        "worktree_root", "base_ref", "feature_flags", "required_checks",
        "created_at", "updated_at",
    )

    async def upsert_project(self, repo_id: str, *, name: str, default_branch: str,
                             local_clone_path: str, worktree_root: str,
                             base_ref: str) -> dict[str, Any]:
        ts = now_iso()
        flags_json = json.dumps(DEFAULT_FLAGS, sort_keys=True)
        await self.db.execute(
            """INSERT INTO factory_project(
                   repo_id, name, default_branch, local_clone_path,
                   worktree_root, base_ref, feature_flags, created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT(repo_id) DO UPDATE SET
                   name=excluded.name,
                   default_branch=excluded.default_branch,
                   local_clone_path=excluded.local_clone_path,
                   worktree_root=excluded.worktree_root,
                   base_ref=excluded.base_ref,
                   updated_at=excluded.updated_at""",
            (repo_id, name, default_branch, local_clone_path,
             worktree_root, base_ref, flags_json, ts, ts),
        )
        await self.db.commit()
        row = await self.get_project(repo_id)
        assert row is not None
        return row

    async def get_project(self, repo_id: str) -> dict[str, Any] | None:
        async with self.db.execute(
            f"SELECT {', '.join(self._PROJECT_COLS)} "
            "FROM factory_project WHERE repo_id=?",
            (repo_id,),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        d = dict(zip(self._PROJECT_COLS, row))
        d["feature_flags"] = json.loads(d["feature_flags"] or "{}")
        d["required_checks"] = _parse_required_checks(d.get("required_checks"))
        return d

    async def list_projects(self) -> list[dict[str, Any]]:
        async with self.db.execute(
            f"SELECT {', '.join(self._PROJECT_COLS)} FROM factory_project ORDER BY repo_id"
        ) as cur:
            rows = await cur.fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            d = dict(zip(self._PROJECT_COLS, row))
            d["feature_flags"] = json.loads(d["feature_flags"] or "{}")
            d["required_checks"] = _parse_required_checks(
                d.get("required_checks"))
            out.append(d)
        return out

    async def get_feature_flags(self, repo_id: str) -> dict[str, Any]:
        """未注册的仓库返回默认关闭的开关。"""
        p = await self.get_project(repo_id)
        if p is None:
            return dict(DEFAULT_FLAGS)
        merged = dict(DEFAULT_FLAGS)
        merged.update(p["feature_flags"])
        return merged

    async def set_feature_flags(self, repo_id: str, *, enabled: bool | None = None,
                                auto_merge: bool | None = None,
                                auto_clean: bool | None = None,
                                issue_discovery: bool | None = None) -> dict[str, Any]:
        p = await self.get_project(repo_id)
        if p is None:
            raise KeyError(f"project not registered: {repo_id}")
        flags = dict(DEFAULT_FLAGS)
        flags.update(p["feature_flags"])
        if enabled is not None:
            flags["enabled"] = enabled
        if auto_merge is not None:
            flags["auto_merge"] = auto_merge
        if auto_clean is not None:
            flags["auto_clean"] = auto_clean
        if issue_discovery is not None:
            flags["issue_discovery"] = issue_discovery
        await self.db.execute(
            "UPDATE factory_project SET feature_flags=?, updated_at=? WHERE repo_id=?",
            (json.dumps(flags, sort_keys=True), now_iso(), repo_id),
        )
        await self.db.commit()
        return flags

    async def is_factory_enabled(self, repo_id: str) -> bool:
        """功能开关：关闭时工厂对该仓库不发生任何派发/合并行为。"""
        return (await self.get_feature_flags(repo_id))["enabled"] is True

    async def set_integration_breaker(self, repo_id: str, active: bool, *,
                                      reason: str = "") -> dict[str, Any]:
        """置/清仓库级 CI 熔断；记入 feature_flags（后续 set_feature_flags 调用保留）。"""
        p = await self.get_project(repo_id)
        if p is None:
            raise KeyError(f"project not registered: {repo_id}")
        flags = dict(DEFAULT_FLAGS)
        flags.update(p["feature_flags"])
        flags["integration_breaker"] = bool(active)
        if active and reason:
            flags["integration_breaker_reason"] = reason[:200]
        else:
            flags.pop("integration_breaker_reason", None)
        await self.db.execute(
            "UPDATE factory_project SET feature_flags=?, updated_at=? WHERE repo_id=?",
            (json.dumps(flags, sort_keys=True), now_iso(), repo_id),
        )
        await self.db.commit()
        return flags

    async def is_integration_breaker_active(self, repo_id: str) -> bool:
        """熔断激活标志；未注册仓库返回 False（与 get_feature_flags 一致，不抛异常）。"""
        return bool((await self.get_feature_flags(repo_id)).get("integration_breaker"))

    async def set_repo_paused(self, repo_id: str, paused: bool) -> dict[str, Any]:
        """置/清仓库暂停标志；记入 feature_flags（后续 set_feature_flags 调用保留）。"""
        p = await self.get_project(repo_id)
        if p is None:
            raise KeyError(f"project not registered: {repo_id}")
        flags = dict(DEFAULT_FLAGS)
        flags.update(p["feature_flags"])
        flags["repo_paused"] = bool(paused)
        await self.db.execute(
            "UPDATE factory_project SET feature_flags=?, updated_at=? WHERE repo_id=?",
            (json.dumps(flags, sort_keys=True), now_iso(), repo_id),
        )
        await self.db.commit()
        return flags

    async def is_repo_paused(self, repo_id: str) -> bool:
        """暂停标志；未注册仓库返回 False（与 get_feature_flags 一致，不抛异常）。"""
        return bool((await self.get_feature_flags(repo_id)).get("repo_paused"))

    # ---------- #71 自治档位与每仓库并行度 ----------
    async def set_autonomy_config(self, repo_id: str, *,
                                  tier: str | None = None,
                                  max_parallel: int | None = None
                                  ) -> dict[str, Any]:
        """置自治档位 / 每仓库并行度（feature_flags 面，每轮重读热生效）。

        None = 移除该键（回落全局默认档 / 全局滚动上限）；其余键保留。
        非法档位 / 并行度 → ValueError/TypeError（端点 422 映射）。
        """
        p = await self.get_project(repo_id)
        if p is None:
            raise KeyError(f"project not registered: {repo_id}")
        if tier is not None and tier not in AUTONOMY_TIERS:
            raise ValueError(
                f"autonomy_tier 非法：{tier!r}"
                f"（可选 {'/'.join(AUTONOMY_TIERS)}）")
        if max_parallel is not None:
            if not isinstance(max_parallel, int) or isinstance(max_parallel, bool):
                raise TypeError("max_parallel 必须为整数")
            if not 1 <= max_parallel <= MAX_PARALLEL_LIMIT:
                raise ValueError(
                    f"max_parallel 需在 1..{MAX_PARALLEL_LIMIT} 之间")
        flags = dict(DEFAULT_FLAGS)
        flags.update(p["feature_flags"])
        if tier is None:
            flags.pop("autonomy_tier", None)
        else:
            flags["autonomy_tier"] = tier
        if max_parallel is None:
            flags.pop("max_parallel", None)
        else:
            flags["max_parallel"] = max_parallel
        await self.db.execute(
            "UPDATE factory_project SET feature_flags=?, updated_at=? WHERE repo_id=?",
            (json.dumps(flags, sort_keys=True), now_iso(), repo_id),
        )
        await self.db.commit()
        # 归一化返回（与 get_autonomy_config 同构：tier/max_parallel/tier_explicit）
        return await self.get_autonomy_config(repo_id)

    async def get_autonomy_config(self, repo_id: str) -> dict[str, Any]:
        """读自治配置：tier 未显式配置回落全局默认档；并行度非法值视同未配置。"""
        p = await self.get_project(repo_id)
        if p is None:
            raise KeyError(f"project not registered: {repo_id}")
        flags = p["feature_flags"]
        explicit = flags.get("autonomy_tier")
        tier = explicit if explicit in AUTONOMY_TIERS else DEFAULT_AUTONOMY_TIER
        mp = flags.get("max_parallel")
        if (not isinstance(mp, int) or isinstance(mp, bool)
                or not 1 <= mp <= MAX_PARALLEL_LIMIT):
            mp = None
        return {"tier": tier, "tier_explicit": explicit in AUTONOMY_TIERS,
                "max_parallel": mp}

    # ---------- #2 P0：必需检查集合（显式声明，判绿门禁依据） ----------
    async def set_required_checks(self, repo_id: str, *,
                                  pre_merge: list[str | dict[str, Any]] | None = None,
                                  post_merge: list[str | dict[str, Any]] | None = None
                                  ) -> dict[str, list[str | dict[str, Any]]]:
        """显式声明判绿所需的必需检查集合；None = 保留现值（部分更新）。

        未注册仓库抛 KeyError（与 set_feature_flags 一致）。
        条目可为 str（旧式）或 {"name", "app_id"} dict（#7 Part 2 来源身份）；
        非法条目抛 ValueError（校验先行，不落库）。
        """
        p = await self.get_project(repo_id)
        if p is None:
            raise KeyError(f"project not registered: {repo_id}")
        checks = _parse_required_checks(p.get("required_checks"))
        if pre_merge is not None:
            checks["pre_merge"] = [_validate_required_entry(x) for x in pre_merge]
        if post_merge is not None:
            checks["post_merge"] = [_validate_required_entry(x) for x in post_merge]
        await self.db.execute(
            "UPDATE factory_project SET required_checks=?, updated_at=?"
            " WHERE repo_id=?", (json.dumps(checks, sort_keys=True), now_iso(),
            repo_id),
        )
        await self.db.commit()
        return checks

    async def get_required_checks(
        self, repo_id: str,
    ) -> dict[str, list[str | dict[str, Any]]]:
        """未注册仓库返回全空默认（与 get_feature_flags 一致，不抛异常）。"""
        p = await self.get_project(repo_id)
        if p is None:
            return dict(DEFAULT_REQUIRED_CHECKS)
        return p["required_checks"]

    # ---------- 请求（幂等键去重） ----------
    _REQUEST_COLS = (
        "request_id", "repo_id", "kind", "spec_ref", "idem_key",
        "state", "planner_task_id", "plan_json", "issues_created",
        "conversation_id",
        "created_at", "updated_at",
    )

    async def create_request(self, repo_id: str, kind: str, *,
                             spec_ref: str | None = None,
                             idem_key: str | None = None,
                             conversation_id: str | None = None
                             ) -> dict[str, Any]:
        if idem_key is not None:
            async with self.db.execute(
                "SELECT request_id FROM factory_request WHERE repo_id=? AND idem_key=?",
                (repo_id, idem_key),
            ) as cur:
                row = await cur.fetchone()
            if row is not None:
                got = await self.get_request(row[0])
                assert got is not None
                return got
        try:
            request_id = "FRQ-" + uuid.uuid4().hex[:12]
            ts = now_iso()
            await self.db.execute(
                "INSERT INTO factory_request("
                "request_id, repo_id, kind, spec_ref, idem_key, state, "
                "conversation_id, created_at, updated_at) "
                "VALUES(?,?,?,?,?,'created',?,?,?)",
                (request_id, repo_id, kind, spec_ref, idem_key,
                 conversation_id, ts, ts),
            )
            await self.db.commit()
            got = await self.get_request(request_id)
            assert got is not None
            return got
        except aiosqlite.IntegrityError:
            # 幂等竞态：并发写入已创建同键行，直接返回既有行
            assert idem_key is not None
            async with self.db.execute(
                "SELECT request_id FROM factory_request "
                "WHERE repo_id=? AND idem_key=?",
                (repo_id, idem_key),
            ) as cur2:
                row2 = await cur2.fetchone()
            assert row2 is not None
            got = await self.get_request(row2[0])
            assert got is not None
            return got

    async def get_request(self, request_id: str) -> dict[str, Any] | None:
        async with self.db.execute(
            f"SELECT {', '.join(self._REQUEST_COLS)} "
            "FROM factory_request WHERE request_id=?",
            (request_id,),
        ) as cur:
            row = await cur.fetchone()
        return dict(zip(self._REQUEST_COLS, row)) if row else None

    # ---------- intake 请求 planner 状态（票 20） ----------
    async def attach_planner(self, request_id: str,
                             planner_task_id: str) -> bool:
        """created → planning：CAS 挂 planner 任务（同任务重放幂等通过）。

        WHERE planner_task_id IS NULL OR =? —— 不同 planner 任务的并发挂接被
        拒绝（False）：调用方须自行取消刚创建的孤儿任务，库内不留孤儿指针。
        """
        cur = await self.db.execute(
            "UPDATE factory_request SET planner_task_id=?, state='planning', "
            "updated_at=? WHERE request_id=? "
            "AND state='created' AND (planner_task_id IS NULL OR planner_task_id=?)",
            (planner_task_id, now_iso(), request_id, planner_task_id),
        )
        accepted = cur.rowcount > 0
        if accepted:
            await self._insert_event(
                "request", request_id, "created", "planning",
                f"planner-attach:{request_id}:{planner_task_id}")
            await self.db.commit()
        return accepted

    async def save_request_plan(self, request_id: str,
                                plan_json: str | None, to_state: str,
                                *, result: str | None = None) -> bool:
        """planning → planned / plan_failed（CAS；事件幂等键去重）。"""
        cur = await self.db.execute(
            "UPDATE factory_request SET plan_json=?, state=?, updated_at=? "
            "WHERE request_id=? AND state='planning'",
            (plan_json, to_state, now_iso(), request_id),
        )
        accepted = cur.rowcount > 0
        if accepted:
            await self.append_event(
                "request", request_id, "planning", to_state,
                idem_key=f"request-{to_state}:{request_id}", result=result)
            await self.db.commit()
        return accepted

    async def append_issue_created(self, request_id: str,
                                   gh_number: int) -> list[int]:
        """把 gh 号追加进请求已建清单（JSON 列表，去重，立即落账）。"""
        row = await self.get_request(request_id)
        assert row is not None
        nums = json.loads(row["issues_created"] or "[]")
        if gh_number not in nums:
            nums.append(gh_number)
        await self.db.execute(
            "UPDATE factory_request SET issues_created=?, updated_at=? "
            "WHERE request_id=?",
            (json.dumps(nums), now_iso(), request_id),
        )
        await self.db.commit()
        return nums

    async def request_by_planner_task(self, task_id: str) -> dict[str, Any] | None:
        """planner 任务 → intake 请求（事件回调路由，重启后映射可从事件回填）。"""
        async with self.db.execute(
            f"SELECT {', '.join(self._REQUEST_COLS)} FROM factory_request "
            "WHERE planner_task_id=?",
            (task_id,),
        ) as cur:
            row = await cur.fetchone()
        return dict(zip(self._REQUEST_COLS, row)) if row else None

    async def list_planner_requests(self) -> list[dict[str, Any]]:
        """已挂 planner 任务的请求（重启恢复扫描）。"""
        async with self.db.execute(
            f"SELECT {', '.join(self._REQUEST_COLS)} FROM factory_request "
            "WHERE planner_task_id IS NOT NULL ORDER BY request_id"
        ) as cur:
            rows = await cur.fetchall()
        return [dict(zip(self._REQUEST_COLS, r)) for r in rows]

    # ---------- issue 状态机 ----------
    _ISSUE_COLS = (
        "issue_id", "repo_id", "request_id", "gh_issue_number",
        "state", "prior_state",
        "recovery_state", "attempts_used", "attempts_total",
        "last_attempt_ts", "last_root_cause",
        "created_at", "updated_at",
    )

    async def register_issue(self, repo_id: str, request_id: str | None,
                             gh_issue_number: int, *,
                             idem_key: str | None = None) -> dict[str, Any]:
        """登记 issue（repo+gh 号唯一去重）；首次登记写 None→PLANNING 事件。"""
        async with self.db.execute(
            "SELECT issue_id FROM factory_issue WHERE repo_id=? AND gh_issue_number=?",
            (repo_id, gh_issue_number),
        ) as cur:
            row = await cur.fetchone()
        if row is not None:
            got = await self.get_issue(row[0])
            assert got is not None
            return got
        try:
            issue_id = "ISS-" + uuid.uuid4().hex[:12]
            ts = now_iso()
            await self.db.execute(
                "INSERT INTO factory_issue("
                "issue_id, repo_id, request_id, gh_issue_number, state, created_at, updated_at) "
                "VALUES(?,?,?,?, 'PLANNING', ?, ?)",
                (issue_id, repo_id, request_id, gh_issue_number, ts, ts),
            )
            await self._insert_event("issue", issue_id, None, "PLANNING", idem_key)
            await self.db.commit()
            got = await self.get_issue(issue_id)
            assert got is not None
            return got
        except aiosqlite.IntegrityError:
            # 幂等竞态：并发登记已创建该 issue，直接返回既有行
            async with self.db.execute(
                "SELECT issue_id FROM factory_issue "
                "WHERE repo_id=? AND gh_issue_number=?",
                (repo_id, gh_issue_number),
            ) as cur2:
                row2 = await cur2.fetchone()
            assert row2 is not None
            got = await self.get_issue(row2[0])
            assert got is not None
            return got

    async def get_issue(self, issue_id: str) -> dict[str, Any] | None:
        async with self.db.execute(
            f"SELECT {', '.join(self._ISSUE_COLS)} "
            "FROM factory_issue WHERE issue_id=?",
            (issue_id,),
        ) as cur:
            row = await cur.fetchone()
        return dict(zip(self._ISSUE_COLS, row)) if row else None

    async def list_issues(self, repo_id: str | None = None, *,
                           state: str | None = None) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if repo_id is not None:
            clauses.append("repo_id=?")
            params.append(repo_id)
        if state is not None:
            clauses.append("state=?")
            params.append(state)
        sql = (
            f"SELECT {', '.join(self._ISSUE_COLS)} FROM factory_issue"
            + ((" WHERE " + " AND ".join(clauses)) if clauses else "")
            + " ORDER BY gh_issue_number"
        )
        async with self.db.execute(sql, tuple(params)) as cur:
            rows = await cur.fetchall()
        return [dict(zip(self._ISSUE_COLS, r)) for r in rows]

    async def list_issues_by_conversation(
            self, conversation_id: str) -> list[dict[str, Any]]:
        """指定对话驱动的 request 产出的 issue（JOIN factory_request）。

        发现类 issue（request_id=None 直接登记）不经过 factory_request，
        内连接天然将其排除：只出现在全量视图（list_issues）。
        """
        cols = ", ".join(
            f"factory_issue.{c}" for c in self._ISSUE_COLS)
        async with self.db.execute(
            f"SELECT {cols} FROM factory_issue "
            "JOIN factory_request "
            "ON factory_request.request_id = factory_issue.request_id "
            "WHERE factory_request.conversation_id=? "
            "ORDER BY factory_issue.gh_issue_number",
            (conversation_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [dict(zip(self._ISSUE_COLS, r)) for r in rows]

    async def add_dependency(self, repo_id: str, gh_issue_number: int,
                              depends_on: int) -> None:
        """登记显式依赖边（幂等；(repo, issue, depends_on) 唯一）。"""
        await self.db.execute(
            "INSERT OR IGNORE INTO factory_issue_dependency"
            "(repo_id, gh_issue_number, depends_on) VALUES(?,?,?)",
            (repo_id, gh_issue_number, depends_on),
        )
        await self.db.commit()

    async def dependency_edges(self, repo_id: str) -> list[tuple[int, int]]:
        """某仓库全量显式依赖边（(issue, depends_on)，确定性顺序）。"""
        async with self.db.execute(
            "SELECT gh_issue_number, depends_on FROM factory_issue_dependency "
            "WHERE repo_id=? ORDER BY gh_issue_number, depends_on",
            (repo_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [(r[0], r[1]) for r in rows]

    async def transition_issue(self, issue_id: str, to_state: str, *,
                               idem_key: str | None = None) -> dict[str, Any]:
        """迁移 issue 状态；非法迁移抛 IllegalTransition。

        同幂等键重复调用是幂等重放：返回当前行，不写重复事件。
        进入 PAUSED 保留现场（prior_state）；离开 PAUSED 仅可回到现场态。

        原子迁移：CAS UPDATE（WHERE 旧状态）+ rowcount 守本，并发失败抛
        IllegalTransition（事件流水不双写）。
        """
        got = await self.get_issue(issue_id)
        if got is None:
            raise KeyError(f"issue not found: {issue_id}")
        if idem_key is not None and await self._event_exists("issue", issue_id, idem_key):
            return got
        from_state = got["state"]
        allowed = set(_ISSUE_TRANSITIONS.get(from_state, frozenset()))
        if from_state == "PAUSED" and got["prior_state"] is not None:
            allowed.add(got["prior_state"])
        if to_state not in allowed:
            raise IllegalTransition(
                f"illegal transition {from_state} -> {to_state} (issue {issue_id})"
            )
        if to_state == "PAUSED":
            prior_state: str | None = from_state
        elif from_state == "PAUSED":
            prior_state = None
        else:
            prior_state = got["prior_state"]
        cur = await self.db.execute(
            "UPDATE factory_issue SET state=?, prior_state=?, updated_at=? "
            "WHERE issue_id=? AND state=?",
            (to_state, prior_state, now_iso(), issue_id, from_state),
        )
        if (cur.rowcount or 0) != 1:
            # CAS 守本：另一执行者已改变状态，拒绝写入，
            # 保证事件流水不双写（交接文档 §5：原子状态转换为必需项）
            raise IllegalTransition(
                f"concurrent transition on issue {issue_id} "
                f"(state changed from {from_state})"
            )
        await self._insert_event("issue", issue_id, from_state, to_state, idem_key)
        await self.db.commit()
        got2 = await self.get_issue(issue_id)
        assert got2 is not None
        return got2

    # ---------- worktree 台账 ----------
    _WORKTREE_COLS = (
        "worktree_id", "issue_id", "path", "branch", "state",
        "created_at", "updated_at",
    )

    async def record_worktree(self, issue_id: str, path: str, branch: str, *,
                              idem_key: str | None = None) -> dict[str, Any]:
        """登记 worktree（path 唯一去重）；首次登记写 created 事件。"""
        async with self.db.execute(
            "SELECT worktree_id FROM factory_worktree WHERE path=?", (path,)
        ) as cur:
            row = await cur.fetchone()
        if row is not None:
            got = await self.get_worktree(row[0])
            assert got is not None
            return got
        try:
            worktree_id = "WT-" + uuid.uuid4().hex[:12]
            ts = now_iso()
            await self.db.execute(
                "INSERT INTO factory_worktree("
                "worktree_id, issue_id, path, branch, state, created_at, updated_at) "
                "VALUES(?,?,?,?, 'created', ?, ?)",
                (worktree_id, issue_id, path, branch, ts, ts),
            )
            await self._insert_event("worktree", worktree_id, None, "created", idem_key)
            await self.db.commit()
            got = await self.get_worktree(worktree_id)
            assert got is not None
            return got
        except aiosqlite.IntegrityError:
            # 幂等竞态：并发写入已登记该 path，直接返回既有行
            async with self.db.execute(
                "SELECT worktree_id FROM factory_worktree WHERE path=?",
                (path,),
            ) as cur2:
                row2 = await cur2.fetchone()
            assert row2 is not None
            got = await self.get_worktree(row2[0])
            assert got is not None
            return got

    async def get_worktree(self, worktree_id: str) -> dict[str, Any] | None:
        async with self.db.execute(
            f"SELECT {', '.join(self._WORKTREE_COLS)} "
            "FROM factory_worktree WHERE worktree_id=?",
            (worktree_id,),
        ) as cur:
            row = await cur.fetchone()
        return dict(zip(self._WORKTREE_COLS, row)) if row else None

    async def set_worktree_state(self, issue_id: str, path: str, state: str, *,
                                 idem_key: str | None = None) -> dict[str, Any]:
        """更新 worktree 状态（issue+path 定位）；写事件流水。"""
        async with self.db.execute(
            "SELECT worktree_id FROM factory_worktree WHERE issue_id=? AND path=?",
            (issue_id, path),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            raise KeyError(f"worktree not found: {issue_id} / {path}")
        worktree_id = row[0]
        got = await self.get_worktree(worktree_id)
        assert got is not None
        if idem_key is not None and await self._event_exists("worktree", worktree_id, idem_key):
            return got
        cur = await self.db.execute(
            "UPDATE factory_worktree SET state=?, updated_at=? "
            "WHERE worktree_id=? AND state=?",
            (state, now_iso(), worktree_id, got["state"]),
        )
        if (cur.rowcount or 0) != 1:
            raise ConcurrentModificationError(
                f"concurrent worktree update: {worktree_id} "
                f"(state changed from {got['state']})"
            )
        await self._insert_event("worktree", worktree_id, got["state"], state, idem_key)
        await self.db.commit()
        got2 = await self.get_worktree(worktree_id)
        assert got2 is not None
        return got2

    async def list_worktrees(self, issue_id: str) -> list[dict[str, Any]]:
        """列出某 issue 的 worktree 台账（对账/接管/审计；不写新事件）。"""
        async with self.db.execute(
            f"SELECT {', '.join(self._WORKTREE_COLS)} "
            "FROM factory_worktree WHERE issue_id=? ORDER BY worktree_id",
            (issue_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [dict(zip(self._WORKTREE_COLS, r)) for r in rows]

    # ---------- 合并台账 ----------
    _MERGE_COLS = (
        "merge_id", "repo_id", "base_ref", "pr_number", "head_sha",
        "state", "created_at", "updated_at",
        # #75 Q8：merge 结果唯一 owner（issue_id 归属 + 合并提交 sha）
        "issue_id", "merged_sha",
    )

    async def record_merge(self, repo_id: str, base_ref: str, pr_number: int,
                           head_sha: str, *, issue_id: str | None = None,
                           idem_key: str | None = None) -> dict[str, Any]:
        """登记合并（repo+pr+head_sha 唯一去重）；首次登记写 created 事件。

        #75 Q8：issue_id 随台账行落库（merge 结果唯一 owner）；
        merged_sha（合并提交 sha）在合并确认时经 set_merge_state 写入。
        head_sha 是合并时锁定的 PR head——与 merged_sha 严格区分，
        两 SHA 不得交叉比对（janitor merged-verified 纪律）。
        """
        async with self.db.execute(
            "SELECT merge_id FROM factory_merge "
            "WHERE repo_id=? AND pr_number=? AND head_sha=?",
            (repo_id, pr_number, head_sha),
        ) as cur:
            row = await cur.fetchone()
        if row is not None:
            got = await self.get_merge(row[0])
            assert got is not None
            return got
        try:
            merge_id = "MG-" + uuid.uuid4().hex[:12]
            ts = now_iso()
            await self.db.execute(
                "INSERT INTO factory_merge("
                "merge_id, repo_id, base_ref, pr_number, head_sha, issue_id, "
                "state, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?, 'created', ?, ?)",
                (merge_id, repo_id, base_ref, pr_number, head_sha, issue_id,
                 ts, ts),
            )
            await self._insert_event("merge", merge_id, None, "created", idem_key)
            await self.db.commit()
            got = await self.get_merge(merge_id)
            assert got is not None
            return got
        except aiosqlite.IntegrityError:
            # 幂等竞态：并发写入已登记该合并，直接返回既有行
            async with self.db.execute(
                "SELECT merge_id FROM factory_merge "
                "WHERE repo_id=? AND pr_number=? AND head_sha=?",
                (repo_id, pr_number, head_sha),
            ) as cur2:
                row2 = await cur2.fetchone()
            assert row2 is not None
            got = await self.get_merge(row2[0])
            assert got is not None
            return got

    async def get_merge(self, merge_id: str) -> dict[str, Any] | None:
        async with self.db.execute(
            f"SELECT {', '.join(self._MERGE_COLS)} "
            "FROM factory_merge WHERE merge_id=?",
            (merge_id,),
        ) as cur:
            row = await cur.fetchone()
        return dict(zip(self._MERGE_COLS, row)) if row else None

    async def list_merges(
        self, repo_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """列出合并台账行（repo 过滤可选，按 merge_id 排序；工单 12 消费）。"""
        sql = "SELECT " + ", ".join(self._MERGE_COLS) + " FROM factory_merge"
        params: list[Any] = []
        if repo_id is not None:
            sql += " WHERE repo_id=?"
            params.append(repo_id)
        sql += " ORDER BY merge_id"
        async with self.db.execute(sql, tuple(params)) as cur:
            rows = await cur.fetchall()
        return [dict(zip(self._MERGE_COLS, r)) for r in rows]

    async def set_merge_state(self, merge_id: str, state: str, *,
                              idem_key: str | None = None,
                              merged_sha: str | None = None) -> dict[str, Any]:
        """更新合并状态；写事件流水（同幂等键重放不重复）。

        #75 Q8：merged_sha（合并提交 sha）在合并确认时随本方法写入台账
        （与 head_sha 严格区分，两 SHA 不得交叉比对）；CAS 语义不变。
        """
        got = await self.get_merge(merge_id)
        if got is None:
            raise KeyError(f"merge not found: {merge_id}")
        if idem_key is not None and await self._event_exists("merge", merge_id, idem_key):
            return got
        merged_part = ""
        merged_params: tuple[Any, ...] = ()
        if merged_sha is not None:
            merged_part = ", merged_sha=?"
            merged_params = (merged_sha,)
        cur = await self.db.execute(
            "UPDATE factory_merge SET state=?, updated_at=?" + merged_part + " "
            "WHERE merge_id=? AND state=?",
            (state, now_iso(), *merged_params, merge_id, got["state"]),
        )
        if (cur.rowcount or 0) != 1:
            raise ConcurrentModificationError(
                f"concurrent merge update: {merge_id} "
                f"(state changed from {got['state']})"
            )
        await self._insert_event("merge", merge_id, got["state"], state, idem_key)
        await self.db.commit()
        got2 = await self.get_merge(merge_id)
        assert got2 is not None
        return got2

    async def human_transition(self, issue_id: str, to_state: str, *,
                               actor: str, reason: str,
                               idem_key: str | None = None) -> dict[str, Any]:
        """人工决策通道（T17 run-3）：绕过 §6.3 状态机，仅用于人工决策。

        机器态（如 BLOCKED）无机器迁出通道，人工决策（如合并后复读
        确认真实已合并）经此通道进行并留审计痕：写 human_transition
        事件（result 携带 actor/reason，不落密钥）；to_state 必须是
        已知 issue 状态（状态机键 ∪ 终态），否则 ValueError；
        CAS 更新 + 幂等键去重（并发 rowcount 失败抛 IllegalTransition）。
        安全基线：人工决策不走机器状态机，须逐次留操作者与理由。
        """
        got = await self.get_issue(issue_id)
        if got is None:
            raise KeyError(f"issue not found: {issue_id}")
        if idem_key is not None and await self._event_exists(
                "human_transition", issue_id, idem_key):
            return got
        known = set(_ISSUE_TRANSITIONS) | ISSUE_TERMINAL_STATES
        if to_state not in known:
            raise ValueError(f"unknown issue state: {to_state}")
        from_state = got["state"]
        sql, params = self._issue_update_sql(issue_id, to_state, from_state)
        cur = await self.db.execute(sql, tuple(params))
        if (cur.rowcount or 0) != 1:
            raise IllegalTransition(
                f"concurrent human transition on issue {issue_id} "
                f"(state changed from {from_state})")
        await self._insert_event(
            "human_transition", issue_id, from_state, to_state, idem_key,
            result=f"actor={actor};reason={reason}")
        await self.db.commit()
        got2 = await self.get_issue(issue_id)
        assert got2 is not None
        return got2

    @staticmethod
    def _issue_update_sql(issue_id: str, to_state: str,
                          from_state: str) -> tuple[str, list[Any]]:
        """主态 UPDATE SQL（human/machine 通道共用）。

        人工决策从 BLOCKED 迁出时同步清空机器恢复台账 5 列
（#35：新事故开新账，旧恢复现场不再被机器核对读取）。
        """
        fields = ["state"]
        values: list[Any] = [to_state]
        if from_state == "BLOCKED" and to_state != "BLOCKED":
            fields += ["recovery_state", "attempts_used", "attempts_total",
                       "last_attempt_ts", "last_root_cause"]
            values += [None, None, None, None, None]
        fields.append("updated_at")
        values += [now_iso(), issue_id, from_state]
        return ("UPDATE factory_issue SET "
                + ", ".join(f"{f}=?" for f in fields)
                + " WHERE issue_id=? AND state=?", values)

    @staticmethod
    def _check_machine_rule(recovery_state: str, reason_rule: str,
                           recovery_fields: dict[str, Any] | None) -> None:
        """机器规则表校验（C901 拆分；§2 受控通道语义）。

        未知 rule / 未知子态目标 / 台账字段白名单外键 → ValueError；
        rule 与目标不匹配 → IllegalTransition。
        """
        targets = MACHINE_RULES.get(reason_rule)
        if targets is None:
            raise ValueError(f"unknown machine rule: {reason_rule}")
        if recovery_state not in RECOVERY_STATES:
            raise ValueError(f"unknown recovery state: {recovery_state}")
        bad = sorted(set(recovery_fields or ())
                     - set(_RECOVERY_BUDGET_KEYS))
        if bad:
            raise ValueError(f"unknown recovery fields: {bad}")
        if recovery_state not in targets:
            raise IllegalTransition(
                f"machine rule '{reason_rule}' cannot target "
                f"{recovery_state} (allowed: {sorted(targets)})")

    @staticmethod
    def _recovery_update_sql(issue_id: str, from_sub: str | None,
                            to_sub: str,
                            recovery_fields: dict[str, Any] | None,
                            ) -> tuple[str, list[Any]]:
        """机器子态 CAS UPDATE SQL（C901 拆分；NULL 安全双变体）。

        主态必须仍为 BLOCKED（ADR-0008 场内分区）；子态 WHERE 按
        from_sub 是否 NULL 选变体。params 顺序：
        [to_sub, now, *字段值, issue_id, from_sub?]。
        """
        sets: list[str] = ["recovery_state=?", "updated_at=?"]
        fields = sorted(recovery_fields or {})
        for key in fields:
            sets.append(f"{key}=?")
        cond = "WHERE issue_id=? AND state='BLOCKED'"
        if from_sub is None:
            cond += " AND recovery_state IS NULL"
        else:
            cond += " AND recovery_state=?"
        params = [to_sub, now_iso()] + [
            (recovery_fields or {})[k] for k in fields]
        params.append(issue_id)
        if from_sub is not None:
            params.append(from_sub)
        return ("UPDATE factory_issue SET "
                + ", ".join(sets) + " " + cond, params)

    async def machine_transition(self, issue_id: str, *, recovery_state: str,
                                recovery_fields: dict[str, Any] | None = None,
                                reason_rule: str,
                                idem_key: str | None = None,
                                episode_id: int | None = None,
                                attempt_no: int | None = None) -> dict[str, Any]:
        """机器受控通道（#35 §2）：BLOCKED 场内恢复子态 CAS 迁移。

        与 human_transition 同构：CAS + rowcount + 幂等键；
        actor=machine、理由由 MACHINE_RULES 规则表生成（不靠 prompt）、
        独立审计台账 kind=machine_transition。仅主态 BLOCKED 可调用；
        子态迁移须同时命中 MACHINE_RULES 与 _RECOVERY_TRANSITIONS，
        并发 rowcount 失败抛 IllegalTransition（事件不双写）。
        设计扩展：NULL → WAITING_HUMAN 直接升级（根因 fatal，ADR-0007）。
        #89：episode_id / attempt_no 经类型化列落账（恢复编排器传入入口
        事件号 / 尝试序号；呈现与预算计数读列，不解析幂等键键面）。
        """
        got = await self.get_issue(issue_id)
        if got is None:
            raise KeyError(f"issue not found: {issue_id}")
        if idem_key is not None and await self._event_exists(
                "machine_transition", issue_id, idem_key):
            return got
        if got["state"] != "BLOCKED":
            raise ValueError(
                f"machine_transition requires state=BLOCKED, "
                f"got {got['state']} (issue {issue_id})")
        self._check_machine_rule(recovery_state, reason_rule,
                                 recovery_fields)
        from_sub: str | None = got["recovery_state"]
        if recovery_state not in _RECOVERY_TRANSITIONS.get(
                from_sub, frozenset()):
            raise IllegalTransition(
                f"illegal recovery transition {from_sub} -> "
                f"{recovery_state} (issue {issue_id})")
        sql, params = self._recovery_update_sql(
            issue_id, from_sub, recovery_state, recovery_fields)
        cur = await self.db.execute(sql, tuple(params))
        if (cur.rowcount or 0) != 1:
            # CAS 守本：并发写已改变子态，拒绝写入，事件不双写
            raise IllegalTransition(
                f"concurrent machine transition on issue {issue_id} "
                f"(recovery_state changed from {from_sub})")
        await self._insert_event(
            "machine_transition", issue_id, from_sub or "BLOCKED",
            recovery_state, idem_key,
            result=(f"actor=machine;rule={reason_rule};"
                    f"target={recovery_state}"),
            episode_id=episode_id, attempt_no=attempt_no)
        await self.db.commit()
        got2 = await self.get_issue(issue_id)
        assert got2 is not None
        return got2

    @staticmethod
    def _release_update_sql(issue_id: str,
                            to_state: str) -> tuple[str, list[Any]]:
        """machine_release 放行 UPDATE SQL（#37）：主态 + 清恢复台账 5 列。

        CAS 条件：主态仍为 BLOCKED 且子态仍为 RECOVERY_VERIFYING。
        """
        return (
            ("UPDATE factory_issue SET state=?, recovery_state=NULL, "
             "attempts_used=NULL, attempts_total=NULL, "
             "last_attempt_ts=NULL, last_root_cause=NULL, updated_at=? "
             "WHERE issue_id=? AND state='BLOCKED' "
             "AND recovery_state='RECOVERY_VERIFYING'"),
            [to_state, now_iso(), issue_id])

    async def machine_release(self, issue_id: str, *, to_state: str,
                              reason_rule: str,
                              idem_key: str | None = None,
                              episode_id: int | None = None,
                              attempt_no: int | None = None) -> dict[str, Any]:
        """BLOCKED 受控放行通道（#37 设计扩展，ADR-0008 修订）。

        机器离开 BLOCKED 的唯一受控出口：恢复验证通过，Issue 回到阻塞前
        主态续跑常规链。前置：主态 BLOCKED 且恢复子态 RECOVERY_VERIFYING；
        to_state 须在 RELEASE_RULES[reason_rule] 白名单内；恢复台账 5 列同步
        清空（与人工迁出同语义）。CAS 守本：子态已被并发写改变则抛
        IllegalTransition（事件不双写）；台账独立 kind=machine_release。
        #89：episode_id / attempt_no 类型化列同范式透传（恢复编排器传入）。
        """
        got = await self.get_issue(issue_id)
        if got is None:
            raise KeyError(f"issue not found: {issue_id}")
        if idem_key is not None and await self._event_exists(
                "machine_release", issue_id, idem_key):
            return got
        if got["state"] != "BLOCKED":
            raise ValueError(
                f"machine_release requires state=BLOCKED, "
                f"got {got['state']} (issue {issue_id})")
        if got["recovery_state"] != "RECOVERY_VERIFYING":
            raise IllegalTransition(
                f"machine_release requires recovery_state="
                f"RECOVERY_VERIFYING, got {got['recovery_state']} "
                f"(issue {issue_id})")
        targets = RELEASE_RULES.get(reason_rule)
        if targets is None:
            raise ValueError(f"unknown release rule: {reason_rule}")
        if to_state not in targets:
            raise ValueError(
                f"release rule '{reason_rule}' cannot target {to_state} "
                f"(allowed: {sorted(targets)})")
        sql, params = self._release_update_sql(issue_id, to_state)
        cur = await self.db.execute(sql, tuple(params))
        if (cur.rowcount or 0) != 1:
            # CAS 守本：并发写已改变子态，拒绝写入，事件不双写
            raise IllegalTransition(
                f"concurrent release on issue {issue_id} "
                f"(recovery_state changed from RECOVERY_VERIFYING)")
        await self._insert_event(
            "machine_release", issue_id, "BLOCKED", to_state, idem_key,
            result=(f"actor=machine;rule={reason_rule};to={to_state}"),
            episode_id=episode_id, attempt_no=attempt_no)
        await self.db.commit()
        got2 = await self.get_issue(issue_id)
        assert got2 is not None
        return got2

    async def machine_cancel(self, issue_id: str, *,
                             reason_rule: str,
                             idem_key: str | None = None) -> dict[str, Any]:
        """#71 自主终止受控通道：BLOCKED → CANCELLED（终态）。

        全托管/AI先判档失败语义的唯一机器出口（共识 3）：BLOCKED 是主状态
        机终态（§6.3 无出边），常规 transition_issue 不可迁出；本通道与
        machine_release 同范式——reason_rule 须在 CANCEL_RULES 白名单、
        目标固定 CANCELLED、CAS 守本（并发写拒绝）、恢复台账 5 列同步清空
        （_issue_update_sql 同语义）、独立 kind=machine_cancel 审计流水。
        已 CANCELLED → 幂等返回当前行（重复终止安全）。
        """
        got = await self.get_issue(issue_id)
        if got is None:
            raise KeyError(f"issue not found: {issue_id}")
        if idem_key is not None and await self._event_exists(
                "machine_cancel", issue_id, idem_key):
            return got
        if got["state"] == "CANCELLED":
            return got  # 幂等：已终止
        if got["state"] != "BLOCKED":
            raise IllegalTransition(
                f"machine_cancel requires state=BLOCKED, "
                f"got {got['state']} (issue {issue_id})")
        targets = CANCEL_RULES.get(reason_rule)
        if targets is None:
            raise ValueError(f"unknown cancel rule: {reason_rule}")
        if "CANCELLED" not in targets:
            raise ValueError(f"cancel rule '{reason_rule}' has no target")
        sql, params = self._issue_update_sql(issue_id, "CANCELLED", "BLOCKED")
        cur = await self.db.execute(sql, tuple(params))
        if (cur.rowcount or 0) != 1:
            raise IllegalTransition(
                f"concurrent cancel on issue {issue_id} "
                "(state changed concurrently)")
        await self._insert_event(
            "machine_cancel", issue_id, "BLOCKED", "CANCELLED", idem_key,
            result=(f"actor=machine;rule={reason_rule};to=CANCELLED"))
        await self.db.commit()
        got2 = await self.get_issue(issue_id)
        assert got2 is not None
        return got2

    # ---------- 事件流水 ----------
    # #75：类型化 Fact 列随事件读出（加法变更——reader 按键取值不受影响；
    # result prose 仍是证据，列是事实，无双真值来源，ADR-0009 Q2/Q7）。
    # #89：episode_id / attempt_no 同范式——恢复 episode/attempt 语义的
    # 事实列（幂等键键面解析退役，历史行经迁移回填）。
    _EVENT_COLS = (
        "event_id", "kind", "object_id", "from_state", "to_state", "idem_key",
        "result", "retry_at", "ts",
        "task_id", "run_id", "pr_number", "head_sha",
        "episode_id", "attempt_no",
    )

    async def _event_exists(self, kind: str, object_id: str, idem_key: str) -> bool:
        async with self.db.execute(
            "SELECT 1 FROM factory_event "
            "WHERE kind=? AND object_id=? AND idem_key=? LIMIT 1",
            (kind, object_id, idem_key),
        ) as cur:
            return (await cur.fetchone()) is not None

    async def _insert_event(self, kind: str, object_id: str,
                            from_state: str | None, to_state: str,
                            idem_key: str | None, *,
                            result: str | None = None,
                            retry_at: str | None = None,
                            task_id: str | None = None,
                            run_id: str | None = None,
                            pr_number: int | None = None,
                            head_sha: str | None = None,
                            episode_id: int | None = None,
                            attempt_no: int | None = None) -> None:
        await self.db.execute(
            "INSERT INTO factory_event(kind, object_id, from_state, to_state, "
            "idem_key, result, retry_at, ts, task_id, run_id, pr_number, "
            "head_sha, episode_id, attempt_no) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (kind, object_id, from_state, to_state, idem_key,
             result, retry_at, now_iso(), task_id, run_id, pr_number, head_sha,
             episode_id, attempt_no),
        )

    async def append_event(self, kind: str, object_id: str,
                           from_state: str | None, to_state: str, *,
                           idem_key: str | None = None,
                           result: str | None = None,
                           retry_at: str | None = None,
                           task_id: str | None = None,
                           run_id: str | None = None,
                           pr_number: int | None = None,
                           head_sha: str | None = None,
                           episode_id: int | None = None,
                           attempt_no: int | None = None) -> bool:
        """写事件流水；同幂等键已存在则不重写，返回 False。

        result=结果标记（不存密钥）；retry_at=下次重试时间（ISO 字符串，
        由调度器工单消费）。

        #75：task_id / run_id / pr_number / head_sha 为类型化 Fact 列
        （ADR-0009 固定词表，代码化而非解析 result prose）；result prose
        照常写入、字节不变（双写过渡期），旧 reader 不受影响。
        #89：episode_id / attempt_no 为恢复 episode/attempt 事实列（写入方
        = recovery 编排器；读方 dashboard/预算计数，键面解析退役）。
        """
        if idem_key is not None and await self._event_exists(kind, object_id, idem_key):
            return False
        await self._insert_event(kind, object_id, from_state, to_state, idem_key,
                                 result=result, retry_at=retry_at,
                                 task_id=task_id, run_id=run_id,
                                 pr_number=pr_number, head_sha=head_sha,
                                 episode_id=episode_id, attempt_no=attempt_no)
        await self.db.commit()
        return True

    async def events(self, kind: str, object_id: str) -> list[dict[str, Any]]:
        """按写入顺序回放事件流水（审计）。"""
        async with self.db.execute(
            f"SELECT {', '.join(self._EVENT_COLS)} "
            "FROM factory_event WHERE kind=? AND object_id=? ORDER BY event_id",
            (kind, object_id),
        ) as cur:
            rows = await cur.fetchall()
        return [dict(zip(self._EVENT_COLS, r)) for r in rows]

    async def list_events(self, *, object_ids: list[str] | None = None,
                          kinds: list[str] | None = None,
                          limit: int = 200,
                          before: int | None = None) -> list[dict[str, Any]]:
        """监控台只读事件聚合查询（按 event_id 降序，游标分页）。

        before：游标（仅取 event_id 严格小于该值的事件）；object_ids /
        kinds：IN 过滤；limit：单页行数上限。
        """
        clauses: list[str] = []
        params: list[Any] = []
        if object_ids:
            clauses.append(
                "object_id IN (" + ",".join("?" for _ in object_ids) + ")")
            params.extend(object_ids)
        if kinds:
            clauses.append("kind IN (" + ",".join("?" for _ in kinds) + ")")
            params.extend(kinds)
        if before is not None:
            clauses.append("event_id < ?")
            params.append(before)
        sql = (
            f"SELECT {', '.join(self._EVENT_COLS)} FROM factory_event"
            + ((" WHERE " + " AND ".join(clauses)) if clauses else "")
            + " ORDER BY event_id DESC LIMIT ?"
        )
        params.append(limit)
        async with self.db.execute(sql, tuple(params)) as cur:
            rows = await cur.fetchall()
        return [dict(zip(self._EVENT_COLS, r)) for r in rows]

    async def list_repo_audit(self, repo_id: str, *,
                              kinds: list[str] | None = None,
                              limit: int = 50) -> list[dict[str, Any]]:
        """#71 仓库级自主处置审计视图（页面只承载查看，不设操作门）。

        factory_event LEFT JOIN factory_issue（object_id=issue_id）取
        issue 级事件；仓库级事件（object_id=repo_id，如 repo_registered /
        repo_autonomy_updated）按 object_id 直取。kinds 可选过滤。
        """
        cols = self._EVENT_COLS
        sql = (
            f"SELECT {', '.join('e.' + c for c in cols)} "
            "FROM factory_event e LEFT JOIN factory_issue i "
            "ON e.object_id = i.issue_id "
            "WHERE (i.repo_id = ? OR e.object_id = ?)"
        )
        params: list[Any] = [repo_id, repo_id]
        if kinds:
            sql += " AND e.kind IN (" + ",".join("?" for _ in kinds) + ")"
            params.extend(kinds)
        sql += " ORDER BY e.event_id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        async with self.db.execute(sql, tuple(params)) as cur:
            rows = await cur.fetchall()
        return [dict(zip(cols, r)) for r in rows]

    # ---------- #75 Fact 读路径（ADR-0009） ----------

    async def facts_for(self, issue_id: str) -> dict[str, Any]:
        """issue 级事实快照：固定键集 FACT_KEYS（代码化词表，非开放字典）。

        四族事实——任务（task_id/run_id：最新任务事件 latest-wins；
        retry_count：task_retry 事件数）、PR（pr_number：最新 pr_open）、
        评审（review_head：最新带 head 的评审事件）、合并（merge_id /
        merge_state / merged_sha / merge_head_sha：factory_merge 连接读取，
        存储归属仍是台账，读路径统一经 store）。

        全部经类型化列读取，不解析 result prose（阶段② #76 reader 切换
        的目标接缝）；缺失事实 → 值 None，键始终齐全。
        """
        facts: dict[str, Any] = {key: None for key in FACT_KEYS}
        async with self.db.execute(
            "SELECT task_id, run_id FROM factory_event "
            "WHERE object_id=? AND kind IN ('task_created','task_retry') "
            "AND task_id IS NOT NULL ORDER BY event_id DESC LIMIT 1",
            (issue_id,),
        ) as cur:
            row = await cur.fetchone()
        if row is not None:
            facts["task_id"], facts["run_id"] = row[0], row[1]
        async with self.db.execute(
            "SELECT COUNT(*) FROM factory_event "
            "WHERE object_id=? AND kind='task_retry'", (issue_id,),
        ) as cur:
            facts["retry_count"] = (await cur.fetchone())[0]
        async with self.db.execute(
            "SELECT pr_number FROM factory_event "
            "WHERE object_id=? AND kind='pr_open' AND pr_number IS NOT NULL "
            "ORDER BY event_id DESC LIMIT 1",
            (issue_id,),
        ) as cur:
            row = await cur.fetchone()
        if row is not None:
            facts["pr_number"] = row[0]
        async with self.db.execute(
            "SELECT head_sha FROM factory_event "
            "WHERE object_id=? AND kind IN ('review_task_created',"
            "'review_passed','review_failed') AND head_sha IS NOT NULL "
            "ORDER BY event_id DESC LIMIT 1",
            (issue_id,),
        ) as cur:
            row = await cur.fetchone()
        if row is not None:
            facts["review_head"] = row[0]
        async with self.db.execute(
            "SELECT merge_id, state, merged_sha, head_sha FROM factory_merge "
            "WHERE issue_id=? ORDER BY updated_at DESC, merge_id DESC LIMIT 1",
            (issue_id,),
        ) as cur:
            row = await cur.fetchone()
        if row is not None:
            (facts["merge_id"], facts["merge_state"],
             facts["merged_sha"], facts["merge_head_sha"]) = row
        return facts

    async def task_map(self) -> dict[str, str]:
        """开发 task_id → issue_id 全量映射（task_created / task_retry
        类型化列）。

        取代对 result prose 的正则扫描（#76 退役）。
        按 event_id 升序构建；幂等键保证 task_id 唯一，防御性后写覆盖。
        #76：kind 过滤与 docstring 语义对齐——review_task_created 自
        #76 起也携带类型化 task_id（评审任务 ID），但评审任务不得进入
        开发任务路由表（否则 on_task_state 会把评审终态误路由到开发
        收尾链）；评审映射经 events("review_task_created") 类型化列直读。
        """
        async with self.db.execute(
            "SELECT task_id, object_id FROM factory_event "
            "WHERE task_id IS NOT NULL "
            "AND kind IN ('task_created','task_retry') ORDER BY event_id"
        ) as cur:
            rows = await cur.fetchall()
        return {task_id: object_id for task_id, object_id in rows}

    async def list_all_worktrees(self) -> list[dict[str, Any]]:
        """全量 worktree 台账行（ORDER BY worktree_id；监控台消费）。"""
        async with self.db.execute(
            f"SELECT {', '.join(self._WORKTREE_COLS)} "
            "FROM factory_worktree ORDER BY worktree_id"
        ) as cur:
            rows = await cur.fetchall()
        return [dict(zip(self._WORKTREE_COLS, r)) for r in rows]

    async def list_requests(self, repo_id: str | None = None,
                            conversation_id: str | None = None,
                            ) -> list[dict[str, Any]]:
        """request 台账只读查询（repo / conversation 过滤可选，按 request_id 排序）。"""
        clauses: list[str] = []
        params: list[Any] = []
        if repo_id is not None:
            clauses.append("repo_id=?")
            params.append(repo_id)
        if conversation_id is not None:
            clauses.append("conversation_id=?")
            params.append(conversation_id)
        sql = (
            f"SELECT {', '.join(self._REQUEST_COLS)} FROM factory_request"
            + ((" WHERE " + " AND ".join(clauses)) if clauses else "")
            + " ORDER BY request_id"
        )
        async with self.db.execute(sql, tuple(params)) as cur:
            rows = await cur.fetchall()
        return [dict(zip(self._REQUEST_COLS, r)) for r in rows]

    # ---------- 租约（lease） ----------
    async def acquire_lease(self, resource: str, holder: str,
                            ttl_seconds: float) -> bool:
        """获取/续期租约：无租约则创建；本持租者续期；过期租约可抢占；否则拒绝。"""
        now = time.time()
        cur = await self.db.execute(
            """INSERT INTO factory_lease(resource, holder, expires_at) VALUES(?,?,?)
               ON CONFLICT(resource) DO UPDATE SET
                   holder=excluded.holder,
                   expires_at=excluded.expires_at
               WHERE factory_lease.holder = excluded.holder
                  OR factory_lease.expires_at <= ?""",
            (resource, holder, now + ttl_seconds, now),
        )
        # SQLite rowcount 语义：DO UPDATE ... WHERE 分支无操作（他人持租且未过期）报 0；
        # 新获取 / 自续期 / 抢占过期租约实际写入，报 >= 1。
        await self.db.commit()
        return (cur.rowcount or 0) >= 1

    async def release_lease(self, resource: str, holder: str) -> bool:
        """仅持租者可释放自己的租约。"""
        cur = await self.db.execute(
            "DELETE FROM factory_lease WHERE resource=? AND holder=?",
            (resource, holder),
        )
        await self.db.commit()
        return (cur.rowcount or 0) >= 1

    async def lease_holder(self, resource: str) -> str | None:
        """当前有效租约的持有者；无租约或已过期返回 None。"""
        async with self.db.execute(
            "SELECT holder FROM factory_lease WHERE resource=? AND expires_at > ?",
            (resource, time.time()),
        ) as cur:
            row = await cur.fetchone()
        return row[0] if row else None

    # ---------- #70 测试战役（配置 / campaign / 维度 run / 缺陷台账） ----------

    _TESTING_CONFIG_COLS = ("repo_id", "config_json", "created_at", "updated_at")
    _CAMPAIGN_COLS = (
        "campaign_id", "repo_id", "target_sha", "mode", "trigger_source",
        "state", "summary_json", "pr_number", "pr_url", "created_at",
        "updated_at",
    )
    _CAMPAIGN_RUN_COLS = (
        "run_id", "campaign_id", "repo_id", "dimension", "state", "verdict",
        "task_id", "branch", "worktree_path", "report_json", "test_files",
        "created_at", "updated_at",
    )
    _DEFECT_COLS = (
        "defect_id", "campaign_id", "repo_id", "run_id", "dimension",
        "severity", "classification", "title", "root_cause", "dedup_key",
        "gh_issue_number", "gh_issue_url", "detail_json", "created_at",
        "updated_at",
    )
    #: update_campaign_run 可写字段白名单（未知键拒绝，防列名注入）
    _RUN_UPDATABLE_COLS = frozenset({
        "state", "verdict", "task_id", "branch", "worktree_path",
        "report_json", "test_files",
    })

    async def get_testing_config(self, repo_id: str) -> dict[str, Any]:
        """每仓库测试配置（与缺省深合并；未注册仓库抛 KeyError）。"""
        if await self.get_project(repo_id) is None:
            raise KeyError(f"project not registered: {repo_id}")
        async with self.db.execute(
            "SELECT config_json FROM factory_testing_config WHERE repo_id=?",
            (repo_id,),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return default_testing_config()
        try:
            stored = json.loads(row[0])
        except json.JSONDecodeError:
            stored = None  # 损坏配置回落缺省（fail-safe，不阻断战役）
        return merge_testing_config(stored if isinstance(stored, dict) else None)

    async def set_testing_config(self, repo_id: str,
                                 patch: dict[str, Any]) -> dict[str, Any]:
        """合并写入测试配置（补丁先经 validate_config_patch 校验；热生效）。"""
        if await self.get_project(repo_id) is None:
            raise KeyError(f"project not registered: {repo_id}")
        clean = validate_config_patch(patch)
        current = await self.get_testing_config(repo_id)
        base = dict(current)
        base.update(clean)
        # dimensions 逐维深合并（补丁只写部分维度时不丢其余维度现值）
        base["dimensions"] = {**current["dimensions"],
                              **clean.get("dimensions", {})}
        merged = merge_testing_config(base)
        ts = now_iso()
        async with self.db.execute(
            "SELECT repo_id FROM factory_testing_config WHERE repo_id=?",
            (repo_id,),
        ) as cur:
            exists = await cur.fetchone() is not None
        if exists:
            await self.db.execute(
                "UPDATE factory_testing_config SET config_json=?, updated_at=?"
                " WHERE repo_id=?",
                (json.dumps(merged, sort_keys=True), ts, repo_id),
            )
        else:
            await self.db.execute(
                "INSERT INTO factory_testing_config(repo_id, config_json,"
                " created_at, updated_at) VALUES(?,?,?,?)",
                (repo_id, json.dumps(merged, sort_keys=True), ts, ts),
            )
        await self.db.commit()
        return merged

    async def create_campaign(self, repo_id: str, target_sha: str, mode: str,
                              trigger_source: str) -> dict[str, Any]:
        campaign_id = "CAM-" + uuid.uuid4().hex[:12]
        ts = now_iso()
        await self.db.execute(
            "INSERT INTO factory_campaign(campaign_id, repo_id, target_sha,"
            " mode, trigger_source, state, created_at, updated_at)"
            " VALUES(?,?,?,?,?,'running',?,?)",
            (campaign_id, repo_id, target_sha, mode, trigger_source, ts, ts),
        )
        await self.db.commit()
        row = await self.get_campaign(campaign_id)
        assert row is not None
        return row

    async def get_campaign(self, campaign_id: str) -> dict[str, Any] | None:
        async with self.db.execute(
            f"SELECT {', '.join(self._CAMPAIGN_COLS)} FROM factory_campaign"
            " WHERE campaign_id=?",
            (campaign_id,),
        ) as cur:
            row = await cur.fetchone()
        return dict(zip(self._CAMPAIGN_COLS, row)) if row else None

    async def list_campaigns(self, repo_id: str | None = None, *,
                             state: str | None = None,
                             limit: int = 50) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if repo_id is not None:
            clauses.append("repo_id=?")
            params.append(repo_id)
        if state is not None:
            clauses.append("state=?")
            params.append(state)
        sql = (
            f"SELECT {', '.join(self._CAMPAIGN_COLS)} FROM factory_campaign"
            + ((" WHERE " + " AND ".join(clauses)) if clauses else "")
            + " ORDER BY created_at DESC, campaign_id DESC LIMIT ?"
        )
        params.append(max(1, min(500, int(limit))))
        async with self.db.execute(sql, tuple(params)) as cur:
            rows = await cur.fetchall()
        return [dict(zip(self._CAMPAIGN_COLS, r)) for r in rows]

    async def set_campaign_state(
            self, campaign_id: str, state: str | None = None, *,
            summary_json: Any = _UNSET, pr_number: Any = _UNSET,
            pr_url: Any = _UNSET) -> dict[str, Any] | None:
        """更新战役行（只写提供的字段；state 缺失 = 不迁移）。"""
        sets: list[str] = []
        params: list[Any] = []
        if state is not None:
            sets.append("state=?")
            params.append(state)
        if summary_json is not _UNSET:
            sets.append("summary_json=?")
            params.append(summary_json)
        if pr_number is not _UNSET:
            sets.append("pr_number=?")
            params.append(pr_number)
        if pr_url is not _UNSET:
            sets.append("pr_url=?")
            params.append(pr_url)
        if not sets:
            return await self.get_campaign(campaign_id)
        sets.append("updated_at=?")
        params.append(now_iso())
        params.append(campaign_id)
        await self.db.execute(
            f"UPDATE factory_campaign SET {', '.join(sets)}"
            " WHERE campaign_id=?", tuple(params))
        await self.db.commit()
        return await self.get_campaign(campaign_id)

    async def create_campaign_run(self, campaign_id: str, repo_id: str,
                                  dimension: str) -> dict[str, Any]:
        run_id = "CR-" + uuid.uuid4().hex[:12]
        ts = now_iso()
        await self.db.execute(
            "INSERT INTO factory_campaign_run(run_id, campaign_id, repo_id,"
            " dimension, state, created_at, updated_at)"
            " VALUES(?,?,?,?, 'pending', ?, ?)",
            (run_id, campaign_id, repo_id, dimension, ts, ts),
        )
        await self.db.commit()
        row = await self.get_campaign_run(run_id)
        assert row is not None
        return row

    async def get_campaign_run(self, run_id: str) -> dict[str, Any] | None:
        async with self.db.execute(
            f"SELECT {', '.join(self._CAMPAIGN_RUN_COLS)}"
            " FROM factory_campaign_run WHERE run_id=?",
            (run_id,),
        ) as cur:
            row = await cur.fetchone()
        return dict(zip(self._CAMPAIGN_RUN_COLS, row)) if row else None

    async def list_campaign_runs(self, campaign_id: str | None = None, *,
                                 repo_id: str | None = None,
                                 limit: int = 500) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if campaign_id is not None:
            clauses.append("campaign_id=?")
            params.append(campaign_id)
        if repo_id is not None:
            clauses.append("repo_id=?")
            params.append(repo_id)
        sql = (
            f"SELECT {', '.join(self._CAMPAIGN_RUN_COLS)}"
            " FROM factory_campaign_run"
            + ((" WHERE " + " AND ".join(clauses)) if clauses else "")
            + " ORDER BY run_id LIMIT ?"
        )
        params.append(max(1, min(2000, int(limit))))
        async with self.db.execute(sql, tuple(params)) as cur:
            rows = await cur.fetchall()
        return [dict(zip(self._CAMPAIGN_RUN_COLS, r)) for r in rows]

    async def update_campaign_run(self, run_id: str,
                                  **fields: Any) -> dict[str, Any] | None:
        """更新 run 台账（白名单列；未知键抛 ValueError）。"""
        bad = set(fields) - self._RUN_UPDATABLE_COLS
        if bad:
            raise ValueError(f"unknown campaign_run columns: {sorted(bad)}")
        if not fields:
            return await self.get_campaign_run(run_id)
        sets = [f"{k}=?" for k in fields]
        params: list[Any] = list(fields.values())
        params.append(now_iso())
        params.append(run_id)
        await self.db.execute(
            f"UPDATE factory_campaign_run SET {', '.join(sets)},"
            " updated_at=? WHERE run_id=?", tuple(params))
        await self.db.commit()
        return await self.get_campaign_run(run_id)

    async def find_run_by_task(self, task_id: str) -> dict[str, Any] | None:
        """按任务 ID 反查战役 run（终态回调路由；重启核对同用）。"""
        async with self.db.execute(
            f"SELECT {', '.join(self._CAMPAIGN_RUN_COLS)}"
            " FROM factory_campaign_run WHERE task_id=? LIMIT 1",
            (task_id,),
        ) as cur:
            row = await cur.fetchone()
        return dict(zip(self._CAMPAIGN_RUN_COLS, row)) if row else None

    async def record_defect(self, campaign_id: str, repo_id: str, *,
                            dedup_key: str, severity: str,
                            classification: str, title: str, **fields: Any
                            ) -> dict[str, Any]:
        """缺陷台账落账：(campaign, dedup_key) 唯一 upsert（重启重汇总不重复）。

        既有行的 gh_issue_number / gh_issue_url 永不被汇总重写覆盖
        （已外化链接唯一事实源）；其余字段取最新汇总。
        """
        defect_id = "DF-" + uuid.uuid4().hex[:12]
        ts = now_iso()
        await self.db.execute(
            "INSERT INTO factory_defect(defect_id, campaign_id, repo_id,"
            " run_id, dimension, severity, classification, title, root_cause,"
            " dedup_key, detail_json, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(campaign_id, dedup_key) DO UPDATE SET"
            " run_id=excluded.run_id, dimension=excluded.dimension,"
            " severity=excluded.severity,"
            " classification=excluded.classification, title=excluded.title,"
            " root_cause=excluded.root_cause, detail_json=excluded.detail_json,"
            " updated_at=excluded.updated_at",
            (defect_id, campaign_id, repo_id, fields.get("run_id"),
             fields.get("dimension"), severity, classification, title,
             fields.get("root_cause"), dedup_key, fields.get("detail_json"),
             ts, ts),
        )
        await self.db.commit()
        async with self.db.execute(
            f"SELECT {', '.join(self._DEFECT_COLS)} FROM factory_defect"
            " WHERE campaign_id=? AND dedup_key=?",
            (campaign_id, dedup_key),
        ) as cur:
            row = await cur.fetchone()
        assert row is not None
        return dict(zip(self._DEFECT_COLS, row))

    async def list_defects(self, *, campaign_id: str | None = None,
                           repo_id: str | None = None,
                           classification: str | None = None,
                           limit: int = 500) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if campaign_id is not None:
            clauses.append("campaign_id=?")
            params.append(campaign_id)
        if repo_id is not None:
            clauses.append("repo_id=?")
            params.append(repo_id)
        if classification is not None:
            clauses.append("classification=?")
            params.append(classification)
        sql = (
            f"SELECT {', '.join(self._DEFECT_COLS)} FROM factory_defect"
            + ((" WHERE " + " AND ".join(clauses)) if clauses else "")
            + " ORDER BY defect_id LIMIT ?"
        )
        params.append(max(1, min(2000, int(limit))))
        async with self.db.execute(sql, tuple(params)) as cur:
            rows = await cur.fetchall()
        return [dict(zip(self._DEFECT_COLS, r)) for r in rows]

    async def set_defect_issue(self, defect_id: str, number: int,
                               url: str) -> dict[str, Any] | None:
        """缺陷外化回填：GitHub issue 号 + URL（仅持链者写）。"""
        await self.db.execute(
            "UPDATE factory_defect SET gh_issue_number=?, gh_issue_url=?,"
            " updated_at=? WHERE defect_id=?",
            (number, url, now_iso(), defect_id),
        )
        await self.db.commit()
        async with self.db.execute(
            f"SELECT {', '.join(self._DEFECT_COLS)} FROM factory_defect"
            " WHERE defect_id=?",
            (defect_id,),
        ) as cur:
            row = await cur.fetchone()
        return dict(zip(self._DEFECT_COLS, row)) if row else None

    async def find_defect_by_dedup(self, repo_id: str,
                                   dedup_key: str) -> dict[str, Any] | None:
        """按根因去重键查已外化缺陷（gh issue 已建 → 防重直接复用）。"""
        async with self.db.execute(
            f"SELECT {', '.join(self._DEFECT_COLS)} FROM factory_defect"
            " WHERE repo_id=? AND dedup_key=? AND gh_issue_url IS NOT NULL"
            " LIMIT 1",
            (repo_id, dedup_key),
        ) as cur:
            row = await cur.fetchone()
        return dict(zip(self._DEFECT_COLS, row)) if row else None

    # ---------- #170 外部代理会话台账（受鉴权上报写路径；dashboard 只读消费） ----------
    _EXTERNAL_AGENT_COLS = (
        "session_id", "source", "name", "role", "repo_id", "issue_number",
        "pr_number", "status", "current_action", "started_at",
        "last_heartbeat_at", "finished_at", "expires_at", "created_at",
        "updated_at",
    )

    async def upsert_external_agent_session(
            self, *, session_id: str, source: str, status: str,
            name: str | None = None, role: str | None = None,
            repo_id: str | None = None, issue_number: int | None = None,
            pr_number: int | None = None,
            current_action: str | None = None,
            started_at: str | None = None,
            now: datetime | None = None,
            retention_min: float =
            EXTERNAL_AGENT_DEFAULT_RETENTION_MIN) -> dict[str, Any]:
        """外部会话上报 UPSERT（#170；幂等键 session_id，同会话只保留一行）。

        - last_heartbeat_at = now（服务端时间权威值，不信任客户端时钟）；
        - 终态（completed/failed/cancelled）→ finished_at=now、
          expires_at=now+retention_min（期满由 list 读时惰性清理）；
          非终态 → 两列清空（终态后再报 running 允许复活）；
        - 重复上报：status/current_action/心跳按新值覆盖；身份字段
          （name/role/repo/issue/pr/started_at）省略（None）时保留旧值
          （COALESCE——裸心跳不必重发全量字段）；created_at 保留首报时间；
        - 词表校验：source/status 词表外 ValueError（纵深防御；服务层
          ExternalAgentService 已先行校验，本层守台账事实不被绕过污染）。
        """
        if source not in EXTERNAL_AGENT_SOURCES:
            raise ValueError(f"unknown external agent source: {source!r}")
        if status not in EXTERNAL_AGENT_STATUSES:
            raise ValueError(f"unknown external agent status: {status!r}")
        now_dt = _as_utc(now)
        ts = now_dt.isoformat()
        terminal = status in EXTERNAL_AGENT_TERMINAL_STATES
        finished_at = ts if terminal else None
        expires_at = ((now_dt + timedelta(minutes=retention_min)).isoformat()
                      if terminal else None)
        await self.db.execute(
            """INSERT INTO external_agent_sessions(
                   session_id, source, name, role, repo_id, issue_number,
                   pr_number, status, current_action, started_at,
                   last_heartbeat_at, finished_at, expires_at,
                   created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(session_id) DO UPDATE SET
                   source=excluded.source,
                   name=COALESCE(excluded.name,
                                 external_agent_sessions.name),
                   role=COALESCE(excluded.role,
                                 external_agent_sessions.role),
                   repo_id=COALESCE(excluded.repo_id,
                                    external_agent_sessions.repo_id),
                   issue_number=COALESCE(excluded.issue_number,
                                         external_agent_sessions.issue_number),
                   pr_number=COALESCE(excluded.pr_number,
                                      external_agent_sessions.pr_number),
                   status=excluded.status,
                   current_action=COALESCE(excluded.current_action,
                                           external_agent_sessions.current_action),
                   started_at=COALESCE(excluded.started_at,
                                       external_agent_sessions.started_at),
                   last_heartbeat_at=excluded.last_heartbeat_at,
                   finished_at=excluded.finished_at,
                   expires_at=excluded.expires_at,
                   updated_at=excluded.updated_at""",
            (session_id, source, name, role, repo_id, issue_number,
             pr_number, status, current_action, started_at, ts,
             finished_at, expires_at, ts, ts),
        )
        await self.db.commit()
        row = await self.get_external_agent_session(session_id)
        assert row is not None
        return row

    async def get_external_agent_session(
            self, session_id: str) -> dict[str, Any] | None:
        """单会话只读（缺失 None，不抛）。"""
        async with self.db.execute(
                f"SELECT {', '.join(self._EXTERNAL_AGENT_COLS)}"
                " FROM external_agent_sessions WHERE session_id=?",
                (session_id,),
        ) as cur:
            row = await cur.fetchone()
        return dict(zip(self._EXTERNAL_AGENT_COLS, row)) if row else None

    async def list_external_agent_sessions(
            self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        """读外部会话台账（#170）：先惰性清理过期终态行，再全量返回。

        过期 = expires_at < now（严格小于：恰到期的行仍可见）；清理即删除
        （终态保留期满不再出现在全量视图，验收 #170-2）。排序：最近心跳
        在前（dashboard 卡片顺序），同心跳按 session_id 稳定。
        """
        now_dt = _as_utc(now)
        await self.db.execute(
            "DELETE FROM external_agent_sessions"
            " WHERE expires_at IS NOT NULL AND expires_at < ?",
            (now_dt.isoformat(),),
        )
        await self.db.commit()
        async with self.db.execute(
                f"SELECT {', '.join(self._EXTERNAL_AGENT_COLS)}"
                " FROM external_agent_sessions"
                " ORDER BY last_heartbeat_at DESC, session_id ASC") as cur:
            rows = await cur.fetchall()
        return [dict(zip(self._EXTERNAL_AGENT_COLS, r)) for r in rows]


def _as_utc(value: datetime | None) -> datetime:
    """归一 UTC aware datetime（None → 当前时间；naive 视为 UTC）。

    ISO 字符串统一 +00:00 形态后字典序 = 时间序——expires_at 的字符串
    比较（list 惰性清理）不会因时区形态漂移误判。
    """
    dt = value if value is not None else datetime.now(UTC)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)
