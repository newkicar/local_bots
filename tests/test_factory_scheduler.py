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

import asyncio
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest

from app.agents.catalog import (
    AgentCatalog,
    ensure_captain_identity,
    ensure_reviewer_identity,
)
from app.dispatcher import Dispatcher
from app.factory.dependency import DependencyError, DependencyGate
from app.factory.github import GhResult, GitHubGateway
from app.factory.scheduler import (
    FactoryScheduler,
)
from app.factory.store import FactoryStore
from app.factory.unblock import UnblockService
from app.factory.worktrees import GitResult, WorktreeManager
from app.task_manager import TaskManager
from tests.factory_seam import make_submission
from tests.fakes import FakeEngine

REPO = "newkicar/local-dots-factory-test"
CLONE = r"C:\clones\test"
WTS = r"C:\clones\test\wts"

# ============================================================
# Fake Gh runner
# ============================================================

class FakeGh:
    """Records argv; dispatches by shape; check_runs / pr queues assignable."""

    def __init__(self, *, issues_fail: bool = False):
        self.calls: list[tuple] = []
        self.issues_fail = issues_fail
        self.check_runs: list[dict] = []
        self.pr_results: list[dict] = []
        self.pr_fail: bool = False
        self.pr_head_sha: str | None = None
        self.open_prs: list[dict] = []
        # #7 Part 1 PR 身份复读门禁：复读字段注入（head/base 默认取最近
        # create/find 的身份，正向用例不受影响；覆盖即触发对应阻塞）
        self.pr_state: str = "open"
        self.pr_head_ref: str | None = None
        self.pr_head_repo: str | None = None
        self.pr_base_ref: str | None = None
        self.pr_read_fail: bool = False
        self.last_head: str | None = None
        self.last_base: str = "main"

    async def run(self, args: list[str], *, timeout: float = 60.0) -> GhResult:
        a = tuple(args)
        self.calls.append(a)
        if a[0] == "--version":
            return GhResult(True, 0, "gh version 2.60.0\n", "")
        if a[0] == "auth" and a[1] == "status":
            return GhResult(True, 0, "Logged in to github.com as newkicar\n", "")
        if a[0] == "api":
            return await self._api(a)
        if a[0] == "pr" and a[1] == "create":
            if "--head" in a:
                self.last_head = a[a.index("--head") + 1]
            if "--base" in a:
                self.last_base = a[a.index("--base") + 1]
            if self.pr_fail:
                return GhResult(False, 1, "", "gh: PR creation failed (simulated)")
            if self.pr_results:
                return GhResult(True, 0, json.dumps(self.pr_results.pop(0)), "")
            return GhResult(True, 0,
                           json.dumps({"url": "https://github.com/x/y/pull/1", "number": 1}), "")
        return GhResult(True, 0, "{}", "")

    async def _api(self, a: tuple[str, ...]) -> GhResult:
        if any("check-runs" in x for x in a):
            return GhResult(True, 0, json.dumps({"check_runs": self.check_runs}), "")
        if any("issues?state=open" in x for x in a):
            if self.issues_fail:
                return GhResult(False, 1, "", "gh: API error (simulated)")
            return GhResult(True, 0, json.dumps([
                {"number": 5, "title": "既有缺陷：旧问题", "state": "open"},
                {"number": 6, "title": "PR 混入", "state": "open",
                 "pull_request": {"url": "https://api.github.com/x/y/pulls/6"}},
            ], ensure_ascii=False), "")
        if any("pulls?" in x for x in a):
            m = re.search(
                r"pulls\?head=([^&]*)", next(x for x in a if "pulls?" in x))
            if m:
                # #54：head 参数为 owner:branch 格式；合成 head.ref 取冒号
                # 后的分支名部分（git 分支名不含冒号，切分安全）
                val = unquote(m.group(1))
                self.last_head = val.split(":", 1)[1] if ":" in val else val
            return GhResult(True, 0, json.dumps(self.open_prs), "")
        if any("pulls/" in x for x in a):
            if self.pr_read_fail:
                return GhResult(False, 1, "", "gh: API error (simulated)")
            if self.pr_head_sha is None:
                return GhResult(False, 1, "", "gh: Not Found (HTTP 404)")
            path = next(x for x in a if "pulls/" in x)
            # repos/<owner>/<repo>/pulls/<num>：仓库全名取 /pulls/ 之前
            # （#7 Part 1 身份复读门禁依赖此值）
            repo_name = path[len("repos/"):].rsplit("/pulls/", 1)[0]
            num = int(path.rsplit("/", 1)[1])
            head_ref = (self.pr_head_ref if self.pr_head_ref is not None
                        else self.last_head)
            head_repo = (self.pr_head_repo if self.pr_head_repo is not None
                         else repo_name)
            base_ref = (self.pr_base_ref if self.pr_base_ref is not None
                        else self.last_base)
            return GhResult(True, 0, json.dumps({
                "number": num,
                "state": self.pr_state,
                "head": {"sha": self.pr_head_sha, "ref": head_ref,
                         "repo": {"full_name": head_repo}},
                "base": {"ref": base_ref,
                         "repo": {"full_name": repo_name}}}), "")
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
    await store.set_feature_flags(REPO, enabled=True, issue_discovery=False)
    # #71：人决策档固定（恢复/核对语义按既有基线，档位行为另测）
    await store.set_autonomy_config(REPO, tier="human")
    issue = await store.register_issue(REPO, None, gh_no)
    await store.transition_issue(issue["issue_id"], "READY")
    return issue["issue_id"]


async def _make_nonready_issue(store: FactoryStore, state: str = "PLANNING",
                               gh_no: int = 2) -> str:
    await store.upsert_project(REPO, name="test-repo", default_branch="main",
                               local_clone_path=CLONE, worktree_root=WTS,
                               base_ref="main")
    await store.set_feature_flags(REPO, enabled=True, issue_discovery=False)
    issue = await store.register_issue(REPO, None, gh_no)
    if state != "PLANNING":
        await store.transition_issue(issue["issue_id"], state)
    return issue["issue_id"]

async def _make_flag_off_issue(store: FactoryStore, gh_no: int = 10) -> str:
    await store.upsert_project(REPO, name="test-repo", default_branch="main",
                               local_clone_path=CLONE, worktree_root=WTS,
                               base_ref="main")
    await store.set_feature_flags(REPO, enabled=False, issue_discovery=False)
    issue = await store.register_issue(REPO, None, gh_no)
    await store.transition_issue(issue["issue_id"], "READY")
    return issue["issue_id"]

def _scheduler(store, gw, wtm, tm, git, **kw):
    return FactoryScheduler(store, gw, wtm, tm, git_runner=git, submission=make_submission(tm), **kw)


async def _await_factory_chain_done(store: FactoryStore,
                                    chain_done: dict[str, asyncio.Event],
                                    issue_ids: list[str], *,
                                    timeout: float = 15.0) -> None:
    """#142：事件等待工厂终态链收尾；超时仅兜底，正常路径由事件唤醒。

    chain_done 事件由测试 _notify 包装器在 on_task_state（含
    finish_dev_task 全链：push → PR → 身份复读 → issue 状态迁移）完整
    返回后置位。任务状态先 commit 落库、随后才同步通知（task_manager
    transition_task），因此「DB 里看到 completed」不代表链已跑完——
    跨协程断言 issue 状态前必须等本事件，否则高负载下偶发读到
    DEVELOPING（#142 竞态）。超时则打印实际状态与事件台账尾部助定位。
    """
    try:
        await asyncio.wait_for(
            asyncio.gather(*(ev.wait() for ev in chain_done.values())),
            timeout=timeout)
    except TimeoutError:
        parts = []
        for iid in issue_ids:
            got = await store.get_issue(iid)
            evs = await store.list_events(object_ids=[iid], limit=8)
            tail = [(e["kind"], e["from_state"], e["to_state"])
                    for e in sorted(evs, key=lambda e: e["event_id"])]
            parts.append(f"issue={iid} state={got['state'] if got else 'missing'} "
                         f"events_tail={tail}")
        raise AssertionError(
            f"工厂终态链未在 {timeout}s 内收尾: " + "; ".join(parts)) from None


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
        sched = FactoryScheduler(store, gw, wtm, tm, git_runner=git, submission=make_submission(tm))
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
        sched = FactoryScheduler(store, gw, wtm, tm, git_runner=git, submission=make_submission(tm))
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
        sched = FactoryScheduler(store, gw, wtm, tm, git_runner=git, submission=make_submission(tm))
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
        sched = FactoryScheduler(store, gw, wtm, tm, git_runner=git, submission=make_submission(tm),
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
        gh.pr_head_sha = REVIEWER_SHA  # #7：身份复读门禁全过 → 自动派发评审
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
        sched = FactoryScheduler(store, gw, wtm, tm2, git_runner=git, submission=make_submission(tm2))
        sched_holder["sched"] = sched

        result = await sched.dispatch(issue_id)
        assert result["dispatched"] is True
        task_id = result["task_id"]

        await tm2.transition_task(task_id, "running")
        await tm2.transition_task(task_id, "completed")
        got = await store.get_issue(issue_id)
        # #7：身份复读全过 → pr_open + 评审派发 → REVIEWING
        assert got["state"] == "REVIEWING"

        pr_calls = [c for c in gh.calls if c[0] == "pr" and c[1] == "create"]
        assert len(pr_calls) == 1
        pr_body = pr_calls[0][pr_calls[0].index("--body") + 1]
        assert "Closes #40" in pr_body
        push_calls = [c for c in git.calls if c[2] == "push"]
        assert len(push_calls) == 1
        # #75：producer 写类型化 Fact 列（result prose 证据不变）
        evs = await store.events("task_created", issue_id)
        assert evs[0]["task_id"] == task_id
        assert evs[0]["run_id"].startswith("R")
        evs = await store.events("pr_open", issue_id)
        assert evs[0]["pr_number"] == 99
        evs = await store.events("review_task_created", issue_id)
        assert evs[0]["pr_number"] == 99
        assert evs[0]["head_sha"] == REVIEWER_SHA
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
        sched = FactoryScheduler(store, gw, wtm, tm2, git_runner=git, submission=make_submission(tm2))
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
        sched = FactoryScheduler(store, gw, wtm, tm, git_runner=git, submission=make_submission(tm))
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
        sched = FactoryScheduler(store, gw, wtm, tm2, git_runner=git, submission=make_submission(tm2))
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
        sched = FactoryScheduler(store, gw, wtm, tm, git_runner=git, submission=make_submission(tm))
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
        sched = FactoryScheduler(store, gw, wtm, tm, git_runner=git, submission=make_submission(tm))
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
        sched = FactoryScheduler(store, gw, wtm, tm, git_runner=git, submission=make_submission(tm))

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
        sched = FactoryScheduler(store, gw, wtm, tm, git_runner=git, submission=make_submission(tm))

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
        sched = FactoryScheduler(store, gw, wtm, tm, git_runner=git, submission=make_submission(tm))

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
        sched1 = FactoryScheduler(store, gw, wtm, tm, git_runner=git, submission=make_submission(tm))
        result = await sched1.dispatch(issue_id)
        task_id = result["task_id"]

        # Simulate restart: new scheduler, empty in-memory map
        gh2 = FakeGh()
        gh2.pr_results = [{"url": "https://github.com/x/y/pull/301", "number": 301}]
        gw2 = GitHubGateway(runner=gh2)
        git2 = FakeGit({"push -u": [GitResult(True, 0, "", "")]})
        wtm2 = WorktreeManager(store, git2)
        sched2 = FactoryScheduler(store, gw2, wtm2, tm, git_runner=git2, submission=make_submission(tm))

        class _FailingGit:
            async def run(self, args, *, timeout=120.0):
                raise RuntimeError("git 冒烟失败（不应外抛）")

        sched2._git = _FailingGit()
        # #76：重启后缓存未命中经 task_map() 类型化映射兜底并回写薄缓存；
        # 终态事件照常路由进 finish_dev_task（git 冒烟失败 → 安全 no-op，现场不动）
        await sched2.on_task_state({"type": "task_state", "task_id": task_id,
                                    "to": "completed"})
        assert sched2._task_issue.get(task_id) == issue_id
        got = await store.get_issue(issue_id)
        assert got["state"] == "DEVELOPING"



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
    """登记 issue 并推到 DONE（§6.3 合法状态链）；从当前状态起步，容忍调度器已自动晋级 READY。"""
    issue = await store.register_issue(REPO, None, gh_no)
    cur = (await store.get_issue(issue["issue_id"]))["state"]
    chain = ["PLANNING"] + list(_T09_TO_DONE)
    for state in chain[chain.index(cur) + 1 : ]:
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
# ============================================================
# T10: 滚动并发 ≤2（poll 补位 + 容量门 + 稳定顺序）
# ============================================================


def _gh_prs(count: int) -> FakeGh:
    """pr create 队列逐条返回不同编号的 FakeGh。"""
    gh = FakeGh()
    gh.pr_results = [
        {"url": f"https://github.com/x/y/pull/{3000 + i}", "number": 3000 + i}
        for i in range(count)
    ]
    # #7 Part 1：正向链需通过 PR 身份复读门禁（head.sha 可读）
    gh.pr_head_sha = REVIEWER_SHA
    return gh


class TestT10RollingConcurrency:

    async def test_rolling_limit_two_and_backfill(self, store, catalog, tmp_dir):
        """框 1：滚动 ≤2——第 3 个 READY issue 只有在前两者之一结束后才启动。"""
        i1 = await _make_ready_issue(store, gh_no=1)
        i2 = await _make_ready_issue(store, gh_no=2)
        i3 = await _make_ready_issue(store, gh_no=3)

        holder: dict[str, Any] = {}

        async def _notify(event: dict[str, Any]) -> None:
            sched = holder.get("sched")
            if sched is not None:
                await sched.on_task_state(event)

        tm2 = TaskManager(tmp_dir / "tasks4.db", notify=_notify)
        await tm2.open()
        try:
            gh = _gh_prs(5)
            gw = GitHubGateway(runner=gh)
            git = FakeGit()
            wtm = WorktreeManager(store, git)
            sched = _scheduler(store, gw, wtm, tm2, git)
            holder["sched"] = sched

            res = await sched.poll()
            dispatched = [r["issue_id"] for r in res if r["dispatched"]]
            assert dispatched == [i1, i2]
            assert (await store.get_issue(i3))["state"] == "READY"
            evs = await store.events("dispatch_refused", i3)
            assert evs and "rolling limit" in evs[-1]["result"]

            task1 = res[0]["task_id"]
            assert await tm2.transition_task(task1, "running")
            assert await tm2.transition_task(task1, "completed")
            # task1 completed → on_task_state → poll 自动补位
            # #7：身份复读全过 → pr_open + 评审派发 → REVIEWING
            assert (await store.get_issue(i1))["state"] == "REVIEWING"
            assert (await store.get_issue(i2))["state"] == "DEVELOPING"
            assert (await store.get_issue(i3))["state"] == "DEVELOPING"
        finally:
            await tm2.close()

    async def _record_dispatch_sequence(self, tmp_dir, suffix: str) -> list[int]:
        """全新 DB：gh 4..7 READY → poll → 完 4 补位 → 完 5 补位；
        记录 issue 进入 DEVELOPING 的首现顺序。"""
        store2 = FactoryStore(tmp_dir / f"t10b_{suffix}.db")
        await store2.init()
        holder: dict[str, Any] = {}

        async def _notify(event: dict[str, Any]) -> None:
            sched = holder.get("sched")
            if sched is not None:
                await sched.on_task_state(event)

        tm2 = TaskManager(tmp_dir / f"t10b_{suffix}.tasks.db", notify=_notify)
        await tm2.open()
        try:
            i4 = await _make_ready_issue(store2, gh_no=4)
            i5 = await _make_ready_issue(store2, gh_no=5)
            i6 = await _make_ready_issue(store2, gh_no=6)
            i7 = await _make_ready_issue(store2, gh_no=7)
            gh = _gh_prs(4)
            gw = GitHubGateway(runner=gh)
            git = FakeGit()
            wtm = WorktreeManager(store2, git)
            sched = _scheduler(store2, gw, wtm, tm2, git)
            holder["sched"] = sched

            by_no = {i4: 4, i5: 5, i6: 6, i7: 7}
            res = await sched.poll()
            tasks: dict[int, str] = {}
            seq: list[int] = []
            for r in res:
                if r["dispatched"]:
                    no = by_no[r["issue_id"]]
                    seq.append(no)
                    tasks[no] = r["task_id"]
            assert seq == [4, 5]

            assert await tm2.transition_task(tasks[4], "running")
            assert await tm2.transition_task(tasks[4], "completed")
            assert (await store2.get_issue(i6))["state"] == "DEVELOPING"
            seq.append(6)

            assert await tm2.transition_task(tasks[5], "running")
            assert await tm2.transition_task(tasks[5], "completed")
            assert (await store2.get_issue(i7))["state"] == "DEVELOPING"
            seq.append(7)
            return seq
        finally:
            await tm2.close()
            await store2.close()

    async def test_stable_dispatch_order_deterministic(self, catalog, tmp_dir):
        """框 2：同输入 → 同派发顺序（两轮全新 DB 结果必须一致）。"""
        a = await self._record_dispatch_sequence(tmp_dir, "a")
        b = await self._record_dispatch_sequence(tmp_dir, "b")
        assert a == b == [4, 5, 6, 7]

    async def test_normal_tasks_do_not_squeeze_factory_quota(self, store, catalog, tmp_dir):
        """框 3：普通任务不挤占工厂额度——inflight 只数工厂 issue。"""
        i1 = await _make_ready_issue(store, gh_no=1)
        i2 = await _make_ready_issue(store, gh_no=2)

        tm2 = TaskManager(tmp_dir / "tasks5.db")
        await tm2.open()
        try:
            gh = _gh_prs(4)
            gw = GitHubGateway(runner=gh)
            git = FakeGit()
            wtm = WorktreeManager(store, git)
            sched = _scheduler(store, gw, wtm, tm2, git)

            res = await sched.dispatch(i1)
            assert res["dispatched"] is True

            for k in range(8):
                t = await tm2.create_task(instruction=f"普通任务 {k}",
                                           engine="codex",
                                           workspace=str(tmp_dir))
                assert await tm2.transition_task(t["task_id"], "running")
            assert await sched.inflight_count() == 1

            res2 = await sched.poll()
            dispatched = [r["issue_id"] for r in res2 if r["dispatched"]]
            assert dispatched == [i2]
        finally:
            await tm2.close()

    async def test_factory_tasks_share_dispatcher_pool(self, store, catalog, tmp_dir):
        """框 3：工厂任务与普通任务共享 Dispatcher 池，两边额度各自独立计数。"""
        i1 = await _make_ready_issue(store, gh_no=1)
        i2 = await _make_ready_issue(store, gh_no=2)

        holder: dict[str, Any] = {}
        # #142：工厂任务终态链收尾事件——_notify 在 on_task_state（含
        # finish_dev_task 全链）完整返回后置位；替代旧「DB 见 completed
        # 即断言 issue 状态」的时序猜测（状态先 commit 后通知，高负载下
        # 断言落在链收尾之前 → issue 仍 DEVELOPING 的偶发失败）
        chain_done: dict[str, asyncio.Event] = {}

        async def _notify(event: dict[str, Any]) -> None:
            sched = holder.get("sched")
            if sched is not None:
                await sched.on_task_state(event)
            done = chain_done.get(event.get("task_id"))
            if done is not None and event.get("to") in ("completed", "failed"):
                done.set()

        tm2 = TaskManager(tmp_dir / "tasks6.db", notify=_notify)
        await tm2.open()
        try:
            gh = _gh_prs(4)
            gh.pr_head_sha = None  # #7：门禁复读 404 → BLOCKED（fail-closed）
            # 若复读放行，派发的评审任务会被 FakeEngine 执行且 verdict 无效，
            # 触发 T23b stale 重评链使 eng.executed 不确定；故意钉死 404
            gw = GitHubGateway(runner=gh)
            git = FakeGit()
            wtm = WorktreeManager(store, git)
            sched = _scheduler(store, gw, wtm, tm2, git)
            holder["sched"] = sched

            eng = FakeEngine(delay=0.05)
            # 全部 10 个任务先入队再启动 Dispatcher：首个 _pump 一次看到全部 10 个，
            # 避免首个空泵之后的 0.2s 睡眠导致分批取件
            normal = []
            for k in range(8):
                normal.append(
                    await tm2.create_task(
                        instruction=f"普通任务 {k}",
                        engine="codex",
                        workspace=str(tmp_dir)))
            res = await sched.poll()
            dispatched = [r["issue_id"] for r in res if r["dispatched"]]
            assert dispatched == [i1, i2]
            for r in res:
                if r["dispatched"]:
                    chain_done[r["task_id"]] = asyncio.Event()
            all_ids = ([r["task_id"] for r in res if r["dispatched"]]
                       + [t["task_id"] for t in normal])

            disp = Dispatcher(tm2, {"codex": eng}, max_concurrent=10)
            disp.start()
            try:
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    rows = [await tm2.get_task(t) for t in all_ids]
                    if all(r["status"] == "completed" for r in rows):
                        break
                    await asyncio.sleep(0.05)
                rows = [await tm2.get_task(t) for t in all_ids]
                assert [r["status"] for r in rows] == ["completed"] * 10
                # #142：终态链收尾事件等待——上面的状态循环只保证「执行
                # 完成」（状态先于通知 commit 落库）；issue 状态与 PR 调用
                # 断言必须等 finish_dev_task 全链真正跑完（正常路径由事件
                # 即刻唤醒，超时兜底并打印实际状态 + 事件台账尾部）
                await _await_factory_chain_done(store, chain_done, [i1, i2])
                # 共享池语义（确定性断言）：8 普通 + 2 工厂任务全部由同一 Dispatcher
                # 与单一引擎实例执行，工厂没有独立执行池。引擎 high_water 受机器 DB
                # 争用的时序扩散影响（引擎启动时刻差可能超过 50ms 窗口），不作断言；
                # 工厂侧额度独立性由 test_rolling_limit_two_and_backfill 覆盖
                # （inflight_count 只数工厂 issue，与 Dispatcher 任务池独立）。
                assert len(eng.executed) == 10
                assert (await store.get_issue(i1))["state"] == "BLOCKED"
                assert (await store.get_issue(i2))["state"] == "BLOCKED"
                pr_creates = [c for c in gh.calls
                              if len(c) > 1 and c[0] == "pr" and c[1] == "create"]
                assert len(pr_creates) == 2
            finally:
                await disp.stop()
        finally:
            await tm2.close()

    async def test_rolling_limit_one_configurable(self, store, catalog, tmp_dir):
        """rolling_limit 可配置：=1 时同一时刻仅 1 个工厂任务在飞。"""
        i1 = await _make_ready_issue(store, gh_no=1)
        i2 = await _make_ready_issue(store, gh_no=2)
        i3 = await _make_ready_issue(store, gh_no=3)

        holder: dict[str, Any] = {}

        async def _notify(event: dict[str, Any]) -> None:
            sched = holder.get("sched")
            if sched is not None:
                await sched.on_task_state(event)

        tm2 = TaskManager(tmp_dir / "tasks7.db", notify=_notify)
        await tm2.open()
        try:
            gh = _gh_prs(3)
            gw = GitHubGateway(runner=gh)
            git = FakeGit()
            wtm = WorktreeManager(store, git)
            sched = _scheduler(store, gw, wtm, tm2, git, rolling_limit=1)
            holder["sched"] = sched

            res = await sched.poll()
            dispatched = [r["issue_id"] for r in res if r["dispatched"]]
            assert dispatched == [i1]
            assert (await store.get_issue(i2))["state"] == "READY"

            task1 = res[0]["task_id"]
            assert await tm2.transition_task(task1, "running")
            assert await tm2.transition_task(task1, "completed")
            assert (await store.get_issue(i1))["state"] == "REVIEWING"
            assert (await store.get_issue(i2))["state"] == "DEVELOPING"
            assert (await store.get_issue(i3))["state"] == "READY"
        finally:
            await tm2.close()

    async def test_rolling_limit_clamp_boundaries(self, store, tmp_dir):
        """票 21 边界：0 钳制为 1；1 保持；大值原样保留（public property 暴露生效值）。"""
        tm2 = TaskManager(tmp_dir / "tasks_t10_bounds.db")
        await tm2.open()
        try:
            gw = GitHubGateway(runner=FakeGh())
            git = FakeGit()
            wtm = WorktreeManager(store, git)
            for limit, expected in ((0, 1), (1, 1), (100, 100)):
                sched = _scheduler(store, gw, wtm, tm2, git,
                                   rolling_limit=limit)
                assert sched.rolling_limit == expected
        finally:
            await tm2.close()

# ============================================================
# T11: 独立评审任务（PR head 稳定后派发；verdict 绑定 head SHA）
# ============================================================

REVIEWER_SHA = "f0dead"

REVIEW_PASS_TEXT = "评审通过。\n" + json.dumps(
    {"verdict": "pass", "reason": "diff 完整，测试通过", "head_sha": REVIEWER_SHA})

REVIEW_FAIL_TEXT = "评审失败：第 3 处逻辑错误。" + json.dumps(
    {"verdict": "fail", "reason": "第 3 处逻辑错误", "head_sha": REVIEWER_SHA})


class TestT11ReviewerIdentity:
    """验收框 3：评审者与开发者 AgentCatalog 身份不同（合并不信任作者自评）。"""

    async def test_reviewer_descriptor_differs_from_captain(self, store, tm, catalog):
        from app.agents.catalog import (
            CAPTAIN_AGENT_ID,
            REVIEWER_AGENT_ID,
            ensure_captain_identity,
            ensure_reviewer_identity,
        )
        assert REVIEWER_AGENT_ID != CAPTAIN_AGENT_ID
        await ensure_reviewer_identity(catalog)
        await ensure_captain_identity(catalog)
        reviewer = await catalog.get_agent(REVIEWER_AGENT_ID)
        captain = await catalog.get_agent(CAPTAIN_AGENT_ID)
        assert reviewer is not None and captain is not None
        assert reviewer["discovery_status"] == "available"
        assert reviewer["trust_state"] == "trusted"
        assert reviewer["agent_id"] != captain["agent_id"]
        assert reviewer["metadata"]["role"] == "reviewer"
        assert captain["metadata"]["role"] == "captain"

    async def test_dispatch_review_task_uses_reviewer_identity(self, store, tm, catalog, tmp_dir):
        i96 = await _make_ready_issue(store, gh_no=96)
        gh = FakeGh()
        gh.pr_results = [{"url": "https://github.com/x/y/pull/501", "number": 501}]
        gh.pr_head_sha = REVIEWER_SHA
        gh.pr_results.append({"url": "https://github.com/x/y/pull/502", "number": 502})
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)

        holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / "tasks8.db", notify=_notify)
        await tm2.open()
        try:
            sched = _scheduler(store, gw, wtm, tm2, git)
            holder["sched"] = sched
            await ensure_reviewer_identity(catalog)

            r = await sched.dispatch(i96)
            assert r["dispatched"] is True
            dev_task = r["task_id"]
            assert await tm2.transition_task(dev_task, "running")
            assert await tm2.transition_task(dev_task, "completed")
            # 开发任务完成 → 自动派发独立评审任务
            got = await store.get_issue(i96)
            assert got["state"] == "REVIEWING"
            review_task = sched._review_tasks.get(dev_task)
            assert review_task is not None, "评审任务未派发"
            rt = await tm2.get_task(review_task)
            assert rt["agent_id"] == "codex:reviewer"
            assert rt["writes_authorized"] == 0, "评审任务不授权写"
            assert rt["engine"] == "codex"
        finally:
            await tm2.close()


class TestT11HeadShaBinding:
    """验收框 1：head 移动后旧 verdict 作废，必须重评。"""

    async def test_matching_head_pass_verdict_advances(self, store, tm, catalog, tmp_dir):
        i97 = await _make_ready_issue(store, gh_no=97)
        gh = FakeGh()
        gh.pr_results = [{"url": "https://github.com/x/y/pull/503", "number": 503}]
        gh.pr_head_sha = REVIEWER_SHA
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)

        holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / "tasks9.db", notify=_notify)
        await tm2.open()
        try:
            sched = _scheduler(store, gw, wtm, tm2, git)
            holder["sched"] = sched
            await ensure_reviewer_identity(catalog)

            r = await sched.dispatch(i97)
            dev_task = r["task_id"]
            assert await tm2.transition_task(dev_task, "running")
            assert await tm2.transition_task(dev_task, "completed")

            # 此时 issue 应已迁至 REVIEWING，评审任务已派发
            got = await store.get_issue(i97)
            assert got["state"] == "REVIEWING"
            review_task = sched._review_tasks.get(dev_task)
            assert review_task is not None

            # 评审者产出 verdict（绑定旧 head SHA）
            old_head = REVIEWER_SHA
            assert await tm2.transition_task(review_task, "running")
            assert await tm2.transition_task(
                review_task, "completed",
                result=REVIEW_PASS_TEXT.replace(REVIEWER_SHA, old_head))
            got2 = await store.get_issue(i97)
            # verdict head_sha 绑定校验：若 head 已移动（模拟 head 移动场景）
            # 则旧 verdict 作废，issue 应留在 REVIEWING（不迁 WAITING_CI）
            # 当前 head_sha 仍为 REVIEWER_SHA（FakeGh 未变），verdict 通过 → WAITING_CI
            assert got2["state"] == "WAITING_CI", (
                f"head 未变时 pass verdict 应迁 WAITING_CI，实际 {got2['state']}")
        finally:
            await tm2.close()

    async def test_head_moved_verdict_rejected(self, store, tm, catalog, tmp_dir):
        """head SHA 在评审期间移动 → verdict 的 head_sha 不匹配 → 留在 REVIEWING（不迁 WAITING_CI）。"""
        i98 = await _make_ready_issue(store, gh_no=98)
        gh = FakeGh()
        gh.pr_results = [{"url": "https://github.com/x/y/pull/504", "number": 504}]
        gh.pr_head_sha = REVIEWER_SHA
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)

        holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / "tasks10.db", notify=_notify)
        await tm2.open()
        try:
            sched = _scheduler(store, gw, wtm, tm2, git)
            holder["sched"] = sched
            await ensure_reviewer_identity(catalog)

            r = await sched.dispatch(i98)
            dev_task = r["task_id"]
            assert await tm2.transition_task(dev_task, "running")
            assert await tm2.transition_task(dev_task, "completed")

            review_task = sched._review_tasks.get(dev_task)
            assert review_task is not None

            # 模拟 head 移动：评审者产出的 verdict head_sha 与当前 PR head 不同
            moved_head = "aaaaaa"
            stale_verdict = json.dumps({
                "verdict": "pass",
                "reason": "pass",
                "head_sha": moved_head  # 与 FakeGh.pr_head_sha (REVIEWER_SHA) 不同
            })
            assert await tm2.transition_task(review_task, "running")
            assert await tm2.transition_task(review_task, "completed", result=stale_verdict)
            got = await store.get_issue(i98)
            # head_sha 不匹配 → verdict 作废，issue 留在 REVIEWING（不迁 WAITING_CI）
            assert got["state"] == "REVIEWING", (
                f"head 移动后旧 verdict 应作废（留在 REVIEWING），实际 {got['state']}")
        finally:
            await tm2.close()


class TestT11VerdictStructure:
    """验收框 2：verdict 结构四要素（pass/fail / 理由 / head SHA）全部必填。"""

    async def test_pass_verdict_transitions_to_waiting_ci(self, store, tm, catalog, tmp_dir):
        i99 = await _make_ready_issue(store, gh_no=99)
        gh = FakeGh()
        gh.pr_results = [{"url": "https://github.com/x/y/pull/505", "number": 505}]
        gh.pr_head_sha = REVIEWER_SHA
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)

        holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / "tasks11.db", notify=_notify)
        await tm2.open()
        try:
            sched = _scheduler(store, gw, wtm, tm2, git)
            holder["sched"] = sched
            await ensure_reviewer_identity(catalog)

            r = await sched.dispatch(i99)
            dev_task = r["task_id"]
            assert await tm2.transition_task(dev_task, "running")
            assert await tm2.transition_task(dev_task, "completed")
            review_task = sched._review_tasks.get(dev_task)
            assert review_task is not None

            # 完整四要素 pass verdict
            assert await tm2.transition_task(review_task, "running")
            assert await tm2.transition_task(review_task, "completed", result=REVIEW_PASS_TEXT)
            got = await store.get_issue(i99)
            assert got["state"] == "WAITING_CI"
            # #75：verdict 事件写类型化 Fact 列（pr_number/head_sha）
            evs = await store.events("review_passed", i99)
            assert evs[0]["pr_number"] == 505
            assert evs[0]["head_sha"] == REVIEWER_SHA
        finally:
            await tm2.close()

    async def test_fail_verdict_transitions_to_needs_fix(self, store, tm, catalog, tmp_dir):
        i100 = await _make_ready_issue(store, gh_no=100)
        gh = FakeGh()
        gh.pr_results = [{"url": "https://github.com/x/y/pull/506", "number": 506}]
        gh.pr_head_sha = REVIEWER_SHA
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)

        holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / "tasks12.db", notify=_notify)
        await tm2.open()
        try:
            sched = _scheduler(store, gw, wtm, tm2, git)
            holder["sched"] = sched
            await ensure_reviewer_identity(catalog)

            r = await sched.dispatch(i100)
            dev_task = r["task_id"]
            assert await tm2.transition_task(dev_task, "running")
            assert await tm2.transition_task(dev_task, "completed")
            review_task = sched._review_tasks.get(dev_task)
            assert review_task is not None

            assert await tm2.transition_task(review_task, "running")
            assert await tm2.transition_task(review_task, "completed", result=REVIEW_FAIL_TEXT)
            got = await store.get_issue(i100)
            assert got["state"] == "NEEDS_FIX"
        finally:
            await tm2.close()

    async def test_verdict_missing_fields_rejected(self, store, tm, catalog, tmp_dir):
        """四要素缺一 → verdict 无效，issue 留在 REVIEWING。"""
        i101 = await _make_ready_issue(store, gh_no=101)
        gh = FakeGh()
        gh.pr_results = [{"url": "https://github.com/x/y/pull/507", "number": 507}]
        gh.pr_head_sha = REVIEWER_SHA
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)

        holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / "tasks13.db", notify=_notify)
        await tm2.open()
        try:
            sched = _scheduler(store, gw, wtm, tm2, git)
            holder["sched"] = sched
            await ensure_reviewer_identity(catalog)

            r = await sched.dispatch(i101)
            dev_task = r["task_id"]
            assert await tm2.transition_task(dev_task, "running")
            assert await tm2.transition_task(dev_task, "completed")
            review_task = sched._review_tasks.get(dev_task)
            assert review_task is not None

            # 缺少 reason 字段
            bad_verdict = json.dumps(
                {"verdict": "pass", "head_sha": REVIEWER_SHA})  # 缺 reason
            assert await tm2.transition_task(review_task, "running")
            assert await tm2.transition_task(review_task, "completed", result=bad_verdict)
            got = await store.get_issue(i101)
            assert got["state"] == "REVIEWING", (
                f"缺 reason 的 verdict 应无效（留 REVIEWING），实际 {got['state']}")
        finally:
            await tm2.close()

    async def test_verdict_invalid_json_rejected(self, store, tm, catalog, tmp_dir):
        """result 非 JSON → verdict 无效，issue 留在 REVIEWING。"""
        i102 = await _make_ready_issue(store, gh_no=102)
        gh = FakeGh()
        gh.pr_results = [{"url": "https://github.com/x/y/pull/508", "number": 508}]
        gh.pr_head_sha = REVIEWER_SHA
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)

        holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / "tasks14.db", notify=_notify)
        await tm2.open()
        try:
            sched = _scheduler(store, gw, wtm, tm2, git)
            holder["sched"] = sched
            await ensure_reviewer_identity(catalog)

            r = await sched.dispatch(i102)
            dev_task = r["task_id"]
            assert await tm2.transition_task(dev_task, "running")
            assert await tm2.transition_task(dev_task, "completed")
            review_task = sched._review_tasks.get(dev_task)
            assert review_task is not None

            assert await tm2.transition_task(review_task, "running")
            assert await tm2.transition_task(review_task, "completed", result="不是 JSON")
            got = await store.get_issue(i102)
            assert got["state"] == "REVIEWING", (
                f"非 JSON result 应视为无效 verdict（留 REVIEWING），实际 {got['state']}")
        finally:
            await tm2.close()


class TestT11DispatchViaExistingTaskManager:
    """验收框 4：评审任务经既有 TaskManager/Dispatcher 派发（不造新运行时）。"""

    async def test_review_task_dispatched_via_task_manager(self, store, tm, catalog, tmp_dir):
        i103 = await _make_ready_issue(store, gh_no=103)
        gh = FakeGh()
        gh.pr_results = [{"url": "https://github.com/x/y/pull/509", "number": 509}]
        gh.pr_head_sha = REVIEWER_SHA
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)

        holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / "tasks15.db", notify=_notify)
        await tm2.open()
        try:
            sched = _scheduler(store, gw, wtm, tm2, git)
            holder["sched"] = sched
            await ensure_reviewer_identity(catalog)

            r = await sched.dispatch(i103)
            dev_task = r["task_id"]
            assert await tm2.transition_task(dev_task, "running")
            assert await tm2.transition_task(dev_task, "completed")

            review_task = sched._review_tasks.get(dev_task)
            assert review_task is not None
            # 评审任务存在于 TaskManager（同一 DB）
            rt = await tm2.get_task(review_task)
            assert rt is not None, "评审任务应在既有 TaskManager 中"
            assert rt["status"] == "queued"
            # 开发任务与评审任务 ID 不同
            assert review_task != dev_task
            assert await tm2.get_task(dev_task) is not None
        finally:
            await tm2.close()


class TestT11FailClosed:
    """T11 评审 fail-closed 分支：任务失败 / PR 缺失 / head 不可读（双轴评审补测）。"""

    async def test_review_task_failed_blocks_issue(self, store, tm, catalog, tmp_dir):
        i104 = await _make_ready_issue(store, gh_no=104)
        gh = FakeGh()
        gh.pr_results = [{"url": "https://github.com/x/y/pull/506", "number": 506}]
        gh.pr_head_sha = REVIEWER_SHA
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)

        holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / "tasks16.db", notify=_notify)
        await tm2.open()
        try:
            sched = _scheduler(store, gw, wtm, tm2, git)
            holder["sched"] = sched
            await ensure_reviewer_identity(catalog)

            r = await sched.dispatch(i104)
            dev_task = r["task_id"]
            assert await tm2.transition_task(dev_task, "running")
            assert await tm2.transition_task(dev_task, "completed")
            review_task = sched._review_tasks.get(dev_task)
            assert review_task is not None, "评审任务未派发"

            assert await tm2.transition_task(review_task, "running")
            assert await tm2.transition_task(
                review_task, "failed", error="评审者进程异常退出")
            got = await store.get_issue(i104)
            assert got["state"] == "BLOCKED", (
                f"评审任务失败后 issue 应 BLOCKED，实际 {got['state']}")
            assert len(await store.events("review_task_failed", i104)) == 1
        finally:
            await tm2.close()

    async def test_pr_missing_blocks_issue(self, store, tm, catalog, tmp_dir):
        i105 = await _make_ready_issue(store, gh_no=105)
        gh = FakeGh()
        gh.pr_results = [{"url": "https://github.com/x/y/pull/507", "number": 507}]
        gh.pr_head_sha = REVIEWER_SHA
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)

        holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / "tasks17.db", notify=_notify)
        await tm2.open()
        try:
            sched = _scheduler(store, gw, wtm, tm2, git)
            holder["sched"] = sched
            await ensure_reviewer_identity(catalog)

            r = await sched.dispatch(i105)
            dev_task = r["task_id"]
            assert await tm2.transition_task(dev_task, "running")
            assert await tm2.transition_task(dev_task, "completed")
            review_task = sched._review_tasks.get(dev_task)
            assert review_task is not None, "评审任务未派发"

            # 模拟 PR 缺失：verdict 复读时 head 不可读
            gh.pr_head_sha = None
            assert await tm2.transition_task(review_task, "running")
            assert await tm2.transition_task(
                review_task, "completed", result=REVIEW_PASS_TEXT)
            got = await store.get_issue(i105)
            assert got["state"] == "BLOCKED", (
                f"PR 缺失时 issue 应 BLOCKED（不放行），实际 {got['state']}")
            assert len(await store.events("pr_missing", i105)) == 1
        finally:
            await tm2.close()

    async def test_pr_head_unreadable_gate_blocks(self, store, tm, catalog, tmp_dir):
        i106 = await _make_ready_issue(store, gh_no=106)
        gh = FakeGh()
        gh.pr_results = [{"url": "https://github.com/x/y/pull/508", "number": 508}]
        gh.pr_head_sha = None  # PR 复读 404（head 始终不可读）
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)

        holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / "tasks18.db", notify=_notify)
        await tm2.open()
        try:
            sched = _scheduler(store, gw, wtm, tm2, git)
            holder["sched"] = sched
            await ensure_reviewer_identity(catalog)

            r = await sched.dispatch(i106)
            dev_task = r["task_id"]
            assert await tm2.transition_task(dev_task, "running")
            assert await tm2.transition_task(dev_task, "completed")
            got = await store.get_issue(i106)
            assert got["state"] == "BLOCKED", (
                f"PR 复读 404 应被门禁阻塞，实际 {got['state']}")
            assert len(await store.events("pr_identity_rejected", i106)) == 1
            assert len(await store.events("pr_open", i106)) == 0
            assert sched._review_tasks.get(dev_task) is None
        finally:
            await tm2.close()


# ============================================================
# T12: 调度器评审事件 head SHA 契约（合并控制器合格性重读依赖）
# ============================================================

class TestT12SchedulerHeadContract:
    """review_passed 事件 result 携带 head_sha 前缀——T12 合并控制器
    据此核对评审 verdict 与合并时 head SHA 一致。"""

    async def test_review_passed_event_carries_head_sha(self, store, tm, catalog, tmp_dir):
        i125 = await _make_ready_issue(store, gh_no=125)
        gh = FakeGh()
        gh.pr_results = [{"url": "https://github.com/x/y/pull/505", "number": 505}]
        gh.pr_head_sha = REVIEWER_SHA
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)

        holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / "tasks19.db", notify=_notify)
        await tm2.open()
        try:
            sched = _scheduler(store, gw, wtm, tm2, git)
            holder["sched"] = sched
            await ensure_reviewer_identity(catalog)

            r = await sched.dispatch(i125)
            dev_task = r["task_id"]
            assert await tm2.transition_task(dev_task, "running")
            assert await tm2.transition_task(dev_task, "completed")
            assert (await store.get_issue(i125))["state"] == "REVIEWING"
            review_task = sched._review_tasks.get(dev_task)
            assert review_task is not None
            assert await tm2.transition_task(review_task, "running")
            assert await tm2.transition_task(review_task, "completed",
                                             result=REVIEW_PASS_TEXT)
            evs = await store.events("review_passed", i125)
            assert evs, "评审通过应写 review_passed 事件"
            assert evs[-1]["result"].startswith(
                "head_sha=" + REVIEWER_SHA + ";"), evs[-1]["result"]
        finally:
            await tm2.close()

    async def test_long_reason_keeps_head_sha_prefix(self, store, tm, catalog, tmp_dir):
        # T12 dual-axis fix: when reason exceeds budget, event result preserves head_sha= prefix, total length <=120
        i126 = await _make_ready_issue(store, gh_no=126)
        gh = FakeGh()
        gh.pr_results = [{"url": "https://github.com/x/y/pull/505", "number": 505}]
        gh.pr_head_sha = REVIEWER_SHA
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)
        holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / "tasks20.db", notify=_notify)
        await tm2.open()
        try:
            sched = _scheduler(store, gw, wtm, tm2, git)
            holder["sched"] = sched
            await ensure_reviewer_identity(catalog)
            long_reason = "logical error" * 60  # 120 chars, exceeds budget after prefix (104)
            long_pass = "review passed." + json.dumps(
                {"verdict": "pass", "reason": long_reason,
                 "head_sha": REVIEWER_SHA})
            r = await sched.dispatch(i126)
            dev_task = r["task_id"]
            assert await tm2.transition_task(dev_task, "running")
            assert await tm2.transition_task(dev_task, "completed")
            assert (await store.get_issue(i126))["state"] == "REVIEWING"
            review_task = sched._review_tasks.get(dev_task)
            assert review_task is not None
            assert await tm2.transition_task(review_task, "running")
            assert await tm2.transition_task(review_task, "completed",
                                             result=long_pass)
            evs = await store.events("review_passed", i126)
            assert evs, "review pass should write review_passed event"
            res = evs[-1]["result"]
            assert res.startswith("head_sha=" + REVIEWER_SHA + ";"), res
            assert len(res) <= 120, res
        finally:
            await tm2.close()


# ============================================================
# T18: task-level single writable root (sandbox_root)
# ============================================================

class TestT18SandboxRoot:

    async def test_compute_sandbox_root(self):
        from app.factory.scheduler import compute_sandbox_root

        # same drive: LCA of clone and worktree_root
        assert compute_sandbox_root(CLONE, WTS) == CLONE
        # case-insensitive LCA (keeps the first path's casing)
        assert compute_sandbox_root(r"C:\Clones\Test", WTS) == r"C:\Clones\Test"
        # cross-drive degeneration: LCA shrinks to drive letter -> fall back to worktree_root
        assert compute_sandbox_root(r"C:\x\repo", r"D:\wts\repo-wt") == r"D:\wts\repo-wt"

    async def test_dispatch_stores_sandbox_root(self, store, tm, catalog, tmp_dir):
        from app.factory.scheduler import compute_sandbox_root

        issue_id = await _make_ready_issue(store, gh_no=91)
        gh = FakeGh()
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)
        sched = FactoryScheduler(store, gw, wtm, tm, git_runner=git, submission=make_submission(tm))
        result = await sched.dispatch(issue_id)
        got = await tm.get_task(result["task_id"])
        assert got["sandbox_root"] == compute_sandbox_root(CLONE, WTS)
        assert got["workspace"] == result["worktree_path"]
        assert got["writes_authorized"] == 1


# ============================================================
# T23: 规划晋级（PLANNING/WAITING_DEPENDENCY → 闸门判定 → READY）
# ============================================================


class TestT23PlanningPromotion:

    async def _sched(self, store, tm, gate, *, block_ci=True):
        """gate=None 即未接闸门（fail-closed 路径）。"""
        gh = FakeGh()
        if block_ci:
            gh.check_runs = [
                {"check_run_id": 1, "conclusion": "failure", "name": "lint"}]
        gw = GitHubGateway(runner=gh)
        git = FakeGit()
        wtm = WorktreeManager(store, git)
        kw = {"dependency_check": gate} if gate is not None else {}
        return FactoryScheduler(store, gw, wtm, tm, git_runner=git, submission=make_submission(tm), **kw), gh

    async def test_planning_no_deps_promotes_ready(self, store, tm, catalog, tmp_dir):
        """无依赖 + 闸门已接：poll() 晋级 PLANNING → READY；base_ci 红则不派发。"""
        issue_id = await _make_nonready_issue(store, state="PLANNING", gh_no=400)
        sched, _ = await self._sched(store, tm, DependencyGate(store).unresolved)
        res = await sched.poll()
        got = await store.get_issue(issue_id)
        assert got["state"] == "READY"
        evs = await store.events("planning_promoted", issue_id)
        assert len(evs) == 1
        assert evs[0]["from_state"] == "PLANNING" and evs[0]["to_state"] == "READY"
        # 晋级后被 base_ci 红挡在派发前：不创建任务（负路径无副作用）
        assert res and all(not r["dispatched"] for r in res)

    async def test_planning_open_dep_waits_then_ready(self, store, tm, catalog, tmp_dir):
        """有未交付依赖：PLANNING → WAITING_DEPENDENCY；依赖交付后 → READY。"""
        i401 = await _make_nonready_issue(store, state="PLANNING", gh_no=401)
        await store.register_issue(REPO, None, 402)
        await store.add_dependency(REPO, 401, 402)
        sched, _ = await self._sched(store, tm, DependencyGate(store).unresolved)
        await sched.poll()
        got = await store.get_issue(i401)
        assert got["state"] == "WAITING_DEPENDENCY"
        evs = await store.events("planning_promoted", i401)
        assert len(evs) == 1
        assert evs[0]["result"].startswith("unresolved dependencies: [402]")
        # 仍在等待：重复 poll 不再迁移、不重复写事件（幂等）
        await sched.poll()
        assert len(await store.events("planning_promoted", i401)) == 1
        # 依赖交付后下一 tick 晋级 READY
        await _t09_drive_to_done(store, 402)
        await sched.poll()
        assert (await store.get_issue(i401))["state"] == "READY"

    async def test_no_gate_stays_planning_refused(self, store, tm, catalog, tmp_dir):
        """闸门未接（dependency_check=None）：fail-closed 滞留 PLANNING + 记账；幂等不刷屏。"""
        issue_id = await _make_nonready_issue(store, state="PLANNING", gh_no=403)
        sched, _ = await self._sched(store, tm, None)
        await sched.poll()
        assert (await store.get_issue(issue_id))["state"] == "PLANNING"
        evs = await store.events("planning_refused", issue_id)
        assert len(evs) == 1 and "fail-closed" in evs[0]["result"]
        await sched.poll()
        assert len(await store.events("planning_refused", issue_id)) == 1

    async def test_gate_error_stays_planning(self, store, tm, catalog, tmp_dir):
        """闸门校验失败（DependencyError）：拒绝晋级 + 失败原因入事件流水。"""
        issue_id = await _make_nonready_issue(store, state="PLANNING", gh_no=404)

        async def _boom(repo_id: str, gh_no: int) -> list[int]:
            raise DependencyError("cycle", "planned cycle for test")

        sched, _ = await self._sched(store, tm, _boom)
        await sched.poll()
        assert (await store.get_issue(issue_id))["state"] == "PLANNING"
        evs = await store.events("planning_refused", issue_id)
        assert len(evs) == 1 and "cycle" in evs[0]["result"]

    async def test_paused_repo_not_promoted(self, store, tm, catalog, tmp_dir):
        """T15 暂停标志门：暂停仓库不晋级。"""
        issue_id = await _make_nonready_issue(store, state="PLANNING", gh_no=405)
        await store.set_repo_paused(REPO, True)
        sched, _ = await self._sched(store, tm, DependencyGate(store).unresolved)
        await sched.poll()
        assert (await store.get_issue(issue_id))["state"] == "PLANNING"
        assert await store.events("planning_promoted", issue_id) == []

    async def test_double_poll_idempotent(self, store, tm, catalog, tmp_dir):
        """双 poll 重入：单次迁移 + 单条 planning_promoted 事件。"""
        issue_id = await _make_nonready_issue(store, state="PLANNING", gh_no=406)
        sched, _ = await self._sched(store, tm, DependencyGate(store).unresolved)
        await sched.poll()
        await sched.poll()
        assert (await store.get_issue(issue_id))["state"] == "READY"
        assert len(await store.events("planning_promoted", issue_id)) == 1

# ============================================================
# T23b：stale-head 重评（poll 同锁重派 / verdict 双门 / 幂等重放）
# ============================================================

T23B_OLD_HEAD = "1122334455667788990011223344556677889900"
T23B_NEW_HEAD = "9900112233445566778899001122334455667788"
T23B_MID_HEAD = "55556666777788889999aaaabbbbccccddeeff00"


async def _t23b_full_chain(store, catalog, tmp_dir, gh_no, pr_no, db_name):
    """READY → dispatch → dev 完成 → 评审通过(head=OLD) → WAITING_CI。

    返回 (sched, tm2, gh, i, dev_task, t1)；调用方负责 close tm2。"""
    i = await _make_ready_issue(store, gh_no=gh_no)
    gh = FakeGh()
    gh.pr_results = [{"url": f"https://github.com/x/y/pull/{pr_no}",
                      "number": pr_no}]
    gh.pr_head_sha = T23B_OLD_HEAD
    gw = GitHubGateway(runner=gh)
    git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                   "worktree add": [GitResult(True, 0, "", "")],
                   "push -u": [GitResult(True, 0, "", "")]})
    wtm = WorktreeManager(store, git)
    holder: dict[str, Any] = {}

    async def _notify(event: dict):
        s = holder.get("sched")
        if s:
            await s.on_task_state(event)

    tm2 = TaskManager(tmp_dir / db_name, notify=_notify)
    await tm2.open()
    sched = _scheduler(store, gw, wtm, tm2, git)
    holder["sched"] = sched
    await ensure_reviewer_identity(catalog)
    r = await sched.dispatch(i)
    assert r["dispatched"] is True
    dev_task = r["task_id"]
    assert await tm2.transition_task(dev_task, "running")
    assert await tm2.transition_task(dev_task, "completed")
    t1 = sched._review_tasks.get(dev_task)
    assert t1 is not None
    assert await tm2.transition_task(t1, "running")
    assert await tm2.transition_task(
        t1, "completed",
        result=REVIEW_PASS_TEXT.replace(REVIEWER_SHA, T23B_OLD_HEAD))
    assert (await store.get_issue(i))["state"] == "WAITING_CI"
    return sched, tm2, gh, i, dev_task, t1


async def _t23b_seed_waiting_ci(store, gh_no, pr_no, head,
                                with_events=True) -> str:
    """READY issue 手工推进到 WAITING_CI，可选种入 pr_open/review_passed 事件。"""
    i = await _make_ready_issue(store, gh_no=gh_no)
    for state in ("CLAIMED", "DEVELOPING", "PR_OPEN", "WAITING_CI"):
        await store.transition_issue(i, state)
    if with_events:
        # #76：类型化列与生产 producer 同形（stale 重评已切 facts_for）
        await store.append_event(
            "pr_open", i, "PR_OPEN", "PR_OPEN",
            idem_key="pr-opened:" + i,
            result=(f"pr=https://github.com/x/y/pull/{pr_no};"
                    f"number={pr_no}"),
            pr_number=pr_no)
        await store.append_event(
            "review_passed", i, "REVIEWING", "WAITING_CI",
            idem_key="review-passed:" + i,
            result=f"head_sha={head};diff 完整，测试通过",
            pr_number=pr_no, head_sha=head)
    return i


def _t23b_seeded_sched(store, tm, gh):
    git = FakeGit()
    return _scheduler(store, GitHubGateway(runner=gh),
                      WorktreeManager(store, git), tm, git)


class TestT23bStaleHeadRedispatch:
    """head 移动后重派独立评审：幂等去重、inflight 挡二派、闸门 fail-closed。"""

    async def test_full_stale_redispatch_chain(self, store, tm, catalog,
                                                tmp_dir):
        sched, tm2, gh, i, dev_task, t1 = await _t23b_full_chain(
            store, catalog, tmp_dir, 110, 511, "tasks_t23b1.db")
        try:
            gh.pr_head_sha = T23B_NEW_HEAD
            res = await sched.redispatch_stale_reviews()
            assert len(res) == 1
            assert res[0]["redispatched"] is True
            t2 = res[0].get("review_task_id")
            assert t2
            assert (await store.get_issue(i))["state"] == "REVIEWING"
            evs = await store.events("review_redispatched", i)
            assert len(evs) == 1
            assert evs[0]["idem_key"] == \
                f"review-redispatched:{i}:511:{T23B_NEW_HEAD}"
            assert evs[0]["result"] == \
                f"head moved {T23B_OLD_HEAD} -> {T23B_NEW_HEAD}"
            t2 = sched._review_tasks.get(dev_task)
            assert t2 is not None and t2 != t1
            assert sched._review_context[t2]["dev_task"] == dev_task
            assert await tm2.transition_task(t2, "running")
            assert await tm2.transition_task(
                t2, "completed",
                result=REVIEW_PASS_TEXT.replace(REVIEWER_SHA,
                                                T23B_NEW_HEAD))
            assert (await store.get_issue(i))["state"] == "WAITING_CI"
            passed = await store.events("review_passed", i)
            assert passed[-1]["result"].startswith(
                f"head_sha={T23B_NEW_HEAD};")
            res2 = await sched.redispatch_stale_reviews()
            assert res2[0]["reason"] == "head-unmoved-or-inflight"
            assert len(await store.events("review_redispatched", i)) == 1
        finally:
            await tm2.close()

    async def test_pr_number_missing(self, store, tm):
        i = await _t23b_seed_waiting_ci(store, 111, 512, T23B_OLD_HEAD,
                                        with_events=False)
        gh = FakeGh()
        gh.pr_head_sha = T23B_NEW_HEAD
        sched = _t23b_seeded_sched(store, tm, gh)
        res = await sched.redispatch_stale_reviews()
        assert res == [{"issue_id": i, "redispatched": False,
                        "reason": "pr-number-missing"}]

    async def test_head_unmoved(self, store, tm):
        i = await _t23b_seed_waiting_ci(store, 112, 513, T23B_OLD_HEAD)
        gh = FakeGh()
        gh.pr_head_sha = T23B_OLD_HEAD
        sched = _t23b_seeded_sched(store, tm, gh)
        res = await sched.redispatch_stale_reviews()
        assert res[0]["reason"] == "head-unmoved-or-inflight"
        assert (await store.get_issue(i))["state"] == "WAITING_CI"

    async def test_first_review_missing_head_readable(self, store, tm,
                                                      catalog):
        """Gap-2: WAITING_CI、从未有过被接受评审(last_head=None)，
        PR head 可读时必须派发首次评审，而不是按 head-unmoved 跳过。"""
        i = await _t23b_seed_waiting_ci(store, 120, 521, T23B_OLD_HEAD,
                                        with_events=False)
        await store.append_event(
            "pr_open", i, "PR_OPEN", "PR_OPEN",
            idem_key="pr-opened:" + i,
            result="pr=https://github.com/x/y/pull/521;number=521",
            pr_number=521)
        gh = FakeGh()
        gh.pr_head_sha = T23B_OLD_HEAD
        sched = _t23b_seeded_sched(store, tm, gh)
        await ensure_reviewer_identity(catalog)
        res = await sched.redispatch_stale_reviews()
        assert res[0]["redispatched"] is True
        assert res[0]["review_task_id"]
        assert (await store.get_issue(i))["state"] == "REVIEWING"
        evs = await store.events("review_redispatched", i)
        assert len(evs) == 1
        assert evs[0]["idem_key"] == \
            f"review-redispatched:{i}:521:{T23B_OLD_HEAD}"
        assert evs[0]["result"] == f"head moved - -> {T23B_OLD_HEAD}"

    async def test_inflight_blocks_second_redispatch(self, store, tm,
                                                     catalog, tmp_dir):
        sched, tm2, gh, i, _dev_task, _ = await _t23b_full_chain(
            store, catalog, tmp_dir, 113, 514, "tasks_t23b4.db")
        try:
            gh.pr_head_sha = T23B_MID_HEAD
            res1 = await sched.redispatch_stale_reviews()
            assert res1[0]["redispatched"] is True
            assert (await store.get_issue(i))["state"] == "REVIEWING"
            # 状态回到 WAITING_CI 但 t2 仍在飞行：二派必须被挡
            await store.transition_issue(i, "WAITING_CI")
            gh.pr_head_sha = T23B_NEW_HEAD
            res2 = await sched.redispatch_stale_reviews()
            assert res2[0]["redispatched"] is False
            assert res2[0]["reason"] == "head-unmoved-or-inflight"
            assert (await store.get_issue(i))["state"] == "WAITING_CI"
            assert len(await store.events("review_redispatched", i)) == 1
        finally:
            await tm2.close()

    async def test_flag_off_noop(self, store, tm):
        i = await _make_flag_off_issue(store, gh_no=114)
        for state in ("CLAIMED", "DEVELOPING", "PR_OPEN", "WAITING_CI"):
            await store.transition_issue(i, state)
        await store.append_event(
            "pr_open", i, "PR_OPEN", "PR_OPEN",
            idem_key="pr-opened:" + i,
            result="pr=https://github.com/x/y/pull/515;number=515",
            pr_number=515)
        await store.append_event(
            "review_passed", i, "REVIEWING", "WAITING_CI",
            idem_key="review-passed:" + i,
            result=f"head_sha={T23B_OLD_HEAD};diff 完整，测试通过",
            pr_number=515, head_sha=T23B_OLD_HEAD)
        gh = FakeGh()
        gh.pr_head_sha = T23B_NEW_HEAD
        sched = _t23b_seeded_sched(store, tm, gh)
        assert await sched.redispatch_stale_reviews() == []

    async def test_repo_paused_noop(self, store, tm):
        i = await _t23b_seed_waiting_ci(store, 115, 516, T23B_OLD_HEAD)
        await store.set_repo_paused(REPO, True)
        gh = FakeGh()
        gh.pr_head_sha = T23B_NEW_HEAD
        sched = _t23b_seeded_sched(store, tm, gh)
        assert await sched.redispatch_stale_reviews() == []
        assert (await store.get_issue(i))["state"] == "WAITING_CI"

    async def test_finish_replay_same_head_idempotent(self, store, tm,
                                                       catalog, tmp_dir):
        sched, tm2, _gh, i, _, t1 = await _t23b_full_chain(
            store, catalog, tmp_dir, 116, 517, "tasks_t23b6.db")
        try:
            # gh.pr_head_sha 保持 OLD：同 head 重放 finish（重启重放场景）
            res = await sched.finish_review_task(t1)
            assert res["finished"] is True
            assert res["to_state"] == "WAITING_CI"
            assert (await store.get_issue(i))["state"] == "WAITING_CI"
            assert len(await store.events("review_passed", i)) == 1
        finally:
            await tm2.close()

    async def test_finish_replay_head_moved_stale_verdict(self, store, tm,
                                                            catalog, tmp_dir):
        sched, tm2, gh, i, dev_task, t1 = await _t23b_full_chain(
            store, catalog, tmp_dir, 117, 518, "tasks_t23b7.db")
        try:
            gh.pr_head_sha = T23B_NEW_HEAD
            res = await sched.finish_review_task(t1)
            assert res["finished"] is False
            assert "已派发重评" in res["reason"]
            evs = await store.events("review_verdict_stale", i)
            assert len(evs) == 1
            assert evs[0]["from_state"] == "WAITING_CI"
            assert (await store.get_issue(i))["state"] == "REVIEWING"
            assert sched._review_tasks.get(dev_task) != t1
        finally:
            await tm2.close()

    async def test_review_task_failed_dual_gate(self, store, tm, catalog,
                                                tmp_dir):
        i = await _make_ready_issue(store, gh_no=118)
        gh = FakeGh()
        gh.pr_results = [{"url": "https://github.com/x/y/pull/519",
                          "number": 519}]
        gh.pr_head_sha = T23B_OLD_HEAD
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)
        holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / "tasks_t23b8.db", notify=_notify)
        await tm2.open()
        try:
            sched = _scheduler(store, gw, wtm, tm2, git)
            holder["sched"] = sched
            await ensure_reviewer_identity(catalog)
            r = await sched.dispatch(i)
            dev_task = r["task_id"]
            assert await tm2.transition_task(dev_task, "running")
            assert await tm2.transition_task(dev_task, "completed")
            t1 = sched._review_tasks.get(dev_task)
            assert t1 is not None
            assert await tm2.transition_task(t1, "running")
            # 双门第二轴：状态被并发推进到 WAITING_CI 后评审任务才失败
            await store.transition_issue(i, "WAITING_CI")
            await sched.on_review_task_failed(t1, "boom")
            assert (await store.get_issue(i))["state"] == "BLOCKED"
            evs = await store.events("review_task_failed", i)
            assert len(evs) == 1
            assert evs[0]["from_state"] == "WAITING_CI"
            assert evs[0]["to_state"] == "BLOCKED"
        finally:
            await tm2.close()

    async def test_poll_wires_stale_redispatch(self, store, tm, catalog):
        i = await _t23b_seed_waiting_ci(store, 119, 520, T23B_OLD_HEAD)
        gh = FakeGh()
        gh.pr_head_sha = T23B_NEW_HEAD
        git = FakeGit()
        sched = _scheduler(store, GitHubGateway(runner=gh),
                           WorktreeManager(store, git), tm, git)
        await ensure_reviewer_identity(catalog)
        results = await sched.poll()
        assert results == []
        assert (await store.get_issue(i))["state"] == "REVIEWING"
        assert len(await store.events("review_redispatched", i)) == 1

# ============================================================
# T24: re-entry cycle (NEEDS_FIX -> DEVELOPING) PR reuse
# ============================================================


class TestT24ReentryCycle:
    """T24: cycle-level idempotency keys are scoped per dev cycle (#60: the
    cycle token is the latest run_id, so the resume path that reuses a task_id
    still gets a fresh key); an open PR on the same head branch is reused
    (find_open_pr), no duplicate creation."""

    async def test_second_cycle_reuses_open_pr(self, store, tm, catalog,
                                                tmp_dir):
        i = await _make_ready_issue(store, gh_no=83)
        gh = FakeGh()
        gh.pr_results = [{"url": f"https://github.com/{REPO}/pull/501",
                          "number": 501}]
        gh.pr_head_sha = REVIEWER_SHA
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)

        holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / "tasks21.db", notify=_notify)
        await tm2.open()
        try:
            sched = _scheduler(store, gw, wtm, tm2, git)
            holder["sched"] = sched
            await ensure_captain_identity(catalog)
            await ensure_reviewer_identity(catalog)

            # cycle 1: normal finish -> fresh PR created
            r1 = await sched.dispatch(i)
            assert r1["dispatched"] is True
            dev1 = r1["task_id"]
            assert await tm2.transition_task(dev1, "running")
            assert await tm2.transition_task(dev1, "completed")
            assert (await store.get_issue(i))["state"] == "REVIEWING"
            assert len(
                [c for c in gh.calls if c[:2] == ("pr", "create")]) == 1

            # cycle 2: NEEDS_FIX -> DEVELOPING re-entry finish
            await store.transition_issue(i, "NEEDS_FIX")
            await store.transition_issue(i, "DEVELOPING")
            gh.open_prs = [{"number": 501, "state": "open",
                            "head": {"ref": "factory/issue-83",
                                     "repo": {"full_name": REPO}}}]
            fin = await sched.finish_dev_task(i, "T-cycle2")
            assert fin["finished"] is True
            assert fin["pr_number"] == 501
            assert (await store.get_issue(i))["state"] == "REVIEWING"
            assert len(
                [c for c in gh.calls if c[:2] == ("pr", "create")]) == 1
            assert sched._review_tasks.get("T-cycle2") is not None
            # #60：pr_open 幂等键按周期令牌（最新 run_id）作用域——
            # 周期 1 用 dev1 的 run_id；周期 2 的 T-cycle2 无 run 史，
            # 回退 task_id（旧键形）。两周期键不同，收尾链各走完整。
            run1 = (await tm2.get_runs(dev1))[-1]["run_id"]
            keys = [e["idem_key"]
                    for e in await store.events("pr_open", i)]
            assert keys == [f"pr-opened:{i}:{run1}",
                            f"pr-opened:{i}:T-cycle2"]
        finally:
            await tm2.close()

    async def test_task_failed_keys_scoped_per_task(self, store, tm,
                                                    catalog, tmp_dir):
        i = await _make_ready_issue(store, gh_no=84)
        gh = FakeGh()
        gw = GitHubGateway(runner=gh)
        git = FakeGit()
        wtm = WorktreeManager(store, git)

        holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / "tasks22.db", notify=_notify)
        await tm2.open()
        try:
            sched = _scheduler(store, gw, wtm, tm2, git)
            holder["sched"] = sched
            await ensure_captain_identity(catalog)

            r1 = await sched.dispatch(i)
            dev1 = r1["task_id"]
            assert await tm2.transition_task(dev1, "running")
            assert await tm2.transition_task(
                dev1, "failed", error="dev cycle 1 broken")
            assert (await store.get_issue(i))["state"] == "BLOCKED"
            ev1 = await store.events("task_failed", i)
            assert len(ev1) == 1
            assert ev1[0]["idem_key"] == f"task-failed:{i}:{dev1}"

            # BLOCKED has no legal exit; raw update mirrors the
            # live manual-unlock precedent
            async with store.db.execute(
                    "UPDATE factory_issue SET state=? "
                    "WHERE issue_id=?", ("DEVELOPING", i)):
                pass
            await store.db.commit()

            await sched.on_task_failed(i, "T-cycle2",
                                       "dev cycle 2 broken")
            assert (await store.get_issue(i))["state"] == "BLOCKED"
            ev2 = await store.events("task_failed", i)
            assert len(ev2) == 2
            assert [e["idem_key"] for e in ev2] == [
                f"task-failed:{i}:{dev1}",
                f"task-failed:{i}:T-cycle2"]
        finally:
            await tm2.close()



# ============================================================
# T25: remote issue discovery (poll discovers remote open issues)
# ============================================================


class TestIssueDiscovery:
    """poll() finds remote open issues missing from the ledger, registers PLANNING."""

    async def _sched(self, store, tm, gh=None, gate=None):
        gh = gh or FakeGh()
        gw = GitHubGateway(runner=gh)
        git = FakeGit()
        wtm = WorktreeManager(store, git)
        kw = {"dependency_check": gate} if gate is not None else {}
        return FactoryScheduler(store, gw, wtm, tm, git_runner=git, submission=make_submission(tm), **kw), gh

    async def _seed_project(self, store, *, enabled=True, discover=None):
        await store.upsert_project(REPO, name="test-repo", default_branch="main",
                                   local_clone_path=CLONE, worktree_root=WTS,
                                   base_ref="main")
        kw = {"enabled": enabled}
        if discover is not None:
            kw["issue_discovery"] = discover
        await store.set_feature_flags(REPO, **kw)

    async def test_discovered_issue_registered_planning(self, store, tm, catalog, tmp_dir):
        """issue_discovery default on: remote #5 not in ledger -> poll registers it PLANNING."""
        await self._seed_project(store)
        sched, _ = await self._sched(store, tm)
        await sched.poll()
        rows = await store.list_issues(REPO, state="PLANNING")
        assert [r["gh_issue_number"] for r in rows] == [5]
        evs = await store.events("issue", rows[0]["issue_id"])
        assert len(evs) == 1
        assert evs[0]["from_state"] is None and evs[0]["to_state"] == "PLANNING"

    async def test_known_remote_issue_not_reregistered(self, store, tm, catalog, tmp_dir):
        """Remote #5 already in ledger (normal path): poll dedupes, events stay at 1."""
        await self._seed_project(store)
        i = await store.register_issue(REPO, None, 5)
        sched, _ = await self._sched(store, tm)
        await sched.poll()
        assert len(await store.list_issues(REPO)) == 1
        assert len(await store.events("issue", i["issue_id"])) == 1

    async def test_gh_api_failure_no_crash_no_register(self, store, tm, catalog, tmp_dir):
        """gh api failure: poll survives, nothing registered."""
        await self._seed_project(store)
        sched, _ = await self._sched(store, tm, gh=FakeGh(issues_fail=True))
        await sched.poll()
        assert await store.list_issues(REPO) == []

    async def test_discovery_flag_off_not_registered(self, store, tm, catalog, tmp_dir):
        """issue_discovery=False: remote issues are not registered."""
        await self._seed_project(store, discover=False)
        sched, _ = await self._sched(store, tm)
        await sched.poll()
        assert await store.list_issues(REPO) == []

    async def test_discovered_issue_promotes_ready_with_gate(self, store, tm, catalog, tmp_dir):
        """Gate wired: discovered #5 promotes PLANNING -> READY in the same poll."""
        await self._seed_project(store)
        gh = FakeGh()
        gh.check_runs = [{"check_run_id": 1, "conclusion": "failure", "name": "lint"}]
        sched, _ = await self._sched(store, tm, gh=gh,
                                     gate=DependencyGate(store).unresolved)
        res = await sched.poll()
        rows = await store.list_issues(REPO)
        assert [r["gh_issue_number"] for r in rows] == [5]
        assert rows[0]["state"] == "READY"
        # base CI red keeps dispatch out of the door (no task created)
        assert res and all(not r["dispatched"] for r in res)

    async def test_flag_default_and_override(self, store):
        """Default flags carry issue_discovery=True; set_feature_flags overrides."""
        await self._seed_project(store)
        flags = await store.get_feature_flags(REPO)
        assert flags["issue_discovery"] is True
        got = await store.set_feature_flags(REPO, issue_discovery=False)
        assert got["issue_discovery"] is False
        assert (await store.get_feature_flags(REPO))["issue_discovery"] is False
class TestPrIdentityGate:
    """#7 Part 1：PR 身份复读门禁——6 项全过才 pr_open + 派发，否则阻塞。"""

    async def _drive(self, store, tm, catalog, tmp_dir, *, gh_no,
                     db_suffix, **gh_overrides):
        i = await _make_ready_issue(store, gh_no=gh_no)
        gh = FakeGh()
        gh.pr_results = [{"url": f"https://github.com/{REPO}/pull/{900 + gh_no}",
                          "number": 900 + gh_no}]
        gh.pr_head_sha = REVIEWER_SHA
        for attr, val in gh_overrides.items():
            setattr(gh, attr, val)
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)
        holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / f"{db_suffix}.db", notify=_notify)
        await tm2.open()
        sched = _scheduler(store, gw, wtm, tm2, git)
        holder["sched"] = sched
        await ensure_reviewer_identity(catalog)
        r = await sched.dispatch(i)
        dev = r["task_id"]
        assert await tm2.transition_task(dev, "running")
        assert await tm2.transition_task(dev, "completed")
        return i, gh, sched, dev, tm2

    async def _assert_blocked(self, store, sched, i, dev, *, fragment):
        got = await store.get_issue(i)
        assert got["state"] == "BLOCKED", f"实际 {got['state']}"
        evs = await store.events("pr_identity_rejected", i)
        assert len(evs) == 1 and fragment in evs[0]["result"]
        assert await store.events("pr_open", i) == []
        assert sched._review_tasks.get(dev) is None

    async def test_read_failure_blocks(self, store, tm, catalog, tmp_dir):
        i, _gh, sched, dev, tm2 = await self._drive(
            store, tm, catalog, tmp_dir, gh_no=71, db_suffix="i7a",
            pr_read_fail=True)
        try:
            await self._assert_blocked(store, sched, i, dev, fragment="复读失败")
        finally:
            await tm2.close()

    async def test_pr_closed_blocks(self, store, tm, catalog, tmp_dir):
        i, _gh, sched, dev, tm2 = await self._drive(
            store, tm, catalog, tmp_dir, gh_no=72, db_suffix="i7b",
            pr_state="closed")
        try:
            await self._assert_blocked(store, sched, i, dev,
                                      fragment="state=closed")
        finally:
            await tm2.close()

    async def test_head_ref_mismatch_blocks(self, store, tm, catalog, tmp_dir):
        i, _gh, sched, dev, tm2 = await self._drive(
            store, tm, catalog, tmp_dir, gh_no=73, db_suffix="i7c",
            pr_head_ref="evil/ref")
        try:
            await self._assert_blocked(store, sched, i, dev,
                                       fragment="head.ref")
        finally:
            await tm2.close()

    async def test_fork_head_blocks(self, store, tm, catalog, tmp_dir):
        i, _gh, sched, dev, tm2 = await self._drive(
            store, tm, catalog, tmp_dir, gh_no=74, db_suffix="i7d",
            pr_head_repo="someone/fork")
        try:
            await self._assert_blocked(store, sched, i, dev, fragment="fork")
        finally:
            await tm2.close()

    async def test_base_ref_mismatch_blocks(self, store, tm, catalog, tmp_dir):
        i, _gh, sched, dev, tm2 = await self._drive(
            store, tm, catalog, tmp_dir, gh_no=75, db_suffix="i7e",
            pr_base_ref="develop")
        try:
            await self._assert_blocked(store, sched, i, dev,
                                       fragment="base.ref")
        finally:
            await tm2.close()

    async def test_empty_head_sha_blocks(self, store, tm, catalog, tmp_dir):
        i, _gh, sched, dev, tm2 = await self._drive(
            store, tm, catalog, tmp_dir, gh_no=76, db_suffix="i7f",
            pr_head_sha="")   # 空字符串（非 None——None 是 404 用例）
        try:
            await self._assert_blocked(store, sched, i, dev,
                                       fragment="head.sha")
        finally:
            await tm2.close()

    async def test_pr_gone_404_blocks(self, store, tm, catalog, tmp_dir):
        i, _gh, sched, dev, tm2 = await self._drive(
            store, tm, catalog, tmp_dir, gh_no=77, db_suffix="i7h",
            pr_head_sha=None)
        try:
            await self._assert_blocked(store, sched, i, dev, fragment="404")
        finally:
            await tm2.close()

    async def test_all_pass_pr_open_and_dispatch(self, store, tm, catalog, tmp_dir):
        i, _gh, sched, dev, tm2 = await self._drive(
            store, tm, catalog, tmp_dir, gh_no=70, db_suffix="i7g")
        try:
            got = await store.get_issue(i)
            assert got["state"] == "REVIEWING", f"实际 {got['state']}"
            assert len(await store.events("pr_open", i)) == 1
            assert await store.events("pr_identity_rejected", i) == []
            assert sched._review_tasks.get(dev) is not None
        finally:
            await tm2.close()


# ============================================================
# #55: PR_OPEN 无 pr_open 事件的收尾重入（解除/重派死路修复）
# ============================================================


class TestPrOpenReentry:
    """#55：finish_dev_task 停在 PR 创建之前（pr_failed/pr_identity_rejected）
    → 前态 PR_OPEN 且无 pr_open 事件 → 解除/重派不得弹回 pr-number-missing，
    必须重入收尾链；已有 pr_open 事件或无任务史时语义不变（no-op/fail-closed）。
    """

    async def _drive_stalled(self, store, tm, catalog, tmp_dir, *, gh_no,
                             db_suffix):
        """播种停放现场：dev completed → finish 因 pr_fail 阻塞。

        返回时 issue=BLOCKED（前态 PR_OPEN、无 pr_open 事件）、dev 任务
        completed——与 #46 验收链实据（ISS-75158be0b8e3 事件 572-574）同构。
        """
        i = await _make_ready_issue(store, gh_no=gh_no)
        gh = FakeGh()
        gh.pr_results = [{"url": f"https://github.com/{REPO}/pull/{900 + gh_no}",
                          "number": 900 + gh_no}]
        gh.pr_head_sha = REVIEWER_SHA
        gh.pr_fail = True
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)
        holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / f"{db_suffix}.db", notify=_notify)
        await tm2.open()
        sched = FactoryScheduler(store, gw, wtm, tm2, git_runner=git, submission=make_submission(tm2))
        holder["sched"] = sched
        await ensure_reviewer_identity(catalog)
        r = await sched.dispatch(i)
        dev = r["task_id"]
        assert await tm2.transition_task(dev, "running")
        assert await tm2.transition_task(dev, "completed")
        got = await store.get_issue(i)
        assert got["state"] == "BLOCKED", f"播种失败：{got['state']}"
        assert await store.events("pr_open", i) == []
        assert len(await store.events("pr_failed", i)) == 1
        return i, gh, sched, dev, tm2

    async def test_finish_reenters_pr_open_without_pr_open_event(
            self, store, tm, catalog, tmp_dir):
        """#55 Part 1：PR_OPEN 无 pr_open → finish_dev_task 重入收尾成功。"""
        i, gh, sched, dev, tm2 = await self._drive_stalled(
            store, tm, catalog, tmp_dir, gh_no=95, db_suffix="i55a")
        try:
            # 人工解除回前态 PR_OPEN（审计通道，清恢复台账）
            await store.human_transition(
                i, "PR_OPEN", actor="test", reason="#55 重入测试解除")
            gh.pr_fail = False
            fin = await sched.finish_dev_task(i, dev)
            assert fin["finished"] is True, fin
            assert fin["pr_number"] == 995
            got = await store.get_issue(i)
            assert got["state"] == "REVIEWING", f"实际 {got['state']}"
            assert len(await store.events("pr_open", i)) == 1
            assert sched._review_tasks.get(dev) is not None
        finally:
            await tm2.close()

    async def test_redispatch_review_reenters_finish_when_no_pr_open(
            self, store, tm, catalog, tmp_dir):
        """#55 Part 2：评审重派遇 PR_OPEN 无 pr_open + dev completed → 重入收尾。"""
        i, gh, sched, _dev, tm2 = await self._drive_stalled(
            store, tm, catalog, tmp_dir, gh_no=96, db_suffix="i55b")
        try:
            await store.human_transition(
                i, "PR_OPEN", actor="test", reason="#55 重派重入测试解除")
            gh.pr_fail = False
            out = await sched.redispatch_review(i)
            assert out["result"] == "finish-reentered", out
            got = await store.get_issue(i)
            assert got["state"] == "REVIEWING", f"实际 {got['state']}"
            assert len(await store.events("pr_open", i)) == 1
        finally:
            await tm2.close()

    async def test_redispatch_review_blocks_without_dev_history(
            self, store, tm, catalog, tmp_dir):
        """#55 语义不变：PR_OPEN 无 pr_open 且无任务史 → 仍 fail-closed 阻塞。"""
        i = await _make_ready_issue(store, gh_no=97)
        gh = FakeGh()
        gw = GitHubGateway(runner=gh)
        git = FakeGit()
        wtm = WorktreeManager(store, git)
        tm2 = TaskManager(tmp_dir / "i55c.db")
        await tm2.open()
        try:
            sched = FactoryScheduler(store, gw, wtm, tm2, git_runner=git, submission=make_submission(tm2))
            await store.human_transition(
                i, "PR_OPEN", actor="test", reason="#55 无任务史播种")
            out = await sched.redispatch_review(i)
            assert out["result"] == "blocked", out
            got = await store.get_issue(i)
            assert got["state"] == "BLOCKED", f"实际 {got['state']}"
            assert len(await store.events("task_missing", i)) == 1
        finally:
            await tm2.close()

    async def test_finish_noop_when_pr_open_event_exists(
            self, store, tm, catalog, tmp_dir):
        """#55 语义不变：已有 pr_open 事件 → PR_OPEN 下 finish 零副作用 no-op。"""
        i = await _make_ready_issue(store, gh_no=98)
        gh = FakeGh()
        gw = GitHubGateway(runner=gh)
        git = FakeGit()
        wtm = WorktreeManager(store, git)
        tm2 = TaskManager(tmp_dir / "i55d.db")
        await tm2.open()
        try:
            sched = FactoryScheduler(store, gw, wtm, tm2, git_runner=git, submission=make_submission(tm2))
            await store.human_transition(
                i, "PR_OPEN", actor="test", reason="#55 no-op 播种")
            await store.append_event(
                "pr_open", i, "PR_OPEN", "PR_OPEN",
                idem_key=f"pr-opened:{i}:T-seed",
                result="pr=https://github.com/x/y/pull/901;number=901")
            fin = await sched.finish_dev_task(i, "T-seed")
            assert fin["finished"] is False, fin
            assert [c for c in git.calls if c[2] == "push"] == []
            assert [c for c in gh.calls if c[:2] == ("pr", "create")] == []
        finally:
            await tm2.close()

    async def test_unblock_redispatch_routes_to_finish_reentry(
            self, store, tm, catalog, tmp_dir):
        """#55 通道级：UnblockService 解除 pre=PR_OPEN → 重派走收尾重入。"""
        i, gh, sched, _dev, tm2 = await self._drive_stalled(
            store, tm, catalog, tmp_dir, gh_no=99, db_suffix="i55e")
        try:
            gh.pr_fail = False
            unblock = UnblockService(store, sched)
            out = await unblock.unblock(
                i, reason="#55 通道级解除", redispatch=True)
            assert out["to_state"] == "PR_OPEN", out
            assert out["redispatch"]["chain"] == "review-redispatch", out
            assert out["redispatch"]["dispatched"] is True, out
            got = await store.get_issue(i)
            assert got["state"] == "REVIEWING", f"实际 {got['state']}"
            assert len(await store.events("pr_open", i)) == 1
        finally:
            await tm2.close()


class TestNeedsFixCycle:
    """#58：NEEDS_FIX 修复环——设计 §6.3 REVIEWING/WAITING_CI → NEEDS_FIX
    → DEVELOPING 由周期协调器消费。覆盖：poll 消费 + 评审反馈注入指令、
    重试耗尽 BLOCKED、容量门、unblock 路由 NEEDS_FIX 不再丢弃修复工作。
    """

    REVIEW_FEEDBACK = ("head_sha=cc3439d;代码实现与 issue 要求一致，"
                       "但 PR 与 master 冲突（分叉夹具），需 rebase 返工")

    async def _seed_needs_fix(self, store, tm, catalog, tmp_dir, *, gh_no,
                              db_suffix):
        """播种 NEEDS_FIX 现场：dev completed → PR → REVIEWING → 评审失败。

        与 #46 验收链实据同构（ISS-75158be0b8e3 事件 612-613）。
        """
        i = await _make_ready_issue(store, gh_no=gh_no)
        gh = FakeGh()
        gh.pr_results = [{"url": f"https://github.com/{REPO}/pull/{800 + gh_no}",
                          "number": 800 + gh_no}]
        gh.pr_head_sha = REVIEWER_SHA
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)
        holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / f"{db_suffix}.db", notify=_notify)
        await tm2.open()
        sched = FactoryScheduler(store, gw, wtm, tm2, git_runner=git, submission=make_submission(tm2))
        holder["sched"] = sched
        await ensure_captain_identity(catalog)
        await ensure_reviewer_identity(catalog)
        r = await sched.dispatch(i)
        dev = r["task_id"]
        assert await tm2.transition_task(dev, "running")
        assert await tm2.transition_task(dev, "completed")
        assert (await store.get_issue(i))["state"] == "REVIEWING"
        # 评审失败 → NEEDS_FIX（模拟 finish_review_task 的评审失败侧）
        await store.append_event(
            "review_failed", i, "REVIEWING", "NEEDS_FIX",
            idem_key=f"review-failed:{i}:{dev}",
            result=self.REVIEW_FEEDBACK)
        await store.transition_issue(i, "NEEDS_FIX")
        return i, gh, sched, dev, tm2

    async def test_poll_consumes_needs_fix_with_review_feedback(
            self, store, tm, catalog, tmp_dir):
        """#58 主验收：poll 消费 NEEDS_FIX → DEVELOPING + 修复任务，
        评审反馈（review_failed 尾部）注入重试指令。"""
        i, _gh, sched, _dev, tm2 = await self._seed_needs_fix(
            store, tm, catalog, tmp_dir, gh_no=101, db_suffix="i58a")
        try:
            results = await sched.poll()
            entry = next(r for r in results if r.get("issue_id") == i)
            assert entry["dispatched"] is True, entry
            assert entry["result"] == "retry-1", entry
            got = await store.get_issue(i)
            assert got["state"] == "DEVELOPING", f"实际 {got['state']}"
            retries = await store.events("task_retry", i)
            assert len(retries) == 1
            assert "class=review-fix" in retries[0]["result"]
            # 新任务（或 resume 同任务）指令含评审反馈与「接着做」框架
            m = re.search(r"task_id=(T[0-9a-f]+)", retries[0]["result"])
            assert m, retries[0]["result"]
            task = await tm2.get_task(m.group(1))
            assert task is not None
            assert "PR 与 master 冲突" in task["instruction"], task["instruction"]
            assert "接着做" in task["instruction"]
        finally:
            await tm2.close()

    async def test_fix_cycle_retry_exhausted_blocks(
            self, store, tm, catalog, tmp_dir):
        """#58 有界：task_retry 计数达 cap → BLOCKED + task_retry_exhausted。"""
        i = await _make_ready_issue(store, gh_no=102)
        gh = FakeGh()
        gw = GitHubGateway(runner=gh)
        git = FakeGit()
        wtm = WorktreeManager(store, git)
        tm2 = TaskManager(tmp_dir / "i58b.db")
        await tm2.open()
        try:
            sched = FactoryScheduler(store, gw, wtm, tm2, git_runner=git, submission=make_submission(tm2),
                                     retry_cap=3)
            await store.human_transition(
                i, "NEEDS_FIX", actor="test", reason="#58 耗尽播种")
            for n in (1, 2, 3):
                await store.append_event(
                    "task_retry", i, "NEEDS_FIX", "NEEDS_FIX",
                    idem_key=f"task-retry:{i}:{n}", result="seed")
            out = await sched._fix_cycle_locked(i)
            assert out["dispatched"] is False, out
            assert out["reason"] == "retry-exhausted", out
            got = await store.get_issue(i)
            assert got["state"] == "BLOCKED", f"实际 {got['state']}"
            exhausted = await store.events("task_retry_exhausted", i)
            assert len(exhausted) == 1
            assert "3" in exhausted[0]["result"]
        finally:
            await tm2.close()

    async def test_fix_cycle_respects_rolling_limit(
            self, store, tm, catalog, tmp_dir):
        """#58 容量门：在飞满额时 NEEDS_FIX 修复被拒（记账事件，不迁移）。"""
        a = await _make_ready_issue(store, gh_no=103)
        b = await _make_ready_issue(store, gh_no=104)
        gh = FakeGh()
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)
        tm2 = TaskManager(tmp_dir / "i58c.db")
        await tm2.open()
        try:
            sched = FactoryScheduler(store, gw, wtm, tm2, git_runner=git, submission=make_submission(tm2),
                                     rolling_limit=1)
            ra = await sched.dispatch(a)
            assert ra["dispatched"] is True
            assert (await store.get_issue(a))["state"] == "DEVELOPING"
            await store.human_transition(
                b, "NEEDS_FIX", actor="test", reason="#58 容量门播种")
            results = await sched.poll()
            entry = next(r for r in results if r.get("issue_id") == b)
            assert entry["dispatched"] is False, entry
            assert "rolling limit" in entry["reason"], entry
            refused = [e for e in await store.events("dispatch_refused", b)
                       if "rolling-limit" in (e.get("idem_key") or "")]
            assert len(refused) == 1
            assert (await store.get_issue(b))["state"] == "NEEDS_FIX"
        finally:
            await tm2.close()

    async def test_fix_cycle_skips_when_dev_inflight(
            self, store, tm, catalog, tmp_dir):
        """#58 防重复做功：最新 dev 任务在途（queued/running）→ 跳过。"""
        i, _gh, sched, dev, tm2 = await self._seed_needs_fix(
            store, tm, catalog, tmp_dir, gh_no=105, db_suffix="i58d")
        try:
            # 修复任务已在途：把上一 dev 任务改回 queued 模拟在途
            # （_last_dev_task 走 task_retry 流水优先，此处无流水 →
            # task_created 命中 dev，状态非终态即跳过）
            await tm2.transition_task(dev, "queued")
            out = await sched._fix_cycle_locked(i)
            assert out["dispatched"] is False, out
            assert out["reason"] == "dev-inflight", out
            assert (await store.get_issue(i))["state"] == "NEEDS_FIX"
        finally:
            await tm2.close()

    async def test_unblock_route_needs_fix_not_dropped(
            self, store, tm, catalog, tmp_dir):
        """#58 通道级：解除 pre=NEEDS_FIX → dev-retry 链必须迁 DEVELOPING，
        修复工作不得被 finish_dev_task 静默丢弃（#58 前态停 NEEDS_FIX）。"""
        i, _gh, sched, _dev, tm2 = await self._seed_needs_fix(
            store, tm, catalog, tmp_dir, gh_no=106, db_suffix="i58e")
        try:
            # NEEDS_FIX → BLOCKED（合法迁移；pre 态记录为 NEEDS_FIX）
            await store.transition_issue(i, "BLOCKED")
            unblock = UnblockService(store, sched)
            out = await unblock.unblock(
                i, reason="#58 路由解除", redispatch=True)
            assert out["to_state"] == "NEEDS_FIX", out
            assert out["redispatch"]["chain"] == "dev-retry", out
            assert out["redispatch"]["dispatched"] is True, out
            got = await store.get_issue(i)
            assert got["state"] == "DEVELOPING", f"实际 {got['state']}"
            assert len(await store.events("task_retry", i)) == 1
        finally:
            await tm2.close()


class TestCycleTokenReentry:
    """#60：resume 路径（followup 复用同 task_id 新增 Run）下，收尾链
    幂等键必须按周期（Run）作用域。否则第二周期的 pr-open / reviewing
    迁移被幂等重放跳过，issue 卡 DEVELOPING、评审 verdict 被静默丢弃
    （生产实证：jarvis 仓事件 618 from_state=DEVELOPING）。"""

    async def test_resume_cycle_reruns_finish_chain(
            self, store, tm, catalog, tmp_dir):
        """#60 主验收：NEEDS_FIX → 修复环 resume → 任务再 completed，
        收尾链必须完整重走（DEVELOPING→PR_OPEN→REVIEWING），
        pr_open 事件按周期各记一次。"""
        i = await _make_ready_issue(store, gh_no=107)
        gh = FakeGh()
        gh.pr_results = [{"url": f"https://github.com/{REPO}/pull/807",
                          "number": 807}]
        gh.pr_head_sha = REVIEWER_SHA
        gw = GitHubGateway(runner=gh)
        git = FakeGit({"worktree list": [GitResult(True, 0, "", "")],
                       "worktree add": [GitResult(True, 0, "", "")],
                       "push -u": [GitResult(True, 0, "", "")]})
        wtm = WorktreeManager(store, git)
        holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / "i60a.db", notify=_notify)
        await tm2.open()
        try:
            sched = FactoryScheduler(store, gw, wtm, tm2, git_runner=git, submission=make_submission(tm2))
            holder["sched"] = sched
            await ensure_captain_identity(catalog)
            await ensure_reviewer_identity(catalog)
            # 周期 1：dispatch → 线程绑定（resume 前提）→ completed → REVIEWING
            r = await sched.dispatch(i)
            dev = r["task_id"]
            await tm2.set_task_thread(dev, "thread-60")
            assert await tm2.transition_task(dev, "running")
            assert await tm2.transition_task(dev, "completed")
            assert (await store.get_issue(i))["state"] == "REVIEWING"
            assert len(await store.events("pr_open", i)) == 1
            # 评审失败 → NEEDS_FIX（模拟 finish_review_task 评审失败侧）
            await store.append_event(
                "review_failed", i, "REVIEWING", "NEEDS_FIX",
                idem_key=f"review-failed:{i}:{dev}",
                result="head_sha=x;评审失败：与 master 冲突，需 rebase 返工")
            await store.transition_issue(i, "NEEDS_FIX")
            # 修复环：resume 路径（同 task 新 Run）
            gh.open_prs = [{"number": 807, "state": "open",
                            "head": {"ref": "factory/issue-107",
                                     "repo": {"full_name": REPO}}}]
            results = await sched.poll()
            entry = next(x for x in results if x.get("issue_id") == i)
            assert entry["dispatched"] is True, entry
            retry_ev = (await store.events("task_retry", i))[-1]
            assert "path=resume" in retry_ev["result"], retry_ev["result"]
            assert (await store.get_issue(i))["state"] == "DEVELOPING"
            # 周期 2：Run 再 completed → 收尾链必须完整重走
            assert await tm2.transition_task(dev, "running")
            assert await tm2.transition_task(dev, "completed")
            got = await store.get_issue(i)
            assert got["state"] == "REVIEWING", (
                f"#60 回归：state={got['state']}"
                f"（幂等键碰撞应卡 DEVELOPING、verdict 被丢弃）")
            assert len(await store.events("pr_open", i)) == 2
        finally:
            await tm2.close()

    async def test_same_cycle_duplicate_finish_still_deduped(
            self, store, tm, catalog, tmp_dir):
        """#60 去重语义不变：同周期（同 Run）重复 finish 仍按幂等键去重，
        不产生第二条 pr_open 事件。"""
        i = await _make_ready_issue(store, gh_no=108)
        gh = FakeGh()
        gh.pr_results = [{"url": f"https://github.com/{REPO}/pull/808",
                          "number": 808}]
        gh.pr_head_sha = REVIEWER_SHA
        gw = GitHubGateway(runner=gh)
        git = FakeGit()
        wtm = WorktreeManager(store, git)
        holder: dict[str, Any] = {}

        async def _notify(event: dict):
            s = holder.get("sched")
            if s:
                await s.on_task_state(event)

        tm2 = TaskManager(tmp_dir / "i60b.db", notify=_notify)
        await tm2.open()
        try:
            sched = FactoryScheduler(store, gw, wtm, tm2, git_runner=git, submission=make_submission(tm2))
            holder["sched"] = sched
            await ensure_captain_identity(catalog)
            await ensure_reviewer_identity(catalog)
            r = await sched.dispatch(i)
            dev = r["task_id"]
            await tm2.set_task_thread(dev, "thread-60b")
            assert await tm2.transition_task(dev, "running")
            assert await tm2.transition_task(dev, "completed")
            assert (await store.get_issue(i))["state"] == "REVIEWING"
            # 同周期手动重放 finish（模拟重复通知/重启核对）
            fin = await sched.finish_dev_task(i, dev)
            assert fin["finished"] is False, fin
            assert len(await store.events("pr_open", i)) == 1
            assert (await store.get_issue(i))["state"] == "REVIEWING"
        finally:
            await tm2.close()
