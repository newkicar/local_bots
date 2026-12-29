"""#83 结果应用器表驱动测试：run 态 × task 态 × 通知。

直驱 ResultApplier + 真 TaskManager（无 HTTP、无引擎、无 notify 回调）；
followup 主路径、approval 拒绝、reconcile 恢复三条主链路由
tests/test_followup.py / test_approval.py / test_reconcile.py 的 E2E 覆盖，
本文件钉死应用器自身的处置表——含状态机守卫拦截、并发决策竞争、幂等守卫行。

临时目录自建（AGENTS.md 禁用 tmp_path / tempfile），复用 tests/tmp_workspace。
"""
from __future__ import annotations

import os
import shutil
from typing import NamedTuple

import pytest

from app.task_manager import InvalidTransition, ResultApplier, TaskManager

BASE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests", "tmp_workspace")

RESULT = "表驱动结果"
ERROR = "表驱动错误"
REASON = "表驱动拒绝"
WAIT_REASON = "test-wait"
SIDE_EFFECTS = [{"kind": "test_exec", "detail": "ledger"}]
SUSPEND_WAIT = "suspend-wait"
SUSPEND_OP = {"kind": "test_op"}
SUSPEND_PATHS = ["C:\\q"]

#: 目标态的合法迁移链（task/run 各自独立推进；waiting-approval 的 run 走 suspend_run）
_TASK_PATH: dict[str, list[str]] = {
    "queued": [],
    "running": ["running"],
    "waiting-approval": ["running", "waiting-approval"],
    "completed": ["running", "completed"],
    "reported": ["running", "completed", "reported"],
    "failed": ["running", "failed"],
    "cancelled": ["running", "cancelled"],
    "rejected": ["running", "rejected"],
    "interrupted": ["interrupted"],
}
_RUN_PATH: dict[str, list[str]] = {
    "queued": [],
    "running": ["running"],
    "completed": ["running", "completed"],
    "failed": ["running", "failed"],
    "cancelled": ["running", "cancelled"],
    "rejected": ["running", "rejected"],
    "interrupted": ["interrupted"],
}


def _dir(name: str) -> str:
    d = os.path.join(BASE, name)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    return d


async def _tm(name: str) -> TaskManager:
    tm = TaskManager(os.path.join(_dir(name), "applier.db"))
    await tm.open()
    return tm


async def _setup(tm: TaskManager, run_state: str, task_state: str) -> tuple[str, str]:
    """把 task+run 推到目标状态对（各自经合法迁移链）；返回 (task_id, run_id)。"""
    task = await tm.create_task(instruction="应用器表驱动")
    tid, rid = task["task_id"], task["runs"][0]["run_id"]
    for to in _TASK_PATH[task_state]:
        assert await tm.transition_task(tid, to)
    if run_state == "waiting-approval":
        assert await tm.transition_run(rid, "running")
        await tm.suspend_run(rid, wait_reason=WAIT_REASON,
                             pending_op={"kind": "seed"}, approved_paths=[])
    else:
        for to in _RUN_PATH[run_state]:
            assert await tm.transition_run(rid, to)
    return tid, rid


class Row(NamedTuple):
    name: str
    run_state: str
    task_state: str
    op: str
    exp_run: str
    exp_task: str
    exp_kind: str | None  # 期望的唯一通知 kind；None = 不得有任何通知
    expect: bool | str    # True/False = 返回值；"raise" = 上抛 InvalidTransition


ROWS: list[Row] = [
    # --- apply_completed：run 迁移先行，task 迁移与通知仅在 run 落地时 ---
    Row("completed__run_live_task_live", "running", "running", "completed",
        "completed", "completed", "task_completed", True),
    Row("completed__run_queued", "queued", "queued", "completed",
        "queued", "queued", None, False),  # queued 无 completed 边：守卫拦截
    Row("completed__run_done", "completed", "running", "completed",
        "completed", "running", None, False),  # run 已终态：task 不被误迁
    Row("completed__task_done", "running", "completed", "completed",
        "completed", "completed", None, False),  # task 已 completed：通知不重发
    Row("completed__both_waiting", "waiting-approval", "waiting-approval", "completed",
        "waiting-approval", "waiting-approval", None, False),
    # --- apply_failed ---
    Row("failed__run_live_task_live", "running", "running", "failed",
        "failed", "failed", "task_failed", True),
    Row("failed__both_queued", "queued", "queued", "failed",
        "failed", "failed", "task_failed", True),  # queued→failed 是合法边
    Row("failed__run_failed", "failed", "running", "failed",
        "failed", "running", None, False),
    Row("failed__task_failed", "running", "failed", "failed",
        "failed", "failed", None, False),
    # --- apply_rejected：run 迁移失败上抛（审批流映 409 / 清扫跳过） ---
    Row("rejected__both_waiting", "waiting-approval", "waiting-approval", "rejected",
        "rejected", "rejected", "task_rejected", True),
    Row("rejected__run_running", "running", "waiting-approval", "rejected",
        "rejected", "rejected", "task_rejected", True),  # 并发批准已推 run：仍可拒
    Row("rejected__both_cancelled", "cancelled", "cancelled", "rejected",
        "cancelled", "cancelled", None, "raise"),  # 并发取消胜出：run 迁移落空
    Row("rejected__both_completed", "completed", "completed", "rejected",
        "completed", "completed", None, "raise"),
    # --- apply_cancelled / apply_interrupted：无通知（台账通知属用户 API 编排） ---
    Row("cancelled__run_live_task_live", "running", "running", "cancelled",
        "cancelled", "cancelled", None, True),
    Row("cancelled__both_queued", "queued", "queued", "cancelled",
        "cancelled", "cancelled", None, True),
    Row("cancelled__run_waiting", "waiting-approval", "running", "cancelled",
        "cancelled", "cancelled", None, True),
    Row("cancelled__run_done", "completed", "running", "cancelled",
        "completed", "running", None, False),  # run 已终态：task 不被误迁
    Row("interrupted__run_live_task_live", "running", "running", "interrupted",
        "interrupted", "interrupted", None, True),
    Row("interrupted__both_queued", "queued", "queued", "interrupted",
        "interrupted", "interrupted", None, True),
    Row("interrupted__self", "interrupted", "interrupted", "interrupted",
        "interrupted", "interrupted", None, False),  # interrupted 无自环
    # --- apply_suspended：suspend_run 无条件写（信封结构归 #84）；通知随 task 迁移 ---
    Row("suspended__run_live_task_live", "running", "running", "suspended",
        "waiting-approval", "waiting-approval", "approval_requested", True),
    Row("suspended__task_waiting", "running", "waiting-approval", "suspended",
        "waiting-approval", "waiting-approval", None, False),  # 通知不重发
    Row("suspended__run_completed", "completed", "running", "suspended",
        "waiting-approval", "waiting-approval", "approval_requested", True),
    # suspend_run 无条件写属既有语义（应用器不另加守卫；压平归 #84）
    # --- fallback_report：GET 兜底 completed→reported（主路径在 followup） ---
    Row("report__completed", "completed", "completed", "report",
        "completed", "reported", None, True),  # reconcile「完成未汇报」形态
    Row("report__running", "running", "running", "report",
        "running", "running", None, False),  # 非 completed：守卫拦截
    Row("report__idempotent", "completed", "reported", "report",
        "completed", "reported", None, False),  # 已 reported：幂等守卫
]


async def _call(applier: ResultApplier, op: str, rid: str, tid: str):
    if op == "completed":
        return await applier.apply_completed(rid, tid, RESULT)
    if op == "failed":
        return await applier.apply_failed(rid, tid, ERROR)
    if op == "rejected":
        return await applier.apply_rejected(rid, tid, reason=REASON,
                                            wait_reason=WAIT_REASON,
                                            side_effects=SIDE_EFFECTS)
    if op == "cancelled":
        return await applier.apply_cancelled(rid, tid, error="cancelled by user")
    if op == "interrupted":
        return await applier.apply_interrupted(rid, tid, error="service stopped")
    if op == "suspended":
        return await applier.apply_suspended(rid, tid, wait_reason=SUSPEND_WAIT,
                                             pending_op=SUSPEND_OP,
                                             approved_paths=SUSPEND_PATHS)
    if op == "report":
        return await applier.fallback_report(tid)
    raise AssertionError(f"未知 op: {op}")


def _expected_payload(kind: str, rid: str) -> dict:
    if kind == "task_completed":
        return {"run_id": rid, "result": RESULT}
    if kind == "task_failed":
        return {"run_id": rid, "error": ERROR}
    if kind == "task_rejected":
        return {"run_id": rid, "reject_reason": REASON,
                "wait_reason": WAIT_REASON, "side_effects": SIDE_EFFECTS}
    if kind == "approval_requested":
        return {"run_id": rid, "wait_reason": SUSPEND_WAIT,
                "pending_op": SUSPEND_OP, "approved_paths": SUSPEND_PATHS}
    raise AssertionError(f"未知通知 kind: {kind}")


@pytest.mark.parametrize("row", ROWS, ids=[r.name for r in ROWS])
async def test_applier_disposition_table(row: Row):
    tm = await _tm("applier-table")
    applier = ResultApplier(tm)
    try:
        tid, rid = await _setup(tm, row.run_state, row.task_state)
        if row.expect == "raise":
            with pytest.raises(InvalidTransition, match="并发决策胜出"):
                await _call(applier, row.op, rid, tid)
        else:
            assert await _call(applier, row.op, rid, tid) is row.expect
        run = await tm.get_run(rid)
        task = await tm.get_task(tid)
        assert run["state"] == row.exp_run
        assert task["status"] == row.exp_task
        notifs = await tm.get_notifications(tid)
        kinds = [n["kind"] for n in notifs]
        if row.exp_kind is None:
            assert kinds == []
        else:
            assert kinds == [row.exp_kind]
            assert notifs[0]["payload"] == _expected_payload(row.exp_kind, rid)
    finally:
        await tm.close()


async def test_applier_clock_injection():
    """finished_at 取自注入时钟（ApprovalGate 超时与拒绝终局共用同一时钟，#83）。"""
    tm = await _tm("applier-clock")
    try:
        applier = ResultApplier(tm, clock=lambda: "2026-12-29T00:00:00+00:00")
        tid, rid = await _setup(tm, "running", "running")
        assert await applier.apply_failed(rid, tid, ERROR) is True
        run = await tm.get_run(rid)
        assert run["finished_at"] == "2026-12-29T00:00:00+00:00"
    finally:
        await tm.close()
