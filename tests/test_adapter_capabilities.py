'''票 09/10：适配器能力面。

base.EngineAdapter.capabilities() 基类安全默认（全 False，#169 起含
action_reporting；无事件源的引擎继承基类默认）；FakeEngine 如实声明支持
动作上报；Jarvis 如实上报能力面（action_reporting=False：无事件流）；
显式非默认 jarvis profile → 显式 EngineError（绝不静默回退 default）；
默认路径行为不变（现有测试锁死）。
'''
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

from app.adapters.base import EngineAdapter, EngineCapabilities, EngineError
from app.adapters.cline import ClineAdapter
from app.adapters.codex import CodexAdapter
from app.adapters.jarvis import JarvisAdapter
from app.adapters.opencode import OpenCodeAdapter
from tests.fakes import FakeEngine

BASE = Path(__file__).resolve().parent
TMP = BASE / "tmp_workspace" / "caps09"


# execute 单测用最小 hooks（execute 路径不回调 hooks）
class _Hooks:
    async def thread_bound(self, tid: str) -> None:
        ...

    async def side_effect(self, kind: str, detail: str, path: str | None = None) -> None:
        ...


def _ws() -> str:
    os.makedirs(TMP / "ws", exist_ok=True)
    return str(TMP / "ws")


def _run() -> dict[str, Any]:
    return {"run_id": "run-1", "attempt": 1, "decision": None, "pending_op": None}


class _NoCallAgent:
    # 非默认 profile 绝不得执行引擎（静默回退 default 即失败）
    async def ainvoke(self, payload: Any, config: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("非默认 profile 绝不得执行引擎（静默回退 default 即失败）")


def _adapter() -> JarvisAdapter:
    async def factory(ws: str, ckpt: Any) -> _NoCallAgent:
        return _NoCallAgent()

    return JarvisAdapter(TMP / "chk.db", agent_factory=factory)


# ---------- 基类安全默认：无事件源引擎能力面全 False（#169 起含 action_reporting） ----------
class _BareEngine(EngineAdapter):
    """最小具体引擎（不覆写 capabilities）：验证基类安全默认。"""

    async def ensure_thread(self, task, run, hooks):
        return None

    async def execute(self, task, run, thread, hooks, *, resume_note=None):
        return ""


def test_base_capabilities_default_all_false():
    caps = _BareEngine().capabilities()
    assert caps == {"agent_discovery": False, "direct_profile_invocation": False,
                    "action_reporting": False}
    assert hasattr(EngineAdapter, "capabilities")
    # #169：FakeEngine 如实声明支持动作上报（execute 发确定性动作链）
    assert FakeEngine().capabilities()["action_reporting"] is True


# ---------- #94 契约：四引擎能力面键集/值类型不超 EngineCapabilities ----------
def test_adapters_capabilities_conform_to_contract():
    contract_keys = set(EngineCapabilities.__annotations__)
    assert contract_keys == {
        "agent_discovery", "direct_profile_invocation", "thread_resume",
        "invocation_modes", "non_default_profile_policy", "action_reporting",
    }
    for caps in (
        CodexAdapter().capabilities(),
        ClineAdapter().capabilities(),
        OpenCodeAdapter().capabilities(),
        _adapter().capabilities(),
    ):
        assert set(caps) <= contract_keys, set(caps) - contract_keys
        assert isinstance(caps.get("agent_discovery", False), bool)
        assert isinstance(caps.get("thread_resume", False), bool)
        assert isinstance(caps.get("action_reporting", False), bool)
        modes = caps.get("invocation_modes", {})
        assert all(m in ("direct", "delegated_only") for m in modes.values())


# ---------- #169：动作上报能力如实标记（有事件源 → True；jarvis 无 → False） ----------
def test_action_reporting_honest_per_engine():
    assert CodexAdapter().capabilities()["action_reporting"] is True
    assert ClineAdapter().capabilities()["action_reporting"] is True
    assert OpenCodeAdapter().capabilities()["action_reporting"] is True
    assert _adapter().capabilities()["action_reporting"] is False


# ---------- jarvis 如实上报能力面 ----------
def test_jarvis_capabilities_honest():
    caps = _adapter().capabilities()
    assert caps["agent_discovery"] is False
    assert caps["direct_profile_invocation"] is False
    assert caps["non_default_profile_policy"] == "explicit_failure"


# ---------- 显式非默认 jarvis profile → 显式 EngineError（不触达引擎） ----------
def test_jarvis_non_default_profile_explicit_failure():
    a = _adapter()
    task = {"task_id": "t1", "instruction": "x", "workspace": _ws(),
            "engine_profile_id": "custom-profile"}
    try:
        asyncio.run(a.execute(task, _run(), "t1", _Hooks()))
    except EngineError as e:
        msg = str(e)
        assert "custom-profile" in msg and "不静默回退" in msg
    else:
        raise AssertionError("非默认 profile 必须显式 EngineError")


# ---------- 默认路径行为不变：无 profile / profile=default 均放行 ----------
def test_jarvis_default_profile_path_unchanged():
    class _OkAgent:
        def __init__(self) -> None:
            self.called = 0

        async def ainvoke(self, payload: Any, config: dict[str, Any]) -> dict[str, Any]:
            self.called += 1
            return {"messages": [{"role": "ai", "content": "done"}]}

    agent = _OkAgent()

    async def factory(ws: str, ckpt: Any) -> _OkAgent:
        return agent

    a = JarvisAdapter(TMP / "chk.db", agent_factory=factory)
    task = {"task_id": "t2", "instruction": "x", "workspace": _ws(),
            "engine_profile_id": "default"}
    assert asyncio.run(a.execute(task, _run(), "t2", _Hooks())) == "done"
    task2 = {"task_id": "t3", "instruction": "x", "workspace": _ws()}
    assert asyncio.run(a.execute(task2, _run(), "t3", _Hooks())) == "done"
    assert agent.called == 2


# ---------- codex 如实上报能力面（票 10） ----------
def test_codex_capabilities_honest():
    caps = CodexAdapter().capabilities()
    assert caps["agent_discovery"] is True
    assert caps["direct_profile_invocation"] == "default_only"
    assert caps["invocation_modes"]["default"] == "direct"
    assert caps["invocation_modes"]["worker"] == "delegated_only"
    assert caps["invocation_modes"]["explorer"] == "delegated_only"
    assert caps["invocation_modes"]["custom"] == "delegated_only"
    assert caps["non_default_profile_policy"] == "explicit_failure"


# ---------- delegated_only 顶层调用 → 显式 EngineError（CLI 绝不启动） ----------
def test_codex_delegated_only_top_level_explicit_failure():
    spawned: list = []

    async def spawn(cmd: list, cwd: str, env: dict | None = None):
        spawned.append(cmd)
        raise AssertionError("delegated_only profile 绝不得启动 CLI")

    a = CodexAdapter(cli="codex", spawn=spawn)
    task = {"task_id": "t9", "instruction": "x", "workspace": _ws(),
            "engine_profile_id": "worker"}
    try:
        asyncio.run(a.execute(task, _run(), None, _Hooks()))
    except EngineError as e:
        msg = str(e)
        assert "worker" in msg and "显式拒绝" in msg
    else:
        raise AssertionError("delegated_only 顶层调用必须显式 EngineError")
    assert not spawned, "CLI 子进程不得启动（不发明无效旗标）"
