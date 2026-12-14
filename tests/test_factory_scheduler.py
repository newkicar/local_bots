"""FactoryScheduler T08 tests — single-issue vertical slice (TDD red → green).

6 acceptance boxes (issue 08-single-issue-vertical-slice.md):
1. Non-ready issue is NOT dispatched (flag off / CI red / CI pending / CI stale / deps / state=PLANNING)
2. Ready issue full chain succeeds (fake runner / pilot repo, evidence left)
3. Task/Thread/Run three-layer id separation maintained (engine_thread_id written at creation)
4. Each issue gets exactly one independent PR
5. Sandbox default conservative: write tasks carry writes_authorized, non-write do not
6. CodexAdapter invocation mode zero difference from existing behavior
"""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

import pytest

from app.agents.catalog import AgentCatalog
from app.factory.dependency import DependencyGate
from app.factory.github import GhResult, GitHubGateway
from app.factory.scheduler import FactoryScheduler, ensure_captain_identity
from app.factory.store import FactoryStore
from app.factory.worktrees import GitResult, WorktreeManager
from app.task_manager import TaskManager

REPO = "newkicar/local-dots-factory-test"
CLONE = r"C:\clones\test"
WTS = r"C:\clones\test\wts"

# ============================================================
# Fake Gh runner
# ============================================================

class FakeGh:
    """Records argv; dispatches by shape; check_runs / pr queues assignable."""

    def __init__(self):
        self.calls: list[tuple] = []
        self.check_runs: list[dict] = []
        self.pr_results: list[dict] = []
        self.pr_fail: bool = False

    async def run(self, args: list[str], *, timeout: float = 60.0) -> GhResult:
        a = tuple(args)
        self.calls.append(a)
        if a[0] == "--version":
            return GhResult(True, 0, "gh version 2.60.0\n", "")
        if a[0] == "auth" and a[1] == "status":
            return GhResult(True, 0, "Logged in to github.com as newkicar\n", "")
        if a[0] == "api" and any("check-runs" in x for x in a):
            return GhResult(True, 0, json.dumps({"check_runs": self.check_runs}), "")
        if a[0] == "pr" and a[1] == "create":
            if self.pr_fail:
                return GhResult(False, 1, "", "gh: PR creation failed (simulated)")
            if self.pr_results:
                return GhResult(True, 0, json.dumps(self.pr_results.pop(0)), "")
            return GhResult(True, 0,
                           json.dumps({"url": "https://github.com/x/y/pull/1", "number": 1}), "")
        return GhResult(True, 0, "{}", "")


# ============================================================
# Fake Git runner
# ============================================================

class FakeGit:
    """Queue-based git runner for worktree + push assertions.

    Queue key = "<verb> <sub>" where verb is args[2] and sub is args[3] after the
    "-C <clone>" prefix, e.g. "worktree list" / "worktree add" / "push -u".
    """

    def __init__(self, queues: dict[str, list] | None = None):
        self.queues: dict[str, list] = queues or {}
        self.calls: list[tuple] = []

    @staticmethod
    def _key(args: list[str]) -> str | None:
        if not args or args[0] != "-C":
            return None
        verb = args[2] if len(args) > 2 else None
        sub = args[3] if len(args) > 3 else None
        return f"{verb} {sub}" if sub else verb

    async def run(self, args: list[str], *, timeout: float = 120.0) -> GitResult:
        args = tuple(args)
        self.calls.append(args)
        key = FakeGit._key(list(args))
        if key and self.queues.get(key):
            return self.queues[key].pop(0)
        return GitResult(True, 0, "", "")


# ============================================================
# Fixtures
# ============================================================

@pytest.fixture
def tmp_dir():
    base = Path(__file__).resolve().parent / "tmp_workspace" / "factory_scheduler"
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


@pytest.fixture
async def tm(tmp_dir):
    t = TaskManager(tmp_dir / "tasks.db")
    await t.open()
    yield t
    await t.close()


@pytest.fixture
async def catalog(tmp_dir):
    c = AgentCatalog(tmp_dir / "tasks.db")
    await c.open()
    yield c
    await c.close()


# ============================================================
# Helpers
# ============================================================

async def _make_ready_issue(store: FactoryStore, gh_no: int = 1) -> str:
    """Register project + issue in READY state; return issue_id."""
    await store.upsert_project(REPO, name="test-repo", default_branch="main",
                               local_clone_path=CLONE, worktree_root=WTS,
                               base_ref="main")
    await store.set_feature_flags(REPO, enabled=True)
    issue = await store.register_issue(REPO, None, gh_no)
    await store.transition_issue(issue["issue_id"], "READY")
    return issue["issue_id"]


async def _make_nonready_issue(store: FactoryStore, state: str = "PLANNING",
                               gh_no: int = 2) -> str:
    await store.upsert_project(REPO, name="test-repo", default_branch="main",
                               local_clone_path=CLONE, worktree_root=WTS,
                               base_ref="main")
    await store.set_feature_flags(REPO, enabled=True)
    issue = await store.register_issue(REPO, None, gh_no)
    if state != "PLANNING":
        await store.transition_issue(issue["issue_id"], state)
    return issue["issue_id"]

async def _make_flag_off_issue(store: FactoryStore, gh_no: int = 10) -> str:
    await store.upsert_project(REPO, name="test-repo", default_branch="main",
                               local_clone_path=CLONE, worktree_root=WTS,
                               base_ref="main")
    await store.set_feature_flags(REPO, enabled=False)
    issue = await store.register_issue(REPO, None, gh_no)
    await store.transition_issue(issue["issue_id"], "READY")
    return issue["issue_id"]

def _scheduler(store, gw, wtm, tm, git, **kw):
    return FactoryScheduler(store, gw, wtm, tm, git_runner=git, **kw)


# ============================================================
# Box 1: Non-ready NOT dispatched
# ============================================================

class TestNonReadyNotDispatched:

    async def test_flag_off(self, store, tm, catalog, tmp_dir):
        issue_id = await _make_flag_off_issue(store, gh_no=10)
        gh = FakeGh()
        gw = GitHubGateway(runner=gh)
        git = FakeGit()
        wtm = WorktreeManager(store, git)
        sched = _scheduler(store, gw, wtm, tm, git)

        result = await sched.dispatch(issue_id)
        assert result["dispatched"] is False
        assert "flag" in result["reason"].lower()
        assert not [c for c in git.calls if FakeGit._key(list(c)) == "worktree add"]

    async def test_state_planning_not_dispatched(self, store, tm, catalog, tmp_dir):
        issue_id = await _make_nonready_issue(store, state="PLANNING", gh_no=20)
        gh = FakeGh()
        gw = GitHubGateway(runner=gh)
        git = FakeGit()
        wtm = WorktreeManager(store, git)
        sched = FactoryScheduler(store, gw, wtm, tm, git_runner=git)
        result = await sched.dispatch(issue_id)
        assert result["dispatched"] is False
        assert "PLANNING" in result["reason"]

    async def test_base_ci_red(self, store, tm, catalog, tmp_dir):
        issue_id = await _make_ready_issue(store, gh_no=30)
        gh = FakeGh()
        gh.check_runs = [
            {"check_run_id": 1, "conclusion": "failure", "name": "lint"},
            {"check_run_id": 2, "conclusion": "success", "name": "build"},
        ]
        gw = GitHubGateway(runner=gh)
        git = FakeGit()
        wtm = WorktreeManager(store, git)
        sched = FactoryScheduler(store, gw, wtm, tm, git_runner=git)
        result = await sched.dispatch(issue_id)
        assert result["dispatched"] is False
        assert "failure=1" in result["reason"]

    async def test_base_ci_pending(self, store, tm, catalog, tmp_dir):
        issue_id = await _make_ready_issue(store, gh_no=31)
        gh = FakeGh()
        gh.check_runs = [
            {"check_run_id": 1, "conclusion": None, "name": "ci", "status": "in_progress"}
        ]
        gw = GitHubGateway(runner=gh)
        git = FakeGit()
        wtm = WorktreeManager(store, git)
        sched = FactoryScheduler(store, gw, wtm, tm, git_runner=git)
        result = await sched.dispatch(issue_id)
        assert result["dispatched"] is False
        assert "pending=1" in result["reason"]

    async def test_base_ci_stale_blocks(self, store, tm, catalog, tmp_dir):
        issue_id = await _make_ready_issue(store, gh_no=33)
        gh = FakeGh()
        gh.check_runs = [
            {"check_run_id": 1, "conclusion": "stale", "name": "ci"}
        ]
        gw = GitHubGateway(runner=gh)
        git = FakeGit()
        wtm = WorktreeManager(store, git)
        sched = _scheduler(store, gw, wtm, tm, git)
        result = await sched.dispatch(issue_id)
        assert result["dispatched"] is False
        assert "pending=1" in result["reason"]

    async def test_dependencies_unresolved(self, store, tm, catalog, tmp_dir):
        issue_id = await _make_ready_issue(store, gh_no=32)

        async def _dep_check(repo_id: str, gh_issue_number: int) -> list[int]:
            return [5, 6]

        gh = FakeGh()
        gw = GitHubGateway(runner=gh)
        git = FakeGit()
        wtm = WorktreeManager(store, git)
        sched = FactoryScheduler(store, gw, wtm, tm, git_runner=git,
                                 dependency_check=_dep_check)
        result = await sched.dispatch(issue_id)
        assert result["dispatched"] is False
        assert "dep" in result["reason"].lower()


# ============================================================
# Box 2: Ready full chain
# ============================================================

class TestReadyFullChain:

    async def test_full_chain_success(self, store, tm, catalog, tmp_dir):
        issue_id = await _make_ready_issue(store, gh_no=40)

        gh = FakeGh()
        gh.pr_results = [{"url": "https://github.com/x/y/pull/99", "number": 99}]
        gw = GitHubGateway(runner=gh)
        git = FakeGit({
            "worktree list": [GitResult(True, 0, "", "")],
            "worktree add": [GitResult(True, 0, "", "")],
            "push -u": [GitResult(True, 0, "", "")],
        })
        wtm = WorktreeManager(store, git)

        sched_holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = sched_holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / "tasks2.db", notify=_notify)
        await tm2.open()
        sched = FactoryScheduler(store, gw, wtm, tm2, git_runner=git)
        sched_holder["sched"] = sched

        result = await sched.dispatch(issue_id)
        assert result["dispatched"] is True
        task_id = result["task_id"]

        await tm2.transition_task(task_id, "running")
        await tm2.transition_task(task_id, "completed")
        got = await store.get_issue(issue_id)
        assert got["state"] == "PR_OPEN"

        pr_calls = [c for c in gh.calls if c[0] == "pr" and c[1] == "create"]
        assert len(pr_calls) == 1
        pr_body = pr_calls[0][pr_calls[0].index("--body") + 1]
        assert "Closes #40" in pr_body
        push_calls = [c for c in git.calls if c[2] == "push"]
        assert len(push_calls) == 1
        await tm2.close()

    async def test_task_failure_marks_blocked(self, store, tm, catalog, tmp_dir):
        issue_id = await _make_ready_issue(store, gh_no=41)
        gh = FakeGh()
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)

        sched_holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = sched_holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / "tasks3.db", notify=_notify)
        await tm2.open()
        sched = FactoryScheduler(store, gw, wtm, tm2, git_runner=git)
        sched_holder["sched"] = sched

        result = await sched.dispatch(issue_id)
        assert result["dispatched"] is True
        task_id = result["task_id"]

        await tm2.transition_task(task_id, "failed", error="build error: syntax")
        got = await store.get_issue(issue_id)
        assert got["state"] == "BLOCKED"
        await tm2.close()


# ============================================================
# Box 3: Three-layer id separation
# ============================================================

class TestThreeLayerIds:

    async def test_ids_distinct(self, store, tm, catalog, tmp_dir):
        issue_id = await _make_ready_issue(store, gh_no=50)
        gh = FakeGh()
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)
        sched = FactoryScheduler(store, gw, wtm, tm, git_runner=git)
        result = await sched.dispatch(issue_id)

        task_id = result["task_id"]
        run_id = result["run_id"]
        branch = result["branch"]
        thread_id = "codex-thread-t08-50"
        await tm.set_task_thread(task_id, thread_id)
        got = await tm.get_task(task_id)
        assert got["engine_thread_id"] == thread_id

        assert task_id.startswith("T")
        assert run_id.startswith("R")
        for left, right in ((task_id, run_id), (task_id, branch),
                            (task_id, thread_id), (run_id, branch),
                            (run_id, thread_id), (branch, thread_id)):
            assert left != right, f"{left!r} == {right!r}"


# ============================================================
# Box 4: One issue = one PR
# ============================================================

class TestOneIssueOnePr:

    async def test_two_issues_two_prs(self, store, tm, catalog, tmp_dir):
        issue1 = await _make_ready_issue(store, gh_no=60)
        issue2 = await _make_ready_issue(store, gh_no=61)

        gh = FakeGh()
        gh.pr_results = [
            {"url": "https://github.com/x/y/pull/101", "number": 101},
            {"url": "https://github.com/x/y/pull/102", "number": 102},
        ]
        gw = GitHubGateway(runner=gh)
        git = FakeGit({
            "worktree list": [GitResult(True, 0, "", "")] * 4,
            "worktree add": [GitResult(True, 0, "", "")] * 2,
            "push -u": [GitResult(True, 0, "", "")] * 2,
        })
        wtm = WorktreeManager(store, git)

        sched_holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = sched_holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / "tasks4.db", notify=_notify)
        await tm2.open()
        sched = FactoryScheduler(store, gw, wtm, tm2, git_runner=git)
        sched_holder["sched"] = sched

        r1 = await sched.dispatch(issue1)
        r2 = await sched.dispatch(issue2)
        assert r1["dispatched"] and r2["dispatched"]
        assert r1["branch"] == "factory/issue-60"
        assert r2["branch"] == "factory/issue-61"

        await tm2.transition_task(r1["task_id"], "running")
        await tm2.transition_task(r1["task_id"], "completed")
        await tm2.transition_task(r2["task_id"], "running")
        await tm2.transition_task(r2["task_id"], "completed")

        pr_calls = [c for c in gh.calls if c[0] == "pr" and c[1] == "create"]
        assert len(pr_calls) == 2
        heads = [c[c.index("--head") + 1] for c in pr_calls]
        assert "factory/issue-60" in heads
        assert "factory/issue-61" in heads
        await tm2.close()


# ============================================================
# Box 5: Sandbox conservative
# ============================================================

class TestSandboxConservative:

    async def test_dispatch_task_has_writes_authorized(self, store, tm, catalog, tmp_dir):
        issue_id = await _make_ready_issue(store, gh_no=70)
        gh = FakeGh()
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)
        sched = FactoryScheduler(store, gw, wtm, tm, git_runner=git)
        result = await sched.dispatch(issue_id)
        got = await tm.get_task(result["task_id"])
        assert got["writes_authorized"] == 1
        assert got["workspace"] == result["worktree_path"]

    async def test_non_write_task_default_without_writes(self, store, tm, catalog, tmp_dir):
        plain = await tm.create_task(instruction="read-only check", engine="codex")
        assert plain["writes_authorized"] is False


# ============================================================
# Box 6: CodexAdapter unchanged
# ============================================================

class TestCodexAdapterUnchanged:

    async def test_agent_engine(self, store, tm, catalog, tmp_dir):
        issue_id = await _make_ready_issue(store, gh_no=80)
        gh = FakeGh()
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)
        sched = FactoryScheduler(store, gw, wtm, tm, git_runner=git)
        result = await sched.dispatch(issue_id)
        got = await tm.get_task(result["task_id"])
        assert got["agent_id"] == "codex:captain"
        assert got["engine"] == "codex"


# ============================================================
# Edge cases
# ============================================================

class TestIdempotencyAndEdges:

    async def test_double_dispatch_refused(self, store, tm, catalog, tmp_dir):
        issue_id = await _make_ready_issue(store, gh_no=90)
        gh = FakeGh()
        gh.pr_results = [{"url": "https://github.com/x/y/pull/200", "number": 200}] * 2
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")] * 2,
                       "worktree add": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)
        sched = FactoryScheduler(store, gw, wtm, tm, git_runner=git)

        r1 = await sched.dispatch(issue_id)
        assert r1["dispatched"] is True
        r2 = await sched.dispatch(issue_id)
        assert r2["dispatched"] is False

    async def test_push_failure_marks_blocked(self, store, tm, catalog, tmp_dir):
        issue_id = await _make_ready_issue(store, gh_no=91)
        gh = FakeGh()
        gh.pr_results = [{"url": "https://github.com/x/y/pull/201", "number": 201}]
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(False, 128, "", "fatal: unable to push")]})
        wtm = WorktreeManager(store, git)
        sched = FactoryScheduler(store, gw, wtm, tm, git_runner=git)

        result = await sched.dispatch(issue_id)
        task_id = result["task_id"]
        await sched.finish_dev_task(issue_id, task_id)
        got = await store.get_issue(issue_id)
        assert got["state"] == "BLOCKED"

    async def test_pr_create_failure_marks_blocked(self, store, tm, catalog, tmp_dir):
        issue_id = await _make_ready_issue(store, gh_no=92)
        gh = FakeGh()
        gh.pr_fail = True
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)
        sched = FactoryScheduler(store, gw, wtm, tm, git_runner=git)

        result = await sched.dispatch(issue_id)
        task_id = result["task_id"]
        await sched.finish_dev_task(issue_id, task_id)
        got = await store.get_issue(issue_id)
        assert got["state"] == "BLOCKED"

    async def test_ensure_captain_identity_idempotent(self, store, tm, catalog):
        await ensure_captain_identity(catalog)
        await ensure_captain_identity(catalog)
        agent = await catalog.get_agent("codex:captain")
        assert agent is not None
        assert agent["discovery_status"] == "available"
        assert agent["trust_state"] == "trusted"

    async def test_restart_recovery_via_events(self, store, tm, catalog, tmp_dir):
        issue_id = await _make_ready_issue(store, gh_no=93)
        gh = FakeGh()
        gh.pr_results = [{"url": "https://github.com/x/y/pull/300", "number": 300}]
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)
        sched1 = FactoryScheduler(store, gw, wtm, tm, git_runner=git)
        result = await sched1.dispatch(issue_id)
        task_id = result["task_id"]

        # Simulate restart: new scheduler, empty in-memory map
        gh2 = FakeGh()
        gh2.pr_results = [{"url": "https://github.com/x/y/pull/301", "number": 301}]
        gw2 = GitHubGateway(runner=gh2)
        git2 = FakeGit({"push -u": [GitResult(True, 0, "", "")]})
        wtm2 = WorktreeManager(store, git2)
        sched2 = FactoryScheduler(store, gw2, wtm2, tm, git_runner=git2)

        await sched2._recover_task_issue(task_id)
        assert sched2._task_issue.get(task_id) == issue_id



# ============================================================
# on_task_state 直测（测试盲区补齐 + 自守护）
# ============================================================

class TestOnTaskState:

    async def test_on_task_state_unknown_task_ignored(self, store, tm, catalog, tmp_dir):
        issue_id = await _make_ready_issue(store, gh_no=95)
        gh = FakeGh()
        gw = GitHubGateway(runner=gh)
        git = FakeGit()
        wtm = WorktreeManager(store, git)
        sched = _scheduler(store, gw, wtm, tm, git)

        await sched.on_task_state({"type": "task_state",
                                   "task_id": "Tdeadbeef0000",
                                   "to": "completed"})
        got = await store.get_issue(issue_id)
        assert got["state"] == "READY"

    async def test_on_task_state_self_guard(self, store, tm, catalog, tmp_dir):
        issue_id = await _make_ready_issue(store, gh_no=97)
        gh = FakeGh()
        gh.pr_results = [{"url": "https://github.com/x/y/pull/400", "number": 400}]
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)
        sched = _scheduler(store, gw, wtm, tm, git)
        result = await sched.dispatch(issue_id)
        task_id = result["task_id"]

        class _FailingGit:
            async def run(self, args, *, timeout=120.0):
                raise RuntimeError("git 冒烟失败（不应外抛）")

        sched._git = _FailingGit()
        await sched.on_task_state({"type": "task_state", "task_id": task_id,
                                   "to": "completed"})
        got = await store.get_issue(issue_id)
        assert got["state"] == "DEVELOPING"


# ============================================================
# T09: 依赖 DAG 校验端到端（框 4 事件流水 + 框 2 真实 gate 阻塞/放行）
# ============================================================

_T09_TO_DONE = ("READY", "CLAIMED", "DEVELOPING", "PR_OPEN", "WAITING_CI",
                "MERGE_READY", "MERGING", "VERIFYING_BASE", "DONE")


async def _t09_drive_to_done(store: FactoryStore, gh_no: int) -> None:
    """登记 issue 并推到 DONE（§6.3 合法状态链）。"""
    issue = await store.register_issue(REPO, None, gh_no)
    for state in _T09_TO_DONE:
        await store.transition_issue(issue["issue_id"], state)


class TestT09DagValidation:

    async def test_validation_failure_writes_refused_event(self, store, tm, catalog, tmp_dir):
        """框 4：环校验失败 → 拒绝派发 + dispatch_refused 事件流水含失败原因。"""
        await store.upsert_project(REPO, name="test-repo", default_branch="main",
                                   local_clone_path=CLONE, worktree_root=WTS,
                                   base_ref="main")
        await store.set_feature_flags(REPO, enabled=True)
        i100 = await store.register_issue(REPO, None, 100)
        await store.register_issue(REPO, None, 101)
        await store.add_dependency(REPO, 100, 101)
        await store.add_dependency(REPO, 101, 100)
        await store.transition_issue(i100["issue_id"], "READY")

        gh = FakeGh()
        gw = GitHubGateway(runner=gh)
        git = FakeGit()
        wtm = WorktreeManager(store, git)
        sched = _scheduler(store, gw, wtm, tm, git,
                          dependency_check=DependencyGate(store).unresolved)

        result = await sched.dispatch(i100["issue_id"])
        assert result["dispatched"] is False
        assert "cycle" in result["reason"]
        last = (await store.events("dispatch_refused", i100["issue_id"]))[-1]
        assert "dependency validation failed" in last["result"]
        assert "cycle" in last["result"]

    async def test_self_dep_refused(self, store, tm, catalog, tmp_dir):
        await store.upsert_project(REPO, name="test-repo", default_branch="main",
                                   local_clone_path=CLONE, worktree_root=WTS,
                                   base_ref="main")
        await store.set_feature_flags(REPO, enabled=True)
        i101 = await store.register_issue(REPO, None, 101)
        await store.add_dependency(REPO, 101, 101)
        await store.transition_issue(i101["issue_id"], "READY")

        gh = FakeGh()
        gw = GitHubGateway(runner=gh)
        git = FakeGit()
        wtm = WorktreeManager(store, git)
        sched = _scheduler(store, gw, wtm, tm, git,
                          dependency_check=DependencyGate(store).unresolved)

        result = await sched.dispatch(i101["issue_id"])
        assert result["dispatched"] is False
        assert "self-dependency" in result["reason"]

    async def test_unknown_dep_refused(self, store, tm, catalog, tmp_dir):
        await store.upsert_project(REPO, name="test-repo", default_branch="main",
                                   local_clone_path=CLONE, worktree_root=WTS,
                                   base_ref="main")
        await store.set_feature_flags(REPO, enabled=True)
        i102 = await store.register_issue(REPO, None, 102)
        await store.add_dependency(REPO, 102, 999)
        await store.transition_issue(i102["issue_id"], "READY")

        gh = FakeGh()
        gw = GitHubGateway(runner=gh)
        git = FakeGit()
        wtm = WorktreeManager(store, git)
        sched = _scheduler(store, gw, wtm, tm, git,
                          dependency_check=DependencyGate(store).unresolved)

        result = await sched.dispatch(i102["issue_id"])
        assert result["dispatched"] is False
        assert "unknown-dependency" in result["reason"]

    async def test_gate_pending_dep_blocks_dispatch(self, store, tm, catalog, tmp_dir):
        await store.upsert_project(REPO, name="test-repo", default_branch="main",
                                   local_clone_path=CLONE, worktree_root=WTS,
                                   base_ref="main")
        await store.set_feature_flags(REPO, enabled=True)
        await store.register_issue(REPO, None, 5)  # 未交付
        i6 = await store.register_issue(REPO, None, 6)
        await store.add_dependency(REPO, 6, 5)
        await store.transition_issue(i6["issue_id"], "READY")

        gh = FakeGh()
        gw = GitHubGateway(runner=gh)
        git = FakeGit()
        wtm = WorktreeManager(store, git)
        sched = _scheduler(store, gw, wtm, tm, git,
                          dependency_check=DependencyGate(store).unresolved)

        result = await sched.dispatch(i6["issue_id"])
        assert result["dispatched"] is False
        assert "unresolved dependencies" in result["reason"]

    async def test_gate_delivered_dep_allows_dispatch(self, store, tm, catalog, tmp_dir):
        await store.upsert_project(REPO, name="test-repo", default_branch="main",
                                   local_clone_path=CLONE, worktree_root=WTS,
                                   base_ref="main")
        await store.set_feature_flags(REPO, enabled=True)
        await _t09_drive_to_done(store, 5)  # 依赖 5 已交付
        i6 = await store.register_issue(REPO, None, 6)
        await store.add_dependency(REPO, 6, 5)
        await store.transition_issue(i6["issue_id"], "READY")

        gh = FakeGh()
        gh.pr_results = [{"url": "https://github.com/x/y/pull/500", "number": 500}]
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)
        sched = _scheduler(store, gw, wtm, tm, git,
                          dependency_check=DependencyGate(store).unresolved)

        result = await sched.dispatch(i6["issue_id"])
        assert result["dispatched"] is True
