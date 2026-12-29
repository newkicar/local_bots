"""#70 测试战役身份：coordinator / tester（带维度参数），仿 captain/reviewer/planner 模式。

描述符构造与引擎解析复用 scheduler 的 #50 身份泛化设施
（_identity_descriptor / resolve_factory_engine；工厂包内私有复用，
先例见 janitor 引用 integration_breaker._MERGED_RE）：
- agent_id 形态：<engine>:coordinator / <engine>:tester:<dimension>
- builtin → 初始 trusted+available，幂等登记（upsert_agent change_kind=metadata）
- 启动登记入口：ensure_coordinator_identity / ensure_tester_identities
  （main.py lifespan 与 captain/reviewer/planner 同段调用，失败只记日志）
"""
from __future__ import annotations

from typing import Any

from app.factory.scheduler import (
    _engine_display,
    _identity_descriptor,
    _norm_engine,
    resolve_factory_engine,
)
from app.factory.testing.models import DIMENSION_LABELS, DIMENSIONS

#: 战役协调者描述（编排/汇总/建缺陷/开 PR 均为机器动作，不改业务代码）
COORDINATOR_DESCRIPTION = (
    "软件工厂测试战役协调者：编排多维度测试 run、汇总结构化报告、"
    "缺陷建单与 tests-only PR（机器执行面，不改业务源码）")

#: 测试员描述（单维度独立 worktree；只写测试代码与报告）
TESTER_DESCRIPTION = (
    "软件工厂蜂群测试 Tester：在独立 worktree 内按单一维度编写并运行测试，"
    "产出结构化报告（只写测试代码与报告目录，禁改业务源码、禁降测试标准）")


def coordinator_agent_id(engine: str) -> str:
    """Coordinator 身份 ID（<engine>:coordinator；空值回落 codex）。"""
    return f"{_norm_engine(engine) or 'codex'}:coordinator"


def tester_agent_id(engine: str, dimension: str) -> str:
    """Tester 身份 ID（<engine>:tester:<dimension>；带维度参数）。"""
    return f"{_norm_engine(engine) or 'codex'}:tester:{dimension}"


def build_coordinator_descriptor(engine: str) -> dict[str, Any]:
    """构造 Coordinator 身份描述符（engine 跟随入参）。"""
    eng = _norm_engine(engine) or "codex"
    return _identity_descriptor(eng, role="coordinator",
                                name=f"{_engine_display(eng)} Test Coordinator",
                                description=COORDINATOR_DESCRIPTION)


def build_tester_descriptor(engine: str, dimension: str) -> dict[str, Any]:
    """构造 Tester 身份描述符（每维度一个身份，source_id 带维度）。"""
    eng = _norm_engine(engine) or "codex"
    label = DIMENSION_LABELS.get(dimension, dimension)
    desc = _identity_descriptor(eng, role=f"tester:{dimension}",
                                name=f"{_engine_display(eng)} Tester·{label}",
                                description=TESTER_DESCRIPTION)
    desc["source_id"] = f"tester:{dimension}"
    return desc


async def ensure_coordinator_identity(catalog: Any,
                                      engine: str | None = None) -> dict[str, Any]:
    """幂等把内置 Coordinator 登记进 AgentCatalog（builtin → trusted+available）。"""
    return await catalog.upsert_agent(
        build_coordinator_descriptor(resolve_factory_engine(engine)),
        change_kind="metadata")


async def ensure_tester_identities(catalog: Any,
                                   engine: str | None = None
                                   ) -> list[dict[str, Any]]:
    """幂等登记全部维度的内置 Tester 身份（7 个维度各一）。"""
    eng = resolve_factory_engine(engine)
    return [await catalog.upsert_agent(
        build_tester_descriptor(eng, dim), change_kind="metadata")
        for dim in DIMENSIONS]
