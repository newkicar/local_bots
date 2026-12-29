"""Codex CLI 子进程适配器（ADR-0002：外部 CLI + JSON 事件流，继承 mimo2codex 网关）。

纪律（AGENTS.md）：
- 引擎唯一接口 = 本适配器；Dispatcher 永不直接起 codex；
- 绝不写 ~/.codex/config.toml；模型/Skills/网关由 CLI 自身配置继承；
- 沙箱默认 read-only，仅任务显式写授权或已批准操作切 workspace-write；
- 取消 = 终止子进程树（Windows 下 taskkill /T 兜底，仅默认 spawn 路径）；
- 重启核对永远"不确定"：子进程无法跨服务存活 → 不盲目重试（票 04 转 waiting-approval）。

prompt 经 stdin 注入（exec/resume 均不带位置参数）；--json 逐行事件流：
thread.started → hooks.thread_bound；item.completed 的 agent_message 为最终回复
（最后一条胜出），其他 item 类型入 Side-Effect Ledger；turn.failed/error → EngineError。

线程存储按任务隔离（#17 STAGE-1）：新任务不再带 --ephemeral；每任务独立
CODEX_HOME（codex_home_root/<task_id>，task_id 非法字符替换为 _，绝对路径）。
execute 在 spawn 前把用户 CODEX_HOME 的配置面
（config.toml / auth.json / hooks.json 与 skills/agents/rules 目录）best-effort
物化到任务 home（同步，零 await，无取消竞态）；同任务 resume 已有绑定，
重跑时重新物化配置面。sessions / thread_history / thread-writer-locks 等状态
文件永不复制，任务间线程存储互不可见，resume 由此读回已持久化线程；线程存储
位置在子进程真正启动后记入 run 元数据（Side-Effect Ledger，
kind=codex_thread_storage）供审计。

T18：Windows 非提权沙箱下，-C 路径的盘上大小写必须与真实一致：工厂台账
（worktrees.canonicalize_windows_path 的 casefold key）会把全小写 workspace
写进 tasks.db，小写 -C 触发 split-writable-roots 拒绝（UnsupportedOperation：
"windows unelevated restricted-token sandbox cannot enforce split writable root
sets directly"），子代理 exec 全阻、升级审批 Rejected。execute() 在 abspath 后
经 canonical_case_path() 从磁盘实况重建真实大小写（任一段不存在则原样返回，
不发明路径）；store 的 casefold 台账语义与 CLI 旗标面均不变，安全基线不削弱。
"""
from __future__ import annotations

import asyncio
import ctypes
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
from app.adapters.codex_mcp import McpTiering, filter_mcp_startup_lines

logger = logging.getLogger(__name__)

# 鸭子类型 spawn：spawn(cmd: list[str], cwd: str, env: dict[str, str] | None) -> async proc
# （proc：stdout.read(n) 分块读（自组行缓冲，行长限制免疫） / stderr.read() /
#  stdin.write()+drain()+close() / wait() / kill() / pid）
SpawnFn = Callable[[list[str], str, dict[str, str] | None], Awaitable[Any]]


# T18：Windows 非提权沙箱 split-writable-roots 判定对 -C 路径的盘上大小写敏感：
# 工厂台账（casefold key）落入 tasks.db 的全小写 workspace 会让子代理 exec 全阻。
# 这里只在 adapter 入口按磁盘实况恢复真实大小写（任一段不存在则原样返回，
# 绝不发明路径）；store 台账语义、CLI 旗标面、安全基线均不变。

def _drive_real_case(drive: str) -> str:
    """Windows 盘符真实大小写恢复（d: -> D:）；任何异常静默回退原值（T18）。"""
    if (os.name != "nt" or len(drive) != 2 or drive[1] != ":"
            or not drive[0].isalpha()):
        return drive
    try:
        import ctypes.wintypes as wt

        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.CreateFileW.argtypes = [
            ctypes.c_wchar_p, wt.DWORD, wt.DWORD, ctypes.c_void_p,
            wt.DWORD, wt.DWORD, wt.HANDLE]
        kernel32.CreateFileW.restype = wt.HANDLE
        kernel32.GetFinalPathNameByHandleW.argtypes = [
            wt.HANDLE, ctypes.c_wchar_p, wt.DWORD, wt.DWORD]
        kernel32.GetFinalPathNameByHandleW.restype = wt.DWORD
        handle = kernel32.CreateFileW(
            drive + "\\", 0x80000000, 0x7, None, 3, 0x02000000, None)
        if not handle:
            return drive
        buf = ctypes.create_unicode_buffer(32768)
        n = kernel32.GetFinalPathNameByHandleW(handle, buf, 32768, 0)
        kernel32.CloseHandle(handle)
    # T18 安全兜底：恢复失败时回退原路径，绝不让 spawn 通道崩溃（有意保留宽捕获）
    except Exception:  # noqa: BLE001
        return drive
    if not n:
        return drive
    final = buf.value
    # GetFinalPathNameByHandleW 对盘符根返回带 \\?\ 扩展前缀（如 \\?\D:\）；剥离后再校验
    final = final.removeprefix("\\\\?\\")
    if (final[:1].isalpha() and final[1:2] == ":"
            and not final.startswith("\\\\")):
        return final[:2]
    return drive


def _find_child_by_case(parent: str, name: str) -> str | None:
    """parent 目录下按大小写不敏感找 name 的真实盘上名；不可枚举则 None（T18）。"""
    target = name.casefold()
    try:
        with os.scandir(parent) as it:
            for entry in it:
                if entry.name.casefold() == target:
                    return entry.name
    except OSError:
        return None
    return None


def canonical_case_path(p: str) -> str:
    """Windows 路径真实盘上大小写恢复（T18）；非 nt / 相对 / UNC / 盘符根
    （无路径段）/ 任一段不存在则原样返回（绝不发明路径），正确大小写输入幂等。"""
    if os.name != "nt":
        return p
    norm = os.path.normpath(p)
    drive, rest = os.path.splitdrive(norm)
    if not drive or drive.startswith("\\\\"):
        return p
    if not rest.strip(os.sep):
        return p  # 盘符根（无路径段）原样返回，T18 评审修正
    rebuilt = _drive_real_case(drive)
    for segment in [s for s in rest.split(os.sep) if s]:
        parent = rebuilt if rebuilt.endswith(os.sep) else rebuilt + os.sep
        child = _find_child_by_case(parent, segment)
        if child is None:
            return p
        rebuilt = parent + child
    return rebuilt if rebuilt != norm else p

def _consume_cancelled_task(task: asyncio.Task) -> None:
    """#20：被取消的 stderr 观测任务收尾（吞 CancelledError，防未处理异常告警）。"""
    with suppress(asyncio.CancelledError):
        task.result()


class _PopenPipe:
    """单根 Popen 管道：阻塞 read 经线程池执行。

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
    """Popen stdin：write 同步阻塞、drain 空操作、close 同步（适配器兼容两种 close）。"""

    def __init__(self, raw: Any) -> None:
        self._raw = raw

    def write(self, data: bytes) -> None:
        self._raw.write(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self._raw.close()


class _PopenBridge:
    """同步 subprocess.Popen 的异步进程面（CodexAdapter.execute() 使用）。

    背景：Python 3.14 Windows proactor 下 asyncio.create_subprocess_exec 报
    WinError 5（git/gh 实测），改线程池 + 同步 Popen。只覆盖适配器实际用到的
    接口：stdout 分块 read、stderr read、wait、kill、pid、stdin write/drain/close；
    注入的 spawner（测试）不走本桥。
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


class CodexAdapter(EngineAdapter):
    """codex exec 子进程（--json 事件流；resume 复用 session；stdin 注入 prompt）。"""

    name = "codex"

    def __init__(self, cli: str = "codex", *, spawn: SpawnFn | None = None,
                 mcp_tiering: McpTiering | None = None,
                 codex_home_root: str | Path | None = None) -> None:
        self._cli = cli
        self._spawn = spawn  # 注入后跳过 shutil.which 检查（可测试）
        self._mcp_tiering = mcp_tiering  # #20：MCP 依赖分级（None = 不观测，原路径）
        # #17 STAGE-1：任务级 CODEX_HOME 根（缺省 data/codex-home；工厂经 main.py 注入）
        self._codex_home_root = codex_home_root

    def capabilities(self) -> dict[str, Any]:
        """能力面如实上报（票 10）：codex exec CLI 只能以默认 profile 顶层启动。

        - agent_discovery=True：user 级发现来源 $CODEX_HOME/agents/*.toml（票 04 reader）；
        - default profile = direct（CLI 顶层启动）；worker/explorer/自定义 =
          delegated_only（只能在会话内经 agent 委派调用；CLI 没有 --agent 旗标，
          本适配器也不读 ~/.codex/config.toml 发明调用路径）；
        - delegated_only agent 被当顶层执行 → 显式 EngineError，绝不静默回退 default；
        - thread_resume=True（#50）：codex exec resume <session> 复用持久会话
          （engine_thread_id 即 session id，followup 沿同一会话续行）。
        """
        return {
            "agent_discovery": True,
            "direct_profile_invocation": "default_only",
            "thread_resume": True,
            "invocation_modes": {
                "default": "direct",
                "worker": "delegated_only",
                "explorer": "delegated_only",
                "custom": "delegated_only",
            },
            "non_default_profile_policy": "explicit_failure",
        }

    @staticmethod
    def _check_profile(task: dict[str, Any]) -> None:
        """票 10：显式请求非默认 profile → delegated_only，不可顶层启动。

        不发明 --agent 旗标、不读 ~/.codex/config.toml；显式 EngineError，
        绝不静默回退 default。旧路径（None / "default"）行为不变。
        """
        pid = task.get("engine_profile_id")
        if pid and pid != "default":
            raise EngineError(
                f"codex 非默认 profile {pid!r} 为 delegated_only"
                "（能力面 direct_profile_invocation=default_only）：只能会话内委派调用，"
                "CLI 不可顶层启动；显式拒绝，不发明调用旗标"
            )

    # ---------- EngineAdapter ----------
    async def ensure_thread(self, task: dict[str, Any], run: dict[str, Any],
                            hooks: RunHooks) -> str | None:
        """Codex 的 session id 由 CLI 在执行中产生（thread.started 事件）；
        已有绑定则沿用；新任务返回 None，执行中经 hooks.thread_bound 上报。

        #17 STAGE-1：本方法零 await 点（配置面物化移到 execute spawn 前同步段，
        见 _prepare_thread_home）：dispatcher drain 队列不拉长，不触发取消竞态。"""
        return task.get("engine_thread_id")

    async def execute(self, task: dict[str, Any], run: dict[str, Any], thread: str | None,  # noqa: C901  引擎调用+resume 分支管道，#79 正抽该管道，拆分归该单
                      hooks: RunHooks, *, resume_note: str | None = None) -> str:
        self._check_profile(task)
        ws = task.get("workspace")
        if not ws or not os.path.isdir(ws):
            raise EngineError(f"workspace 缺席或不是目录：{ws!r}")
            # -C must be an absolute path: the child cwd is the task workspace itself, and a
            # relative -C would be re-resolved against that cwd (workspace\<id>\workspace\<id>)
            # and codex would fail with "The system cannot find the specified path" (os error 3).
        ws = os.path.abspath(ws)
        # T18：台账可能落小写（casefold 台账 key）；-C 入沙箱前恢复盘上真实大小写
        ws = canonical_case_path(ws)
        # T18：任务级单一可写根（覆盖共享 .git + worktree），-C 优先用它
        sb_root = task.get("sandbox_root")
        if sb_root:
            sb_root = canonical_case_path(os.path.abspath(sb_root))
        cmd = self._build_cmd(thread, ws, task, run, sandbox_root=sb_root)
        # #17 STAGE-1：线程存储按任务隔离——新任务与同任务 resume 落在同一 CODEX_HOME，
        # resume 由此读回已持久化线程；配置面物化在本方法 spawn 前同步段
        #（零 await，无取消竞态；与 _write_stdin_sync 同步先例一致）
        home = self._thread_home(task)
        self._prepare_thread_home(home)
        env = {**os.environ, "CODEX_HOME": str(home)}
        prompt = task.get("instruction") or ""
        if resume_note:
            prompt = f"{prompt}\n[恢复备注] {resume_note}" if prompt else f"[恢复备注] {resume_note}"
        proc = None
        observer = None
        stderr_task: asyncio.Task | None = None
        try:
            proc = await self._start(cmd, ws, env)
            await hooks.side_effect(
                "codex_thread_storage",
                "按任务 CODEX_HOME 线程存储位置（新任务与 resume 同址；resume 从此读持久线程）",
                str(home))
            self._write_stdin_sync(proc, prompt)
            await self._drain_stdin(proc)
            if self._mcp_tiering is not None:
                # #20：MCP 依赖观测（并发 drain stderr；required 不可用 → 观测侧终止进程树）
                observer = self._mcp_tiering.new_observer(
                    str(run.get("run_id") or ""), hooks)
                stderr_task = asyncio.create_task(
                    self._observe_stderr(proc, observer,
                                         injected=self._spawn is not None),
                    name="codex-stderr-observe")
            final_text: str | None = None
            turn_fail: str | None = None

            async def consume(raw: bytes) -> None:
                nonlocal final_text, turn_fail
                text = raw.decode("utf-8", errors="replace").strip()
                if not text:
                    return
                try:
                    event = json.loads(text)
                except json.JSONDecodeError:
                    return  # 非 JSON 行（诊断输出）跳过
                etype = event.get("type")
                if etype == "thread.started":
                    tid = event.get("thread_id") or event.get("id")
                    if tid:
                        await hooks.thread_bound(str(tid))
                elif etype == "item.completed":
                    item = event.get("item") or {}
                    itype = item.get("type")
                    if itype == "agent_message":
                        final_text = item.get("text") or ""
                    elif itype in ("reasoning", "error", "function_call_output"):
                        return
                    else:
                        await hooks.side_effect(
                            itype or "unknown",
                            json.dumps(item, ensure_ascii=False)[:500],
                            item.get("path") or item.get("file_path"),
                        )
                elif etype in ("turn.failed", "error"):
                    turn_fail = str(event.get("error") or event.get("message") or text[:300])

            # 分块 read + 自组行缓冲：免疫 StreamReader 默认 64 KiB 行长限制（票 11）：
            # 单个事件行超限（如大段 agent_message）时 readline() 会抛
            # "Separator is not found, and chunk exceed the limit"
            linebuf = b""
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    break
                linebuf += chunk
                while b"\n" in linebuf:
                    raw_line, linebuf = linebuf.split(b"\n", 1)
                    await consume(raw_line)
            if linebuf:
                await consume(linebuf)  # EOF 后残留行可能不以换行结尾
            rc = await proc.wait()
            if observer is not None:
                # #20：stderr 已由观测任务 drain；尾部过滤 MCP 噪声，required 失败 fast-fail
                err_tail = filter_mcp_startup_lines(
                    await stderr_task)[-500:].strip()
                if observer.required_failed is not None:
                    raise EngineError(observer.failure_message)
            else:
                err_tail = (await self._read_stderr(proc))[-500:].strip()
            if turn_fail:
                raise EngineError(
                    f"codex 轮次失败：{turn_fail}"
                    + (f"（stderr 尾部 {err_tail}）" if err_tail else "")
                )
            if rc != 0:
                raise EngineError(f"codex 退出码 {rc}（{err_tail or '无 stderr'}）")
            return final_text if final_text else "（codex 未产出最终回复）"
        except asyncio.CancelledError:
            # 取消/关停：终止子进程树后原样抛出（Dispatcher 落 cancelled/interrupted）
            self._kill_tree(proc, injected=self._spawn is not None)
            self._discard_stderr_task(stderr_task)  # #20：收尾未完成的 stderr 观测任务
            raise
        except BaseException:
            # 其他崩溃路径（EngineError / 解析异常等）：同样终止子进程树，防孤儿 CLI 残留
            self._kill_tree(proc, injected=self._spawn is not None)
            self._discard_stderr_task(stderr_task)  # #20：收尾未完成的 stderr 观测任务
            raise

    async def reconcile_running(self, task: dict[str, Any], run: dict[str, Any],
                                thread: str | None) -> dict[str, Any]:
        return {
            "safe": False,
            "result": None,
            "detail": "codex exec 子进程无法跨服务重启存活，最终状态未知；需人工核实（不盲目重试）",
        }

    # ---------- 内部 ----------
    def _thread_home(self, task: dict[str, Any]) -> Path:
        """#17 STAGE-1：任务级 CODEX_HOME（task_id 非法字符替换为 _），绝对路径。

        相对 CODEX_HOME 会被 CLI 按子进程 CWD（任务 workspace）解析，
        故 resolve() 锚到调用进程 CWD，避免误解析。"""
        tid = re.sub(r"[^A-Za-z0-9._-]", "_", str(task.get("task_id") or "anon"))
        if self._codex_home_root:
            return Path(self._codex_home_root).resolve() / tid
        return (Path("data") / "codex-home").resolve() / tid

    def _prepare_thread_home(self, home: Path) -> None:
        """同步（由 execute spawn 前段调用，无 await 点）：把用户 CODEX_HOME 的配置面物化到任务 home。

        复制 config.toml / auth.json / hooks.json 与 skills / agents / rules 目录
        （best-effort：缺源或缺权限只告警不中止）；sessions / thread_history /
        thread-writer-locks 等状态文件永不复制（任务隔离，#17）。
        """
        home.mkdir(parents=True, exist_ok=True)
        user_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        if not user_home.is_dir() or user_home.resolve() == home.resolve():
            return
        for name in ("config.toml", "auth.json", "hooks.json"):
            src = user_home / name
            if src.is_file():
                try:
                    shutil.copy2(src, home / name)
                except OSError:
                    logger.warning("任务 CODEX_HOME 物化 %s 失败：%s", name, src)
        for name in ("skills", "agents", "rules"):
            src = user_home / name
            if src.is_dir():
                dst = home / name
                try:
                    if dst.exists():
                        shutil.rmtree(dst)
                    shutil.copytree(src, dst)
                except OSError:
                    logger.warning("任务 CODEX_HOME 物化 %s/ 目录失败：%s", name, src)

    def _build_cmd(
        self,
        thread: str | None,
        ws: str,
        task: dict[str, Any],
        run: dict[str, Any],
        sandbox_root: str | None = None,
    ) -> list[str]:
        if thread:
            # resume 继承会话沙箱（不带 -C/-s）；resume 必须读持久化线程
            return [self._cli, "exec", "resume", thread, "--json", "--skip-git-repo-check"]
        # #17 STAGE-1：不再带 --ephemeral；线程存储按任务 CODEX_HOME 隔离（见 _thread_home）
        # T18：任务级单一可写根给定则 -C 指向它（覆盖共享 .git + worktree），否则退回 workspace
        root = sandbox_root or ws
        return [self._cli, "exec", "-C", root, "-s", self._sandbox(task, run),
                "--json", "--skip-git-repo-check"]

    @staticmethod
    def _sandbox(task: dict[str, Any], run: dict[str, Any]) -> str:
        if task.get("writes_authorized"):
            return "workspace-write"
        if run.get("decision") == "approved" and run.get("pending_op"):
            return "workspace-write"
        return "read-only"

    async def _start(self, cmd: list[str], ws: str,
                     env: dict[str, str] | None = None) -> Any:
        if self._spawn is not None:
            return await self._spawn(cmd, ws, env)
        resolved = shutil.which(self._cli)
        if resolved is None:
            raise EngineError(f"codex CLI 缺席：{self._cli!r}（shutil.which 未命中）")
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
        # #17 STAGE-1：任务级 CODEX_HOME 经全量环境 + 覆盖项传入子进程
        if env:
            kwargs["env"] = env
        # Python 3.14 Windows proactor：create_subprocess_exec 报 WinError 5（实测），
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

    async def _observe_stderr(self, proc: Any, observer: Any, *,
                              injected: bool) -> str:
        """#20：分块 drain stderr 逐行喂 MCP 观测器；required 不可用即终止子进程树。"""
        if proc.stderr is None:
            return ""
        chunks: list[bytes] = []
        buf = b""
        while True:
            chunk = await proc.stderr.read(65536)
            if not chunk:
                break
            chunks.append(chunk)
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                await observer.feed_line(line.decode("utf-8", errors="replace"))
            if observer.required_failed is not None:
                self._kill_tree(proc, injected=injected)
                break
        if buf:
            await observer.feed_line(buf.decode("utf-8", errors="replace"))
        return b"".join(chunks).decode("utf-8", errors="replace")

    @staticmethod
    def _discard_stderr_task(task: asyncio.Task | None) -> None:
        """#20：未完成的 stderr 观测任务收尾（cancel + 吞其 CancelledError）。"""
        if task is None or task.done():
            return
        task.cancel()
        task.add_done_callback(_consume_cancelled_task)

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