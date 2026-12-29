"""#89 blocked-issue 路由表——路由 / 根因与预算分类 / 幂等键契约单一 owner。

此前跨模块私入与正则解析的三类契约收拢于此（票面范围 1/2/4）：

1. **前阻塞状态查询 + 重派路由表**（原 UnblockService 私有方法对，被
   recovery 私入消耗）：BlockedIssueRouter 是命名公共接口，人工解阻
   （unblock.UnblockService，human_transition 通道）与机器恢复
   （recovery.RecoveryOrchestrator，恢复子态通道）是同一张表的两个调用方。
2. **根因分类**（classify_root_cause，原 recovery）与**预算分类**
   （blocked_recovery_action，原 scheduler）——路由表的决策输入，随表同迁。
3. **恢复幂等键格式**（recovery-attempt:{iid}:ev{eid}:n{n} 等）：本模块是
   格式唯一 owner（构造器 + 遗留解析器）。#89 起 dashboard 改读事件类型化
   列（episode_id / attempt_no，ADR-0009「列是事实」），幂等键正则解析退役；
   parse_legacy_recovery_idem 仅供 store 迁移对历史行一次性回填，新代码
   不得用它读路径。

纪律：重派只复用调度器既有重试链（dispatch / retry_dev_task /
redispatch_review / redispatch_stale_reviews），不造新派发路径；链内任务
创建一律经 submit_for_issue 接缝（#87），本模块绝不直连 create_task。
状态词表校验读 store.KNOWN_ISSUE_STATES 公共常量，不私入迁移表。
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from app.factory.failure_classify import classify_failure
from app.factory.store import KNOWN_ISSUE_STATES, RECOVERY_FATAL_CAUSES

if TYPE_CHECKING:  # 运行期零依赖 scheduler/store 实例类型（避免反向 import）
    from app.factory.scheduler import FactoryScheduler
    from app.factory.store import FactoryStore

#: dev 侧重派前态集合（有任务史 → dev-retry；无 → dispatch 重新排队）
_DEV_REDISPATCH_STATES = frozenset({"CLAIMED", "DEVELOPING", "NEEDS_FIX"})

#: 致命入口 kind（ADR-0007：即使错误文本看似瞬时也永不恢复）
_FATAL_ENTRY_KINDS = frozenset({"pr_identity_rejected", "task_reconcile_fatal"})


class BlockedIssueRouter:
    """BLOCKED issue 重派路由表——人工解阻与机器恢复共用的单一 owner。

    三项命名能力（recovery 只经此接口消费，私入已删，#89 验收口径）：

    - pre_blocked_state：前阻塞状态查询（事件流回放，无史回退 READY）；
    - unblock_target：人工解阻目标态解析（dev 前态无任务史 → READY）；
    - route_redispatch：重派路由表（前态 → 既有调度链，只复用不开新路径）。
    """

    def __init__(self, store: FactoryStore,
                 scheduler: FactoryScheduler) -> None:
        self._store = store
        self._scheduler = scheduler

    async def pre_blocked_state(self, issue_id: str) -> str:
        """前阻塞状态：to_state==BLOCKED 事件中 event_id 最大者的 from_state。

        事件源 = issue 自身事件 + human_transition 事件（人工通道也可能写入
        BLOCKED 史）；无 BLOCKED 史或 from_state 超出已知词表 → 回退 READY
        （fail-safe：READY 经 dispatch 链重排队，绝不猜现场态）。
        """
        evs = (await self._store.events("issue", issue_id)) + \
            (await self._store.events("human_transition", issue_id))
        blocked = [e for e in evs if e.get("to_state") == "BLOCKED"]
        if not blocked:
            return "READY"
        last = max(blocked, key=lambda e: e.get("event_id") or 0)
        from_state = last.get("from_state") or ""
        return from_state if from_state in KNOWN_ISSUE_STATES else "READY"

    async def unblock_target(self, issue_id: str, pre: str, *,
                             redispatch: bool) -> str:
        """人工解阻目标态：dev 侧前态且无任务史（worktree-failed 等停放）
        → READY 重新排队派发；否则回前态。redispatch=False（仅解除不派发）
        → 恒回前态。
        """
        if (redispatch and pre in _DEV_REDISPATCH_STATES
                and await self._scheduler.last_dev_task(issue_id) is None):
            return "READY"
        return pre

    async def route_redispatch(
            self, issue_id: str, pre: str, target: str) -> dict[str, Any]:
        """重派路由表：只复用调度器既有重试链，不开新路径。

        返回 {dispatched, chain, result|note}——chain 为枚举词
        （dev-retry / dispatch / review-redispatch / ci-redispatch / None），
        呈现层（dashboard/web）按枚举词消费，不解析自由文本。
        """
        sched = self._scheduler
        if pre in _DEV_REDISPATCH_STATES:
            if await sched.last_dev_task(issue_id) is not None:
                out = await sched.retry_dev_task(issue_id)
                return {"dispatched": bool(out.get("redispatched")),
                        "chain": "dev-retry", "result": out}
            out = await sched.dispatch(issue_id)
            return {"dispatched": bool(out.get("dispatched")),
                    "chain": "dispatch", "result": out}
        if pre == "READY" or target == "READY":
            out = await sched.dispatch(issue_id)
            return {"dispatched": bool(out.get("dispatched")),
                    "chain": "dispatch", "result": out}
        if pre in {"PR_OPEN", "REVIEWING"}:
            out = await sched.redispatch_review(issue_id)
            # #55：PR_OPEN 无 pr_open 事件时重入收尾链，同属已派发
            dispatched = out.get("result") in ("review-redispatched",
                                               "finish-reentered")
            return {"dispatched": dispatched, "chain": "review-redispatch",
                    "result": out}
        if pre == "WAITING_CI":
            out = await sched.redispatch_stale_reviews()
            entry = next(
                (r for r in out if r.get("issue_id") == issue_id), None)
            return {"dispatched": bool(entry and entry.get("redispatched")),
                    "chain": "ci-redispatch", "result": entry}
        return {"dispatched": False, "chain": None,
                "note": (f"前阻塞状态 {pre} 无既有重新派发链，"
                         f"仅解除至 {target}")}


# ---------- 根因分类（原 recovery.py；#89 随路由表同迁） ----------

def classify_root_cause(
    *,
    entry_kind: str,
    error_text: str | None,
    gateway_up: bool,
) -> str:
    """规则表根因判定（纯函数、fail-closed，优先级从高到低）。

    1. 致命入口 kind（pr_identity_rejected / task_reconcile_fatal）→ fatal-security
       （ADR-0007：即使错误文本看似瞬时也永不恢复）
    2. task_retry_exhausted → retry-exhausted（#18 快照「接着做」resume）
    3. 错误文本命中致命模式 → fatal-security
    4. 错误文本命中瞬时模式 → gateway 已恢复 transient-network / 未恢复 transient-gateway
    5. restart_recovery_orphan 入口（未命中上述）→ restart-orphan
    6. 其余 → unknown（永不机器恢复，fail-closed）
    """
    if entry_kind in _FATAL_ENTRY_KINDS:
        return "fatal-security"
    if entry_kind == "task_retry_exhausted":
        return "retry-exhausted"
    cls = classify_failure(error_text)
    if cls == "fatal":
        return "fatal-security"
    if cls == "transient":
        return "transient-network" if gateway_up else "transient-gateway"
    if entry_kind == "restart_recovery_orphan":
        return "restart-orphan"
    return "unknown"


# ---------- 预算分类（原 scheduler.py；#89 随路由表同迁） ----------

def _recovery_budget_exhausted(attempts_used: int | None,
                               attempts_total: int | None) -> bool:
    """#35 重启核对：恢复预算判定（total None = 无限预算，未耗尽）。"""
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


# ---------- 恢复幂等键契约（#89：格式唯一 owner） ----------
#
# 幂等键是持久化契约（unique index 去重 + 历史台账可读）：格式变更即迁移
# 事件。episode 段 :ev{eid}: 与 attempt 段 :n{n} 的呈现语义已由事件类型化
# 列（episode_id / attempt_no）承载，dashboard 不再解析键面（_EPISODE_RE /
# _ATTEMPT_N_RE 退役）；键面仅余去重职责 + 遗留回填解析（下方）。

def recovery_attempt_key(issue_id: str, event_id: int, n: int) -> str:
    """episode 内第 n 次恢复尝试（recovery_attempt 台账 + RECOVERING 迁移共用）。"""
    return f"recovery-attempt:{issue_id}:ev{event_id}:n{n}"


def root_cause_fatal_key(issue_id: str, event_id: int) -> str:
    """致命/未知根因冻结升级（WAITING_HUMAN）。"""
    return f"root-cause-fatal:{issue_id}:ev{event_id}"


def gateway_window_exhausted_key(issue_id: str, event_id: int) -> str:
    """网关等待窗口耗尽升级（WAITING_HUMAN）。"""
    return f"gateway-window-exhausted:{issue_id}:ev{event_id}"


def budget_exhausted_key(issue_id: str, event_id: int) -> str:
    """episode 预算耗尽升级（WAITING_HUMAN）。"""
    return f"budget-exhausted:{issue_id}:ev{event_id}"


def recover_verify_key(issue_id: str, event_id: int,
                       task_id: str | None) -> str:
    """推进验证（RECOVERY_VERIFYING）；task 维度令牌防同 episode 多任务碰撞。"""
    return f"recover-verify:{issue_id}:ev{event_id}:t{task_id or 'none'}"


def verify_release_key(issue_id: str, event_id: int) -> str:
    """验证通过放行（machine_release 回阻塞前主态）。"""
    return f"verify-release:{issue_id}:ev{event_id}"


def verify_failed_key(issue_id: str, event_id: int, token: str) -> str:
    """验证硬失败升级（WAITING_HUMAN）；token 为枚举前缀 + 脱敏细节。"""
    return f"verify-failed:{issue_id}:ev{event_id}:{token}"


# 遗留键面解析正则——与原 dashboard._EPISODE_RE / _ATTEMPT_N_RE 字节一致
# （:ev 段要求尾冒号；无尾冒号键如 root-cause-fatal:{iid}:ev{eid} 历史上
# 即按 orphan 并入当前 episode，回填保持同一语义，不改历史呈现）。
_LEGACY_EPISODE_RE = re.compile(r":ev(\d+):")
_LEGACY_ATTEMPT_RE = re.compile(r":n(\d+)$")


def parse_legacy_recovery_idem(idem_key: str | None) -> tuple[int | None,
                                                                 int | None]:
    """遗留幂等键 → (episode_id, attempt_no)；仅供 store 迁移一次性回填。

    #89：dashboard 已改读类型化列，本函数是键面解析的唯一幸存消费点——
    历史行（键面含 :ev{eid}: / :n{n} 段）在 _migrate_typed_fact_columns
    回填类型化列后，读路径一律走列，不再解析键面。新代码禁止用本函数
    做读取判定（类型化列是唯一事实源，ADR-0009）。
    """
    if not idem_key:
        return (None, None)
    text = str(idem_key)
    ep = _LEGACY_EPISODE_RE.search(text)
    at = _LEGACY_ATTEMPT_RE.search(text)
    return (int(ep.group(1)) if ep else None,
            int(at.group(1)) if at else None)
