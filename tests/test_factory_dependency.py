"""DependencyGate T09 tests — issue 依赖 DAG 校验（TDD 红 → 绿）。

工单 09 验收框（issue 09-dag-validation.md）：
1. 环 / 自依赖 / 未知依赖三类拒绝测试
2. 依赖读取不完整 → 拒绝派发（fail-closed，无默认放行路径）
3. 正文手写 Closes #N 不改变 ready 判定（只有显式依赖边可信）
4. 每次校验失败写事件流水 → tests/test_factory_scheduler.py TestT09DagValidation
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any

import pytest

from app.factory.dependency import (
    DELIVERED_STATES,
    DependencyError,
    DependencyGate,
    validate_dag,
)
from app.factory.store import FactoryStore

REPO = "newkicar/local-dots-factory-test"


@pytest.fixture
def tmp_dir():
    base = Path(__file__).resolve().parent / "tmp_workspace" / "factory_dependency"
    os.makedirs(base, exist_ok=True)
    d = base / uuid.uuid4().hex[:8]
    os.makedirs(d, exist_ok=True)
    return d


@pytest.fixture
async def store(tmp_dir):
    s = FactoryStore(tmp_dir / "factory.db")
    await s.init()
    yield s
    await s.close()


# ============================================================
# 框 1：纯函数校验——环 / 自依赖 / 未知依赖
# ============================================================

class TestValidateDag:

    def test_valid_dag_passes(self):
        assert validate_dag([(6, 5), (6, 4), (5, 4)], {4, 5, 6}) is None

    def test_empty_graph_passes(self):
        assert validate_dag([], set()) is None

    def test_self_dependency_rejected(self):
        with pytest.raises(DependencyError) as ei:
            validate_dag([(5, 5)], {5})
        assert ei.value.reason == "self-dependency"

    def test_unknown_target_rejected(self):
        with pytest.raises(DependencyError) as ei:
            validate_dag([(1, 99)], {1})
        assert ei.value.reason == "unknown-dependency"

    def test_unknown_source_rejected(self):
        with pytest.raises(DependencyError) as ei:
            validate_dag([(9, 1)], {1})
        assert ei.value.reason == "unknown-dependency"

    def test_two_node_cycle_rejected(self):
        with pytest.raises(DependencyError) as ei:
            validate_dag([(100, 101), (101, 100)], {100, 101})
        assert ei.value.reason == "cycle"

    def test_three_node_cycle_rejected(self):
        with pytest.raises(DependencyError) as ei:
            validate_dag([(1, 2), (2, 3), (3, 1)], {1, 2, 3})
        assert ei.value.reason == "cycle"

    def test_diamond_without_cycle_passes(self):
        assert validate_dag([(8, 7), (8, 6), (7, 5), (6, 5)], {5, 6, 7, 8}) is None


# ============================================================
# 框 1：gate 层三类拒绝（真实 store + 显式边）
# ============================================================

class TestGateRejections:

    async def test_self_dependency_rejected_by_gate(self, store):
        await store.register_issue(REPO, None, 101)
        await store.add_dependency(REPO, 101, 101)
        gate = DependencyGate(store)
        with pytest.raises(DependencyError) as ei:
            await gate.unresolved(REPO, 101)
        assert ei.value.reason == "self-dependency"

    async def test_unknown_dependency_rejected_by_gate(self, store):
        await store.register_issue(REPO, None, 102)
        await store.add_dependency(REPO, 102, 999)
        gate = DependencyGate(store)
        with pytest.raises(DependencyError) as ei:
            await gate.unresolved(REPO, 102)
        assert ei.value.reason == "unknown-dependency"

    async def test_cycle_rejected_by_gate(self, store):
        await store.register_issue(REPO, None, 100)
        await store.register_issue(REPO, None, 101)
        await store.add_dependency(REPO, 100, 101)
        await store.add_dependency(REPO, 101, 100)
        gate = DependencyGate(store)
        with pytest.raises(DependencyError) as ei:
            await gate.unresolved(REPO, 100)
        assert ei.value.reason == "cycle"

    async def test_add_dependency_idempotent(self, store):
        await store.register_issue(REPO, None, 4)
        await store.register_issue(REPO, None, 5)
        await store.add_dependency(REPO, 5, 4)
        await store.add_dependency(REPO, 5, 4)
        edges = await store.dependency_edges(REPO)
        assert (5, 4) in edges
        assert edges.count((5, 4)) == 1


# ============================================================
# 框 2：读取不完整 → fail-closed（无默认放行路径）
# ============================================================

class _FaultyStore:
    """读故障 stub：指定读操作抛 RuntimeError（模拟读不完整/读失败）。"""

    def __init__(self, fail_on: str):
        self.fail_on = fail_on

    async def list_issues(self, repo_id: str | None = None, *,
                          state: str | None = None) -> list[dict[str, Any]]:
        if self.fail_on == "issues":
            raise RuntimeError("sqlite3.OperationalError: database is locked")
        return []

    async def dependency_edges(self, repo_id: str) -> list[tuple[int, int]]:
        if self.fail_on == "edges":
            raise RuntimeError("sqlite3.OperationalError: no such table")
        return []


class TestFailClosed:

    @pytest.mark.parametrize("fail_on", ["issues", "edges"])
    async def test_faulty_read_raises_incomplete(self, fail_on):
        gate = DependencyGate(_FaultyStore(fail_on))
        with pytest.raises(DependencyError) as ei:
            await gate.unresolved(REPO, 1)
        assert ei.value.reason == "incomplete-read"

    @pytest.mark.parametrize("fail_on", ["issues", "edges"])
    async def test_fault_never_returns_empty_pass(self, fail_on):
        """框 2 核心：读故障时 gate 必须拒绝，绝不回 []（无默认放行路径）。"""
        gate = DependencyGate(_FaultyStore(fail_on))
        with pytest.raises(DependencyError, match="incomplete-read"):
            await gate.unresolved(REPO, 1)


# ============================================================
# gate 正常语义：已交付态解锁、仅直接依赖阻塞
# ============================================================

async def _drive_to_done(store: FactoryStore, gh_no: int) -> None:
    """登记 issue 并推到 DONE（§6.3 合法状态链）。"""
    issue = await store.register_issue(REPO, None, gh_no)
    for state in ("READY", "CLAIMED", "DEVELOPING", "PR_OPEN", "WAITING_CI",
                  "MERGE_READY", "MERGING", "VERIFYING_BASE", "DONE"):
        await store.transition_issue(issue["issue_id"], state)


class TestGateUnresolved:

    async def test_no_edges_means_no_unresolved(self, store):
        await store.register_issue(REPO, None, 6)
        gate = DependencyGate(store)
        assert await gate.unresolved(REPO, 6) == []

    async def test_pending_dependency_blocks(self, store):
        await store.register_issue(REPO, None, 5)
        await store.register_issue(REPO, None, 6)
        await store.add_dependency(REPO, 6, 5)
        gate = DependencyGate(store)
        assert await gate.unresolved(REPO, 6) == [5]

    async def test_delivered_dependency_unlocks(self, store):
        assert sorted(DELIVERED_STATES) == ["CLEANED", "CLEANUP_ELIGIBLE", "DONE"]
        await _drive_to_done(store, 5)
        await store.register_issue(REPO, None, 6)
        await store.add_dependency(REPO, 6, 5)
        gate = DependencyGate(store)
        assert await gate.unresolved(REPO, 6) == []

    async def test_only_direct_dependencies_block(self, store):
        # 6→5→4：4 未交付但只是 6 的传递依赖；T09 只校验直接依赖
        await store.register_issue(REPO, None, 4)
        await store.register_issue(REPO, None, 5)
        await store.register_issue(REPO, None, 6)
        await store.add_dependency(REPO, 5, 4)
        await store.add_dependency(REPO, 6, 5)
        gate = DependencyGate(store)
        assert await gate.unresolved(REPO, 6) == [5]


# ============================================================
# 框 3：正文手写 Closes #N 不改变 ready 判定（构造保证）
# ============================================================

class TestBodyIrrelevant:

    async def test_body_closes_text_creates_no_edge(self, store):
        # issue 7 正文手写 "Closes #5"：store 中无显式边，5 未交付也不解锁 7
        await store.register_issue(REPO, None, 5)
        await store.register_issue(REPO, None, 7)
        gate = DependencyGate(store)
        assert await gate.unresolved(REPO, 7) == []
        assert (7, 5) not in await store.dependency_edges(REPO)

    async def test_explicit_edge_still_blocks_when_body_says_closed(self, store):
        # 6 对 5 有显式依赖且 5 未交付：正文手写 Closes #5 不能解锁
        await store.register_issue(REPO, None, 5)
        await store.register_issue(REPO, None, 6)
        await store.add_dependency(REPO, 6, 5)
        gate = DependencyGate(store)
        assert await gate.unresolved(REPO, 6) == [5]
