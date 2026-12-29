"""#18：重试 worktree 进度快照 + 「接着做」指令注入（内容层幂等）。"""
from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any

import pytest

from app.agents.catalog import (
    AgentCatalog,
    ensure_captain_identity,
    ensure_reviewer_identity,
)
from app.factory.github import GitHubGateway
from app.factory.retry_snapshot import (
    build_worktree_snapshot,
    render_retry_instruction,
    snapshot_status,
)
from app.factory.scheduler import (
    FactoryScheduler,
    captain_instruction,
)
from app.factory.store import FactoryStore
from app.factory.worktrees import GitResult, WorktreeManager
from app.task_manager import TaskManager
from tests.factory_seam import make_submission
from tests.test_factory_reconcile import _dispatch_to_developing
from tests.test_factory_scheduler import (
    REPO,
    REVIEWER_SHA,
    WTS,
    FakeGh,
    FakeGit,
    _make_ready_issue,
)


@pytest.fixture
def tmp_dir():
    base = Path(__file__).resolve().parent / "tmp_workspace" / "factory_retry_snapshot"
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


WT = r"C:\wt\i18"


class TestBuildSnapshot:
    async def test_all_ok(self):
        git = FakeGit({
            "log main..HEAD": [GitResult(True, 0,
                                         "abc1234 feat(x): partial\ndef5678 fix(y)\n", "")],
            "status --porcelain": [GitResult(True, 0, " M app/x.py\n?? y.py\n", "")],
            "diff HEAD": [GitResult(True, 0, " app/x.py | 40 +++++++\n", "")],
        })
        snap = await build_worktree_snapshot(
            git=git, worktree_path=WT, base_ref="main",
            pr_state="open", prev_error="boom")
        assert snap is not None
        assert "abc1234" in snap["commits"]
        assert " M app/x.py" in snap["dirty"]
        assert snap["pr"] == "open"
        assert snap["prev_error"] == "boom"
        assert snap["unavailable"] == {}
        assert snapshot_status(snap) == "ok"

    async def test_partial_failure(self):
        git = FakeGit({
            "log main..HEAD": [GitResult(False, 128, "", "fatal: not a git repository")],
            "status --porcelain": [GitResult(True, 0, " M x.py\n", "")],
            "diff HEAD": [GitResult(True, 0, "x.py | 1\n", "")],
        })
        snap = await build_worktree_snapshot(git=git, worktree_path=WT, base_ref="main")
        assert snap is not None
        assert snap["commits"] == ""
        assert "commits" in snap["unavailable"]
        assert snap["dirty"] == " M x.py"
        assert snapshot_status(snap) == "partial:commits"

    async def test_all_fail_returns_none(self):
        git = FakeGit({
            "log main..HEAD": [GitResult(False, 128, "", "fatal")],
            "status --porcelain": [GitResult(False, 128, "", "fatal")],
            "diff HEAD": [GitResult(False, 128, "", "fatal")],
        })
        snap = await build_worktree_snapshot(git=git, worktree_path=WT, base_ref="main")
        assert snap is None
        assert snapshot_status(snap) == "unavailable"

    async def test_runner_exception_all_fail(self):
        class BoomGit:
            async def run(self, args: list[str], *, timeout: float = 120.0) -> GitResult:
                raise RuntimeError("runner boom")
        snap = await build_worktree_snapshot(
            git=BoomGit(), worktree_path=WT, base_ref="main")
        assert snap is None


class TestRenderInstruction:
    def test_none_returns_base_identity(self):
        base = "base instruction"
        assert render_retry_instruction(None, base_instruction=base) is base

    def test_with_snapshot_renders_sections_and_discipline(self):
        snap = {"commits": "abc1234 feat(x): partial", "dirty": " M app/x.py",
                "diff_stat": "app/x.py | 40", "pr": "open",
                "prev_error": "boom-999",
                "unavailable": {"diff_stat": "git diff 失败（模拟）"}}
        out = render_retry_instruction(snap, base_instruction="base")
        assert "接着做" in out
        assert "abc1234" in out
        assert "PR 状态：open" in out
        assert "boom-999" in out
        assert "不要重复 push" in out
        assert "diff_stat（git diff 失败（模拟））" in out

    def test_empty_snapshot_sections(self):
        snap = {"commits": "", "dirty": "", "diff_stat": "",
                "pr": "none", "prev_error": None, "unavailable": {}}
        out = render_retry_instruction(snap, base_instruction="base")
        assert "无未 push 提交" in out
        assert "无未提交变更" in out
        assert "PR 状态：none" in out


class TestRetrySnapshotScheduler:
    """#18 调度器级：resume 优先 / 无线程新建 / fail-soft / 未 push 提交渲染。"""

    async def test_resume_preferred_when_thread_present(self, store, tm):
        sched, issue_id, dev = await _dispatch_to_developing(store, tm, 918)
        assert await tm.transition_task(dev, "running")
        assert await tm.transition_task(dev, "failed", error="boom-1")
        await tm.set_task_thread(dev, "t-918")
        out = await sched.retry_dev_task(issue_id)
        assert out["redispatched"] is True
        evs = await store.events("task_retry", issue_id)
        assert len(evs) == 1
        res = evs[0]["result"]
        assert res.split(";")[0].removeprefix("task_id=") == dev, "resume 复用同 task"
        assert ";path=resume;" in res
        assert ";snapshot=ok" in res
        # #75：retry 事件写类型化 Fact 列（task_id/run_id）
        assert evs[0]["task_id"] == dev
        got = await tm.get_task(dev)
        assert evs[0]["run_id"] == got["runs"][-1]["run_id"]
        assert got["status"] == "queued"
        assert got["runs"][-1]["origin"] == "followup"
        assert "进度快照" in got["instruction"]
        assert any(e.get("kind") == "retry_snapshot" and e.get("path") == "resume"
                   for e in got["runs"][-1]["side_effects"])

    async def test_no_thread_creates_new_task(self, store, tm):
        sched, issue_id, dev = await _dispatch_to_developing(store, tm, 919)
        assert await tm.transition_task(dev, "running")
        assert await tm.transition_task(dev, "failed", error="boom-2")
        out = await sched.retry_dev_task(issue_id)
        assert out["redispatched"] is True
        res = (await store.events("task_retry", issue_id))[0]["result"]
        new_id = res.split(";")[0].removeprefix("task_id=")
        assert new_id != dev
        assert ";path=new-task;" in res
        got = await tm.get_task(new_id)
        assert got["status"] == "queued"
        assert "进度快照" in got["instruction"]

    async def _manual_sched(self, store, tm, gh_no, git):
        issue_id = await _make_ready_issue(store, gh_no=gh_no)
        gh = FakeGh()
        gh.pr_results.append({"url": f"https://github.com/{REPO}/pull/{gh_no}",
                              "number": gh_no})
        gh.pr_head_sha = REVIEWER_SHA
        gw = GitHubGateway(runner=gh)
        wtm = WorktreeManager(store, git)
        sched = FactoryScheduler(store, gw, wtm, tm, git_runner=git, submission=make_submission(tm))
        return sched, issue_id

    async def test_fail_soft_degrades_to_plain_retry(self, store, tm, catalog):
        git = FakeGit({
            "log main..HEAD": [GitResult(False, 128, "", "fatal: not a git worktree")],
            "status --porcelain": [GitResult(False, 128, "", "fatal")],
            "diff HEAD": [GitResult(False, 128, "", "fatal")],
        })
        sched, issue_id = await self._manual_sched(store, tm, 920, git)
        await ensure_captain_identity(catalog)
        r = await sched.dispatch(issue_id)
        dev = r["task_id"]
        assert await tm.transition_task(dev, "running")
        assert await tm.transition_task(dev, "failed", error="snap-fail")
        out = await sched.retry_dev_task(issue_id)
        assert out["redispatched"] is True
        res = (await store.events("task_retry", issue_id))[0]["result"]
        assert ";snapshot=unavailable" in res
        assert ";path=new-task;" in res
        new_id = res.split(";")[0].removeprefix("task_id=")
        got = await tm.get_task(new_id)
        base = captain_instruction(
            repo_id=REPO, gh_issue_number=920, branch="factory/issue-920",
            worktree_path=str(Path(WTS) / "issue-920"))
        assert got["instruction"] == base, "快照全失败必须降级为普通重试指令"

    async def test_unpushed_commit_rendered_in_instruction(self, store, tm, catalog):
        git = FakeGit({"log main..HEAD": [
            GitResult(True, 0, "abc1234 feat(x): partial\n", "")]})
        sched, issue_id = await self._manual_sched(store, tm, 921, git)
        await ensure_captain_identity(catalog)
        r = await sched.dispatch(issue_id)
        dev = r["task_id"]
        assert await tm.transition_task(dev, "running")
        assert await tm.transition_task(dev, "failed", error="partial-done")
        out = await sched.retry_dev_task(issue_id)
        assert out["redispatched"] is True
        new_id = (await store.events("task_retry", issue_id))[0]["result"].split(";")[0].removeprefix("task_id=")
        got = await tm.get_task(new_id)
        assert "abc1234" in got["instruction"]
        assert "不要重复 push" in got["instruction"]


class TestNoDuplicatePr:
    """#18 回归：重试/再入循环不重复建 PR（沿用 T24 口径：自动收尾 + 再入复用 open PR）。"""

    async def test_second_cycle_reuses_open_pr(self, store, tm, catalog, tmp_dir):
        i = await _make_ready_issue(store, gh_no=922)
        gh = FakeGh()
        gh.pr_results = [{"url": f"https://github.com/{REPO}/pull/501", "number": 501}]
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

        tm2 = TaskManager(tmp_dir / "tasks_i18.db", notify=_notify)
        await tm2.open()
        try:
            sched = FactoryScheduler(store, gw, wtm, tm2, git_runner=git, submission=make_submission(tm2))
            holder["sched"] = sched
            await ensure_captain_identity(catalog)
            await ensure_reviewer_identity(catalog)
            # cycle 1：dev 任务 completed 自动收尾 -> 建 PR 501，issue 转 REVIEWING
            r1 = await sched.dispatch(i)
            assert r1["dispatched"] is True
            dev1 = r1["task_id"]
            assert await tm2.transition_task(dev1, "running")
            assert await tm2.transition_task(dev1, "completed")
            assert (await store.get_issue(i))["state"] == "REVIEWING"
            creates = len([c for c in gh.calls if c[:2] == ("pr", "create")])
            assert creates == 1
            # cycle 2：NEEDS_FIX -> DEVELOPING 再入收尾：复用既有 open PR，不重复建
            await store.transition_issue(i, "NEEDS_FIX")
            await store.transition_issue(i, "DEVELOPING")
            gh.open_prs = [{"number": 501, "state": "open",
                            "head": {"ref": "factory/issue-922",
                                     "repo": {"full_name": REPO}}}]
            fin2 = await sched.finish_dev_task(i, "T-cycle2")
            assert fin2["finished"] is True
            assert fin2["pr_number"] == 501
            creates = len([c for c in gh.calls if c[:2] == ("pr", "create")])
            assert creates == 1, "重试/再入循环不得重复建 PR"
        finally:
            await tm2.close()
