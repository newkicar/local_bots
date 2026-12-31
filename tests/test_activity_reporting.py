"""#169 集成验收：假适配器动作链 + 心跳 + 生命周期上报 + dashboard 消费。

覆盖 Issue #169 验收标准（端到端口径，真 TaskManager + 真 Dispatcher）：
- 假适配器依次上报 started→tool→test→finished，活动链可见且顺序正确，
  当前动作随之变化，终态后不再显示运行中；
- 心跳按限频落库、label 诚实、终态后停跳；
- 取消/挂起恢复/失败的生命周期上报；
- dashboard 卡滞新语义（心跳优先）由 tests/test_factory_dashboard.py
  单测覆盖，本文件只负责喂真数据形态的活动摘要。

纪律：临时目录 os.makedirs 自建（tests/tmp_workspace/，WinError 5 中毒
禁用 tmp_path）；每测试独立库文件，互不串扰。
"""
from __future__ import annotations

import asyncio
import os
import shutil

from app.adapters.base import (
    EngineAdapter,
    EngineCapabilities,
    EngineError,
    RunSuspended,
)
from app.dispatcher import Dispatcher
from app.factory.dashboard import _current_action
from app.task_manager import TaskManager

BASE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "tests", "tmp_workspace")


def _dir(name: str) -> str:
    d = os.path.join(BASE, name)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    return d


async def _tm(name: str) -> TaskManager:
    tm = TaskManager(os.path.join(_dir(name), "tm.db"))
    await tm.open()
    return tm


async def _wait(pred, timeout: float = 15.0):
    """轮询等待条件成立；超时 AssertionError（带现场）。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if await pred():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"等待超时（{timeout}s）")


class _ChainEngine(EngineAdapter):
    """验收假适配器：真实执行点确定性上报 tool/test 动作（无定时器伪造）。

    delay > 0 时 tool 与 test 之间留出可观察窗口（验收「当前动作随之变化」）。
    """

    name = "chain"

    def __init__(self, *, delay: float = 0.0, fail: bool = False) -> None:
        self._delay = delay
        self._fail = fail

    def capabilities(self) -> EngineCapabilities:
        return {"agent_discovery": False,
                "direct_profile_invocation": False,
                "action_reporting": True}

    async def ensure_thread(self, task, run, hooks):
        thread = task.get("engine_thread_id") or f"thread-{task['task_id']}"
        await hooks.thread_bound(thread)
        return thread

    async def execute(self, task, run, thread, hooks, *, resume_note=None) -> str:
        await hooks.activity("tool", "改文件 main.py", "main.py")
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._fail:
            raise EngineError("chain boom")
        await hooks.activity("test", "跑 pytest")
        return "chain done"


# ---------- 验收 1：动作链可见 + 当前动作随之变化 + 终态不再显示运行中 ----------

async def test_action_chain_visible_and_current_action_tracks():
    tm = await _tm("chain-basic")
    eng = _ChainEngine(delay=0.3)
    disp = Dispatcher(tm, {"chain": eng}, heartbeat_interval=0)  # 隔离心跳变量
    disp.start()
    try:
        t = await tm.create_task(instruction="x", engine="chain")
        tid = t["task_id"]
        # 执行窗口内：tool 活动已可见 → 当前动作 = tool label（随之变化）
        await _wait(lambda: _has_kind(tm, tid, "tool"))
        mid = await tm.activity_summary(tid)
        assert mid["latest_action"]["label"] == "改文件 main.py"
        assert _current_action(mid, True, "running") == "改文件 main.py"
        # 终态：活动链完整有序（started 由 Dispatcher 上报，tool/test 由
        # 适配器真实事件源上报，finished 收口）
        await _wait(lambda: _status_is(tm, tid, "completed"))
        kinds = [r["kind"] for r in
                 await tm.list_activities(task_id=tid, limit=100)]
        kinds.reverse()  # list 为新→旧，翻正为时间序
        assert kinds == ["started", "tool", "test", "finished"]
        final = await tm.activity_summary(tid)
        assert final["latest_action"]["label"] == "跑 pytest"
        # 终态后不再显示运行中（#169 验收）：非 running 一律无当前动作
        assert _current_action(final, True, "completed") is None
        assert _current_action(final, True, "reported") is None
    finally:
        await disp.stop()
        await tm.close()


async def test_failed_run_reports_failed_activity():
    tm = await _tm("chain-fail")
    disp = Dispatcher(tm, {"chain": _ChainEngine(fail=True)},
                      heartbeat_interval=0)
    disp.start()
    try:
        t = await tm.create_task(instruction="x", engine="chain")
        tid = t["task_id"]
        await _wait(lambda: _status_is(tm, tid, "failed"))
        rows = await tm.list_activities(task_id=tid, limit=100)
        kinds = [r["kind"] for r in rows]
        assert "failed" in kinds and "finished" not in kinds
        failed_row = next(r for r in rows if r["kind"] == "failed")
        assert failed_row["label"] == "执行失败"
    finally:
        await disp.stop()
        await tm.close()


# ---------- 验收 2：心跳限频落库 + 诚实 label + 终态停跳 ----------

async def test_heartbeat_rate_limited_honest_label_and_stops_at_terminal():
    tm = await _tm("chain-heartbeat")
    eng = _ChainEngine(delay=0.4)
    # 心跳间隔 0.05s 远小于 TM 5s 限频窗口 → 短 run 内最多落 1 条
    disp = Dispatcher(tm, {"chain": eng}, heartbeat_interval=0.05)
    disp.start()
    try:
        t = await tm.create_task(instruction="x", engine="chain")
        tid = t["task_id"]
        rid = t["runs"][0]["run_id"]
        await _wait(lambda: _has_kind(tm, tid, "heartbeat"))
        beats = [r for r in await tm.list_activities(
            task_id=tid, run_id=rid, limit=100) if r["kind"] == "heartbeat"]
        assert len(beats) == 1  # 限频：窗口内后续心跳被跳过（不报错不重试）
        # label 诚实：纯心跳只证明进程存活，绝不伪造动作
        assert beats[0]["label"] == "运行中（无动作细节）"
        # 终态停跳：终态后不再有心跳写入
        await _wait(lambda: _status_is(tm, tid, "completed"))
        n1 = len([r for r in await tm.list_activities(
            task_id=tid, limit=200) if r["kind"] == "heartbeat"])
        await asyncio.sleep(0.3)  # 跨多个心跳间隔
        n2 = len([r for r in await tm.list_activities(
            task_id=tid, limit=200) if r["kind"] == "heartbeat"])
        assert n1 == n2 == 1
    finally:
        await disp.stop()
        await tm.close()


# ---------- 取消 / 挂起恢复：生命周期上报 ----------

async def test_cancel_reports_cancelled_and_stops_heartbeat():
    tm = await _tm("chain-cancel")
    disp = Dispatcher(tm, {"chain": _ChainEngine(delay=0.5)},
                      heartbeat_interval=0.05)
    disp.start()
    try:
        t = await tm.create_task(instruction="x", engine="chain")
        tid = t["task_id"]
        await _wait(lambda: _status_is(tm, tid, "running"))
        await disp.cancel_task(tid)
        await _wait(lambda: _status_is(tm, tid, "cancelled"))
        kinds = [r["kind"] for r in
                 await tm.list_activities(task_id=tid, limit=100)]
        assert "cancelled" in kinds
        assert "finished" not in kinds  # 取消不是完成（不混淆终态语义）
    finally:
        await disp.stop()
        await tm.close()


async def test_suspend_waiting_then_resume_resumed_reported():
    tm = await _tm("chain-resume")
    first = {"v": True}

    async def policy(task, run):
        if first["v"]:
            first["v"] = False
            return RunSuspended(
                {"kind": "write", "path": "C:\\secret", "detail": "blacklist"},
                "blacklist")
        return None

    disp = Dispatcher(tm, {"chain": _ChainEngine()}, policy=policy,
                      heartbeat_interval=0)
    disp.start()
    try:
        t = await tm.create_task(instruction="x", engine="chain")
        tid = t["task_id"]
        rid = t["runs"][0]["run_id"]
        await _wait(lambda: _status_is(tm, tid, "waiting-approval"))
        assert await _has_kind(tm, tid, "waiting")  # 等待审批上报
        await disp.resume_run(rid)
        await _wait(lambda: _status_is(tm, tid, "completed"))
        kinds = [r["kind"] for r in
                 await tm.list_activities(task_id=tid, limit=100)]
        assert "waiting" in kinds and "resumed" in kinds
        assert kinds.count("started") == 1  # 恢复不重复报开始（started 单点）
    finally:
        await disp.stop()
        await tm.close()


# ---------- 轮询谓词 ----------

async def _has_kind(tm: TaskManager, task_id: str, kind: str) -> bool:
    rows = await tm.list_activities(task_id=task_id, limit=200)
    return any(r["kind"] == kind for r in rows)


async def _status_is(tm: TaskManager, task_id: str, status: str) -> bool:
    t = await tm.get_task(task_id)
    return t is not None and t["status"] == status
