"""T14 测试：近合并 rebase 与冲突处理（受控 rebase + 单写者租约 + 成本阈值）。

验收框对照（工单 14 四框）：
- 框 1 单写者：test_second_party_refused_by_lease
- 框 2 force-with-lease 形状且仅自己分支：test_green_path_pushes_force_with_lease
  + test_refuses_unsafe_branches
- 框 3 冲突/推送失败 → BLOCKED + 事件：test_conflict_blocks_issue
  + test_push_failure_blocks_issue
- 框 4 近合并判定规则（成本阈值 MAX_BASE_COST）：test_base_unmoved_skips
  + test_cost_exceeded_skips
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest

from app.factory.rebase import MAX_BASE_COST, RebaseController
from app.factory.store import FactoryStore
from app.factory.worktrees import GitResult
from tests.test_factory_merge_controller import _register_project
from tests.test_factory_scheduler import CLONE, REPO, WTS, FakeGit

GH_NO = 219
BRANCH = "factory/issue-219"
WT_PATH = r"C:\wt\r219"
OLD_SHA = "a" * 40
PUSH_FLAG = "--force-with-lease=refs/heads/" + BRANCH + ":" + OLD_SHA
_LS_REMOTE_OUT = OLD_SHA + "\trefs/heads/" + BRANCH + "\n"


@pytest.fixture
def tmp_dir():
    base = Path(__file__).resolve().parent / "tmp_workspace" / "factory_rebase"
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


def _ctrl(store: FactoryStore, fake: FakeGit) -> RebaseController:
    return RebaseController(store, None, fake)


async def _setup_merge_ready(store: FactoryStore, gh_no: int = GH_NO,
                             branch: str | None = None,
                             to_merge_ready: bool = True) -> str:
    """登记项目 + issue，推进到 MERGE_READY（或前一站），并登记活跃 worktree。"""
    await _register_project(store, REPO, CLONE, WTS)
    issue = await store.register_issue(REPO, None, gh_no)
    iid = issue["issue_id"]
    for state in ("READY", "CLAIMED", "DEVELOPING", "PR_OPEN", "WAITING_CI"):
        await store.transition_issue(iid, state)
    if to_merge_ready:
        await store.transition_issue(iid, "MERGE_READY")
    if branch is None:
        branch = f"factory/issue-{gh_no}"
    wt = f"C:\\wt\\r{gh_no}"
    await store.record_worktree(iid, wt, branch, idem_key="wt:" + iid)
    await store.set_worktree_state(iid, wt, "ready", idem_key="wt-ready:" + iid)
    return iid


class TestNearMergeRebase:

    async def test_green_path_pushes_force_with_lease(self, store):
        """验收框 2：推送形状为 force-with-lease，仅限自己分支；成功 → WAITING_CI。"""
        iid = await _setup_merge_ready(store)
        fake = FakeGit(queues={
            "rev-list --count": [GitResult(True, 0, "2\n", "")],
            "ls-remote origin": [GitResult(True, 0, _LS_REMOTE_OUT, "")],
        })
        res = await _ctrl(store, fake).run(iid)
        assert res["rebased"] is True
        assert res["reason"] == "ok"
        assert res["cost"] == 2
        assert res["old_sha"] == OLD_SHA
        assert (await store.get_issue(iid))["state"] == "WAITING_CI"
        evs = await store.events("rebase_pushed", iid)
        assert len(evs) == 1
        assert evs[0]["result"] == f"old={OLD_SHA};cost=2;branch={BRANCH}"
        pushes = [c for c in fake.calls if len(c) > 2 and c[2] == "push"]
        assert pushes == [("-C", WT_PATH, "push", PUSH_FLAG, "origin", BRANCH)]
        assert await store.lease_holder("wt:" + iid) is None

    async def test_second_party_refused_by_lease(self, store):
        """验收框 1：第二方持有 worktree 租约时 rebase 被拒，零 git 调用。"""
        iid = await _setup_merge_ready(store)
        assert await store.acquire_lease("wt:" + iid, "worktree-manager", 300.0)
        fake = FakeGit()
        res = await _ctrl(store, fake).run(iid)
        assert res == {"rebased": False, "reason": "lease-busy"}
        assert fake.calls == []
        evs = await store.events("rebase_refused", iid)
        assert len(evs) == 1
        assert evs[0]["result"] == "lease-busy;holder=worktree-manager"
        assert (await store.get_issue(iid))["state"] == "MERGE_READY"

    async def test_base_unmoved_skips(self, store):
        """验收框 4：成本 0 → base 未动，跳过（不 rebase 不推送）。"""
        iid = await _setup_merge_ready(store)
        fake = FakeGit(queues={"rev-list --count": [GitResult(True, 0, "0\n", "")]})
        res = await _ctrl(store, fake).run(iid)
        assert res == {"rebased": False, "reason": "base-unmoved", "cost": 0}
        evs = await store.events("rebase_skipped", iid)
        assert len(evs) == 1 and evs[0]["result"] == "base-unmoved"
        assert [c for c in fake.calls if len(c) > 2 and c[2] in ("rebase", "push")] == []
        assert (await store.get_issue(iid))["state"] == "MERGE_READY"

    async def test_cost_exceeded_skips(self, store):
        """验收框 4：成本超阈值（>MAX_BASE_COST）→ 跳过，避免 rebase 成本过高。"""
        cost = MAX_BASE_COST + 3
        iid = await _setup_merge_ready(store)
        fake = FakeGit(queues={
            "rev-list --count": [GitResult(True, 0, str(cost) + "\n", "")]})
        res = await _ctrl(store, fake).run(iid)
        assert res == {"rebased": False, "reason": "cost-exceeded", "cost": cost}
        evs = await store.events("rebase_skipped", iid)
        assert len(evs) == 1
        assert evs[0]["result"] == f"cost-exceeded;cost={cost};max={MAX_BASE_COST}"
        assert [c for c in fake.calls if len(c) > 2 and c[2] in ("rebase", "push")] == []

    async def test_conflict_blocks_issue(self, store):
        """验收框 3：rebase 冲突 → abort 复原 + BLOCKED + rebase_conflict 事件。"""
        iid = await _setup_merge_ready(store)
        fake = FakeGit(queues={
            "rev-list --count": [GitResult(True, 0, "2\n", "")],
            "ls-remote origin": [GitResult(True, 0, _LS_REMOTE_OUT, "")],
            "rebase origin/main": [GitResult(
                False, 1, "", "CONFLICT (content): Merge conflict in a.py")],
        })
        res = await _ctrl(store, fake).run(iid)
        assert res == {"rebased": False, "reason": "conflict", "cost": 2}
        assert (await store.get_issue(iid))["state"] == "BLOCKED"
        evs = await store.events("rebase_conflict", iid)
        assert len(evs) == 1 and "CONFLICT" in evs[0]["result"]
        assert [c for c in fake.calls if len(c) > 2 and c[2] == "rebase"
                and c[3] == "--abort"]
        assert [c for c in fake.calls if len(c) > 2 and c[2] == "push"] == []

    async def test_push_failure_blocks_issue(self, store):
        """验收框 3：推送失败 → abort + BLOCKED + rebase_push_failed 事件。"""
        iid = await _setup_merge_ready(store)
        fake = FakeGit(queues={
            "rev-list --count": [GitResult(True, 0, "2\n", "")],
            "ls-remote origin": [GitResult(True, 0, _LS_REMOTE_OUT, "")],
            "push " + PUSH_FLAG: [GitResult(False, 1, "", "remote rejected (stale info)")],
        })
        res = await _ctrl(store, fake).run(iid)
        assert res == {"rebased": False, "reason": "push-failed", "cost": 2}
        assert (await store.get_issue(iid))["state"] == "BLOCKED"
        evs = await store.events("rebase_push_failed", iid)
        assert len(evs) == 1 and ("old=" + OLD_SHA) in evs[0]["result"]
        assert [c for c in fake.calls if len(c) > 2 and c[2] == "rebase"
                and c[3] == "--abort"]

    async def test_refuses_non_merge_ready_state(self, store):
        """只收 MERGE_READY 的近合并候选；WAITING_CI 不在 rebase 范围。"""
        iid = await _setup_merge_ready(store, to_merge_ready=False)
        fake = FakeGit()
        res = await _ctrl(store, fake).run(iid)
        assert res == {"rebased": False, "reason": "state-waiting_ci"}
        assert fake.calls == []
        evs = await store.events("rebase_refused", iid)
        assert len(evs) == 1 and evs[0]["result"] == "state-waiting_ci"

    async def test_refuses_unsafe_branches(self, store):
        """验收框 2：分支必须恰为 factory/issue-<N>；非工厂分支与集成分支 main 均拒。"""
        for gh_no, branch in ((220, "feature/xyz"), (221, "main")):
            iid = await _setup_merge_ready(store, gh_no=gh_no, branch=branch)
            fake = FakeGit()
            res = await _ctrl(store, fake).run(iid)
            assert res == {"rebased": False, "reason": "unsafe-branch"}
            assert fake.calls == []
            evs = await store.events("rebase_refused", iid)
            assert len(evs) == 1 and "unsafe-branch" in evs[0]["result"]
# ============================================================
# T23b：probe_cost 零副作用预探测（不走租约、不触发 rebase）
# ============================================================


def _ok_queues(stdout: str = "2\n") -> dict:
    return {
        "fetch origin": [GitResult(True, 0, "", "")],
        "rev-list --count": [GitResult(True, 0, stdout, "")],
    }


class TestT23bProbeCost:
    """probe_cost 闸门顺序：state/project/worktree/branch/fetch/rev-list；
    不可判定返回 None，且闸门前零 git 调用（不消耗远端）。"""

    async def test_waiting_ci_cost_two(self, store):
        iid = await _setup_merge_ready(store, gh_no=230, to_merge_ready=False)
        fake = FakeGit(queues=_ok_queues())
        assert await _ctrl(store, fake).probe_cost(iid) == 2

    async def test_merge_ready_cost_two_and_max_cost(self, store):
        iid = await _setup_merge_ready(store, gh_no=231, to_merge_ready=True)
        ctrl = _ctrl(store, FakeGit(queues=_ok_queues()))
        assert await ctrl.probe_cost(iid) == 2
        assert ctrl.max_cost == MAX_BASE_COST == 3

    async def test_unknown_issue_zero_git_calls(self, store):
        fake = FakeGit()
        assert await _ctrl(store, fake).probe_cost("no-such-issue") is None
        assert fake.calls == []

    async def test_state_gate_ready_returns_none(self, store):
        await _register_project(store, REPO, CLONE, WTS)
        issue = await store.register_issue(REPO, None, 232)
        await store.transition_issue(issue["issue_id"], "READY")
        fake = FakeGit()
        assert await _ctrl(store, fake).probe_cost(issue["issue_id"]) is None
        assert fake.calls == []

    async def test_project_gate_no_fk_enforced(self, store):
        # register_issue 不强制 project 外键：探测在 project 门 fail-closed。
        issue = await store.register_issue(REPO, None, 233)
        iid = issue["issue_id"]
        for state in ("READY", "CLAIMED", "DEVELOPING", "PR_OPEN", "WAITING_CI"):
            await store.transition_issue(iid, state)
        fake = FakeGit()
        assert await _ctrl(store, fake).probe_cost(iid) is None
        assert fake.calls == []

    async def test_worktree_closed_gate(self, store):
        iid = await _setup_merge_ready(store, gh_no=234, to_merge_ready=False)
        await store.set_worktree_state(iid, r"C:\wt\r234", "closed",
                                      idem_key="wt-closed:234")
        fake = FakeGit()
        assert await _ctrl(store, fake).probe_cost(iid) is None
        assert fake.calls == []

    async def test_dual_worktree_gate(self, store):
        iid = await _setup_merge_ready(store, gh_no=235, to_merge_ready=False)
        await store.record_worktree(iid, r"C:\wt\r235b", "factory/issue-235",
                                    idem_key="wt2:235")
        fake = FakeGit()
        assert await _ctrl(store, fake).probe_cost(iid) is None
        assert fake.calls == []

    async def test_branch_mismatch_gate(self, store):
        iid = await _setup_merge_ready(store, gh_no=236, branch="feature/x",
                                       to_merge_ready=False)
        fake = FakeGit()
        assert await _ctrl(store, fake).probe_cost(iid) is None
        assert fake.calls == []

    async def test_fetch_failure_gate(self, store):
        iid = await _setup_merge_ready(store, gh_no=237, to_merge_ready=False)
        fake = FakeGit(queues={"fetch origin": [GitResult(False, 1, "", "")]})
        assert await _ctrl(store, fake).probe_cost(iid) is None

    async def test_rev_list_failure_gate(self, store):
        iid = await _setup_merge_ready(store, gh_no=238, to_merge_ready=False)
        fake = FakeGit(queues={
            "fetch origin": [GitResult(True, 0, "", "")],
            "rev-list --count": [GitResult(False, 1, "", "")],
        })
        assert await _ctrl(store, fake).probe_cost(iid) is None

    async def test_empty_rev_list_stdout_cost_zero(self, store):
        iid = await _setup_merge_ready(store, gh_no=239, to_merge_ready=False)
        fake = FakeGit(queues=_ok_queues(""))
        assert await _ctrl(store, fake).probe_cost(iid) == 0
