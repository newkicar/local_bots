"""opencode CLI 子进程适配器（#49：opencode run headless 非交互执行，照 CodexAdapter 范式）。

纪律（AGENTS.md）：
- 引擎唯一接口 = 本适配器；Dispatcher 永不直接起 opencode；
- 取消 = 终止子进程树（Windows 下 taskkill /T 兜底，仅默认 spawn 路径）；
- 重启核对永远"不确定"：子进程无法跨服务存活 → 不盲目重试（转 waiting-approval）；
- 默认保守：无任务写授权时不带 --auto（opencode CLI 对 permission.asked 自动拒绝，
  写操作被拒 = 只读基线）；仅 writes_authorized（或已批准 pending_op）才加 --auto；
- 永不 os.chdir；workspace 显式作子进程 cwd。

CLI 契约（本机实测 v2.6.7：opencode --help / opencode run --help，
对照上游 packages/opencode/src/cli/cmd/run.ts）：
- 调用形态 `opencode run --format json [--session <id>] [--auto]`；prompt 经 stdin
  注入（不带位置参数——run.ts resolveRunInput 支持管道输入；规避命令行长度限制
  与含空格参数的引号包裹行为）；
- --format json 为 NDJSON（每行一个 JSON 对象 {type, timestamp, sessionID, part?}）：
  step_start / text（part.text=回复文本段）/ tool_use（part.tool + part.state）/
  step_finish / error（error.name + error.data.message，无 part 字段）；
  非 JSON 行（权限告警等诊断输出）跳过；
- session/thread 映射：新任务不带 --session，会话由 opencode 后台服务创建
  （ses_ 前缀 id），首个事件即带 sessionID → hooks.thread_bound 立即上报
  （Task/Thread/Run 三层分离：engine_thread_id 创建后立即写库）；
  resume（followup）带 --session <engine_thread_id> 续同一会话；
- 权限基线：不带 --auto 时 CLI 对 permission.asked 一律自动拒绝；带 --auto 时
  未被显式拒绝的权限自动批准一次（--auto 是 opencode 唯一权限开关，粒度粗于
  codex 沙箱分级，见 PR 说明）；
- 注意：opencode run 默认连接用户共享后台服务（opencode 自管理 daemon）；
  kill tree 只终止 run 客户端进程树，不停共享服务（非本任务孤儿，是用户常驻进程）。

线程存储：opencode 会话数据由后台服务按项目目录持久化；本适配器不管理其存储，
只上报/复用 session id（与 codex 的任务级 CODEX_HOME 物化不同，无需物化）。

_PopenBridge/_PopenPipe/_PopenStdin/_kill_tree 与 codex.py 同构（Windows proactor
下 asyncio.create_subprocess_exec 报 WinError 5 的线程池 + 同步 Popen 规避）；
保持本模块自包含（并行开发隔离），共享模块抽取留待后续重构。
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any

from app.adapters.base import EngineAdapter, EngineError, RunHooks

# 鸭子类型 spawn（同 codex.py SpawnFn 形态）：spawn(cmd, cwd, env) -> async proc
# （proc：stdout.read(n) 分块读 / stderr.read() / stdin.write()+drain()+close() /
#  wait() / kill() / pid）；测试注入 fake，不碰真进程
SpawnFn = Callable[[list[str], str, dict[str, str] | None], Awaitable[Any]]


def _tool_path(tool_input: Any) -> str | None:
    """工具入参中的文件路径（write/edit/read 的 filePath 等）→ 副作用台账 path。"""
    if not isinstance(tool_input, dict):
        return None
    for key in ("filePath", "path", "file_path"):
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            return value
    return None


class _PopenPipe:
    """单根 Popen 管道：阻塞 read 经线程池执行（同 codex.py）。

    os.read 有数据即返回（短读，至多 n 字节），与 asyncio StreamReader 分块语义
    一致；read(-1) 读到 EOF 为止。
    """

    def __init__(self, raw: Any) -> None:
        self._fd = raw.fileno()

    async def read(self, n: int = -1) -> bytes:
        return await asyncio.get_running_loop().run_in_executor(None, self._read_sync, n)

    def _read_sync(self, n: int) -> bytes:
        if n < 0:
            chunks: list[bytes] = []
            while True:
                chunk = os.read(self._fd, 65536)
                if not chunk:
                    break
                chunks.append(chunk)
            return b"".join(chunks)
        return os.read(self._fd, n)


class _PopenStdin:
    """Popen stdin：write 同步阻塞、drain 空操作、close 同步（同 codex.py）。"""

    def __init__(self, raw: Any) -> None:
        self._raw = raw

    def write(self, data: bytes) -> None:
        self._raw.write(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self._raw.close()


class _PopenBridge:
    """同步 subprocess.Popen 的异步进程面（OpenCodeAdapter.execute() 使用）。

    背景同 codex.py：Python 3.14 Windows proactor 下
    asyncio.create_subprocess_exec 报 WinError 5，改线程池 + 同步 Popen。
    只覆盖适配器实际用到的接口：stdout 分块 read、stderr read、wait、kill、pid、
    stdin write/drain/close；注入的 spawner（测试）不走本桥。
    """

    def __init__(self, proc: subprocess.Popen) -> None:
        self._proc = proc
        self.stdin = _PopenStdin(proc.stdin) if proc.stdin is not None else None
        self.stdout = _PopenPipe(proc.stdout) if proc.stdout is not None else None
        self.stderr = _PopenPipe(proc.stderr) if proc.stderr is not None else None
        self.pid = proc.pid

    @property
    def returncode(self) -> int | None:
        return self._proc.returncode

    def kill(self) -> None:
        self._proc.kill()

    async def wait(self) -> int:
        rc = await asyncio.get_running_loop().run_in_executor(None, self._proc.wait)
        return rc if rc is not None else 0


class _EventCollector:
    """`--format json` NDJSON 事件流收集器（每行一个 JSON 对象）。

    - 首个带 sessionID 的事件 → hooks.thread_bound 立即上报（会话由 CLI/后台
      服务创建，engine_thread_id 建后即写库）；
    - text 事件 → part.text 按序拼接为最终回复；
    - tool_use 事件 → hooks.side_effect 副作用台账（kind=工具名，path=入参文件路径）；
    - error 事件 → turn_fail（error.data.message 优先）；
    - 非 JSON 行（权限告警 / 诊断输出）跳过。
    """

    def __init__(self, hooks: RunHooks) -> None:
        self._hooks = hooks
        self.final_parts: list[str] = []
        self.turn_fail: str | None = None
        self._bound = False

    async def feed(self, raw: bytes) -> None:
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            return
        try:
            event = json.loads(text)
        except json.JSONDecodeError:
            return  # 非 JSON 行（诊断输出）跳过
        await self._bind_thread(event)
        etype = event.get("type")
        if etype == "text":
            self._collect_text(event)
        elif etype == "tool_use":
            await self._ledger_tool(event)
        elif etype == "error":
            self._capture_error(event, text)

    async def _bind_thread(self, event: dict[str, Any]) -> None:
        if self._bound:
            return
        sid = event.get("sessionID")
        if sid:
            self._bound = True
            await self._hooks.thread_bound(str(sid))

    def _collect_text(self, event: dict[str, Any]) -> None:
        part = event.get("part") or {}
        body = (part.get("text") or "").strip()
        if body:
            self.final_parts.append(body)

    async def _ledger_tool(self, event: dict[str, Any]) -> None:
        part = event.get("part") or {}
        state = part.get("state") or {}
        await self._hooks.side_effect(
            str(part.get("tool") or "tool"),
            json.dumps({"status": state.get("status"),
                        "input": state.get("input"),
                        "output": state.get("output")},
                       ensure_ascii=False)[:500],
            _tool_path(state.get("input")),
        )

    def _capture_error(self, event: dict[str, Any], raw: str) -> None:
        err = event.get("error") or {}
        data = err.get("data") or {}
        self.turn_fail = str(data.get("message") or err.get("name") or raw[:300])


class OpenCodeAdapter(EngineAdapter):
    """opencode run 子进程（--format json 事件流；resume 复用 session；stdin 注入 prompt）。"""

    name = "opencode"

    def __init__(self, cli: str = "opencode", *, spawn: SpawnFn | None = None) -> None:
        self._cli = cli
        self._spawn = spawn  # 注入后跳过 shutil.which 检查（可测试）

    def capabilities(self) -> dict[str, Any]:
        """能力面如实上报（#49）：opencode run 有 --agent <name>（具名 agent），
        但本适配器能力面仍只报 default：

        - agent_discovery=False：CLI 无 agent/profile 发现入口（无 list 类子命令；
          agent 定义在配置文件，无已验证的发现来源，不发明读取路径）；
        - direct_profile_invocation=False：上游 run.ts 对不存在的具名 agent 静默
          回退 default agent（违反"绝不静默回退"纪律），且无发现面可预校验
          profile 存在性；非默认 profile 显式 EngineError；
        - 后续若 discovery 框架落地并可显式校验，可解锁 --agent 直通；
        - thread_resume=True（#50）：resume 带 --session <engine_thread_id>
          续同一 opencode 会话（session id 建后即写库）。
        """
        return {
            "agent_discovery": False,
            "direct_profile_invocation": False,
            "thread_resume": True,
            "non_default_profile_policy": "explicit_failure",
        }

    @staticmethod
    def _check_profile(task: dict[str, Any]) -> None:
        """显式请求非默认 profile → 显式 EngineError（绝不静默回退 default agent）。

        旧路径（engine_profile_id 为 None / "default"）行为不变。
        """
        pid = task.get("engine_profile_id")
        if pid and pid != "default":
            raise EngineError(
                f"opencode 不支持非默认 profile {pid!r}"
                "（能力面 direct_profile_invocation=False）：显式拒绝执行，"
                "不静默回退 default agent"
            )

    # ---------- EngineAdapter ----------
    async def ensure_thread(self, task: dict[str, Any], run: dict[str, Any],
                            hooks: RunHooks) -> str | None:
        """opencode 的 session id 由后台服务在执行时创建（首个 JSON 事件带
        sessionID）；已有绑定则沿用；新任务返回 None，执行中经 hooks.thread_bound
        上报（创建后立即写库）。"""
        return task.get("engine_thread_id")

    async def execute(self, task: dict[str, Any], run: dict[str, Any], thread: str | None,
                      hooks: RunHooks, *, resume_note: str | None = None) -> str:
        self._check_profile(task)
        ws = self._workspace(task)
        cmd = self._build_cmd(thread, task, run)
        prompt = self._prompt(task, resume_note)
        proc = None
        try:
            proc = await self._start(cmd, ws)
            self._write_stdin_sync(proc, prompt)
            await self._drain_stdin(proc)
            collector = _EventCollector(hooks)
            await self._pump_stdout(proc, collector)
            rc = await proc.wait()
            err_tail = (await self._read_stderr(proc))[-500:].strip()
            return self._final_result(collector, rc, err_tail)
        except asyncio.CancelledError:
            # 取消/关停：终止子进程树后原样抛出（Dispatcher 落 cancelled/interrupted）
            self._kill_tree(proc, injected=self._spawn is not None)
            raise
        except BaseException:
            # 其他崩溃路径（EngineError / 解析异常等）：同样终止子进程树，防孤儿 CLI 残留
            self._kill_tree(proc, injected=self._spawn is not None)
            raise

    async def reconcile_running(self, task: dict[str, Any], run: dict[str, Any],
                                thread: str | None) -> dict[str, Any]:
        return {
            "safe": False,
            "result": None,
            "detail": "opencode run 子进程无法跨服务重启存活，最终状态未知；"
                      "需人工核实（不盲目重试）",
        }

    # ---------- 内部 ----------
    @staticmethod
    def _workspace(task: dict[str, Any]) -> str:
        """任务 workspace 校验 + 绝对化（子进程 cwd 显式传参，永不 os.chdir）。"""
        ws = task.get("workspace")
        if not ws or not os.path.isdir(ws):
            raise EngineError(f"workspace 缺席或不是目录：{ws!r}")
        return os.path.abspath(ws)

    @staticmethod
    def _prompt(task: dict[str, Any], resume_note: str | None) -> str:
        prompt = task.get("instruction") or ""
        if resume_note:
            prompt = f"{prompt}\n[恢复备注] {resume_note}" if prompt else f"[恢复备注] {resume_note}"
        return prompt

    async def _pump_stdout(self, proc: Any, collector: _EventCollector) -> None:
        """分块 read + 自组行缓冲：免疫 StreamReader 默认 64 KiB 行长限制
        （同 codex 票 11：单个事件行超限——如大段工具输出——readline() 会抛）。"""
        linebuf = b""
        while True:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                break
            linebuf += chunk
            while b"\n" in linebuf:
                raw_line, linebuf = linebuf.split(b"\n", 1)
                await collector.feed(raw_line)
        if linebuf:
            await collector.feed(linebuf)  # EOF 后残留行可能不以换行结尾

    @staticmethod
    def _final_result(collector: _EventCollector, rc: int, err_tail: str) -> str:
        """终局装配：轮次失败 / 非零退出 → EngineError；否则 text 段按序拼接。"""
        if collector.turn_fail:
            raise EngineError(
                f"opencode 轮次失败：{collector.turn_fail}"
                + (f"（stderr 尾部 {err_tail}）" if err_tail else "")
            )
        if rc != 0:
            raise EngineError(f"opencode 退出码 {rc}（{err_tail or '无 stderr'}）")
        return "\n".join(collector.final_parts) if collector.final_parts \
            else "（opencode 未产出最终回复）"

    def _build_cmd(self, thread: str | None, task: dict[str, Any],
                   run: dict[str, Any]) -> list[str]:
        cmd = [self._cli, "run", "--format", "json"]
        if thread:
            # resume：续同一会话（--session 既有 id；会话数据由后台服务持久化）
            cmd += ["--session", thread]
        if self._writes_allowed(task, run):
            # 写授权：--auto 自动批准未被显式拒绝的权限一次；
            # 缺省不带 → CLI 对 permission.asked 自动拒绝（保守只读基线）
            cmd.append("--auto")
        return cmd

    @staticmethod
    def _writes_allowed(task: dict[str, Any], run: dict[str, Any]) -> bool:
        """与 codex _sandbox 同语义：任务写授权或已批准的挂起操作 → 放开。"""
        if task.get("writes_authorized"):
            return True
        return run.get("decision") == "approved" and bool(run.get("pending_op"))

    async def _start(self, cmd: list[str], ws: str) -> Any:
        if self._spawn is not None:
            return await self._spawn(cmd, ws, None)
        resolved = shutil.which(self._cli)
        if resolved is None:
            raise EngineError(f"opencode CLI 缺席：{self._cli!r}（shutil.which 未命中）")
        # npm 安装的 CLI 常是 .CMD shim：Windows CreateProcess 不能直接跑它，需经 cmd /c
        argv: list[str] = [resolved, *cmd[1:]]
        if resolved.lower().endswith((".cmd", ".bat", ".batch")):
            argv = [os.environ.get("ComSpec") or "cmd.exe", "/c", resolved, *cmd[1:]]
        kwargs: dict[str, Any] = {
            "cwd": ws,
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
        }
        cfn = getattr(subprocess, "CREATE_NO_WINDOW", None)
        if cfn:
            kwargs["creationflags"] = cfn
        # Python 3.14 Windows proactor：create_subprocess_exec 报 WinError 5（同 codex），
        # 改线程池 + 同步 Popen，经 _PopenBridge 提供 execute() 使用的异步进程面
        #（语义不变：不拼 shell、参数数组、CREATE_NO_WINDOW、.cmd shim 经 cmd /c）
        def _spawn() -> _PopenBridge:
            return _PopenBridge(subprocess.Popen(argv, **kwargs))

        return await asyncio.to_thread(_spawn)

    @staticmethod
    def _write_stdin_sync(proc: Any, prompt: str) -> None:
        if proc.stdin is not None:
            proc.stdin.write(prompt.encode("utf-8"))

    @staticmethod
    async def _drain_stdin(proc: Any) -> None:
        if proc.stdin is None:
            return
        await proc.stdin.drain()
        closed = proc.stdin.close()  # 真实 asyncio 管道 close() 同步；fake 可能 async——两者兼容
        if asyncio.iscoroutine(closed):
            await closed

    @staticmethod
    async def _read_stderr(proc: Any) -> str:
        if proc.stderr is None:
            return ""
        raw = await proc.stderr.read()
        return raw.decode("utf-8", errors="replace") if raw else ""

    @staticmethod
    def _kill_tree(proc: Any, *, injected: bool) -> None:
        if proc is None:
            return
        with suppress(ProcessLookupError):
            proc.kill()
        if injected:
            return  # 测试注入的 fake proc 无真实 PID，不 taskkill
        pid = getattr(proc, "pid", None)
        if not pid:
            return
        kw: dict[str, Any] = {"capture_output": True, "timeout": 5}
        cfn = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if cfn:
            kw["creationflags"] = cfn
        with suppress(Exception):
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], check=False, **kw)
