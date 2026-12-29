"""票 16：解除 BLOCKED 与重新派发（人工决策通道）。

BLOCKED 为终态，机器状态机无迁出通道（§6.3），任务失败等 fail-closed
均把 issue 停放于此；人工解除只能走 human_transition 审计通道（留操作
者与理由）。

#89：前阻塞状态查询与重新派发路由表已收拢 app/factory/routing.py 的
BlockedIssueRouter（命名公共接口）——人工解阻（本模块，human_transition
通道）与机器恢复（recovery 编排器，恢复子态通道）是同一张路由表的两个
调用方，本模块不再持有私有路由实现。UnblockService 构造签名向后兼容：
router 参数可注入（默认内部构建 BlockedIssueRouter(store, scheduler)）。

路由语义（详见 routing.BlockedIssueRouter docstring）：

- dev 侧前态（CLAIMED/DEVELOPING/NEEDS_FIX）：有任务史 → dev-retry 链；
  无任务史（如 worktree-failed 停放）→ 解回 READY 经 dispatch 链重排队；
- 前态 READY → dispatch 链；PR_OPEN/REVIEWING → 评审重派链；
  WAITING_CI → T23b stale 重评链；其余前态（PLANNING/PAUSED/MERGING/…）
  无既有链，仅解除状态并在 note 字段说明。
"""
from __future__ import annotations

from typing import Any

from app.factory.routing import BlockedIssueRouter
from app.factory.scheduler import FactoryScheduler
from app.factory.store import (
    FactoryStore,
    IllegalTransition,
)


class UnblockConflictError(RuntimeError):
    """issue 不处于 BLOCKED（已解除或并发被改）：端点映 409。"""


class UnblockService:
    """解除 BLOCKED：human_transition 回前态 + 可选按既有链重新派发。

    路由决策（前态解析 / 目标态 / 重派链选择）全部委托
    app.factory.routing.BlockedIssueRouter——本模块只保留人工通道职责：
    理由校验、BLOCKED 前置检查、human_transition 审计写入与冲突映射。
    """

    def __init__(self, store: FactoryStore, scheduler: FactoryScheduler,
                 *, router: BlockedIssueRouter | None = None) -> None:
        self._store = store
        self._scheduler = scheduler
        self._router = router or BlockedIssueRouter(store, scheduler)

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
        pre = await self._router.pre_blocked_state(issue_id)
        target = await self._router.unblock_target(
            issue_id, pre, redispatch=redispatch)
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
                await self._router.route_redispatch(issue_id, pre, target))
        return {
            "issue_id": issue_id,
            "from_state": "BLOCKED",
            "to_state": target,
            "actor": "web-ui",
            "reason": reason_clean,
            "audit": await self._last_human_transition(issue_id),
            "redispatch": redispatch_out,
        }

    async def _last_human_transition(self, issue_id: str) -> dict[str, Any]:
        evs = await self._store.events("human_transition", issue_id)
        ev = evs[-1] if evs else {}
        return {"event_id": ev.get("event_id"), "ts": ev.get("ts"),
                "result": ev.get("result")}
