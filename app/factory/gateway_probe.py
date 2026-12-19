"""票 15：mimo2codex 网关（8788）健康探测——纯 stdlib，不写库。

探测组件与工厂调度器/store 解耦：check() TTL 缓存读（周期循环驱动
刷新、派发闸门读快照）；run_cycle() 强制探测 + 可选宕机自启钩子
（fire-and-forget 子进程、恢复窗口内复探、每宕机窗口仅触发一次）；
初始状态 fail-closed（未探测=不可用，闸门不放行）。
"""
from __future__ import annotations

import asyncio
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime

UNREACHABLE_DETAIL = "网关不可达（连接拒绝或探测超时）"   # 连接级失败脱敏固定文案（不含异常文本/URL）
_MAX_DETAIL_LEN = 160


class GatewayProbe:
    """mimo2codex 网关健康探测：快照缓存 + 可选宕机自启钩子。

    读路径（check）永远不阻塞：仅读内存快照（TTL 内）；写路径
    （probe_once / run_cycle）才发起 HTTP 探测或子进程钩子。
    """

    def __init__(self, *, probe_url: str, timeout_s: float = 3.0,
                 interval_s: float = 30.0, startup_command: str = "",
                 hook_wait_s: float = 15.0) -> None:
        self._probe_url = probe_url
        self._timeout_s = float(timeout_s)
        self._interval_s = float(interval_s)
        self._startup_command = startup_command.strip()
        self._hook_wait_s = float(hook_wait_s)
        self._snap: dict = {"up": False, "detail": "未探测", "checked_at": None}
        self._last_probe_at: float | None = None
        self._hook_armed = False
        self._hook_proc: asyncio.subprocess.Process | None = None

    @property
    def probe_url(self) -> str:
        return self._probe_url

    @property
    def hook_enabled(self) -> bool:
        return bool(self._startup_command)

    @property
    def state(self) -> dict:
        return dict(self._snap)

    def _probe_blocking(self) -> dict:
        """单次 HTTP 探测（同步，供 to_thread 调用）：2xx=在线，
        HTTPError=宕机（记录状态码），连接级失败=宕机（脱敏固定文案）。"""
        checked_at = datetime.now(UTC).isoformat()
        req = urllib.request.Request(
            self._probe_url,
            headers={"User-Agent": "local-dots-gateway-probe/1.0"})
        try:
            with urllib.request.urlopen(req,
                                        timeout=self._timeout_s) as resp:
                return {"up": True,
                        "detail": f"HTTP {resp.getcode()}"[:_MAX_DETAIL_LEN],
                        "checked_at": checked_at}
        except urllib.error.HTTPError as exc:
            # HTTPError 是 URLError 子类，必须先于 URLError 捕获
            return {"up": False,
                    "detail": f"HTTP {exc.code}"[:_MAX_DETAIL_LEN],
                    "checked_at": checked_at}
        except (urllib.error.URLError, OSError):
            return {"up": False, "detail": UNREACHABLE_DETAIL,
                    "checked_at": checked_at}

    async def probe_once(self) -> dict:
        """强制探测一次并刷新快照（线程内执行，不阻塞事件循环）。"""
        snap = await asyncio.to_thread(self._probe_blocking)
        self._snap = snap
        self._last_probe_at = time.monotonic()
        return snap

    async def check(self, max_age_s: float | None = None) -> dict:
        """TTL 缓存读：距上次探测 < age 直接返回快照，否则强制探测。

        age 缺省取构造期 interval_s；max_age_s=0 永远强制。
        闸门（调度器）只调本方法：宕机窗口内探测循环已刷新快照。
        """
        age = self._interval_s if max_age_s is None else float(max_age_s)
        if (self._last_probe_at is not None
                and time.monotonic() - self._last_probe_at < age):
            return dict(self._snap)
        return await self.probe_once()

    async def run_cycle(self) -> dict:
        """周期循环驱动一轮：强制探测；宕机且钩子启用且本窗口未触发
        → fire-and-forget 子进程 + 恢复窗口内复探（armed 一次性）。"""
        prev_up = self._snap["up"]
        snap = await self.probe_once()
        fired = False
        if snap["up"]:
            self._hook_armed = False
        elif self.hook_enabled and not self._hook_armed:
            self._hook_armed = True
            fired = await self._fire_hook()
            if fired:
                snap = dict(self._snap)  # 恢复窗口后刷新，up/prev_up 才正确
        return {"up": snap["up"], "detail": snap["detail"],
                "checked_at": snap["checked_at"], "prev_up": prev_up,
                "hook_fired": fired}

    async def _fire_hook(self) -> bool:
        try:
            self._hook_proc = await asyncio.create_subprocess_shell(
                self._startup_command,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL)
        except (OSError, ValueError, RuntimeError):
            return False
        await self._await_recovery()
        return True

    async def _await_recovery(self) -> None:
        deadline = time.monotonic() + self._hook_wait_s
        step = max(0.5, min(2.0, self._hook_wait_s / 4.0))
        while time.monotonic() < deadline:
            await asyncio.sleep(step)
            if (await self.probe_once())["up"]:
                return
