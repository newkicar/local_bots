"""FactoryScheduler T15 tests — 重启核对 + 暂停/恢复 (issue 15 四个验收框)。"""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

import pytest

from app.factory.github import GitHubGateway
from app.factory.scheduler import FactoryScheduler
from app.factory.store import FactoryStore
from app.factory.worktrees import WorktreeManager
from app.task_manager import TaskManager
from tests.test_factory_scheduler import REPO, FakeGh, FakeGit, _make_ready_issue

HEAD_SHA = "b" * 40


def _verdict(sha: str, verdict: str = "pass") -> str:
    return f"review done {json.dumps({'verdict': verdict, 'reason': 'T15 ok', 'head_sha': sha})}"


@pytest.fixture
def tmp_dir():
    base = Path(__file__).resolve().parent / "tmp_workspace" / "factory_reconcile"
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


def _sched(store, tm, *, gh=None, git=None, **kw: Any) -> FactoryScheduler:
    gh = gh or FakeGh()
    gh.pr_head_sha = HEAD_SHA
    git = git or FakeGit()
    gw = GitHubGateway(runner=gh)
    wtm = WorktreeManager(store, git)
    return FactoryScheduler(store, gw, wtm, tm, git_runner=git, **kw)


async def _dispatch_to_developing(store, tm, gh_no, *, rolling_limit=2):
    """READY issue → 派发到 DEVELOPING；返回 (sched, issue_id, dev_task_id)。"""
    issue_id = await _make_ready_issue(store, gh_no=gh_no)
    gh = FakeGh()
    gh.pr_results.append({"url": f"https://github.com/x/y/pull/{gh_no}", "number": gh_no})
    sched = _sched(store, tm, gh=gh, rolling_limit=rolling_limit)
    result = await sched.dispatch(issue_id)
    assert result["dispatched"] is True
    return sched, issue_id, result["task_id"]


class TestRestartReconcile:

    async def test_completed_dev_task_finishes_to_reviewing(self, store, tm):
        """框1：开发任务 completed → 收尾（PR+评审），issue→REVIEWING，映射回填。"""
        _, issue_id, dev_task = await _dispatch_to_developing(store, tm, 50)
        assert await tm.transition_task(dev_task, "running")
        assert await tm.transition_task(dev_task, "completed")
        fresh = _sched(store, tm)
        rep = await fresh.reconcile_on_restart()
        assert rep["actions"].get("completed-finished") == 1, rep
        got = await store.get_issue(issue_id)
        assert got["state"] == "REVIEWING"
        evs = [e["result"] or "" for e in await store.events("review_task_created", issue_id)]
        assert evs and "review_task_id=" in evs[0]
        assert fresh._task_issue.get(dev_task) == issue_id
        assert dev_task in fresh._review_tasks

    async def test_inflight_dev_task_orphaned_auto_retry(self, store, tm):
        """T24：running 任务（属主消失）→ 落 failed + 自动重试-1，无幽灵运行。

        任务与其活动 run CAS 落 failed；仅新建 1 个开发任务；
        记账事件带幂等键；issue 保持 DEVELOPING。
        """
        _, issue_id, dev_task = await _dispatch_to_developing(store, tm, 51)
        assert await tm.transition_task(dev_task, "running")
        runs = await tm.get_runs(dev_task)
        assert await tm.transition_run(runs[-1]["run_id"], "running")
        before = len(await tm.list_tasks())
        fresh = _sched(store, tm)
        rep = await fresh.reconcile_on_restart()
        assert rep["actions"].get("retry-1") == 1, rep
        old = await tm.get_task(dev_task)
        assert old["status"] == "failed"
        old_runs = await tm.get_runs(dev_task)
        assert old_runs[-1]["state"] == "failed"
        assert "restart-reconcile" in (old_runs[-1]["error"] or "")
        assert len(await tm.list_tasks()) == before + 1
        evs = await store.events("task_failed", issue_id)
        assert evs and evs[-1]["idem_key"] == f"restart-orphaned:{issue_id}:{dev_task}"
        assert len(await store.events("restart_reconciled", issue_id)) == 1
        got = await store.get_issue(issue_id)
        assert got["state"] == "DEVELOPING"

    async def test_orphaned_waiting_approval_auto_retry(self, store, tm):
        """T24：任务级核对已落 waiting-approval（挂起）→ 自动重试-1。"""
        _, issue_id, dev_task = await _dispatch_to_developing(store, tm, 80)
        assert await tm.transition_task(dev_task, "running")
        runs = await tm.get_runs(dev_task)
        assert await tm.transition_run(runs[-1]["run_id"], "running")
        assert await tm.transition_run(
            runs[-1]["run_id"], "waiting-approval",
            wait_reason="restart_reconciliation")
        assert await tm.transition_task(dev_task, "waiting-approval")
        fresh = _sched(store, tm)
        rep = await fresh.reconcile_on_restart()
        assert rep["actions"].get("retry-1") == 1, rep
        old = await tm.get_task(dev_task)
        assert old["status"] == "failed"
        assert (await store.get_issue(issue_id))["state"] == "DEVELOPING"


    async def test_orphaned_retries_exhausted_blocks(self, store, tm):
        """T24：孤儿且自动重试 3 次耗尽 → BLOCKED（安全门，不再第 4 次重试）。"""
        _, issue_id, dev_task = await _dispatch_to_developing(store, tm, 82)
        assert await tm.transition_task(dev_task, "running")
        runs = await tm.get_runs(dev_task)
        assert await tm.transition_run(runs[-1]["run_id"], "running")
        for n in (1, 2, 3):
            assert await store.append_event(
                "task_retry", issue_id, "DEVELOPING", "DEVELOPING",
                idem_key=f"task-retry:{issue_id}:{n}")
        fresh = _sched(store, tm)
        rep = await fresh.reconcile_on_restart()
        assert rep["actions"].get("blocked") == 1, rep
        got = await store.get_issue(issue_id)
        assert got["state"] == "BLOCKED"
        assert await store.events("task_retry_exhausted", issue_id)

    async def test_completed_review_task_finishes_to_waiting_ci(self, store, tm):
        """框1：评审任务 completed（pass verdict）→ WAITING_CI + review_passed。"""
        _, issue_id, dev_task = await _dispatch_to_developing(store, tm, 52)
        assert await tm.transition_task(dev_task, "running")
        assert await tm.transition_task(dev_task, "completed")
        s1 = _sched(store, tm)
        assert (await s1.reconcile_on_restart())["actions"].get("completed-finished") == 1
        rid = s1._review_tasks[dev_task]
        assert await tm.transition_task(rid, "running")
        assert await tm.transition_task(rid, "completed", result=_verdict(HEAD_SHA))
        s2 = _sched(store, tm)
        rep2 = await s2.reconcile_on_restart()
        assert rep2["actions"].get("review-finished") == 1, rep2
        assert (await store.get_issue(issue_id))["state"] == "WAITING_CI"
        assert await store.events("review_passed", issue_id)

    async def test_failed_review_task_blocks_issue(self, store, tm):
        """框1/4：评审任务 failed → BLOCKED + review_task_failed 事件。"""
        _, issue_id, dev_task = await _dispatch_to_developing(store, tm, 53)
        assert await tm.transition_task(dev_task, "running")
        assert await tm.transition_task(dev_task, "completed")
        s1 = _sched(store, tm)
        await s1.reconcile_on_restart()
        rid = s1._review_tasks[dev_task]
        assert await tm.transition_task(rid, "running")
        assert await tm.transition_task(rid, "failed", error="reviewer exploded")
        s2 = _sched(store, tm)
        rep2 = await s2.reconcile_on_restart()
        assert rep2["actions"].get("review-failed-blocked") == 1, rep2
        assert (await store.get_issue(issue_id))["state"] == "BLOCKED"
        assert await store.events("review_task_failed", issue_id)


class TestRetryCap:

    async def test_retry_cap_then_blocked(self, store, tm):
        """框2：开发任务 failed 自动重试 3 次，耗尽 BLOCKED + task_retry_exhausted。"""
        _, issue_id, dev_task = await _dispatch_to_developing(store, tm, 60)
        assert await tm.transition_task(dev_task, "failed", error="boom-0")
        for n, expected in enumerate(("retry-1", "retry-2", "retry-3", "blocked"), start=1):
            s = _sched(store, tm)
            rep = await s.reconcile_on_restart()
            assert rep["actions"].get(expected) == 1, rep
            if expected.startswith("retry-"):
                evs = await store.events("task_retry", issue_id)
                new_task = evs[-1]["result"].split(";")[0].removeprefix("task_id=")
                assert await tm.transition_task(new_task, "failed", error=f"boom-{n}")
        assert (await store.get_issue(issue_id))["state"] == "BLOCKED"
        assert len(await store.events("task_retry", issue_id)) == 3
        assert await store.events("task_retry_exhausted", issue_id)

    async def test_task_missing_blocks(self, store, tm):
        """框2/4：事件流指向不可读任务 → BLOCKED + task_missing。"""
        issue_id = await _make_ready_issue(store, gh_no=61)
        assert await store.transition_issue(issue_id, "CLAIMED")
        await store.append_event(
            "task_created", issue_id, "CLAIMED", "DEVELOPING",
            idem_key=f"task-created:{issue_id}",
            result=f"task_id=T{'f' * 12};run_id=R{'e' * 12};branch=factory/issue-61")
        assert await store.transition_issue(issue_id, "DEVELOPING")
        s = _sched(store, tm)
        rep = await s.reconcile_on_restart()
        assert rep["actions"].get("blocked") == 1, rep
        assert (await store.get_issue(issue_id))["state"] == "BLOCKED"
        assert await store.events("task_missing", issue_id)
        assert await store.events("restart_reconciled", issue_id)

    async def test_reconcile_twice_no_duplicate_retry(self, store, tm):
        """框3：同一失败任务两次核对——第二次不新建任务（幂等键去重）。"""
        _, issue_id, dev_task = await _dispatch_to_developing(store, tm, 62)
        assert await tm.transition_task(dev_task, "failed", error="boom")
        s = _sched(store, tm)
        rep1 = await s.reconcile_on_restart()
        assert rep1["actions"].get("retry-1") == 1, rep1
        # retry-1 新任务保持 queued（在途）→ 第二次核对不动作
        rep2 = await s.reconcile_on_restart()
        assert rep2["actions"].get("inflight-no-action") == 1, rep2
        assert len(await store.events("task_retry", issue_id)) == 1
        assert len(await store.events("restart_reconciled", issue_id)) == 1


class TestPauseResume:

    async def test_pause_skips_dispatch_resume_only_new(self, store, tm):
        """框3/4：暂停 → poll 跳过；恢复 → 只派 READY，不重复派在途任务。"""
        s, a_id, a_task = await _dispatch_to_developing(store, tm, 70, rolling_limit=4)
        assert await tm.transition_task(a_task, "running")
        b_id = await _make_ready_issue(store, gh_no=71)

        res = await s.pause_repo(REPO)
        assert res["issues"] == [a_id, b_id]
        assert await store.is_repo_paused(REPO)
        got = await store.get_issue(a_id)
        assert got["state"] == "PAUSED" and got["prior_state"] == "DEVELOPING"
        r_a = await s.dispatch(a_id)
        assert r_a["dispatched"] is False and "PAUSED" in r_a["reason"]
        assert await s.poll() == []

        res2 = await s.resume_repo(REPO)
        assert {i["to"] for i in res2["issues"]} == {"DEVELOPING", "READY"}
        assert not await store.is_repo_paused(REPO)
        dispatched = await s.poll()
        assert [r["issue_id"] for r in dispatched if r["dispatched"]] == [b_id]
        assert len(await store.events("task_created", a_id)) == 1

    async def test_pause_resume_events_and_state_pairs(self, store, tm):
        """框4：核对/暂停/恢复动作全部进事件流水。"""
        s, a_id, a_task = await _dispatch_to_developing(store, tm, 72)
        assert await tm.transition_task(a_task, "failed", error="boom")
        rep = await s.reconcile_on_restart()
        assert rep["actions"].get("retry-1") == 1, rep
        assert await store.events("restart_reconciled", a_id)
        assert await store.events("task_retry", a_id)
        assert await s.pause_repo(REPO)
        assert await store.events("repo_paused", REPO)
        assert await s.resume_repo(REPO)
        assert await store.events("repo_resumed", REPO)
        pairs = {(e["from_state"], e["to_state"]) for e in await store.events("issue", a_id)}
        assert ("DEVELOPING", "PAUSED") in pairs
        assert ("PAUSED", "DEVELOPING") in pairs
