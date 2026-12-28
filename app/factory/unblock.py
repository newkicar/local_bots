"""票 16：解除 BLOCKED 与重新派发（人工决策通道）。

BLOCKED 为终态，机器状态机无迁出通道（§6.3），任务失败等 fail-closed
均把 issue 停放于此；人工解除只能走 human_transition 审计通道（留操作
者与理由），重新派发路由复用既有调度器重试链（不造新运行时）：

- dev 侧前态（CLAIMED/DEVELOPING/NEEDS_FIX）：有任务史 → dev-retry 链；
  无任务史（如 worktree-failed 停放）→ 解回 READY 经 dispatch 链重排队；
- 前态 READY → dispatch 链；PR_OPEN/REVIEWING → 评审重派链；
  WAITING_CI → T23b stale 重评链；其余前态（PLANNING/PAUSED/MERGING/…）
  无既有链，仅解除状态并在 note 字段说明。
"""
from __future__ import annotations

from typing import Any

from app.factory.scheduler import FactoryScheduler
from app.factory.store import (
    _ISSUE_TRANSITIONS,
    ISSUE_TERMINAL_STATES,
    FactoryStore,
    IllegalTransition,
)

#: 已知 issue 状态（状态机键 ∪ 终态）；事件流 from_state 超范围时回退 READY
_KNOWN_STATES: frozenset[str] = frozenset(
    set(_ISSUE_TRANSITIONS) | ISSUE_TERMINAL_STATES)


class UnblockConflictError(RuntimeError):
    """issue 不处于 BLOCKED（已解除或并发被改）：端点映 409。"""


class UnblockService:
    """解除 BLOCKED：human_transition 回前态 + 可选按既有链重新派发。"""

    def __init__(self, store: FactoryStore, scheduler: FactoryScheduler) -> None:
        self._store = store
        self._scheduler = scheduler

    async def unblock(self, issue_id: str, *, reason: str,
                      redispatch: bool = False) -> dict[str, Any]:
        reason_clean = (reason or "").strip()
        if not reason_clean:
            raise ValueError("解除理由不能为空")
        row = await self._store.get_issue(issue_id)
        if row is None:
            raise KeyError(f"issue not found: {issue_id}")
        if row["state"] != "BLOCKED":
            raise UnblockConflictError(
                f"issue {issue_id} state={row['state']}（仅 BLOCKED 可解除）")
        pre = await self._pre_blocked_state(issue_id)
        target = pre
        if (redispatch and pre in {"CLAIMED", "DEVELOPING", "NEEDS_FIX"}
                and await self._scheduler.last_dev_task(issue_id) is None):
            # 无任务史（worktree-failed 等停放）：回 READY 重新排队派发
            target = "READY"
        try:
            # idem_key=None：每次解除独立留痕，不被上一 BLOCKED 周期幂等键吞
            await self._store.human_transition(
                issue_id, target, actor="web-ui", reason=reason_clean)
        except IllegalTransition:
            # 并发状态变更：拒绝重写，端点映 409
            raise UnblockConflictError(
                f"issue {issue_id} 状态已被并发修改，解除失败") from None
        redispatch_out: dict[str, Any] = {"requested": redispatch}
        if redispatch:
            redispatch_out.update(
                await self._route_redispatch(issue_id, pre, target))
        return {
            "issue_id": issue_id,
            "from_state": "BLOCKED",
            "to_state": target,
            "actor": "web-ui",
            "reason": reason_clean,
            "audit": await self._last_human_transition(issue_id),
            "redispatch": redispatch_out,
        }

    async def _pre_blocked_state(self, issue_id: str) -> str:
        """前阻塞状态：to_state==BLOCKED 事件中 event_id 最大者的 from_state；无史回退 READY。"""
        evs = (await self._store.events("issue", issue_id)) + \
            (await self._store.events("human_transition", issue_id))
        blocked = [e for e in evs if e.get("to_state") == "BLOCKED"]
        if not blocked:
            return "READY"
        last = max(blocked, key=lambda e: e.get("event_id") or 0)
        from_state = last.get("from_state") or ""
        return from_state if from_state in _KNOWN_STATES else "READY"

    async def _last_human_transition(self, issue_id: str) -> dict[str, Any]:
        evs = await self._store.events("human_transition", issue_id)
        ev = evs[-1] if evs else {}
        return {"event_id": ev.get("event_id"), "ts": ev.get("ts"),
                "result": ev.get("result")}

    async def _route_redispatch(
            self, issue_id: str, pre: str, target: str) -> dict[str, Any]:
        """重新派发路由：只复用调度器既有重试链，不开新路径。"""
        sched = self._scheduler
        if pre in {"CLAIMED", "DEVELOPING", "NEEDS_FIX"}:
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