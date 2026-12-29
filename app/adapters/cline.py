"""#48: Cline CLI headless 子进程适配器（cline CLI 非交互执行）。

纪律（AGENTS.md）：
- 引擎唯一接口 = 本适配器；Dispatcher 永不直接起 cline；
- 绝不 os.chdir；workspace 显式 -c 传参（绝对路径）；
- 默认保守：--auto-approve false（act 模式，工具不自动批准）；仅任务
  writes_authorized 或已批准挂起操作 → true（cline 缺省 true/yolo，DANGEROUS，
  必须显式传参覆盖）；
- 取消 = 终止子进程树（同 codex 的 kill tree 路径）；
- 重启核对永远「不安全」：子进程无法跨服务重启存活 → 不盲目重试。

CLI 契约实测（cline 3.0.77，Windows npm shim，2026-12-29；完整记录见 PR 正文）：

调用形态：cline --json --auto-approve <true|false> -c <ws> <prompt>
- prompt 为单个 argv 参数且必须含空白（CLI 以 /\\s/ 校验，否则报
  "Unknown command or unquoted prompt"）→ 适配器在无空白时补尾空格；
- Windows npm shim 是 .cmd（CreateProcess 不能直跑），两种传输：
  1) node 直解 resolver（优先）：<npm>/node_modules/cline/bin/cline 经
     spawnSync(argv 数组、无 shell) 转发 → 多行/引号/中文完好（实测）；
  2) cmd /c shim（兜底）：实测参数内换行被 cmd 拆分（多行 prompt 仅首行
     到达）→ 该路径换行归一为空格（_shim_safe_prompt，内容保留、行结构丢失）；
- CLINE_TRUST_WORKSPACE=1：跳过信任目录门（未信任目录直接报错；该 env 由
  cline 错误信息自证）。任务 workspace 由服务端按任务分配，安全基线由
  Local Dots 强制（writes_authorized / 黑名单 / auto-approve），故注入；
- stdin：主链路不读 stdin 当 prompt（"piped stdin" 文案实测误导：单独管道
  stdin 仍报错；stdin 读取分支只把内容追加到 argv prompt 且位于 json 校验
  之后）→ stdin=DEVNULL（立即 EOF，防等待）；
- --id resume：实测强制 interactive=true 并清空 prompt → --json 模式拒绝
  （"requires a prompt argument or piped stdin"）、文本模式无 TTY 报错
  （"interactive mode requires a TTY"）→ cline 3.0.77 headless 无法恢复会话。
  每个 Run 均为新会话；resume_note 注入 prompt，不做静默续会话。

输出（--json）：stdout JSONL 事件流；错误实测走 stderr（JSON 行，stdout 也
防御性扫描）：
- hook_event(agent_start).taskId = 会话标识（conv_ 前缀）→ 首现即经
  hooks.thread_bound 上报（Task/Thread/Run 三层分离，建后立即写库）；
- agent_event.event：content_start(contentType=tool) → 副作用台账（记尝试
  即记，进程被杀也留痕；submit_and_exit 为完成信号不记）；
- run_result.text = 权威最终回复（done.text 兜底）；type=error 事件 /
  非零退出 → EngineError。

线程存储说明（与 codex #17 任务级 CODEX_HOME 隔离的差异）：cline 会话按
进程唯一 sessionId 落 ~/.cline/data/sessions/（实测无全局写锁，locks/ 仅
hub 使用），并发任务互不干扰 → 不做任务级 data-dir 隔离（缺省状态目录，
--config 认证面共享）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from app.adapters.base import EngineAdapter, EngineError, RunHooks

logger = logging.getLogger(__name__)

# 鸭子类型 spawn（同 codex）：spawn(cmd, cwd, env) -> async proc
# （proc：stdout.read(n) 分块读（自组行缓冲） / stderr.read() / wait() / kill() / pid）
SpawnFn = Callable[[list[str], str, dict[str, str] | None], Awaitable[Any]]

# 副作用台账不记的工具：submit_and_exit 是 cline 完成信号（其 summary 即
# run_result.text 最终回复），再记一遍纯噪声。
_LEDGER_SKIP_TOOLS = frozenset({"submit_and_exit"})

_NEWLINE_RUN = re.compile(r"[\r\n]+")
# ASCII 空白子集（Python 与 JS /\s/ 判定一致的部分）：CLI prompt 含空白校验用
_WHITESPACE_RE = re.compile(r"[ \t\n\r\f\v]")


def _shim_safe_prompt(text: str) -> str:
    """cmd /c shim 传输限制：参数内换行被 cmd 拆分（实测多行 prompt 仅首行
    到达 CLI）。折叠为单空格（内容保留、行结构丢失）；node 直解 resolver
    传输不经本函数（换行完好）。"""
    return _NEWLINE_RUN.sub(" ", text)


class _PopenPipe:
    """单根 Popen 管道：阻塞 read 经线程池执行（同 codex）。

    os.read 有数据即返回（短读，至多 n 字节）；read(-1) 读到 EOF 为止。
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


class _PopenBridge:
    """同步 subprocess.Popen 的异步进程面（无 stdin：cline stdin=DEVNULL）。

    背景同 codex：Python 3.14 Windows proactor 下 asyncio.create_subprocess_exec
    报 WinError 5，改线程池 + 同步 Popen。注入的 spawner（测试）不走本桥。
    """

    def __init__(self, proc: subprocess.Popen) -> None:
        self._proc = proc
        self.stdout = _PopenPipe(proc.stdout) if proc.stdout is not None else None
        self.stderr = _PopenPipe(proc.stderr) if proc.stderr is not None else None
        self.pid = proc.pid

    def kill(self) -> None:
        self._proc.kill()

    async def wait(self) -> int:
        rc = await asyncio.get_running_loop().run_in_executor(None, self._proc.wait)
        return rc if rc is not None else 0


class _EventSink:
    """--json 事件流解析状态机：会话 id 首现上报 / 工具台账 / 最终回复收集。

    与进程生命周期解耦（纯解析）：execute 只管喂行与收尾判定。
    """

    def __init__(self, hooks: RunHooks) -> None:
        self._hooks = hooks
        self.conv_bound = False
        self.final_text: str | None = None  # run_result.text（权威）
        self.done_text: str | None = None   # agent_event.done.text（兜底）
        self.err_messages: list[str] = []

    async def feed(self, raw: bytes) -> None:
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            return
        try:
            event = json.loads(text)
        except json.JSONDecodeError:
            return  # 非 JSON 行（诊断输出）跳过
        etype = event.get("type")
        if etype == "error":
            self.err_messages.append(str(event.get("message") or text[:300]))
        elif etype == "hook_event":
            await self._report_thread(event.get("taskId"))
        elif etype == "agent_event":
            await self._consume_agent_event(event.get("event") or {})
        elif etype == "run_result":
            self.final_text = str(event.get("text") or "") or self.final_text

    async def _report_thread(self, tid: Any) -> None:
        """会话标识首现即报（hook_event.taskId / agent_event.conversationId）。"""
        if tid and not self.conv_bound:
            self.conv_bound = True
            await self._hooks.thread_bound(str(tid))

    async def _consume_agent_event(self, inner: dict[str, Any]) -> None:
        await self._report_thread(inner.get("conversationId"))
        itype = inner.get("type")
        if itype == "done":
            self.done_text = str(inner.get("text") or "") or self.done_text
        elif itype == "content_start" and inner.get("contentType") == "tool":
            await self._record_tool_use(inner)

    async def _record_tool_use(self, inner: dict[str, Any]) -> None:
        """工具调用意图入副作用台账（content_start 含 input：即使进程随后被杀，
        台账也保留尝试记录）；submit_and_exit 完成信号不记。"""
        tool = str(inner.get("toolName") or "unknown")
        if tool in _LEDGER_SKIP_TOOLS:
            return
        payload = inner.get("input")
        detail = (json.dumps(payload, ensure_ascii=False)[:500]
                  if payload is not None else "")
        path = payload.get("path") if isinstance(payload, dict) else None
        await self._hooks.side_effect(f"cline_tool_{tool}", detail, path)


class ClineAdapter(EngineAdapter):
    """cline headless 子进程（--json 事件流；每 Run 新会话；stdin DEVNULL）。"""

    name = "cline"

    def __init__(self, cli: str = "cline", *, spawn: SpawnFn | None = None,
                 which: Callable[[str], str | None] | None = None,
                 prefer_node_resolver: bool = True) -> None:
        self._cli = cli
        self._spawn = spawn  # 注入后跳过 which/shim 解析（可测试）
        # 探测缝（同 registry 纪律）：传输决策可注入 which，测试确定化
        self._which = which if which is not None else shutil.which
        self._prefer_node_resolver = prefer_node_resolver

    def capabilities(self) -> dict[str, Any]:
        """能力面如实上报（#48）：cline CLI 3.0.77 实测 --help 无 --agent/profile
        启动旗标，亦无 user 级 agent 发现来源 → 双 False（基类安全默认）；
        显式非默认 profile 请求 → _check_profile 显式 EngineError，绝不静默回退。"""
        return {"agent_discovery": False, "direct_profile_invocation": False}

    @staticmethod
    def _check_profile(task: dict[str, Any]) -> None:
        """显式请求非默认 profile → 显式 EngineError（不发明调用旗标）。"""
        pid = task.get("engine_profile_id")
        if pid and pid != "default":
            raise EngineError(
                f"cline 非默认 profile {pid!r} 不可执行（能力面 "
                "direct_profile_invocation=False）：CLI 无名命 profile 启动面；"
                "显式拒绝，不发明调用旗标"
            )

    # ---------- EngineAdapter ----------
    async def ensure_thread(self, task: dict[str, Any], run: dict[str, Any],
                            hooks: RunHooks) -> str | None:
        """cline 会话标识由 CLI 执行中产生（hook_event.taskId，conv_ 前缀）；
        已有绑定则沿用；新任务返回 None，执行中经 hooks.thread_bound 上报。"""
        return task.get("engine_thread_id")

    async def execute(self, task: dict[str, Any], run: dict[str, Any], thread: str | None,
                      hooks: RunHooks, *, resume_note: str | None = None) -> str:
        self._check_profile(task)
        ws = task.get("workspace")
        if not ws or not os.path.isdir(ws):
            raise EngineError(f"workspace 缺席或不是目录：{ws!r}")
        ws = os.path.abspath(ws)
        prompt = self._build_prompt(task, resume_note)
        cmd = self._build_cmd(ws, task, run, prompt)
        env = {**os.environ, "CLINE_TRUST_WORKSPACE": "1"}
        proc = None
        try:
            proc = await self._start(cmd, ws, env)
            sink = _EventSink(hooks)
            await self._drain_stdout(proc, sink)
            return await self._finalize(proc, sink)
        except asyncio.CancelledError:
            # 取消/关停：终止子进程树后原样抛出（Dispatcher 落 cancelled/interrupted）
            self._kill_tree(proc, injected=self._spawn is not None)
            raise
        except BaseException:
            # 其他崩溃路径（EngineError / 解析异常等）：同样终止子进程树，防孤儿残留
            self._kill_tree(proc, injected=self._spawn is not None)
            raise

    async def reconcile_running(self, task: dict[str, Any], run: dict[str, Any],
                                thread: str | None) -> dict[str, Any]:
        return {
            "safe": False,
            "result": None,
            "detail": "cline headless 子进程无法跨服务重启存活，最终状态未知；"
                      "需人工核实（不盲目重试）",
        }

    # ---------- 内部 ----------
    @staticmethod
    def _build_prompt(task: dict[str, Any], resume_note: str | None) -> str:
        """instruction + resume_note 合并 → CLI prompt 校验（非空 + 含空白）。

        headless 无法续会话（见模块 docstring）：resume_note 注入新会话 prompt，
        不做静默续会话。
        """
        prompt = task.get("instruction") or ""
        if resume_note:
            prompt = f"{prompt}\n[恢复备注] {resume_note}" if prompt else f"[恢复备注] {resume_note}"
        if not prompt.strip():
            raise EngineError("cline 需要非空 prompt：task instruction 与 resume_note 均为空")
        if not _WHITESPACE_RE.search(prompt):
            # CLI 校验：prompt 参数必须含空白（否则 "Unknown command or
            # unquoted prompt"）；补一个空格（无语义影响）
            prompt += " "
        return prompt

    def _build_cmd(self, ws: str, task: dict[str, Any], run: dict[str, Any],
                   prompt: str) -> list[str]:
        """逻辑 argv（cmd[0] 为逻辑 CLI 名；真实启动前缀由 _start 解析替换）。"""
        return [self._cli, "--json", "--auto-approve", self._auto_approve(task, run),
                "-c", ws, prompt]

    @staticmethod
    def _auto_approve(task: dict[str, Any], run: dict[str, Any]) -> str:
        """安全基线同 codex _sandbox 语义：缺省 false（保守，工具不自动批准）；
        writes_authorized 或已批准挂起操作 → true（放开工具自动批准）。"""
        if task.get("writes_authorized"):
            return "true"
        if run.get("decision") == "approved" and run.get("pending_op"):
            return "true"
        return "false"

    def _resolve_launch(self) -> tuple[list[str], bool]:
        """解析真实启动前缀：(argv 前缀, 是否 cmd /c shim 模式)。

        - 非 shim（直接 exe / Unix shebang 脚本）→ 原样使用；
        - Windows .cmd/.bat shim → 优先 node 直解 resolver（绕过 cmd 拆换行，
          实测多行/引号/中文完好）；node 或 resolver 缺席 → cmd /c 兜底
          （shim_mode=True，调用方对参数做换行归一）。
        """
        resolved = self._which(self._cli)
        if resolved is None:
            raise EngineError(f"cline CLI 缺席：{self._cli!r}（shutil.which 未命中）")
        if not resolved.lower().endswith((".cmd", ".bat", ".batch")):
            return [resolved], False
        if os.name == "nt" and self._prefer_node_resolver:
            node = self._which("node")
            resolver = (Path(resolved).parent / "node_modules"
                        / Path(self._cli).name / "bin" / Path(self._cli).name)
            if node and resolver.is_file():
                return [node, str(resolver)], False
        return [os.environ.get("ComSpec") or "cmd.exe", "/c", resolved], True

    async def _start(self, cmd: list[str], ws: str,
                     env: dict[str, str] | None = None) -> Any:
        if self._spawn is not None:
            return await self._spawn(cmd, ws, env)
        prefix, shim_mode = self._resolve_launch()
        tail = cmd[1:]
        if shim_mode:
            tail = [_shim_safe_prompt(part) for part in tail]
        argv = [*prefix, *tail]
        kwargs: dict[str, Any] = {
            "cwd": ws,
            # cline 主链路不读 stdin 当 prompt（实测）；DEVNULL 立即 EOF 防等待
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
        }
        cfn = getattr(subprocess, "CREATE_NO_WINDOW", None)
        if cfn:
            kwargs["creationflags"] = cfn
        if env:
            kwargs["env"] = env
        # Python 3.14 Windows proactor：create_subprocess_exec 报 WinError 5（同
        # codex 实测），改线程池 + 同步 Popen，经 _PopenBridge 提供异步进程面
        def _spawn() -> _PopenBridge:
            return _PopenBridge(subprocess.Popen(argv, **kwargs))

        return await asyncio.to_thread(_spawn)

    @staticmethod
    async def _drain_stdout(proc: Any, sink: _EventSink) -> None:
        """分块 read + 自组行缓冲：免疫 StreamReader 默认 64 KiB 行长限制（同 codex 票 11）。"""
        linebuf = b""
        while True:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                break
            linebuf += chunk
            while b"\n" in linebuf:
                raw_line, linebuf = linebuf.split(b"\n", 1)
                await sink.feed(raw_line)
        if linebuf:
            await sink.feed(linebuf)  # EOF 后残留行可能不以换行结尾

    @staticmethod
    async def _finalize(proc: Any, sink: _EventSink) -> str:
        """收尾判定：error 事件（stdout/stderr）→ 非零退出 → 最终回复。"""
        rc = await proc.wait()
        stderr_full = await ClineAdapter._read_stderr(proc)
        err_tail = stderr_full[-500:].strip()
        failures = sink.err_messages + ClineAdapter._scan_stderr_errors(stderr_full)
        if failures:
            raise EngineError(
                f"cline 执行失败：{failures[0]}"
                + (f"（stderr 尾部 {err_tail}）" if err_tail else "")
            )
        if rc != 0:
            raise EngineError(f"cline 退出码 {rc}（{err_tail or '无 stderr'}）")
        return sink.final_text or sink.done_text or "（cline 未产出最终回复）"

    @staticmethod
    async def _read_stderr(proc: Any) -> str:
        if proc.stderr is None:
            return ""
        raw = await proc.stderr.read()
        return raw.decode("utf-8", errors="replace") if raw else ""

    @staticmethod
    def _scan_stderr_errors(raw: str) -> list[str]:
        """stderr 中的 JSON error 行（实测错误事件走 stderr）→ 消息列表；
        非 JSON 行属诊断噪声，只入 err_tail 不作失败依据。"""
        msgs: list[str] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") == "error":
                msgs.append(str(event.get("message") or line[:300]))
        return msgs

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
