"""#20：codex 远端 MCP server 依赖分级（required/optional）单元 + API 验收测试。

验收（issue #20）：
- optional server 不可用 → 任务继续，且事件恰好一条、结构化
  （kind=mcp_server_unavailable，detail 为 JSON）；
- required server 不可用 → run fast-fail，原因带稳定前缀 mcp_dependency_failed
  （票 19 故障分类按前缀归因），并终止子进程树；
- 配置项（ld_mcp_required_servers）/ 默认值（空 = 全 optional）/ 审计事件
  均有测试。
"""
from __future__ import annotations

import json
import os

import pytest
from fastapi.testclient import TestClient

from app.adapters.base import EngineError, RunHooks
from app.adapters.codex import CodexAdapter
from app.adapters.codex_mcp import (
    McpTiering,
    filter_mcp_startup_lines,
    parse_mcp_startup_line,
    parse_required_servers,
)
from app.main import create_app
from tests.fake_proc import FakeSpawn
from tests.fakes import FakeEngine
from tests.test_api_skeleton import _headers, _settings
from tests.test_codex_adapter import _codex_events

# 实测样例行（任务 T228d8f8a0327）：WARN 前双空格（regex \s+ 已兼容）
MCP_WARN_LINE = ("2026-12-16T19:17:56.607321Z  WARN codex_mcp_startup: "
                 "MCP server unavailable server_name=\"tavily\" "
                 "reason=\"startup still pending; omitted from this turn\"")
MCP_ERROR_LINE = ("2026-12-16T19:18:00.000001Z  ERROR codex_mcp_startup: "
                  "MCP server startup failed server_name=\"reference-langchain\" "
                  "reason=\"connection refused\"")


class _RecordingDispatcher:
    """最小 dispatcher（RunHooks 用）：记录副作用，thread 绑定空操作。"""

    def __init__(self) -> None:
        self.effects: list[tuple[str, str]] = []

    async def thread_bound(self, task_id: str, thread_id: str) -> None:
        pass

    async def record_side_effect(self, run_id: str, kind: str, detail: str,
                                 path: str | None = None) -> None:
        self.effects.append((kind, detail))


def _task_run(name: str) -> tuple[dict, dict, _RecordingDispatcher]:
    ws = os.path.join("tests", "tmp_workspace", f"ws_mcp20_{name}")
    os.makedirs(ws, exist_ok=True)
    task = {"task_id": f"T{name}", "workspace": ws, "instruction": "x",
            "engine_thread_id": None, "writes_authorized": False}
    run = {"run_id": f"R{name}"}
    return task, run, _RecordingDispatcher()


# ---------------------------------------------------------------------------
# 解析 / 配置 / 注册表 单元
# ---------------------------------------------------------------------------

def test_parse_required_servers_default_empty_all_optional():
    """配置默认空 = 全 optional（等价现状降级行为）。"""
    assert parse_required_servers("") == frozenset()
    assert parse_required_servers(None) == frozenset()
    got = parse_required_servers("tavily; reference-langchain ;tavily;")
    assert got == {"tavily", "reference-langchain"}


def test_parse_mcp_startup_line_warn_error_and_skip():
    info = parse_mcp_startup_line(MCP_WARN_LINE)
    assert info == {"server": "tavily", "level": "WARN",
                    "status": "unavailable",
                    "reason": "startup still pending; omitted from this turn"}
    info2 = parse_mcp_startup_line(MCP_ERROR_LINE)
    assert info2["server"] == "reference-langchain"
    assert info2["status"] == "failed"
    assert parse_mcp_startup_line("2026-12-16 INFO app-server: something") is None
    # 非 WARN/ERROR 级别的 codex_mcp_startup 行只过滤、不观测
    assert parse_mcp_startup_line("INFO codex_mcp_startup: available") is None


def test_filter_mcp_startup_lines_keeps_other_noise():
    text = f"boom line\n{MCP_WARN_LINE}\n{MCP_ERROR_LINE}\nkeep"
    assert filter_mcp_startup_lines(text) == "boom line\nkeep"
    assert filter_mcp_startup_lines("") == ""
    assert filter_mcp_startup_lines("plain") == "plain"


def test_registry_snapshot_unobserved_required_is_unknown():
    tiering = McpTiering({"tavily", "missing"})
    tiering.registry.record(server="tavily", status="unavailable", reason="r",
                            level="WARN", run_id="R1")
    snap = tiering.snapshot()
    rows = {r["name"]: r for r in snap["servers"]}
    assert snap["required"] == ["missing", "tavily"]
    assert rows["tavily"]["status"] == "unavailable"
    assert rows["tavily"]["required"] is True
    assert rows["missing"]["status"] == "unknown"
    assert rows["missing"]["required"] is True


# ---------------------------------------------------------------------------
# 观测器：同 server 恰好一条结构化事件；required → fast-fail 原因
# ---------------------------------------------------------------------------

async def test_observer_one_structured_event_per_server():
    tiering = McpTiering({"reference-langchain"})
    task, run, rec = _task_run("obs")
    obs = tiering.new_observer("Robs", RunHooks(task, run, rec))
    for _ in range(3):
        await obs.feed_line(MCP_WARN_LINE)
    await obs.feed_line(MCP_ERROR_LINE)
    assert len(rec.effects) == 2  # tavily 一条 + reference-langchain 一条
    mcp = [json.loads(d) for k, d in rec.effects if k == "mcp_server_unavailable"]
    assert [e["server"] for e in mcp] == ["tavily", "reference-langchain"]
    assert mcp[0]["status"] == "unavailable" and mcp[0]["required"] is False
    assert mcp[1]["status"] == "failed" and mcp[1]["required"] is True
    assert mcp[1]["run_id"] == "Robs"
    assert obs.required_failed == "reference-langchain"
    assert obs.failure_message.startswith("mcp_dependency_failed")
    # 全 optional → 不可用不置 fast-fail 标记（运行继续）
    obs2 = McpTiering(set()).new_observer("Robs2", RunHooks(task, run, rec))
    await obs2.feed_line(MCP_WARN_LINE)
    assert obs2.required_failed is None and obs2.failure_message is None


# ---------------------------------------------------------------------------
# 适配器：optional 继续 / required fast-fail 杀树 / None 原路径不变
# ---------------------------------------------------------------------------

async def test_adapter_optional_mcp_unavailable_run_continues():
    """验收①：optional 不可用 → 运行继续，事件恰好一条且结构化。"""
    tiering = McpTiering(set())
    spawn = FakeSpawn(events=_codex_events(), stderr=MCP_WARN_LINE + "\n")
    adapter = CodexAdapter(cli="codex", spawn=spawn, mcp_tiering=tiering)
    task, run, rec = _task_run("opt")
    result = await adapter.execute(task, run, None, RunHooks(task, run, rec))
    assert result == "done codex"
    mcp = [d for k, d in rec.effects if k == "mcp_server_unavailable"]
    assert len(mcp) == 1
    payload = json.loads(mcp[0])
    assert payload["server"] == "tavily"
    assert payload["status"] == "unavailable"
    assert payload["required"] is False
    assert payload["run_id"] == "Ropt"


async def test_adapter_required_mcp_failure_fast_fails_and_kills_tree():
    """验收②：required 不可用 → EngineError(mcp_dependency_failed…) 且杀子进程树。"""
    tiering = McpTiering({"reference-langchain"})
    spawn = FakeSpawn(events=[], rc=1, stderr=MCP_ERROR_LINE + "\n")
    adapter = CodexAdapter(cli="codex", spawn=spawn, mcp_tiering=tiering)
    task, run, rec = _task_run("req")
    with pytest.raises(EngineError) as ei:
        await adapter.execute(task, run, None, RunHooks(task, run, rec))
    assert str(ei.value).startswith("mcp_dependency_failed")
    assert "reference-langchain" in str(ei.value)
    assert spawn.last_proc.killed is True
    mcp = [d for k, d in rec.effects if k == "mcp_server_unavailable"]
    assert len(mcp) == 1 and json.loads(mcp[0])["required"] is True


async def test_adapter_tiering_none_keeps_original_stderr_path():
    """默认路径（不观测）：stderr 尾部仍走旧 _read_stderr，行为不变。"""
    spawn = FakeSpawn(events=_codex_events(), rc=1, stderr="boom: 权限拒绝")
    adapter = CodexAdapter(cli="codex", spawn=spawn)
    task, run, rec = _task_run("noobs")
    with pytest.raises(EngineError) as ei:
        await adapter.execute(task, run, None, RunHooks(task, run, rec))
    assert "codex 退出码 1" in str(ei.value)
    assert "boom: 权限拒绝" in str(ei.value)
    # 原路径：不产生 MCP 观测事件（shell 副作用事件照常记录）
    assert all(k != "mcp_server_unavailable" for k, _ in rec.effects)


# ---------------------------------------------------------------------------
# API：GET /api/mcp/servers（状态 API，与 #14 协同展示）
# ---------------------------------------------------------------------------

def test_api_mcp_servers_default_no_required_no_observation():
    """默认配置（required 空）且无观测：端点返回空表，不发明状态。"""
    spawn = FakeSpawn(events=_codex_events())
    settings = _settings("mcp-default")
    with TestClient(create_app(settings,
                               {"codex": CodexAdapter(cli="codex", spawn=spawn)})) as c:
        body = c.get("/api/mcp/servers", headers=_headers()).json()
    assert body == {"required": [], "servers": []}


def test_api_mcp_servers_reports_configured_required_unknown():
    """配置了 required 但未观测 → unknown 行（供 #14 状态展示）。"""
    settings = _settings("mcp-req", ld_mcp_required_servers="tavily")
    with TestClient(create_app(settings, {"codex": FakeEngine()})) as c:
        r = c.get("/api/mcp/servers", headers=_headers())
        assert r.status_code == 200
        body = r.json()
    assert body["required"] == ["tavily"]
    rows = {row["name"]: row for row in body["servers"]}
    assert rows["tavily"]["status"] == "unknown"
    assert rows["tavily"]["required"] is True
