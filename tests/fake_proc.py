"""三个 CLI 适配器共享的子进程测试替身（#79 归一）。

鸭子类型对齐 app/adapters/base.py 的 SpawnFn 异步 proc 面（#80 定义迁 base）：
stdout.read(n) 分块读（自组行缓冲，行长限制免疫）/ stderr.read(n) /
stdin.write()+drain()+close() / wait() / kill() / pid / returncode。
真实 Popen 桥（_PopenBridge）测试不走；spawner 由各测试注入本模块替身。
"""
from __future__ import annotations

import asyncio


class FakeStdin:
    def __init__(self) -> None:
        self.data = b""

    def write(self, chunk: bytes) -> None:
        self.data += chunk

    async def drain(self) -> None:
        pass

    async def close(self) -> None:
        pass


class FakeStderr:
    def __init__(self, data: bytes) -> None:
        self._d = data

    async def read(self, n: int = -1) -> bytes:
        # #20：兼容分块观测（read(65536)）与旧路径全量读（read() → n=-1）
        if n < 0:
            out, self._d = self._d, b""
            return out
        out = self._d[:n]
        self._d = self._d[n:]
        return out


class FakeProc:
    """模拟 CLI 子进程（duck-typed）：JSONL 事件流 + 可注入退出码/阻塞 stdout。"""

    def __init__(self, events: list[str], rc: int = 0, stderr: str = "",
                 block_stdout: bool = False) -> None:
        self._lines = [e.encode("utf-8") + b"\n" for e in events]
        self.returncode = rc
        self._stderr = stderr.encode("utf-8")
        self._block = block_stdout
        self._block_event = asyncio.Event()
        self.killed = False
        self.stdin = FakeStdin()
        self.stdout = self
        self.stderr = FakeStderr(self._stderr)
        self.pid = 42424

    async def readline(self) -> bytes:
        if self._block:
            await self._block_event.wait()  # 永不返回，直到任务被取消
        if self._lines:
            return self._lines.pop(0)
        return b""

    async def read(self, n: int = -1) -> bytes:
        """票 11：分块 read 兼容（适配器自组行缓冲，不再依费 readline）。"""
        if self._block:
            await self._block_event.wait()
        if not self._lines:
            return b""
        data = self._lines.pop(0)
        if 0 <= n < len(data):
            self._lines.insert(0, data[n:])
            return data[:n]
        return data

    async def wait(self) -> int:
        return self.returncode

    def kill(self) -> None:
        self.killed = True


class FakeSpawn:
    def __init__(self, *, events: list[str] | None = None, rc: int = 0,
                 stderr: str = "", block_stdout: bool = False) -> None:
        self.events = events or []
        self.rc = rc
        self.stderr = stderr
        self.block_stdout = block_stdout
        self.calls: list[dict] = []
        self.last_proc: FakeProc | None = None

    async def __call__(self, cmd: list[str], cwd: str,
                       env: dict[str, str] | None = None) -> FakeProc:
        self.calls.append({"cmd": list(cmd), "cwd": cwd, "env": env})
        self.last_proc = FakeProc(self.events, rc=self.rc, stderr=self.stderr,
                                  block_stdout=self.block_stdout)
        return self.last_proc
