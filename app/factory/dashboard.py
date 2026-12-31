"""工厂端到端执行监控台（只读聚合层，#14）。

只读 FactoryStore 台账（issue / worktree / merge / request / 事件流水）、
TaskManager、ApprovalGate 与 GitHubGateway，聚合工厂整体执行态势；
不写任何库、不推进任何状态机（Scheduler/Dispatcher/ApprovalGate/
MergeController/Janitor 的执行链路一律不动）。拿不到的部分
（GitHub 不可达、任务缺失、时间戳不可解析）统一返回 Unknown/Unavailable，
绝不填虚构状态。

快照契约延伸（#166 子任务 1 / #167）：顶层 summary 汇总、issue 统一阶段
（stage/stage_label/stage_index/waiting_reason/next_action）、agent 角色
的 issue 归属/时间/关注原因（current_action 与 last_heartbeat_at 为心跳
子任务 3 预留契约，现阶段恒 None，不按运行时长猜动作）。

快照契约延伸（#170）：外部代理会话（external_agent_sessions 台账，受
鉴权上报接口写入）合并进 agents 同屏显示——外部行 issue_id=None、
source=上报来源（≠factory，前端 fdash-src 徽章如实渲染）、关注原因复用
#169 词表（stalled/failed，不新增词）；仅全量视图（conversation 圈定
视图不混入无对话归属的外部会话）。summary 计数自然含外部运行中/需关注。
外部上报对工厂执行面零影响：本层只读消费，不推进状态机。
"""

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from app.approval import ApprovalGate
from app.factory.external_agents import (
    EXTERNAL_AGENT_ACTIVE_STATES,
    EXTERNAL_AGENT_TERMINAL_STATES,
    external_status_label,
)
from app.factory.github import GhError, GitHubGateway
from app.factory.store import MACHINE_RULES, FactoryStore
from app.task_manager import TaskManager

# ---- issue 状态中文标签（未知态回退原值） ----
_ISSUE_STATE_LABELS: dict[str, str] = {
    "PLANNING": "规划中",
    "WAITING_DEPENDENCY": "等待依赖",
    "READY": "就绪",
    "CLAIMED": "已领取",
    "DEVELOPING": "开发中",
    "PR_OPEN": "PR已开",
    "REVIEWING": "评审中",
    "WAITING_CI": "等待CI",
    "NEEDS_FIX": "待修复",
    "MERGE_READY": "可合并",
    "NEEDS_REBASE": "需变基",
    "MERGING": "合并中",
    "VERIFYING_BASE": "校验基线",
    "DONE": "已完成",
    "CLEANUP_ELIGIBLE": "待清理",
    "PAUSED": "已暂停",
    "BLOCKED": "已阻塞",
    "CANCELLED": "已取消",
    "INTEGRATION_FAILED": "集成失败",
    "CLEANED": "已清理",
}

_COMPLETED_STATES = {"DONE", "CLEANED"}
_WAITING_STATES = {"WAITING_DEPENDENCY", "WAITING_CI", "NEEDS_REBASE"}

# ---- issue 统一阶段（#167 子任务 1）----
# stage 词表固定：planning|developing|pr|review|ci|merge|done|blocked|
# paused|cancelled。stage_index 仅正常流水线六阶段取 0–5；done/blocked/
# paused/cancelled 一律 None。映射表覆盖 KNOWN_ISSUE_STATES 全集
# （store._ISSUE_TRANSITIONS 键 ∪ 终态，测试锁定防漂移）；未知态一律
# 映射 blocked（fail-closed，不静默丢弃——原始 state 原样保留在简报）。
_STAGE_LABELS: dict[str, str] = {
    "planning": "规划",
    "developing": "开发",
    "pr": "开 PR",
    "review": "评审",
    "ci": "CI",
    "merge": "合并",
    "done": "完成",
    "blocked": "阻塞",
    "paused": "暂停",
    "cancelled": "取消",
}

_STAGE_INDEX: dict[str, int | None] = {
    "planning": 0,
    "developing": 1,
    "pr": 2,
    "review": 3,
    "ci": 4,
    "merge": 5,
    "done": None,
    "blocked": None,
    "paused": None,
    "cancelled": None,
}

# state → (stage, waiting_reason, next_action)。waiting_reason 仅在 issue
# 确实不在推进时非 None（口径与旧 `waiting` 字段 = _WAITING_STATES 一致，
# 新旧字段语义不冲突）；next_action 只由状态机事实派生（规则表，
# 不是模型猜测）。
_STATE_STAGE: dict[str, tuple[str, str | None, str]] = {
    "PLANNING": ("planning", None, "等待规划完成"),
    "WAITING_DEPENDENCY": ("planning", "上游依赖", "等待上游依赖"),
    "READY": ("planning", None, "等待派发"),
    "CLAIMED": ("planning", None, "等待开发启动"),
    "DEVELOPING": ("developing", None, "等待开发完成"),
    "PR_OPEN": ("pr", None, "等待评审"),
    "REVIEWING": ("review", None, "等待评审"),
    "WAITING_CI": ("ci", "CI", "等待 CI"),
    "NEEDS_FIX": ("developing", None, "等待修复"),
    "MERGE_READY": ("merge", None, "等待合并"),
    "NEEDS_REBASE": ("merge", "变基", "等待变基"),
    "MERGING": ("merge", None, "合并中"),
    "VERIFYING_BASE": ("merge", None, "校验基线"),
    "DONE": ("done", None, "无"),
    "CLEANUP_ELIGIBLE": ("done", None, "等待清理"),
    "CLEANED": ("done", None, "无"),
    "PAUSED": ("paused", None, "等待恢复"),
    "BLOCKED": ("blocked", None, "需要解除阻塞"),
    "CANCELLED": ("cancelled", None, "无"),
    "INTEGRATION_FAILED": ("blocked", None, "需要解除阻塞"),
}


def _stage_view(state: str | None) -> dict[str, Any]:
    """issue 主态 → 统一阶段视图（纯函数，#167 子任务 1）。

    未知态（含 None）一律映射 blocked：stage_index=None、
    next_action="需要解除阻塞"；原始 state 由调用方原样保留，不丢弃。
    """
    mapped = _STATE_STAGE.get(state)
    if mapped is None:
        stage, waiting_reason = "blocked", None
        next_action = "需要解除阻塞"
    else:
        stage, waiting_reason, next_action = mapped
    return {
        "stage": stage,
        "stage_label": _STAGE_LABELS[stage],
        "stage_index": _STAGE_INDEX[stage],
        "waiting_reason": waiting_reason,
        "next_action": next_action,
    }

_TASK_STATE_LABELS: dict[str, str] = {
    "queued": "排队中",
    "running": "执行中",
    "waiting-approval": "等待审批",
    "interrupted": "已中断",
    "reported": "已完成",
    "failed": "失败",
    "cancelled": "已取消",
    "rejected": "已拒绝",
    "unknown": "未知",
}

# 视为「仍在活动」的 task 状态（卡滞判定的范围）
_ACTIVE_TASK_STATES = {"queued", "running", "waiting-approval", "interrupted"}

# CI conclusion 分类
_CI_PASSED = {"success", "neutral", "skipped"}
_CI_FAILED = {"failure", "cancelled", "timed_out", "action_required"}

# 事件聚合上限：IN 子句按 500 一块，总量封顶 5000（超出标记 truncated）
_EVENT_CHUNK = 500
_EVENT_CAP = 5000

# issue 详情页事件条数上限
_DETAIL_EVENT_CAP = 200

# ---- 秘书对话状态视图（#46 子单 E，设计契约 §7 呈现延伸）----
_STATUS_ISSUE_CAP = 20       # 单次查询 issue 数硬上限
_STATUS_EVENT_CAP = 500      # 单 issue 事件拉取上限（episode 台账重建需足量事件）
_STATUS_COMPACT_EVENTS = 8   # 紧凑事件条数上限（最新在前）

# ---- 恢复呈现（#38 子单 D，设计契约 §6/§7）----
# 恢复泳道事件 kind（timeline 泳道标记 + attempt 历史重建来源）
RECOVERY_EVENT_KINDS = frozenset({
    "machine_transition", "recovery_attempt", "machine_release",
    "recovery_verify_failed",
})

# 根因枚举词（与 recovery.classify_root_cause 输出同表；表外一律显示 unknown，
# 脱敏纪律 §6：呈现层永不输出原始错误文本）
_ROOT_CAUSES = frozenset({
    "transient-network", "transient-gateway", "retry-exhausted",
    "restart-orphan", "fatal-security", "unknown",
})

# 升级规则 = MACHINE_RULES 中唯一目标为 WAITING_HUMAN 的规则（随规则表自动同步）
_ESCALATION_RULES = frozenset(
    rule for rule, targets in MACHINE_RULES.items()
    if targets == frozenset({"WAITING_HUMAN"})
)

# 验证失败 token 枚举（recovery._verify_fail 生成的固定前缀；冒号后可能带
# 脱敏细节，呈现层只取前缀，未识别 token 一律回退通用词 verify-failed）
_VERIFY_FAIL_TOKENS = frozenset({
    "verify-prestate-unsupported", "verify-task-missing",
    "verify-release-rejected", "verify-unavailable", "project-missing",
    "pr-read-failed", "identity-rejected", "checks-unconfigured",
    "checks-read-failed", "checks-failed", "release-target-unsupported",
})

# #89：episode/attempt 呈现语义改读事件类型化列（episode_id / attempt_no，
# ADR-0009「列是事实」）；原幂等键键面正则 _EPISODE_RE / _ATTEMPT_N_RE 退役
# （格式契约归 app/factory/routing.py，历史行经 store 迁移回填类型化列）。


def _label_issue(state: str | None) -> str:
    """issue 状态 → 中文标签；未知态回退原值，缺失回退「未知」。"""
    if state is None:
        return "未知"
    return _ISSUE_STATE_LABELS.get(state, state)


def _label_task(status: str | None) -> str:
    """task 状态 → 中文标签；未知态回退原值，缺失回退「未知」。"""
    if status is None:
        return "未知"
    return _TASK_STATE_LABELS.get(status, status)


def _parse_result(result: str | None) -> dict[str, str]:
    """解析事件 result（分号分隔 k=v；值内可含 =，按首个 = 切分）。"""
    out: dict[str, str] = {}
    if not result:
        return out
    for part in str(result).split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        key, _, value = part.partition("=")
        key = key.strip()
        if key:
            out[key] = value
    return out


def _parse_iso(value: str | None) -> datetime | None:
    """解析 ISO 时间戳；naive 视为 UTC；解析失败返回 None（不猜）。"""
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _stalled(now: datetime, ts, threshold_min: float) -> bool | None:
    """是否超过卡滞阈值；时间戳不可解析返回 None（不猜）。"""
    parsed = ts if isinstance(ts, datetime) else _parse_iso(ts)
    if parsed is None:
        return None
    return (now - parsed).total_seconds() > threshold_min * 60.0


def _minutes_since(now: datetime, ts: str | None) -> float | None:
    parsed = _parse_iso(ts)
    if parsed is None:
        return None
    return round((now - parsed).total_seconds() / 60.0, 1)


def _timed_out(timeout_at: str | None, now: datetime) -> bool | None:
    parsed = _parse_iso(timeout_at)
    if parsed is None:
        return None
    return now > parsed


def _to_int(value: Any, default: int | None = None) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _classify_checks(rows: list[dict] | None) -> str:
    """CI 分类：任一 failed → failed；否则任一 pending → pending；否则 passed。"""
    conclusions = [r.get("conclusion") for r in (rows or [])]
    if any(c in _CI_FAILED for c in conclusions):
        return "failed"
    if any(c is None for c in conclusions):
        return "pending"
    return "passed"


def _newer(old: dict, new: dict) -> bool:
    """updated_at 较新则替换；不可解析视为不新（保守）。"""
    o = _parse_iso(old.get("updated_at"))
    n = _parse_iso(new.get("updated_at"))
    if o is None or n is None:
        return False
    return n > o


def _issue_events(
        events_by_object: dict[str, list[dict]], issue_id: str,
        worktree_ids: list[str]) -> list[dict]:
    """issue 事件池 = 自身事件 + 名下 worktree 事件（按 event_id 降序）。"""
    pool = list(events_by_object.get(issue_id, ()))
    for wt in worktree_ids:
        pool.extend(events_by_object.get(wt, ()))
    pool.sort(key=lambda e: e["event_id"], reverse=True)
    return pool


def _blocked_evidence(pool: list[dict]) -> dict[str, Any] | None:
    """池中最近一条 to_state=BLOCKED 事件（DESC 首条）。"""
    for ev in pool:
        if ev.get("to_state") == "BLOCKED":
            return {"kind": ev["kind"], "from_state": ev.get("from_state"),
                   "ts": ev["ts"],
                   "result_parsed": _parse_result(ev["result"])}
    return None


def _waiting_view(pool: list[dict], now: datetime,
                  threshold_min: float) -> dict[str, Any] | None:
    """等待视角：池空 → None；否则给最近事件时间与疑似卡滞判定。"""
    if not pool:
        return None
    first = pool[0]
    return {"last_event_at": first["ts"],
            "stalled_suspected": _stalled(now, first["ts"], threshold_min)}


def _linked_ids(pool: list[dict]) -> dict[str, list[Any]]:
    """关联台账 ID（task / run / PR）：#76 起读事件类型化列
    （task_id / run_id / pr_number），去重保序（最新在前），每类上限 10 条。

    脱敏纪律 §6：result 原文永不进视图——只输出 ID，不输出错误文本。
    """
    seen: dict[str, list[Any]] = {"task_ids": [], "run_ids": [],
                                  "pr_numbers": []}
    for ev in pool:
        for key, bucket in (("task_id", "task_ids"), ("run_id", "run_ids")):
            value = ev.get(key)
            if value and value not in seen[bucket]:
                seen[bucket].append(value)
        pr = ev.get("pr_number")
        if pr is not None and pr not in seen["pr_numbers"]:
            seen["pr_numbers"].append(pr)
    return {k: v[:10] for k, v in seen.items()}


def _role_entry(role: str, task_id: str, task: dict | None) -> dict:
    """agent 角色条目；任务缺失 → unknown（不猜）。"""
    if task is None:
        status = "unknown"
        agent = "unknown"
    else:
        status = task.get("status") or "unknown"
        agent = task.get("agent_id") or "unknown"
    entry: dict[str, Any] = {
        "role": role, "task_id": task_id, "status": status,
        "status_label": _label_task(status), "agent_id": agent}
    if status == "waiting-approval":
        entry["approval_pending"] = True
    return entry


# ---------- #167 子任务 1：角色时间/关注原因 与 顶层 summary ----------

def _gated_ts(value: str | None) -> str | None:
    """时间戳：可解析 → 返回原值；缺失/不可解析 → None（不猜、
    不拿当前时间冒充）。"""
    return value if _parse_iso(value) is not None else None


def _earliest_run_start(task: dict[str, Any] | None) -> str | None:
    """角色开始时间 = runs 中最早的非空 started_at（该角色首次启动；
    tasks 表无 started_at 列，启动事实只在 runs）；任务缺失 / 无可解析
    run → None。返回最早那条的原值。"""
    runs = (task or {}).get("runs")
    if not isinstance(runs, list):
        return None
    best: str | None = None
    best_dt: datetime | None = None
    for r in runs:
        if not isinstance(r, dict):
            continue
        parsed = _parse_iso(r.get("started_at"))
        if parsed is None:
            continue
        if best_dt is None or parsed < best_dt:
            best_dt, best = parsed, r.get("started_at")
    return best


def _elapsed_seconds(now: datetime, started_at: str | None) -> int | None:
    """开始至今的时长（整秒）；开始时间缺失/不可解析 → None（不猜）。"""
    parsed = _parse_iso(started_at)
    if parsed is None:
        return None
    return int((now - parsed).total_seconds())


def _attention_reason(status: str | None, stalled: bool | None,
                      task_missing: bool, *,
                      has_heartbeat: bool = False) -> str | None:
    """关注原因枚举词（#167 子任务 1；#169 增 no_heartbeat）；None = 无需关注。

    优先级（具体事实先于通用卡滞）：unknown_task > waiting_approval >
    failed > unknown_time > stalled/no_heartbeat。unknown_time = 任务仍在
    活动状态但台账时间缺失/不可解析，无法判定死活（不猜，attention 仍为
    true）。stalled 与 no_heartbeat 互斥（#169）：有过心跳但停跳超阈 →
    stalled；从无心跳、回退 updated_at 判超阈 → no_heartbeat（可能未
    启动/引擎未及第一跳）。
    """
    if task_missing:
        return "unknown_task"
    if status == "waiting-approval":
        return "waiting_approval"
    if status == "failed":
        return "failed"
    if stalled is None:
        return "unknown_time"
    if stalled is True:
        return "stalled" if has_heartbeat else "no_heartbeat"
    return None


def _current_action(activity: dict[str, Any] | None,
                    supports: bool | None,
                    status: str | None) -> str | None:
    """当前动作（#169）：仅 running 任务有当前动作，绝不伪造。

    - 最近一条动作类活动（tool/file/test）标签优先（适配器真实事件源）；
    - 无动作活动时按能力面如实降级：支持上报 → 「运行中（无动作细节）」
      （与心跳诚实文案同口径）；不支持 → 「暂无动作上报」；
    - 能力未知（supports None）→ None（不猜）；
    - 非 running（终态/排队/缺失）→ None（终态后不再显示运行中）。
    """
    if status != "running":
        return None
    latest = (activity or {}).get("latest_action") or {}
    label = latest.get("label")
    if label:
        return str(label)
    if supports is True:
        return "运行中（无动作细节）"
    if supports is False:
        return "暂无动作上报"
    return None


def _external_current_action(session: dict[str, Any]) -> str | None:
    """外部会话当前动作（#170）：只用代理自报文本，绝不伪造。

    - 终态 → None（终态后不再显示运行中，与 _current_action 同口径）；
    - 非终态有自报 current_action → 原值（短动作纪律：上报接口已限长）；
    - running 无自报动作 → 「运行中（无动作细节）」（与 #169 心跳活着的
      降级文案同口径——外部行 last_heartbeat_at 恒在，活着是事实）；
    - waiting/blocked 无自报动作 → None（前端显示「暂无动作上报」，如实）。
    """
    status = session.get("status")
    if status in EXTERNAL_AGENT_TERMINAL_STATES:
        return None
    action = session.get("current_action")
    if action:
        return str(action)
    if status == "running":
        return "运行中（无动作细节）"
    return None


def _issue_title(request: dict | None, gh_no: int | None) -> str | None:
    """issue 标题：经 request 的 plan_json 与 issues_created 位置对应
    取得（intake.create_issues 按同序建 issue，issues_created[k] ↔
    plan.issues[k].title）；无 request 的发现类 issue、JSON 非法、
    位置越界 → None（不猜）。"""
    if request is None or gh_no is None:
        return None
    try:
        plan = json.loads(request.get("plan_json") or "{}")
        nums = json.loads(request.get("issues_created") or "[]")
    except (TypeError, ValueError):
        return None
    if not isinstance(plan, dict) or not isinstance(nums, list):
        return None
    items = plan.get("issues")
    if not isinstance(items, list):
        return None
    for idx, no in enumerate(nums):
        if no == gh_no and idx < len(items):
            item = items[idx]
            title = item.get("title") if isinstance(item, dict) else None
            return str(title) if title else None
    return None


def _summary(briefs: list[dict], agents: list[dict], repos: list[dict],
             now: datetime) -> dict[str, Any]:
    """顶层汇总（纯函数，#167 子任务 1；口径由单测锁定）。

    - running_agents：任务状态 == "running" 的 agent 角色数（按角色计，
      同一 issue 多角色分别计；queued / waiting-approval 不算运行中）；
    - active_issues：处于正常流水线（stage_index 0–5）的 issue 数
      （issue 只计一次；done/blocked/paused/cancelled 不计）；
    - attention_count：attention=True 的 agent 角色数（口径同角色
      attention_reason）；
    - waiting_ci_or_review：stage ∈ {review, ci} 的 issue 数；
    - breaker_active：任一可见项目主分支熔断（与 status() 同口径：
      对话视图随可见行聚合）；
    - generated_at：快照生成时间（与顶层字段同值）。
    """
    return {
        "running_agents": sum(
            1 for row in agents for r in row["roles"]
            if r["status"] == "running"),
        "active_issues": sum(
            1 for b in briefs if b["stage_index"] is not None),
        "attention_count": sum(
            1 for row in agents for r in row["roles"] if r["attention"]),
        "waiting_ci_or_review": sum(
            1 for b in briefs if b["stage"] in ("review", "ci")),
        "breaker_active": any(r["integration_breaker"] for r in repos),
        "generated_at": now.isoformat(),
    }


# ---------- 恢复呈现（#38 子单 D；纯函数、只读、脱敏） ----------

def _safe_cause(value: Any) -> str | None:
    """根因只呈现枚举词；表外值一律显示 unknown（脱敏纪律 §6）。"""
    if value is None:
        return None
    text = str(value)
    return text if text in _ROOT_CAUSES else "unknown"


def _episode_groups(events: list[dict]) -> tuple[int | None, list[dict]]:
    """按类型化列 episode_id 分组，返回（当前 episode, 其事件）。

    当前 episode = 最大 episode_id（issue 放行后再次阻塞会开新事故，旧台账
    不再混入）；episode_id 为 NULL 的事件（非恢复编排器生成的防御性事件）
    并入当前 episode——与退役前的 orphan 语义一致（#89：幂等键键面解析
    退役，事实源是列；历史行经 store 迁移回填）。
    """
    groups: dict[int, list[dict]] = {}
    orphans: list[dict] = []
    for ev in events:
        episode = ev.get("episode_id")
        if episode is not None:
            groups.setdefault(int(episode), []).append(ev)
        else:
            orphans.append(ev)
    if not groups:
        return (-1, orphans) if orphans else (None, [])
    current = max(groups)
    return current, groups[current] + orphans


def _attempt_history(events: list[dict]) -> list[dict[str, Any]]:
    """当前 episode 的 attempt 列表重建（事件按 event_id 升序）。

    每条 recovery_attempt 开一个新 attempt（n/cause/ts 取自事件）；其后的
    machine_transition / recovery_verify_failed / machine_release 挂到最近
    attempt，直到下一条 recovery_attempt。无 attempt 在前的事件（如根因
    fatal 直接升级）不挂 attempt——机器没有尝试过，如实呈现。
    输出只含枚举词/状态名/数字/时间戳，result 原文不入库。
    """
    attempts: list[dict[str, Any]] = []
    for ev in events:
        kind = ev.get("kind")
        parsed = _parse_result(ev.get("result"))
        if kind == "recovery_attempt":
            # #89：n 取数优先级——类型化列 attempt_no → result 解析 n →
            # 位置序兜底（键面解析退役）
            attempts.append({
                "n": (_to_int(ev.get("attempt_no"))
                      or _to_int(parsed.get("n"))
                      or len(attempts) + 1),
                "cause": _safe_cause(parsed.get("cause")),
                "ts": ev.get("ts"),
                "verify_started": False,
                "verify": None,
                "outcome": "in-flight",
                "escalation_rule": None,
                "to_state": None,
            })
            continue
        if not attempts:
            continue
        last = attempts[-1]
        if kind == "machine_transition":
            rule = parsed.get("rule")
            rule = rule if rule in MACHINE_RULES else None
            if rule == "recover-verify":
                last["verify_started"] = True
            elif rule == "verify-rerun":
                last["verify_started"] = False
            elif rule in _ESCALATION_RULES:
                last["outcome"] = "escalated"
                last["escalation_rule"] = rule
        elif kind == "recovery_verify_failed":
            last["outcome"] = "escalated"
            token = str(ev.get("result") or "").split(":", 1)[0]
            last["verify"] = (token if token in _VERIFY_FAIL_TOKENS
                              else "verify-failed")
        elif kind == "machine_release":
            last["outcome"] = "released"
            last["verify"] = "verify-passed"
            to = parsed.get("to")
            last["to_state"] = to if to in _ISSUE_STATE_LABELS else None
    return attempts


def _suggested_action(state: str | None) -> str:
    """建议动作（枚举词）：仅由恢复子态推导（规则表，不自由发挥）。

    - WAITING_HUMAN → human-intervention（人工处置：解除或修根因）
    - RECOVERING / RECOVERY_VERIFYING → machine-working（机器在恢复，等待）
    - 其余（含 NULL）→ none
    """
    if state == "WAITING_HUMAN":
        return "human-intervention"
    if state in ("RECOVERING", "RECOVERY_VERIFYING"):
        return "machine-working"
    return "none"


def recovery_view(issue: dict, pool: list[dict]) -> dict[str, Any]:
    """恢复呈现视图（#38 子单 D，设计契约 §6/§7；纯函数、只读）。

    输入 = factory_issue 行 + 该 issue 事件池（_issue_events 同形，顺序不限）。
    输出 = 恢复子态 + 预算台账 + 当前 episode attempt 历史（根因/结果/验证
    结论）+ 建议动作。**脱敏纪律（验收 3）**：只输出规则表枚举词/状态名/
    数字/时间戳，永不输出原始错误全文与凭据——根因对 _ROOT_CAUSES 白名单、
    规则对 MACHINE_RULES 白名单、验证失败只取枚举前缀、未识别一律降级通用词。
    """
    state = issue.get("recovery_state")
    events = [ev for ev in pool if ev.get("kind") in RECOVERY_EVENT_KINDS]
    episode, episode_events = _episode_groups(events)
    episode_events.sort(key=lambda e: e["event_id"])
    return {
        "state": state,
        "budget": {
            "attempts_used": issue.get("attempts_used"),
            "attempts_total": issue.get("attempts_total"),
            "last_attempt_ts": issue.get("last_attempt_ts"),
            "last_root_cause": _safe_cause(issue.get("last_root_cause")),
        },
        "episode": None if episode is None or episode < 0 else episode,
        "attempts": _attempt_history(episode_events),
        "suggested_action": _suggested_action(state),
    }


class FactoryDashboard:
    """监控台聚合层：纯只读——不写库、不推进状态机、不 spawn 子进程。"""

    def __init__(self, store: FactoryStore, task_manager: TaskManager,
                 gate: ApprovalGate, gateway: GitHubGateway | None = None,
                 *, stall_after_min: float = 30.0,
                 action_reporting: Mapping[str, bool] | None = None) -> None:
        self._store = store
        self._tm = task_manager
        self._gate = gate
        self._gateway = gateway
        self._stall_after_min = stall_after_min
        # #169：引擎名 → 是否支持动作上报（main.py 经 capabilities 装配）。
        # None / 引擎缺席 = 能力未知 → 当前动作不猜（None），不伪造。
        self._action_reporting = (
            dict(action_reporting) if action_reporting is not None else None)

    # ---------- 公开入口 ----------
    async def snapshot(
            self, *, conversation_id: str | None = None,
            now: datetime | None = None) -> dict[str, Any]:
        """全量（或对话圈定）监控快照。

        summary / agents 一律基于同一圈定口径的 briefs 聚合：
        conversation 视图不混入其他对话的计数（#167）。
        """
        now = now or datetime.now(UTC)
        bundle = await self._gather(conversation_id)
        cache: dict[str, Any] = {}
        briefs = await self._issues_view(bundle, cache, now)
        approvals = await self._approvals_view(
            briefs, cache, now, conversation_id)
        prs = await self._prs_view(bundle["merges"], briefs)
        worktrees = await self._worktrees_view(
            bundle["worktrees"], bundle["issues_by_id"])
        agents = await self._agents_view(briefs, cache, now, bundle)
        if conversation_id is None:
            # #170：外部代理会话合并进同屏（仅全量视图——外部上报无对话
            # 归属，conversation 圈定视图不混入；summary 计数随 agents 聚合）
            agents = agents + await self._external_agents_view(now)
        repos = await self._repos_view(bundle, conversation_id)
        return {
            "generated_at": now.isoformat(),
            "conversation": conversation_id,
            "stall_threshold_min": self._stall_after_min,
            "summary": _summary(briefs, agents, repos, now),
            "event_coverage":
                "truncated" if bundle["truncated"] else "complete",
            "repos": repos,
            "issues": briefs,
            "agents": agents,
            "worktrees": worktrees,
            "approvals": approvals,
            "prs": prs,
            "task_status": {
                "active": len(await self._tm.active_task_ids()),
                "queued": await self._tm.queued_count(),
            },
        }

    async def status(
            self, *, rolling_limit: int,
            conversation_id: str | None = None) -> dict[str, Any]:
        """/api/factory/status 聚合（#82 自 main.py 路由移入；路由为薄壳）。

        可选 conversation_id 将 issue 统计圈定到该对话：带 conversation_id
        的对话视图只返回该对话名下至少 1 个 issue 的项目（breaker_active 随
        可见行聚合）；仓库 / 熔断 / feature flag 字段本身仍是全局值；发现类
        issue（request_id=None）只出现在不带 conversation_id 的全量视图，
        全量视图统计口径不变。rolling_limit 由调用方传入（调度器持有，
        dashboard 不依赖调度器实例）。
        """
        conv_issues: dict[str, list[dict[str, Any]]] = {}
        if conversation_id is not None:
            for iss in await self._store.list_issues_by_conversation(
                    conversation_id):
                conv_issues.setdefault(iss["repo_id"], []).append(iss)
        rows: list[dict[str, Any]] = []
        for p in await self._store.list_projects():
            repo = p["repo_id"]
            flags = p["feature_flags"]
            counts: dict[str, int] = {}
            if conversation_id is not None:
                pool = conv_issues.get(repo)
                if pool is None:
                    # 对话视图：只保留该对话名下至少 1 个 issue 的项目
                    continue
            else:
                pool = await self._store.list_issues(repo)
            for iss in pool:
                counts[iss["state"]] = counts.get(iss["state"], 0) + 1
            # #38 子单 D：BLOCKED 卡片带机器诊断（恢复子态 + 预算 + attempt
            # 历史 + 建议动作）；recovery_view 纯呈现，脱敏纪律见其 docstring
            blocked: list[dict[str, Any]] = []
            for i in pool:
                if i["state"] != "BLOCKED":
                    continue
                evs = await self._store.list_events(
                    object_ids=[i["issue_id"]],
                    kinds=sorted(RECOVERY_EVENT_KINDS), limit=200)
                blocked.append({
                    "issue_id": i["issue_id"],
                    "gh_issue_number": i["gh_issue_number"],
                    "recovery_state": i.get("recovery_state"),
                    "recovery": recovery_view(i, evs),
                })
            rows.append({
                "repo_id": repo,
                "base_ref": p["base_ref"],
                "enabled": bool(flags.get("enabled")),
                "auto_merge": bool(flags.get("auto_merge")),
                "auto_clean": bool(flags.get("auto_clean")),
                "integration_breaker": bool(flags.get("integration_breaker")),
                "required_checks": p["required_checks"],
                "issue_counts": counts,
                "blocked_issues": blocked,
            })
        return {"conversation": conversation_id,
                "breaker_active": any(r["integration_breaker"] for r in rows),
                "rolling_limit": rolling_limit,
                "projects": rows}

    async def issue_detail(self, issue_id: str) -> dict[str, Any] | None:
        """单 issue 全貌：简报 + 所属项目 + worktree + 最近事件；无此 issue 返回 None。"""
        issue = await self._store.get_issue(issue_id)
        if issue is None:
            return None
        now = datetime.now(UTC)
        bundle = await self._gather(None)
        cache: dict[str, Any] = {}
        brief = await self._issue_brief(issue, bundle, cache, now)
        wts = [w for w in bundle["worktrees"]
               if w.get("issue_id") == issue_id]
        pool = _issue_events(bundle["events_by_object"], issue_id,
                             bundle["wts_by_issue"].get(issue_id, []))
        events = [{**ev, "result_parsed": _parse_result(ev["result"]),
                   "lane": ("recovery"
                            if ev.get("kind") in RECOVERY_EVENT_KINDS
                            else None)}
                  for ev in pool[:_DETAIL_EVENT_CAP]]
        repo = None
        for p in bundle["projects"]:
            if p["repo_id"] == issue["repo_id"]:
                repo = p
                break
        return {"issue": brief, "repo": repo,
                "worktrees": await self._worktrees_view(
                    wts, bundle["issues_by_id"]),
                "events": events}

    async def timeline(
            self, *, issue_id: str | None = None,
            repo_id: str | None = None,
            conversation_id: str | None = None,
            before: int | None = None,
            limit: int = 50) -> dict[str, Any]:
        """事件流水游标分页（event_id 降序；next_cursor 为页尾 event_id）。

        issue / repo / conversation 三过滤可叠加（取交集）；不传过滤 =
        全局流水；过滤交集为空 = 空页。
        """
        limit = _to_int(limit, 50) or 50
        limit = max(1, min(limit, 500))
        pool = await self._timeline_pool(issue_id, repo_id, conversation_id)
        rows: list[dict] = []
        if pool is None:
            rows = await self._store.list_events(before=before, limit=limit)
        elif pool:
            unique = list(dict.fromkeys(pool))
            for i in range(0, len(unique), _EVENT_CHUNK):
                chunk = unique[i:i + _EVENT_CHUNK]
                got = await self._store.list_events(
                    object_ids=chunk, before=before,
                    limit=limit - len(rows))
                rows.extend(got)
                if len(rows) >= limit:
                    break
        rows.sort(key=lambda e: e["event_id"], reverse=True)
        rows = rows[:limit]
        for ev in rows:
            ev["result_parsed"] = _parse_result(ev["result"])
            ev["lane"] = ("recovery"
                          if ev.get("kind") in RECOVERY_EVENT_KINDS
                          else None)
        next_cursor = rows[-1]["event_id"] if len(rows) == limit else None
        return {"events": rows, "next_cursor": next_cursor,
                "count": len(rows), "limit": limit, "before": before}

    # ---------- 秘书对话状态视图（#46 子单 E） ----------

    async def issue_status(
            self, *, issue_id: str | None = None,
            repo_id: str | None = None,
            gh_issue_number: int | None = None,
            state: str | None = None,
            limit: int = 10) -> dict[str, Any]:
        """秘书对话用只读状态视图（#46 子单 E；纯只读，脱敏纪律同 recovery_view）。

        过滤（可叠加；issue_id 精确查询优先，命中后忽略其余过滤）：
        repo_id / gh_issue_number / state（主态，如 "BLOCKED"）。
        BLOCKED 在前、其余按 gh 号升序；超出上限 truncated=True。
        每行 = 主态 + recovery_view 全量视图 + 紧凑事件（白名单字段，
        result 原文不出库）+ 关联 issue（上游依赖）/run/PR ID。
        """
        cap = max(1, min(_to_int(limit, 10) or 10, _STATUS_ISSUE_CAP))
        note: str | None = None
        truncated = False
        if issue_id is not None:
            issue = await self._store.get_issue(issue_id)
            issues = [issue] if issue is not None else []
            if issue is None:
                note = f"issue 不存在: {issue_id}"
        else:
            rows = await self._store.list_issues(repo_id, state=state)
            if gh_issue_number is not None:
                rows = [r for r in rows
                        if r.get("gh_issue_number") == gh_issue_number]
            issues = sorted(
                rows,
                key=lambda r: (r.get("state") != "BLOCKED",
                               r.get("gh_issue_number") or 0))
            truncated = len(issues) > cap
            issues = issues[:cap]
        return {
            "issues": [await self._status_row(i) for i in issues],
            "count": len(issues),
            "truncated": truncated,
            "note": note,
        }

    async def _status_row(self, issue: dict[str, Any]) -> dict[str, Any]:
        """单 issue 状态行：主态 + 恢复视图 + 紧凑事件 + 关联 ID。"""
        iid = issue["issue_id"]
        wts = await self._store.list_worktrees(iid)
        pool = await self._store.list_events(
            object_ids=[iid] + [w["worktree_id"] for w in wts],
            limit=_STATUS_EVENT_CAP)
        # list_events 已按 event_id 降序（与 _issue_events 池同形）
        return {
            "issue_id": iid,
            "repo_id": issue["repo_id"],
            "gh_issue_number": issue.get("gh_issue_number"),
            "request_id": issue.get("request_id"),
            "state": issue.get("state"),
            "state_label": _label_issue(issue.get("state")),
            "upstreams": await self._status_upstreams(issue),
            "recovery": recovery_view(issue, pool),
            "events": [
                {"event_id": ev["event_id"], "kind": ev.get("kind"),
                 "from_state": ev.get("from_state"),
                 "to_state": ev.get("to_state"), "ts": ev.get("ts"),
                 "lane": ("recovery"
                          if ev.get("kind") in RECOVERY_EVENT_KINDS
                          else None)}
                for ev in pool[:_STATUS_COMPACT_EVENTS]
            ],
            "linked": _linked_ids(pool),
            "events_truncated": len(pool) >= _STATUS_EVENT_CAP,
        }

    async def _status_upstreams(self, issue: dict[str, Any]) -> list[dict]:
        """关联 issue（上游依赖）：gh 号 + 状态（枚举/标签）；未登记 → unknown。"""
        gh_no = issue.get("gh_issue_number")
        if gh_no is None:
            return []
        deps = [dep for (src, dep)
                in await self._store.dependency_edges(issue["repo_id"])
                if src == gh_no]
        if not deps:
            return []
        index = {i["gh_issue_number"]: i
                 for i in await self._store.list_issues(issue["repo_id"])}
        out: list[dict[str, Any]] = []
        for dep in deps:
            up = index.get(dep)
            out.append({"gh_issue_number": dep,
                        "state": up["state"] if up is not None else "unknown",
                        "state_label": _label_issue(
                            up["state"] if up is not None else None)})
        return out

    # ---------- 事件对象池（timeline 过滤） ----------
    async def _timeline_pool(
            self, issue_id: str | None, repo_id: str | None,
            conversation_id: str | None) -> list[str] | None:
        parts: list[set] = []
        if issue_id is not None:
            parts.append(await self._pool_for_issue(issue_id))
        if repo_id is not None:
            parts.append(await self._pool_for_repo(repo_id))
        if conversation_id is not None:
            parts.append(
                await self._pool_for_conversation(conversation_id))
        if not parts:
            return None
        result: set | None = None
        for part in parts:
            result = part if result is None else result & part
        return sorted(result or ())

    async def _pool_for_issue(self, issue_id: str) -> set:
        pool = {issue_id}
        for w in await self._store.list_all_worktrees():
            if w.get("issue_id") == issue_id:
                pool.add(w["worktree_id"])
        return pool

    async def _pool_for_repo(self, repo_id: str) -> set:
        issues = await self._store.list_issues(repo_id)
        issue_ids = {i["issue_id"] for i in issues}
        pool = set(issue_ids)
        for w in await self._store.list_all_worktrees():
            if w.get("issue_id") in issue_ids:
                pool.add(w["worktree_id"])
        for m in await self._store.list_merges(repo_id):
            pool.add(m["merge_id"])
        for r in await self._store.list_requests(repo_id=repo_id):
            pool.add(r["request_id"])
        return pool

    async def _pool_for_conversation(self,
                                     conversation_id: str) -> set:
        issues = await self._store.list_issues_by_conversation(
            conversation_id)
        pool = {i["issue_id"] for i in issues}
        for w in await self._store.list_all_worktrees():
            if w.get("issue_id") in pool:
                pool.add(w["worktree_id"])
        for r in await self._store.list_requests(
                conversation_id=conversation_id):
            pool.add(r["request_id"])
        return pool

    # ---------- 只读源数据聚合 ----------
    async def _gather(
            self, conversation_id: str | None) -> dict[str, Any]:
        """聚合监控所需全部只读源数据；对话视图把台账圈定到该对话。"""
        if conversation_id is not None:
            issues = await self._store.list_issues_by_conversation(
                conversation_id)
        else:
            issues = await self._store.list_issues()
        requests = await self._store.list_requests(
            conversation_id=conversation_id)
        projects = await self._store.list_projects()
        merges = await self._store.list_merges()
        worktrees = await self._store.list_all_worktrees()
        issues_by_id = {i["issue_id"]: i for i in issues}
        if conversation_id is not None:
            repo_ids = {i["repo_id"] for i in issues}
            worktrees = [w for w in worktrees
                         if w.get("issue_id") in issues_by_id]
            merges = [m for m in merges if m["repo_id"] in repo_ids]
        events, truncated = await self._fetch_events(
            self._event_object_ids(issues, worktrees, requests, merges))
        events_by_object: dict[str, list[dict]] = {}
        for ev in events:
            events_by_object.setdefault(ev["object_id"], []).append(ev)
        for rows in events_by_object.values():
            rows.sort(key=lambda e: e["event_id"], reverse=True)
        wts_by_issue: dict[str, list[str]] = {}
        for w in worktrees:
            if w.get("issue_id"):
                wts_by_issue.setdefault(w["issue_id"], []).append(
                    w["worktree_id"])
        gh_index = {(i["repo_id"], i["gh_issue_number"]): i
                    for i in issues}
        edges: dict[str, list] = {}
        for repo in sorted({i["repo_id"] for i in issues}):
            edges[repo] = await self._store.dependency_edges(repo)
        return {
            "issues": issues,
            "requests_by_id": {r["request_id"]: r for r in requests},
            "projects": projects,
            "merges": merges,
            "worktrees": worktrees,
            "issues_by_id": issues_by_id,
            "events": events,
            "events_by_object": events_by_object,
            "wts_by_issue": wts_by_issue,
            "gh_index": gh_index,
            "edges": edges,
            "truncated": truncated,
        }

    # ---------- 事件对象池与事件拉取 ----------
    @staticmethod
    def _event_object_ids(
            issues: list[dict], worktrees: list[dict],
            requests: list[dict], merges: list[dict]) -> list[str]:
        """事件对象全集：issue / worktree / request / merge 的 id，去重排序。"""
        ids: set[str] = set()
        for i in issues:
            ids.add(i["issue_id"])
        for w in worktrees:
            ids.add(w["worktree_id"])
        for r in requests:
            ids.add(r["request_id"])
        for m in merges:
            ids.add(m["merge_id"])
        return sorted(ids)

    async def _fetch_events(
            self, object_ids: list[str]) -> tuple[list[dict], bool]:
        """事件聚合：IN 子句按 500 一块；对象总数 > 5000 → truncated=True
        且只取前 5000 个对象（event_coverage 报 truncated）。"""
        unique = sorted(set(object_ids))
        if not unique:
            return [], False
        truncated = len(unique) > _EVENT_CAP
        fetchable = unique[:_EVENT_CAP]
        rows: list[dict] = []
        for i in range(0, len(fetchable), _EVENT_CHUNK):
            chunk = fetchable[i:i + _EVENT_CHUNK]
            rows.extend(
                await self._store.list_events(
                    object_ids=chunk, limit=_EVENT_CAP))
        rows.sort(key=lambda e: e["event_id"], reverse=True)
        return rows, truncated

    # ---------- issue 简报 ----------
    async def _issues_view(self, bundle: dict[str, Any],
                           cache: dict, now: datetime) -> list[dict]:
        """全量（或对话圈定的）issue 简报，按 updated_at 降序。"""
        out = [await self._issue_brief(i, bundle, cache, now)
               for i in bundle["issues"]]
        out.sort(key=lambda b: (b["updated_at"] or "", b["issue_id"]),
                 reverse=True)
        return out

    async def _issue_brief(self, issue: dict, bundle: dict[str, Any],
                           cache: dict, now: datetime) -> dict[str, Any]:
        """单个 issue 简报：固定键集合；缺数据 → None / unknown，不猜。"""
        request = (bundle["requests_by_id"].get(issue["request_id"])
                   if issue.get("request_id") else None)
        pool = _issue_events(bundle["events_by_object"],
                             issue["issue_id"],
                             bundle["wts_by_issue"].get(
                                 issue["issue_id"], []))
        dev_task = await self._dev_fields(pool, cache)
        review_task = self._review_fields(pool)
        waiting_view = _waiting_view(pool, now, self._stall_after_min)
        stage_view = _stage_view(issue.get("state"))
        return {
            "issue_id": issue["issue_id"],
            "repo_id": issue["repo_id"],
            "gh_issue_number": issue.get("gh_issue_number"),
            "request_id": issue.get("request_id"),
            "conversation_id": (
                request.get("conversation_id") if request else None),
            "state": issue.get("state"),
            "state_label": _label_issue(issue.get("state")),
            "prior_state": issue.get("prior_state"),
            "recovery_state": issue.get("recovery_state"),
            "completed": issue.get("state") in _COMPLETED_STATES,
            "waiting": issue.get("state") in _WAITING_STATES,
            "created_at": issue.get("created_at"),
            "updated_at": issue.get("updated_at"),
            "planner_task_id": (
                request.get("planner_task_id") if request else None),
            "dev_task": dev_task,
            "review_task": review_task,
            "retry_count": dev_task["retry_count"],
            "pr_number": review_task["pr_number"],
            "head_sha": review_task["head_sha"],
            "upstreams": self._upstreams(issue, bundle),
            "blocked_evidence": _blocked_evidence(pool),
            "stage": stage_view["stage"],
            "stage_label": stage_view["stage_label"],
            "stage_index": stage_view["stage_index"],
            "last_event_at": (waiting_view["last_event_at"]
                              if waiting_view else None),
            "waiting_reason": stage_view["waiting_reason"],
            "next_action": stage_view["next_action"],
            "waiting_view": waiting_view,
            "recovery": recovery_view(issue, pool),
        }

    async def _dev_fields(self, pool: list[dict],
                          cache: dict) -> dict[str, Any]:
        """开发任务字段：最新 task_retry（带类型化 task_id）优先，
        task_created 兜底（#76：task_id / run_id 经类型化列读取；
        branch / worktree 非四族事实，仍取事件 prose）；
        任务缺失（orphan）→ unknown 字段。"""
        retry_count = sum(1 for ev in pool if ev["kind"] == "task_retry")
        picked: dict[str, Any] | None = None
        for ev in pool:
            if ev["kind"] == "task_retry" and ev.get("task_id"):
                picked = ev
                break
        if picked is None:
            for ev in pool:
                if ev["kind"] == "task_created" and ev.get("task_id"):
                    picked = ev
                    break
        out = dict(_unknown_task_fields())
        out["retry_count"] = retry_count
        if picked is not None:
            task_id = picked["task_id"]
            out["task_id"] = task_id
            out["run_id"] = picked.get("run_id")
            prose = _parse_result(picked.get("result"))
            out["branch"] = prose.get("branch")
            out["worktree"] = prose.get("worktree")
            task = await self._load_task(task_id, cache)
            if task is not None:
                status = task.get("status") or "unknown"
                out["status"] = status
                out["status_label"] = _label_task(status)
                out["agent_id"] = task.get("agent_id")
                out["engine"] = task.get("engine")
                out["updated_at"] = task.get("updated_at")
        return out

    def _review_fields(self, pool: list[dict]) -> dict[str, Any]:
        """评审任务字段：最新 review_task_created（#76：rid / pr_number /
        head_sha 经类型化列读取，不再解析 result prose）。"""
        out = {"task_id": None, "pr_number": None, "head_sha": None}
        for ev in pool:
            if ev["kind"] == "review_task_created":
                out = {"task_id": ev.get("task_id"),
                       "pr_number": ev.get("pr_number"),
                       "head_sha": ev.get("head_sha")}
                break
        return out

    async def _load_task(self, task_id: str | None,
                         cache: dict) -> dict[str, Any] | None:
        """任务只读取（共享 cache）；缺失返回 None（不抛）。"""
        if task_id is None:
            return None
        if task_id not in cache:
            cache[task_id] = await self._tm.get_task(task_id)
        return cache[task_id]

    async def _activity_summary(self, task_id: str) -> dict[str, Any]:
        """任务活动摘要只读消费（#169）：快照只带摘要，不碰全量流水。

        测试替身/旧版 TaskManager 无 activity_summary → 空摘要（角色行
        回退台账时间，不崩）。
        """
        fn = getattr(self._tm, "activity_summary", None)
        if fn is None:
            return {}
        return await fn(task_id) or {}

    def _upstreams(self, issue: dict, bundle: dict[str, Any]) -> list[dict]:
        """上游依赖状态：依赖 DAG 边中本 issue gh 为依赖方的边；
        上游未登记 → unknown。"""
        repo_id = issue["repo_id"]
        gh_no = issue.get("gh_issue_number")
        out: list[dict] = []
        for dep in bundle["edges"].get(repo_id, ()):
            if dep[0] != gh_no:
                continue
            up = bundle["gh_index"].get((repo_id, dep[1]))
            if up is not None:
                out.append({"gh_issue_number": dep[1],
                            "state": up["state"],
                            "state_label": _label_issue(up["state"])})
            else:
                out.append({"gh_issue_number": dep[1],
                            "state": "unknown",
                            "state_label": "未知"})
        return out

    # ---------- agent 角色视图 ----------
    async def _agents_view(self, briefs: list[dict], cache: dict,
                           now: datetime,
                           bundle: dict[str, Any]) -> list[dict]:
        """agent 视图：每行一个至少带一个角色（planner / dev /
        reviewer）的 issue；无角色的 issue 不出现。issue 归属字段
        （issue_number / issue_title）逐角色携带；标题取不到 → None
        （#167 子任务 1）。"""
        rows: list[dict] = []
        for b in briefs:
            request = (bundle["requests_by_id"].get(b["request_id"])
                       if b["request_id"] else None)
            gh_no = b["gh_issue_number"]
            title = _issue_title(request, gh_no)
            roles: list[dict] = []
            if b["planner_task_id"]:
                t = await self._load_task(b["planner_task_id"], cache)
                roles.append(self._agent_row(
                    "planner", b["planner_task_id"], t, now, gh_no, title,
                    await self._activity_summary(b["planner_task_id"])))
            if b["dev_task"].get("task_id"):
                t = await self._load_task(b["dev_task"]["task_id"], cache)
                roles.append(self._agent_row(
                    "dev", b["dev_task"]["task_id"], t, now, gh_no, title,
                    await self._activity_summary(b["dev_task"]["task_id"])))
            if b["review_task"].get("task_id"):
                t = await self._load_task(
                    b["review_task"]["task_id"], cache)
                roles.append(self._agent_row(
                    "reviewer", b["review_task"]["task_id"], t, now,
                    gh_no, title,
                    await self._activity_summary(b["review_task"]["task_id"])))
            if not roles:
                continue
            rows.append({
                "issue_id": b["issue_id"],
                "state": b["state"],
                "state_label": b["state_label"],
                "roles": roles,
                "active": any(r["status"] in _ACTIVE_TASK_STATES
                              for r in roles),
            })
        return rows

    def _agent_row(self, role: str, task_id: str,
                   task: dict[str, Any] | None, now: datetime,
                   issue_number: int | None,
                   issue_title: str | None,
                   activity: dict[str, Any] | None = None) -> dict[str, Any]:
        """单角色行：状态 / agent / 审批挂起 + 卡滞判定 + 活动摘要字段
        （#167 子任务 1 契约 + #169 心跳/当前动作）。

        卡滞判定（#169）：active 任务优先看 last_heartbeat_at（心跳在跳 =
        进程活着，长任务不因状态未变化误报）；从无心跳回退任务台账
        updated_at（旧行为）；两者皆缺失/不可解析 → None（不猜）。

        时间字段：started_at = runs 最早非空 started_at（该角色首次启动）；
        last_activity_at = 活动摘要最近活动时间，无活动数据回退台账
        updated_at；last_heartbeat_at = 最近心跳活动时间（无 → None）；
        current_action 见 _current_action（仅 running，绝不伪造）。
        """
        entry = _role_entry(role, task_id, task)
        act = activity or {}
        last_hb = act.get("last_heartbeat_at")
        if entry["status"] not in _ACTIVE_TASK_STATES:
            entry["stalled"] = False
        elif last_hb is not None:
            entry["stalled"] = _stalled(
                now, last_hb, self._stall_after_min)
        elif (task or {}).get("updated_at") is None:
            entry["stalled"] = None
        else:
            entry["stalled"] = _stalled(
                now, task["updated_at"], self._stall_after_min)
        started = _earliest_run_start(task)
        updated = _gated_ts((task or {}).get("updated_at"))
        reason = _attention_reason(
            entry["status"], entry["stalled"], task is None,
            has_heartbeat=last_hb is not None)
        entry.update({
            "issue_number": issue_number,
            "issue_title": issue_title,
            "source": "factory",
            "started_at": started,
            "updated_at": updated,
            "elapsed_seconds": _elapsed_seconds(now, started),
            "last_activity_at": act.get("last_activity_at") or updated,
            "attention": reason is not None,
            "attention_reason": reason,
            "current_action": _current_action(
                act, self._supports_action_reporting(task), entry["status"]),
            "last_heartbeat_at": last_hb,
        })
        return entry

    def _supports_action_reporting(self, task: dict[str, Any] | None) -> bool | None:
        """引擎是否支持动作上报（#169）：能力映射未装配 / 任务缺失 / 引擎
        不在映射 → None（未知，不猜）。"""
        if self._action_reporting is None or task is None:
            return None
        engine = task.get("engine")
        if not engine:
            return None
        return self._action_reporting.get(engine)

    # ---------- #170 外部代理会话视图（仅全量视图） ----------
    async def _external_agents_view(self, now: datetime) -> list[dict]:
        """外部代理会话行：台账只读（store 侧先惰性清理过期终态行），
        每会话一行，最近心跳在前（store 排序）。

        只在 snapshot 全量视图调用：外部上报无对话归属，conversation
        圈定视图不混入（Issue #170 验收口径）。
        """
        sessions = await self._store.list_external_agent_sessions(now=now)
        return [self._external_agent_row(s, now) for s in sessions]

    def _external_agent_row(self, session: dict[str, Any],
                            now: datetime) -> dict[str, Any]:
        """单个外部会话行：形态对齐工厂 agent 行（前端 #168 卡片/筛选与
        summary 计数零改动消费），source=上报来源原值（≠factory →
        fdash-src 外部代理徽章）。

        卡滞判定（#170，复用 #169 词表不新增词）：仅 running 会话判心跳
        停跳（last_heartbeat_at 为服务端时间恒在且可解析 → no_heartbeat
        对外部行不可达）；waiting/blocked 是代理自报的安静状态，不算需要
        关注；failed 终态 → failed。恢复上报（心跳更新）后 attention 自动
        解除——判定纯函数化自当前台账值，无残留状态。
        """
        status = session["status"]
        hb = session.get("last_heartbeat_at")
        stalled = (_stalled(now, hb, self._stall_after_min)
                   if status == "running" else False)
        reason = _attention_reason(status, stalled, False,
                                   has_heartbeat=hb is not None)
        started = _gated_ts(session.get("started_at"))
        entry: dict[str, Any] = {
            "role": "external",
            "task_id": None,  # 外部会话无工厂任务归属（不猜）
            "status": status,
            "status_label": external_status_label(status),
            "agent_id": session.get("name") or session["session_id"],
            "session_id": session["session_id"],
            "stalled": stalled,
            "issue_number": session.get("issue_number"),
            "issue_title": None,  # 外部会话不属工厂 issue，标题不猜
            "source": session["source"],
            "started_at": started,
            "updated_at": _gated_ts(session.get("updated_at")),
            "elapsed_seconds": _elapsed_seconds(now, started),
            "last_activity_at": hb,  # 心跳是外部会话唯一活动信号
            "attention": reason is not None,
            "attention_reason": reason,
            "current_action": _external_current_action(session),
            "last_heartbeat_at": hb,
        }
        return {
            "issue_id": None,
            "state": None,
            "state_label": None,
            "roles": [entry],
            "active": status in EXTERNAL_AGENT_ACTIVE_STATES,
        }

    # ---------- worktree 视图 ----------
    async def _worktrees_view(self, wts: list[dict],
                              issues_by_id: dict) -> list[dict]:
        """worktree 台账行 + 租约占用；git 实况不猜（恒 unknown）。"""
        rows: list[dict] = []
        for w in wts:
            holder = None
            if w.get("issue_id"):
                holder = await self._store.lease_holder(
                    f"wt:{w['issue_id']}")
            issue = issues_by_id.get(w.get("issue_id") or "")
            row = {c: w.get(c) for c in
                   ("worktree_id", "issue_id", "path", "branch", "state",
                    "created_at", "updated_at")}
            row["repo_id"] = issue["repo_id"] if issue else None
            row["lease_holder"] = holder
            row["occupied"] = holder is not None
            row["git_state"] = "unknown"
            rows.append(row)
        return rows

    # ---------- 审批等待视图 ----------
    async def _approvals_view(self, briefs: list[dict], cache: dict,
                              now: datetime,
                              conversation_id: str | None) -> list[dict]:
        """审批挂起台账（gate 只读）：任务 → issue 归属
        （planner / dev / review），等待时长 / 超时判定；
        对话视图只保留该对话名下的挂起。"""
        task_to_issue: dict[str, str] = {}
        for b in briefs:
            for tid in (b["planner_task_id"],
                        b["dev_task"].get("task_id"),
                        b["review_task"].get("task_id")):
                if tid:
                    task_to_issue.setdefault(tid, b["issue_id"])
        conv_issues = ({b["issue_id"] for b in briefs}
                       if conversation_id is not None else None)
        rows: list[dict] = []
        for p in await self._gate.list_pending():
            issue_id = (task_to_issue.get(p["task_id"])
                        if p.get("task_id") else None)
            if conv_issues is not None and issue_id not in conv_issues:
                continue
            task = await self._load_task(p.get("task_id"), cache)
            if task is None:
                agent_id = None
                task_status = "unknown"
            else:
                agent_id = task.get("agent_id")
                task_status = task.get("status") or "unknown"
            row = dict(p)
            row["issue_id"] = issue_id
            row["agent_id"] = agent_id
            row["task_status"] = task_status
            row["waited_minutes"] = _minutes_since(
                now, p.get("wait_requested_at"))
            row["timed_out"] = _timed_out(p.get("timeout_at"), now)
            rows.append(row)
        return rows

    # ---------- PR / CI 视图 ----------
    async def _prs_view(self, merges: list[dict],
                        briefs: list[dict]) -> list[dict]:
        """PR 台账：merge 台账（(repo, pr) 去重，保留 updated_at 较新）
        + 仅存在于评审事件的 PR（state unknown）；
        head_sha 存在时附 CI checks。"""
        by_pr: dict[tuple, dict] = {}
        for m in merges:
            key = (m["repo_id"], m.get("pr_number"))
            cur = by_pr.get(key)
            if cur is None or _newer(cur, m):
                by_pr[key] = m
        for b in briefs:
            pr = b["review_task"].get("pr_number")
            if pr is None:
                continue
            key = (b["repo_id"], pr)
            if key in by_pr:
                continue
            by_pr[key] = {"repo_id": b["repo_id"], "pr_number": pr,
                          "head_sha": b["review_task"].get("head_sha"),
                          "state": "unknown", "merge_id": None,
                          "updated_at": b["updated_at"]}
        check_cache: dict[tuple, dict] = {}
        rows: list[dict] = []
        for key in sorted(
                by_pr,
                key=lambda k: (k[0], k[1] if k[1] is not None else -1)):
            rec = by_pr[key]
            head_sha = rec.get("head_sha")
            checks = (None if head_sha is None
                      else await self._checks_for(
                          rec["repo_id"], head_sha, check_cache))
            rows.append({
                "repo_id": rec["repo_id"],
                "pr_number": rec.get("pr_number"),
                "head_sha": head_sha,
                "state": rec.get("state"),
                "state_label": _label_issue(rec.get("state")),
                "merge_id": rec.get("merge_id"),
                "checks": checks,
            })
        return rows

    async def _checks_for(self, repo: str, head_sha: str,
                          cache: dict) -> dict[str, Any]:
        """commit 的 check runs：gateway 未配置 / gh 不可达 →
        unavailable + reason，不抛异常、不虚构状态。"""
        key = (repo, head_sha)
        if key in cache:
            return cache[key]
        if self._gateway is None:
            result: dict[str, Any] = {
                "status": "unavailable",
                "reason": "github gateway not configured",
                "checks": None, "fetched_at": None}
        else:
            try:
                checks = await self._gateway.read_checks(repo, head_sha)
            except GhError as exc:
                result = {"status": "unavailable", "reason": str(exc),
                          "checks": None, "fetched_at": None}
            else:
                result = {"status": _classify_checks(checks),
                          "reason": None, "checks": checks,
                          "fetched_at":
                              datetime.now(UTC).isoformat()}
        cache[key] = result
        return result

    # ---------- 项目行 ----------
    async def _repos_view(self, bundle: dict[str, Any],
                          conversation_id: str | None) -> list[dict]:
        """项目行：形状逐字对齐 /api/factory/status；
        对话视图跳过该对话 0 issue 的项目。"""
        issues = bundle["issues"]
        rows: list[dict] = []
        for p in bundle["projects"]:
            repo = p["repo_id"]
            pool = [i for i in issues if i["repo_id"] == repo]
            if conversation_id is not None and not pool:
                continue
            flags = p["feature_flags"]
            counts: dict[str, int] = {}
            for iss in pool:
                counts[iss["state"]] = counts.get(iss["state"], 0) + 1
            rows.append({
                "repo_id": repo,
                "base_ref": p["base_ref"],
                "enabled": bool(flags.get("enabled")),
                "auto_merge": bool(flags.get("auto_merge")),
                "auto_clean": bool(flags.get("auto_clean")),
                "integration_breaker":
                    bool(flags.get("integration_breaker")),
                "required_checks": p["required_checks"],
                "issue_counts": counts,
                "blocked_issues": [
                    {"issue_id": i["issue_id"],
                     "gh_issue_number": i["gh_issue_number"],
                     "recovery_state": i.get("recovery_state"),
                     "recovery": recovery_view(
                         i, _issue_events(
                             bundle["events_by_object"], i["issue_id"],
                             bundle["wts_by_issue"].get(
                                 i["issue_id"], [])))}
                    for i in pool if i["state"] == "BLOCKED"],
            })
        return rows


def _unknown_task_fields() -> dict[str, Any]:
    """开发任务缺失（orphan）→ 全字段 unknown / None，不猜。"""
    return {
        "task_id": None,
        "status": "unknown",
        "status_label": _label_task(None),
        "agent_id": None,
        "engine": None,
        "run_id": None,
        "branch": None,
        "worktree": None,
        "updated_at": None,
    }
