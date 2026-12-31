"""测试替身引擎（票 01 纪律：不 import 任何真实引擎模块——只依赖 adapters.base）。"""
from __future__ import annotations

import asyncio
import os
from typing import Any

from app.adapters.base import (
    EngineAdapter,
    EngineCapabilities,
    EngineError,
    RunSuspended,
)


class FakeEngine(EngineAdapter):
    """假引擎：确定性延迟 + 可注入行为（失败/挂起/核对），驱动状态机验收。"""

    name = "fake"

    def __init__(
        self,
        *,
        delay: float = 0.0,
        fail: bool = False,
        suspend: bool = False,
        suspend_times: int = 0,
        reconcile_safe: bool = False,
        reconcile_result: str | None = None,
    ) -> None:
        self._delay = delay
        self._fail = fail
        self._suspend = suspend
        # 前 suspend_times 次 execute 挂起（批准后恢复才放行的有状态行为）；
        # 0 = 不挂起；suspend=True 保持旧行为（始终挂起）
        self._suspend_times = suspend_times
        self._suspended = 0
        self._reconcile_safe = reconcile_safe
        self._reconcile_result = reconcile_result
        self.executed: list[tuple[str, str]] = []
        self.in_flight = 0
        self.high_water = 0
        self._lock = asyncio.Lock()

    def capabilities(self) -> EngineCapabilities:
        """#169：FakeEngine 声明支持动作上报——execute 在真实执行点发出
        确定性 tool/test 动作（非定时器伪造；挂起/失败路径不执行不上报）。"""
        return {"agent_discovery": False,
                "direct_profile_invocation": False,
                "action_reporting": True}

    async def ensure_thread(self, task: dict[str, Any], run: dict[str, Any], hooks) -> str | None:
        thread = task.get("engine_thread_id") or f"thread-{task['task_id']}"
        await hooks.thread_bound(thread)
        return thread

    async def execute(self, task, run, thread, hooks, *, resume_note=None) -> str:
        if self._suspend or self._suspended < self._suspend_times:
            if self._suspend_times:
                self._suspended += 1
            raise RunSuspended(
                {"kind": "write", "path": r"C:\secret", "detail": "fake-blacklist"},
                "fake-blacklist",
            )
        if self._fail:
            raise EngineError("fake engine boom")
        # #169 验收动作链：执行开始报 tool、结束报 test（hasattr 守卫兼容
        # 无 activity 方法的最小 hooks 测试替身）
        if hasattr(hooks, "activity"):
            await hooks.activity("tool", "fake tool call")
        async with self._lock:
            self.in_flight += 1
            self.high_water = max(self.high_water, self.in_flight)
        try:
            if self._delay:
                await asyncio.sleep(self._delay)
            self.executed.append((task["task_id"], run["run_id"]))
        finally:
            async with self._lock:
                self.in_flight -= 1
        if hasattr(hooks, "activity"):
            await hooks.activity("test", "fake test run")
        return f"fake result [{task['task_id']} attempt={run['attempt']} note={resume_note} thread={thread}"

    async def reconcile_running(self, task, run, thread) -> dict[str, Any]:
        if self._reconcile_result is not None:
            return {"safe": self._reconcile_safe, "result": self._reconcile_result,
                    "detail": "fake-reconcile-known"}
        return {"safe": self._reconcile_safe, "result": None, "detail": "fake-reconcile"}

def make_fake_cli(base_dir: str, version: str = "0.178.0") -> str:
    """创建 fake codex CLI 可执行文件（#22 钉选校验测试支持），返回其路径。

    跨平台：Windows → .cmd shim（python "<py>" %*）；Unix → .sh（python3 shebang + chmod 755）。
    输出仿 codex-cli（含 stderr WARNING 噪声行），供 app.cli_validator 版本正则解析。
    """
    os.makedirs(base_dir, exist_ok=True)
    py = os.path.join(base_dir, "fake_cli.py")
    with open(py, "w", encoding="utf-8") as f:
        f.write("import sys\n")
        f.write("print('WARNING: some noise line', file=sys.stderr)\n")
        f.write(f"print('codex-cli {version}')\n")
        f.write("sys.exit(0)\n")
    if os.name == "nt":
        shim = os.path.join(base_dir, "fake_cli.cmd")
        with open(shim, "w", encoding="utf-8") as f:
            f.write(f'python "{py}" %*\n')
        return shim
    shim = os.path.join(base_dir, "fake_cli.sh")
    with open(shim, "w", encoding="utf-8") as f:
        f.write("#!/usr/bin/env python3\n")
        f.write(f"print('codex-cli {version}')\n")
    os.chmod(shim, 0o755)
    return shim
