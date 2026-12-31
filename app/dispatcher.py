"""Dispatcher：后台任务调度器（ADR-0003 可配并发上限 + 同 Thread 串行化）。

纪律：
- 只依赖 app.adapters.base 抽象；真实引擎（codex/jarvis）永不直接出现在这里；
- Run 执行期间尊重 CancelledError（取消/关停即终止底层进程）；
- 状态迁移全部走 TaskManager 的状态机守卫（原子），本类只做编排。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any

from app.adapters.base import (
    HEARTBEAT_LABEL,
    EngineAdapter,
    EngineError,
    RunHooks,
    RunSuspended,
)
from app.task_manager import (
    TASK_TERMINAL_STATES,
    InvalidTransition,
    ResultApplier,
    TaskManager,
)
from app.timeutil import now_iso

logger = logging.getLogger(__name__)

# 审批策略钩子（票 03 接 Blacklist）：返回 RunSuspended 即挂起该 Run。
PolicyFn = Callable[[dict[str, Any], dict[str, Any]], Awaitable[RunSuspended | None]]


class Dispatcher:
    def __init__(
        self,
        tm: TaskManager,
        engines: dict[str, EngineAdapter],
        *,
        max_concurrent: int = 10,
        policy: PolicyFn | None = None,
        heartbeat_interval: float = 10.0,
    ) -> None:
        self._tm = tm
        self._applier = ResultApplier(tm)
        self._engines = dict(engines)
        self._max = max(1, int(max_concurrent))
        self._policy = policy
        self._execs: dict[str, asyncio.Task] = {}
        self._task_locks: dict[str, asyncio.Lock] = {}
        self._cancel_flags: set[str] = set()
        self._shutdown = False
        self._loop_task: asyncio.Task | None = None
        # #169 心跳：每 run 一个心跳任务（间隔须大于 TM 的 5 秒限频窗口，
        # 避免系统性被限频丢弃；<=0 关闭心跳）。落库限频单点在 TaskManager。
        self._heartbeat_interval = float(heartbeat_interval)
        self._heartbeats: dict[str, asyncio.Task] = {}

    # ---------- 生命周期 ----------
    @property
    def active_count(self) -> int:
        return len(self._execs)

    @property
    def shutdown(self) -> bool:
        return self._shutdown

    @property
    def engine_names(self) -> set[str]:
        """已挂载引擎名集合（公共只读视图，#94）：secretary 等调用方
        依此判引擎可用性，不再私入 _engines；返回副本，外部改动不伤内部。"""
        return set(self._engines)

    def start(self) -> None:
        """必须跑在运行中的事件循环内（FastAPI lifespan 调起）。幂等。"""
        if self._loop_task is None or self._loop_task.done():
            self._loop_task = asyncio.get_running_loop().create_task(self._loop())

    async def stop(self) -> None:
        """关停：取消 pump 与所有在飞 Run（CancelledError → interrupted/cancelled 落库）。"""
        self._shutdown = True
        if self._loop_task is not None:
            self._loop_task.cancel()
            with suppress(Exception, asyncio.CancelledError):
                await self._loop_task
            self._loop_task = None
        for t in list(self._execs.values()):
            t.cancel()
        with suppress(Exception):
            await asyncio.gather(*self._execs.values(), return_exceptions=True)
        self._execs.clear()

    async def _loop(self) -> None:
        while not self._shutdown:
            try:
                await self._pump()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("dispatcher pump error")
            await asyncio.sleep(0.2)

    async def _pump(self) -> None:
        exclude = await self._tm.active_task_ids()
        while len(self._execs) < self._max:
            run = await self._tm.next_queued_run(exclude)
            if run is None:
                break
            task = await self._tm.get_task(run["task_id"])
            if task is None:
                await self._tm.transition_run(run["run_id"], "cancelled", error="task missing")
                continue
            if task["status"] in TASK_TERMINAL_STATES:
                await self._tm.transition_run(
                    run["run_id"], "cancelled", error="task already terminal"
                )
                continue
            exclude.add(task["task_id"])  # 同 Thread 串行：本批不再取该任务的下一个 queued Run
            self._execs[run["run_id"]] = asyncio.get_running_loop().create_task(
                self._drive(run["run_id"])
            )

    def _lock_for(self, task_id: str) -> asyncio.Lock:
        if task_id not in self._task_locks:
            self._task_locks[task_id] = asyncio.Lock()
        return self._task_locks[task_id]

    # ---------- 单次驱动（首次执行 / 恢复执行） ----------
    async def _drive(self, run_id: str, resume_note: str | None = None) -> None:
        run: dict[str, Any] | None = None
        task: dict[str, Any] | None = None
        try:
            run = await self._tm.get_run(run_id)
            if run is None:
                raise KeyError(run_id)
            task = await self._tm.get_task(run["task_id"])
            if task is None:
                await self._tm.transition_run(run_id, "cancelled", error="task missing")
                return
            if task["status"] in TASK_TERMINAL_STATES:
                await self._tm.transition_run(run_id, "cancelled", error="task already terminal")
                return
            if self._policy is not None:
                verdict = await self._policy(task, run)
                if verdict is not None:
                    await self._suspend(run, task, verdict)
                    return
            async with self._lock_for(task["task_id"]):
                await self._execute_in_lock(run, task, resume_note)
        except asyncio.CancelledError:
            if run is not None and task is not None:
                await self._on_cancel(run, task)
        finally:
            # #169：无论终态/挂起/取消，心跳任务随驱动结束（先停心跳再收尾，
            # 终态后不再有心跳写入）
            self._stop_heartbeat(run_id)
            self._execs.pop(run_id, None)

    async def _execute_in_lock(
        self, run: dict[str, Any], task: dict[str, Any], resume_note: str | None
    ) -> None:
        try:
            await self._do_execute(run, task, resume_note)
        except asyncio.CancelledError:
            await self._on_cancel(run, task)

    async def _do_execute(  # noqa: C901  #83 收拢三件套后仍 13>10（引擎多路异常处置聚合）；拆分归后续单
        self, run: dict[str, Any], task: dict[str, Any], resume_note: str | None
    ) -> None:
        engine = self._engines.get(task["engine"])
        if engine is None:
            await self._fail(run, task, f"engine unavailable: {task['engine']}")
            return
        thread = task.get("engine_thread_id")
        hooks = RunHooks(task, run, self)
        try:
            if thread is None:
                bound = await engine.ensure_thread(task, run, hooks)
                if bound:
                    await self._tm.set_task_thread(task["task_id"], bound)
                    thread = bound
        except EngineError as exc:
            await self._fail(run, task, f"ensure_thread failed: {exc}")
            return
        except asyncio.CancelledError:
            await self._on_cancel(run, task)
            return
        except Exception as exc:  # noqa: BLE001
            await self._fail(run, task, f"engine crash: {exc}")
            return
        # resume 路径（resume_run）已把 run/task 预置为 running：状态机无自环可跳，须守卫
        if task["status"] != "running" and not await self._tm.transition_task(task["task_id"], "running"):
            await self._tm.transition_run(run["run_id"], "cancelled", error="task no longer active")
            return
        if run["state"] != "running":
            # #169：started 每 run 恰一条——redrive 重驱动 interrupted run 时
            # started_at 已有值（崩溃前已报过），不再重复；仅首次启动上报
            first_start = not run.get("started_at")
            await self._tm.transition_run(run["run_id"], "running", started_at=now_iso())
            if first_start:
                # #169：run 开始上报单点（resume/redrive 预迁移路径的 started
                # 由 resume_run 按同一 first_start 判据补报，不重复）
                await self._report_activity(
                    task["task_id"], run["run_id"], "started", "开始执行")
        # 心跳启动幂等（_heartbeats 字典去重）：resume/redrive 重新驱动时恢复心跳；
        # 心跳停止统一在 _drive finally（终态后不再有心跳写入）
        self._start_heartbeat(run["run_id"], task["task_id"])
        try:
            result = await engine.execute(task, run, thread, hooks, resume_note=resume_note)
        except RunSuspended as s:
            await self._suspend(run, task, s)
            return
        except EngineError as exc:
            await self._fail(run, task, str(exc))
            return
        except asyncio.CancelledError:
            await self._on_cancel(run, task)
            return
        except Exception as exc:  # noqa: BLE001
            await self._fail(run, task, f"engine crash: {exc}")
            return
        await self._finish(run, task, result)

    # ---------- 终局处理（#83：三件套处置收拢至 ResultApplier，本处只余编排） ----------
    async def _finish(
        self, run: dict[str, Any], task: dict[str, Any], result: str
    ) -> None:
        await self._applier.apply_completed(run["run_id"], task["task_id"], result)
        await self._report_activity(
            task["task_id"], run["run_id"], "finished", "执行完成")

    async def _fail(
        self, run: dict[str, Any], task: dict[str, Any], error: str
    ) -> None:
        logger.warning("run %s failed: %s", run["run_id"], error)
        await self._applier.apply_failed(run["run_id"], task["task_id"], error)
        await self._report_activity(
            task["task_id"], run["run_id"], "failed", "执行失败", str(error))

    async def _suspend(
        self, run: dict[str, Any], task: dict[str, Any], s: RunSuspended
    ) -> None:
        await self._applier.apply_suspended(
            run["run_id"],
            task["task_id"],
            wait_reason=s.wait_reason,
            pending_op=s.pending_op,
            approved_paths=s.approved_paths,
        )
        await self._report_activity(
            task["task_id"], run["run_id"], "waiting", "等待审批",
            str(s.wait_reason))

    async def _on_cancel(self, run: dict[str, Any], task: dict[str, Any]) -> None:
        if run["run_id"] in self._cancel_flags:
            self._cancel_flags.discard(run["run_id"])
            await self._applier.apply_cancelled(
                run["run_id"], task["task_id"], error="cancelled by user"
            )
            await self._report_activity(
                task["task_id"], run["run_id"], "cancelled", "已取消")
        else:
            await self._applier.apply_interrupted(
                run["run_id"], task["task_id"], error="service stopped"
            )
            await self._report_activity(
                task["task_id"], run["run_id"], "interrupted", "已中断（服务停止）")

    # ---------- 用户 API（被 main.py 路由调用） ----------
    async def cancel_task(self, task_id: str) -> list[dict[str, Any]]:
        """取消整个任务（ADR-0006 只取消，不留半状态）；返回各 Run 结局台账。"""
        task = await self._tm.get_task(task_id)
        if task is None:
            raise KeyError(task_id)
        if task["status"] in TASK_TERMINAL_STATES:
            raise InvalidTransition(f"任务 {task_id} 已终态 {task['status']}，不可取消")
        for run in task["runs"]:
            rid = run["run_id"]
            if run["state"] == "running":
                self._cancel_flags.add(rid)
                drive = self._execs.get(rid)
                if drive is not None:
                    drive.cancel()
                    with suppress(Exception, asyncio.CancelledError):
                        await drive
            elif run["state"] in ("queued", "waiting-approval"):
                # #83：未执行 Run 的取消终局同走应用器（task 迁移随之落地；
                # 末尾 transition_task 仅作全 interrupted 等边角的安全网）
                await self._applier.apply_cancelled(
                    rid, task_id, error="cancelled by user"
                )
                # #169：未经 _drive 的 Run 在此上报取消（running Run 经
                # drive.cancel() → _on_cancel 上报，不重复）
                await self._report_activity(
                    task_id, rid, "cancelled", "已取消")
        with suppress(InvalidTransition):
            await self._tm.transition_task(task_id, "cancelled")
        task = await self._tm.get_task(task_id)
        assert task is not None
        ledger = [
            {"run_id": r["run_id"], "attempt": r["attempt"], "state": r["state"],
             "side_effects": r["side_effects"]}
            for r in task["runs"]
        ]
        await self._tm.add_notification(task_id, "task_cancelled", {"ledger": ledger})
        return ledger

    async def resume_run(self, run_id: str, resume_note: str | None = None) -> None:
        """审批恢复（票 03 决策 API 调用）：waiting-approval 的 Run 继续执行。"""
        run = await self._tm.get_run(run_id)
        if run is None:
            raise KeyError(run_id)
        if run["state"] != "waiting-approval":
            raise InvalidTransition(f"Run {run_id} 状态 {run['state']}，不可恢复")
        while not self._shutdown and len(self._execs) >= self._max:
            await asyncio.sleep(0.2)
        if self._shutdown:
            raise RuntimeError("dispatcher 已关停")
        # #169：政策挂起发生在 run 启动前（policy 在 _drive 前置检查，run 从未
        # 迁移 running）——恢复时按 first_start 判据补报 started（每 run 恰一条，
        # 与 _do_execute 的 started 单点判据一致：started_at 为空 = 从未启动）
        first_start = not run.get("started_at")
        await self._tm.transition_run(run_id, "running", started_at=now_iso())
        await self._tm.transition_task(run["task_id"], "running")
        if first_start:
            await self._report_activity(
                run["task_id"], run_id, "started", "开始执行")
        await self._report_activity(
            run["task_id"], run_id, "resumed", "恢复执行", "审批恢复")
        self._execs[run_id] = asyncio.get_running_loop().create_task(
            self._drive(run_id, resume_note)
        )

    async def redrive(self, run_id: str, resume_note: str | None = None) -> None:
        """重启核对恢复（票 04）：直接驱动 running/interrupted 的 Run，不预迁移。

        _drive 重读新行，_do_execute 的状态机守卫完成 interrupted→running 迁移
        （票 04 过渡表新增合法边）；若 Run 已为 running（kill -9 残留）则跳过。
        容量等待同 resume_run；关停后拒绝驱动。
        """
        while not self._shutdown and len(self._execs) >= self._max:
            await asyncio.sleep(0.2)
        if self._shutdown:
            raise RuntimeError("dispatcher 已关停")
        # #169：恢复上报（run 缺失则跳过——_drive 自会按 task missing 收尾）
        run_row = await self._tm.get_run(run_id)
        if run_row is not None:
            await self._report_activity(
                run_row["task_id"], run_id, "resumed", "恢复执行", "重启核对恢复")
        self._execs[run_id] = asyncio.get_running_loop().create_task(
            self._drive(run_id, resume_note)
        )

    # ---------- RunHooks 实现（适配器回调） ----------
    async def thread_bound(self, task_id: str, thread_id: str) -> None:
        task = await self._tm.get_task(task_id)
        if task is None or task.get("engine_thread_id") == thread_id:
            return
        await self._tm.set_task_thread(task_id, thread_id)

    async def record_side_effect(
        self, run_id: str, kind: str, detail: str, path: str | None = None
    ) -> None:
        effect: dict[str, Any] = {"kind": kind, "detail": detail}
        if path is not None:
            effect["path"] = path
        await self._tm.append_side_effect(run_id, effect)

    # ---------- 活动上报 / 心跳（#169：可观测性，失败不拖垮任务） ----------
    async def record_activity(
        self, task_id: str, run_id: str, kind: str, label: str,
        detail: str | None = None,
    ) -> None:
        """RunHooks.activity 的落点（公开：钩子经此写 task_activity）。

        fail-soft：写库失败只记日志，不外抛、不重试（不许无限重试写库；
        RunHooks.activity 另有一层兜底）。
        """
        await self._report_activity(task_id, run_id, kind, label, detail)

    async def _report_activity(
        self, task_id: str, run_id: str, kind: str, label: str,
        detail: str | None = None,
    ) -> None:
        """生命周期/活动上报单点（fail-soft）：失败记日志，绝不打断编排。"""
        if not task_id or not run_id:
            return
        try:
            await self._tm.append_activity(task_id, run_id, kind, label, detail)
        except Exception as exc:  # noqa: BLE001
            logger.warning("活动上报失败（task=%s run=%s kind=%s，忽略）：%s",
                           task_id, run_id, kind, exc)

    def _start_heartbeat(self, run_id: str, task_id: str) -> None:
        """run 进入 running 即启动心跳任务（间隔缺省 10s > TM 5s 限频窗口；
        <=0 关闭）。心跳 label 固定诚实文案，不伪造动作。"""
        if self._heartbeat_interval <= 0 or run_id in self._heartbeats:
            return

        async def _beat() -> None:
            while True:
                await asyncio.sleep(self._heartbeat_interval)
                await self._report_activity(
                    task_id, run_id, "heartbeat", HEARTBEAT_LABEL)

        self._heartbeats[run_id] = asyncio.get_running_loop().create_task(_beat())

    def _stop_heartbeat(self, run_id: str) -> None:
        """终态/挂起/取消/驱动结束统一停心跳（终态后不再有心跳写入）。"""
        task = self._heartbeats.pop(run_id, None)
        if task is not None and not task.done():
            task.cancel()
