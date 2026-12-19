"""codex CLI 远端 MCP server 依赖分级（#20）：required/optional + 结构化观测。

背景：用户 ~/.codex/config.toml（继承，本仓永不改写）里的远端 MCP server
启动 pending 时，codex CLI stderr 会刷 ``codex_mcp_startup`` WARN
（``MCP server unavailable ... reason="startup still pending; omitted from
this turn"``）。此前无分级：可选失败不可观测，必需失败不 fast-fail。

本模块只声明分级（本项目自有配置，settings.ld_mcp_required_servers，
分号分隔；**默认空 = 全 optional ≈ 现状降级行为**）：

- optional 不可用：同一 server 在一次 Run 内**恰好一条**结构化事件
  （kind=mcp_server_unavailable，detail 为 JSON：server/status/reason/
  level/required/run_id）后经 hooks.side_effect 入账，运行继续；
- required 不可用：Run fast-fail —— 观测侧立即终止子进程树，adapter 抛带
  稳定原因码前缀 ``mcp_dependency_failed`` 的 EngineError（#19 故障分类
  按前缀归因，不依赖 #19 落地）；
- 错误路径的 stderr 尾部经 filter_mcp_startup_lines 剔除 codex_mcp_startup
  噪声行（分级后以结构化事件替代，避免 "omitted from this turn" 刷行）；
- McpStatusRegistry 进程内 last-observation，GET /api/mcp/servers 暴露
  （与 #14 状态 API 协同）；未观测的 required server 报 unknown。

观测面：stderr 中匹配 codex_mcp_startup 的 WARN/ERROR 行；WARN→
status=unavailable，ERROR→status=failed；其他级别只过滤、不观测。
"""
from __future__ import annotations

import json
import re
import time
from typing import Any

from app.adapters.base import RunHooks

# codex_mcp_startup stderr 行（实测样例，任务 T228d8f8a0327）：
# 2026-12-16T19:17:56.607321Z  WARN codex_mcp_startup: MCP server unavailable
#     server_name="docs-langchain" reason="startup still pending; ..."
_MCP_LINE_RE = re.compile(
    r"(?P<level>TRACE|DEBUG|INFO|WARN|ERROR)\s+codex_mcp_startup:\s*(?P<msg>.*)$"
)
_SERVER_NAME_RE = re.compile(r'server_name="([^"]*)"')
_REASON_RE = re.compile(r'reason="([^"]*)"')
_OBSERVED_LEVELS = ("WARN", "ERROR")
_STATUS_BY_LEVEL = {"WARN": "unavailable", "ERROR": "failed"}


def parse_required_servers(value: str | None) -> frozenset[str]:
    """settings.ld_mcp_required_servers（分号分隔）→ required 名集合；空 = 全 optional。"""
    return frozenset(p.strip() for p in (value or "").split(";") if p.strip())


def parse_mcp_startup_line(line: str) -> dict[str, str] | None:
    """解析一行 stderr；非 codex_mcp_startup WARN/ERROR 行返回 None。"""
    m = _MCP_LINE_RE.search(line)
    if m is None:
        return None
    level = m.group("level")
    if level not in _OBSERVED_LEVELS:
        return None
    msg = m.group("msg")
    server = _SERVER_NAME_RE.search(msg)
    reason = _REASON_RE.search(msg)
    return {
        "server": server.group(1) if server else "unknown",
        "level": level,
        "status": _STATUS_BY_LEVEL[level],
        "reason": reason.group(1) if reason else "",
    }


def filter_mcp_startup_lines(text: str) -> str:
    """剔除 codex_mcp_startup 日志噪声行（分级后以结构化事件替代）；
    非本 logger 的行原样保留。"""
    if not text or "codex_mcp_startup" not in text:
        return text or ""
    kept = [ln for ln in text.splitlines() if "codex_mcp_startup:" not in ln]
    return "\n".join(kept)


class McpStatusRegistry:
    """MCP server last-observation（进程内内存；重启不保留，状态 API 参考面）。"""

    def __init__(self) -> None:
        self._servers: dict[str, dict[str, Any]] = {}

    def record(self, *, server: str, status: str, reason: str,
               level: str, run_id: str) -> None:
        self._servers[server] = {
            "name": server, "status": status, "reason": reason,
            "level": level, "run_id": run_id, "observed_at": time.time(),
        }

    def status_snapshot(self, required: frozenset[str]) -> dict[str, Any]:
        rows = [dict(row, name=n) for n, row in self._servers.items()]
        for name in sorted(required - set(self._servers)):
            rows.append({
                "name": name, "status": "unknown", "reason": "", "level": "",
                "run_id": "", "observed_at": None,
            })
        for row in rows:
            row["required"] = row["name"] in required
        rows.sort(key=lambda r: r["name"])
        return {"required": sorted(required), "servers": rows}


class McpRunObserver:
    """单次 Run 的 stderr 观测器：同 server 去重 → 恰好一条结构化事件；
    required 不可用置位（drain 侧据此终止子进程树，adapter 随后 fast-fail）。"""

    def __init__(self, tiering: McpTiering, registry: McpStatusRegistry,
                 run_id: str, hooks: RunHooks) -> None:
        self._tiering = tiering
        self._registry = registry
        self._run_id = run_id
        self._hooks = hooks
        self._reported: set[str] = set()
        self._required_failed: str | None = None
        self._required_reason = ""

    @property
    def required_failed(self) -> str | None:
        """首个不可用的 required server（无则 None）。"""
        return self._required_failed

    @property
    def failure_message(self) -> str | None:
        if self._required_failed is None:
            return None
        return (
            f"mcp_dependency_failed: required MCP server "
            f"'{self._required_failed}' 不可用"
            f"（reason: {self._required_reason}），required 分级 → run fast-fail"
        )

    async def feed_line(self, line: str) -> None:
        info = parse_mcp_startup_line(line)
        if info is None:
            return
        server = info["server"]
        if server not in self._reported:
            self._reported.add(server)
            self._registry.record(
                server=server, status=info["status"], reason=info["reason"],
                level=info["level"], run_id=self._run_id)
            await self._hooks.side_effect(
                "mcp_server_unavailable",
                json.dumps({
                    "server": server,
                    "status": info["status"],
                    "reason": info["reason"],
                    "level": info["level"],
                    "required": self._tiering.is_required(server),
                    "run_id": self._run_id,
                }, ensure_ascii=False),
            )
        if self._tiering.is_required(server) and self._required_failed is None:
            self._required_failed = server
            self._required_reason = info["reason"]


class McpTiering:
    """MCP 依赖分级容器：required 声明 + 状态 registry；adapter 每次 Run 取 observer。"""

    def __init__(self, required: frozenset[str] | set[str] | None = None,
                 *, registry: McpStatusRegistry | None = None) -> None:
        self._required = frozenset(required or set())
        self._registry = registry if registry is not None else McpStatusRegistry()

    @property
    def registry(self) -> McpStatusRegistry:
        return self._registry

    @property
    def required(self) -> frozenset[str]:
        return self._required

    def is_required(self, server: str) -> bool:
        return server in self._required

    def new_observer(self, run_id: str, hooks: RunHooks) -> McpRunObserver:
        return McpRunObserver(self, self._registry, run_id, hooks)

    def snapshot(self) -> dict[str, Any]:
        return self._registry.status_snapshot(self._required)