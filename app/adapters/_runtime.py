"""三个 CLI 子进程适配器（codex/cline/opencode）共享的进程运行时（#79，包私有）。

机械抽取自三处字节相同的复制实现（#78 已定决策：共享模块落点本文件，
adapters 包私有，不开新公共接缝——base.py 是既有接缝；政策合并归 #80）：

- 进程门面 `_PopenPipe`/`_PopenStdin`/`_PopenBridge`：同步 subprocess.Popen 的
  异步进程面。背景：Python 3.14 Windows proactor 下
  asyncio.create_subprocess_exec 报 WinError 5（git/gh 实测），改线程池 +
  同步 Popen；阻塞 read/wait 经线程池执行。只覆盖适配器实际用到的接口，
  注入的 spawner（测试）不走本桥。
- `_kill_tree`：取消/崩溃路径终止子进程树（Windows 下 taskkill /T 兜底，
  仅默认 spawn 路径；测试注入的 fake proc 无真实 PID，不 taskkill）。
- `pump_lines`：分块 read + 自组行缓冲（读取 → 按行回调）：免疫 StreamReader
  默认 64 KiB 行长限制（票 11）——单个事件行超限（如大段 agent_message）时
  readline() 会抛 "Separator is not found, and chunk exceed the limit"。
  JSON 事件方言解析留在各 adapter 的回调里（硬边界，见 #79）。
- `read_stderr`/`write_stdin_sync`/`drain_stdin`：proc 面收尾与 stdin 注入 helper。
- `SpawnFn`：鸭子类型 spawn 别名（②#80 再收进 base.py）。

引擎命令构造与事件方言解析**不在**本模块——留在各 adapter。
"""
from __future__ import annotations

import asyncio
import os
import subprocess
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any

# 鸭子类型 spawn：spawn(cmd: list[str], cwd: str, env: dict[str, str] | None) -> async proc
# （proc：stdout.read(n) 分块读（自组行缓冲，行长限制免疫） / stderr.read() /
#  stdin.write()+drain()+close() / wait() / kill() / pid）
SpawnFn = Callable[[list[str], str, dict[str, str] | None], Awaitable[Any]]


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
    """同步 subprocess.Popen 的异步进程面（三 Adapter 的 _start 默认路径使用）。

    背景：Python 3.14 Windows proactor 下 asyncio.create_subprocess_exec 报
    WinError 5（git/gh 实测），改线程池 + 同步 Popen。只覆盖适配器实际用到的
    接口：stdout 分块 read、stderr read、wait、kill、pid、stdin write/drain/close；
    注入的 spawner（测试）不走本桥。stdin 模式按 Popen 实况桥接：
    cline 传 stdin=DEVNULL → proc.stdin 为 None → bridge.stdin 为 None
    （cline 主链路本就不读 stdin）。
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


def _kill_tree(proc: Any, *, injected: bool) -> None:
    """终止子进程树（取消/崩溃路径兜底，防孤儿 CLI 残留）。"""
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


async def pump_lines(stream: Any, feed: Callable[[bytes], Awaitable[None]]) -> None:
    """分块 read + 自组行缓冲：免疫 StreamReader 默认 64 KiB 行长限制（票 11）。

    逐行喂 `feed`（bytes，不含换行符）；EOF 后残留行可能不以换行结尾，
    收尾补喂一次。JSON 事件解析是 feed 回调的事（各 adapter 方言）。
    """
    linebuf = b""
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        linebuf += chunk
        while b"\n" in linebuf:
            raw_line, linebuf = linebuf.split(b"\n", 1)
            await feed(raw_line)
    if linebuf:
        await feed(linebuf)  # EOF 后残留行可能不以换行结尾


async def read_stderr(proc: Any) -> str:
    """stderr 全量读 → utf-8 解码文本（无 stderr 管道 → 空串）；尾部截取由调用方做。"""
    if proc.stderr is None:
        return ""
    raw = await proc.stderr.read()
    return raw.decode("utf-8", errors="replace") if raw else ""


def write_stdin_sync(proc: Any, prompt: str) -> None:
    """prompt 经 stdin 注入（无 stdin 管道则跳过；同步写，spawn 后零 await 竞态）。"""
    if proc.stdin is not None:
        proc.stdin.write(prompt.encode("utf-8"))


async def drain_stdin(proc: Any) -> None:
    """stdin 排空 + 关闭（真实 asyncio 管道 close() 同步；fake 可能 async——两者兼容）。"""
    if proc.stdin is None:
        return
    await proc.stdin.drain()
    closed = proc.stdin.close()
    if asyncio.iscoroutine(closed):
        await closed
