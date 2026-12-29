"""FactoryScheduler T15 tests — 重启核对 + 暂停/恢复 (issue 15 四个验收框)。"""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

import pytest

from app.factory.github import GitHubGateway
from app.factory.scheduler import FactoryScheduler, blocked_recovery_action
from app.factory.store import FactoryStore
from app.factory.worktrees import WorktreeManager
from app.task_manager import TaskManager
from tests.factory_seam import make_submission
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
    return FactoryScheduler(store, gw, wtm, tm, git_runner=git, submission=make_submission(tm), **kw)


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
        # #76：类型化列与生产 producer 同形——事件指向的任务在任务库
        # 不可读（task_missing 路径的原本意图，不因 reader 切换而失真）
        await store.append_event(
            "task_created", issue_id, "CLAIMED", "DEVELOPING",
            idem_key=f"task-created:{issue_id}",
            result=f"task_id=T{'f' * 12};run_id=R{'e' * 12};branch=factory/issue-61",
            task_id=f"T{'f' * 12}", run_id=f"R{'e' * 12}")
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


class TestBlockedRecoveryReconcile:
    """#35 重启核对恢复侧骨架：BLOCKED + 恢复子态三分处置（重派归 #36、验证 e2e 归 #37）。"""

    async def test_verify_advance_then_wait(self, store, tm):
        """gh 90：任务 completed + RECOVERING → 推进 RECOVERY_VERIFYING；再核对只 waiting。"""
        _, issue_id, dev_task = await _dispatch_to_developing(store, tm, 90)
        assert await tm.transition_task(dev_task, "running")
        assert await tm.transition_task(dev_task, "completed")
        assert await store.transition_issue(
            issue_id, "BLOCKED", idem_key=f"manual-block:{issue_id}")
        assert await store.machine_transition(
            issue_id, recovery_state="RECOVERING",
            recovery_fields={"attempts_used": 1, "attempts_total": 3,
                            "last_root_cause": "code"},
            reason_rule="enter-recovering", idem_key=f"enter-recovering:{issue_id}")
        rep = await _sched(store, tm).reconcile_on_restart()
        assert rep["actions"].get("recovery-verify-advanced") == 1, rep
        assert (await store.get_issue(issue_id))["recovery_state"] == "RECOVERY_VERIFYING"
        rep2 = await _sched(store, tm).reconcile_on_restart()
        assert rep2["actions"].get("recovery-verifying-wait") == 1, rep2
        evs = await store.events("machine_transition", issue_id)
        assert len(evs) == 2 and "rule=recover-verify" in evs[-1]["result"], evs
        assert len(await store.events("restart_reconciled", issue_id)) == 1
        got = await store.get_issue(issue_id)
        assert (got["attempts_used"], got["attempts_total"]) == (1, 3)

    async def test_orphan_recorded_ledger_only(self, store, tm):
        """gh 91：重试耗尽 BLOCKED + RECOVERING（任务 failed）→ 只记台账，不重派、幂等。"""
        _, issue_id, dev_task = await _dispatch_to_developing(store, tm, 91)
        assert await tm.transition_task(dev_task, "running")
        runs = await tm.get_runs(dev_task)
        assert await tm.transition_run(runs[-1]["run_id"], "running")
        for n in (1, 2, 3):
            assert await store.append_event(
                "task_retry", issue_id, "DEVELOPING", "DEVELOPING",
                idem_key=f"task-retry:{issue_id}:{n}")
        rep0 = await _sched(store, tm).reconcile_on_restart()
        assert rep0["actions"].get("blocked") == 1, rep0
        assert await store.machine_transition(
            issue_id, recovery_state="RECOVERING",
            recovery_fields={"attempts_used": 1, "attempts_total": 3,
                            "last_root_cause": "code"},
            reason_rule="enter-recovering", idem_key=f"enter-recovering:{issue_id}")
        before = len(await tm.list_tasks())
        rep1 = await _sched(store, tm).reconcile_on_restart()
        assert rep1["actions"].get("recovery-orphan-recorded") == 1, rep1
        assert (await store.get_issue(issue_id))["recovery_state"] == "RECOVERING"
        evs = await store.events("restart_recovery_orphan", issue_id)
        assert len(evs) == 1 and evs[0]["result"].startswith("attempts_used=1;"), evs
        assert len(await tm.list_tasks()) == before
        rep2 = await _sched(store, tm).reconcile_on_restart()
        assert rep2["actions"].get("recovery-orphan-recorded") == 1, rep2
        assert len(await store.events("restart_recovery_orphan", issue_id)) == 1
        assert len(await store.events("machine_transition", issue_id)) == 1
        assert len(await store.events("restart_reconciled", issue_id)) == 1

    async def test_orphan_exhausted_upgrades_waiting_human(self, store, tm):
        """gh 92：task-missing BLOCKED + RECOVERING 预算耗尽 → 机器升级 WAITING_HUMAN。"""
        issue_id = await _make_ready_issue(store, gh_no=92)
        assert await store.transition_issue(issue_id, "CLAIMED")
        # #76：类型化列与生产 producer 同形（_last_dev_task 已切 facts_for）
        await store.append_event(
            "task_created", issue_id, "CLAIMED", "DEVELOPING",
            idem_key=f"task-created:{issue_id}",
            result=f"task_id=T{'e' * 12};run_id=R{'e' * 12};branch=factory/issue-92",
            task_id=f"T{'e' * 12}", run_id=f"R{'e' * 12}")
        assert await store.transition_issue(issue_id, "DEVELOPING")
        rep0 = await _sched(store, tm).reconcile_on_restart()
        assert rep0["actions"].get("blocked") == 1, rep0
        assert await store.machine_transition(
            issue_id, recovery_state="RECOVERING",
            recovery_fields={"attempts_used": 3, "attempts_total": 3,
                            "last_root_cause": "code"},
            reason_rule="enter-recovering", idem_key=f"enter-recovering:{issue_id}")
        rep1 = await _sched(store, tm).reconcile_on_restart()
        assert rep1["actions"].get("recovery-orphan-exhausted") == 1, rep1
        assert (await store.get_issue(issue_id))["recovery_state"] == "WAITING_HUMAN"
        evs = await store.events("machine_transition", issue_id)
        assert len(evs) == 2 and "rule=restart-orphan-exhausted" in evs[-1]["result"], evs
        rep2 = await _sched(store, tm).reconcile_on_restart()
        assert rep2["actions"].get("recovery-waiting-human") == 1, rep2

    async def test_fatal_root_causes_freeze(self, store, tm):
        """gh 93/94：fatal-security（RECOVERING）与 unknown（RECOVERY_VERIFYING）双冻结。"""
        _, i93, t93 = await _dispatch_to_developing(store, tm, 93)
        assert await tm.transition_task(t93, "running")
        assert await tm.transition_task(t93, "completed")
        assert await store.transition_issue(
            i93, "BLOCKED", idem_key=f"manual-block:{i93}")
        assert await store.machine_transition(
            i93, recovery_state="RECOVERING",
            recovery_fields={"attempts_used": 1, "attempts_total": 3,
                            "last_root_cause": "fatal-security"},
            reason_rule="enter-recovering", idem_key=f"enter-recovering:{i93}")
        _, i94, t94 = await _dispatch_to_developing(store, tm, 94)
        assert await tm.transition_task(t94, "running")
        assert await tm.transition_task(t94, "completed")
        assert await store.transition_issue(
            i94, "BLOCKED", idem_key=f"manual-block:{i94}")
        assert await store.machine_transition(
            i94, recovery_state="RECOVERING",
            recovery_fields={"attempts_used": 1, "attempts_total": 3,
                            "last_root_cause": "unknown"},
            reason_rule="enter-recovering", idem_key=f"enter-recovering:{i94}")
        assert await store.machine_transition(
            i94, recovery_state="RECOVERY_VERIFYING", reason_rule="recover-verify",
            idem_key=f"recover-verify:{i94}")
        rep = await _sched(store, tm).reconcile_on_restart()
        assert rep["actions"].get("recovery-fatal-frozen") == 2, rep
        assert (await store.get_issue(i93))["recovery_state"] == "WAITING_HUMAN"
        assert (await store.get_issue(i94))["recovery_state"] == "WAITING_HUMAN"
        assert len(await store.events("machine_transition", i93)) == 2
        assert len(await store.events("machine_transition", i94)) == 3
        rep2 = await _sched(store, tm).reconcile_on_restart()
        assert rep2["actions"].get("recovery-waiting-human") == 2, rep2

    async def test_inflight_dev_task_waits(self, store, tm):
        """gh 95：手动 BLOCK 后任务仍在途 → RECOVERING 只记 inflight-wait，不动任务。"""
        _, issue_id, dev_task = await _dispatch_to_developing(store, tm, 95)
        assert await tm.transition_task(dev_task, "running")
        runs = await tm.get_runs(dev_task)
        assert await tm.transition_run(runs[-1]["run_id"], "running")
        assert await store.transition_issue(
            issue_id, "BLOCKED", idem_key=f"manual-block:{issue_id}")
        assert await store.machine_transition(
            issue_id, recovery_state="RECOVERING",
            recovery_fields={"attempts_used": 1, "attempts_total": 3,
                            "last_root_cause": "code"},
            reason_rule="enter-recovering", idem_key=f"enter-recovering:{issue_id}")
        rep = await _sched(store, tm).reconcile_on_restart()
        assert rep["actions"].get("recovery-inflight-wait") == 1, rep
        assert (await store.get_issue(issue_id))["recovery_state"] == "RECOVERING"
        assert not await store.events("restart_recovery_orphan", issue_id)
        assert (await tm.get_task(dev_task))["status"] == "running"

    async def test_waiting_human_and_verifying_noop(self, store, tm):
        """gh 96/97：终态 WAITING_HUMAN 与在途 RECOVERY_VERIFYING 核对零动作零事件。"""
        _, i96, t96 = await _dispatch_to_developing(store, tm, 96)
        assert await tm.transition_task(t96, "running")
        assert await tm.transition_task(t96, "failed", error="fatal-security incident")
        assert await store.transition_issue(
            i96, "BLOCKED", idem_key=f"manual-block:{i96}")
        assert await store.machine_transition(
            i96, recovery_state="WAITING_HUMAN",
            recovery_fields={"last_root_cause": "fatal-security"},
            reason_rule="root-cause-fatal", idem_key=f"freeze:{i96}")
        _, i97, t97 = await _dispatch_to_developing(store, tm, 97)
        assert await tm.transition_task(t97, "running")
        assert await tm.transition_task(t97, "completed")
        assert await store.transition_issue(
            i97, "BLOCKED", idem_key=f"manual-block:{i97}")
        assert await store.machine_transition(
            i97, recovery_state="RECOVERING",
            recovery_fields={"attempts_used": 1, "attempts_total": 3,
                            "last_root_cause": "code"},
            reason_rule="enter-recovering", idem_key=f"enter-recovering:{i97}")
        assert await store.machine_transition(
            i97, recovery_state="RECOVERY_VERIFYING", reason_rule="recover-verify",
            idem_key=f"recover-verify:{i97}")
        assert len(await store.events("machine_transition", i96)) == 1
        assert len(await store.events("machine_transition", i97)) == 2
        for rep in (await _sched(store, tm).reconcile_on_restart(),
                    await _sched(store, tm).reconcile_on_restart()):
            assert rep["actions"].get("recovery-waiting-human") == 1, rep
            assert rep["actions"].get("recovery-verifying-wait") == 1, rep
        assert len(await store.events("machine_transition", i96)) == 1
        assert len(await store.events("machine_transition", i97)) == 2
        assert len(await store.events("restart_reconciled", i96)) == 1

    async def test_blocked_without_recovery_substate(self, store, tm):
        """gh 98：重试耗尽 BLOCKED 未进恢复流程 → 后续核对无恢复动作、无台账。"""
        _, issue_id, dev_task = await _dispatch_to_developing(store, tm, 98)
        assert await tm.transition_task(dev_task, "failed", error="boom-0")
        for n, expected in enumerate(("retry-1", "retry-2", "retry-3", "blocked"), start=1):
            rep = await _sched(store, tm).reconcile_on_restart()
            assert rep["actions"].get(expected) == 1, rep
            if expected.startswith("retry-"):
                evs = await store.events("task_retry", issue_id)
                new_task = evs[-1]["result"].split(";")[0].removeprefix("task_id=")
                assert await tm.transition_task(new_task, "failed", error=f"boom-{n}")
        rep5 = await _sched(store, tm).reconcile_on_restart()
        assert rep5["actions"] == {} and rep5["issues"] == 0, rep5
        assert len(await store.events("restart_reconciled", issue_id)) == 1
        assert not await store.events("restart_recovery_orphan", issue_id)

    def test_blocked_recovery_action_decision_table(self):
        """纯函数判定表：fail-closed 优先级与预算边界（sync，无 fixture）。"""
        assert blocked_recovery_action(None, "completed") == "recovery-none"
        assert blocked_recovery_action("WAITING_HUMAN", "failed",
                                   last_root_cause="fatal-security") == "recovery-waiting-human"
        assert blocked_recovery_action("RECOVERING", "completed",
                                   last_root_cause="fatal-security") == "recovery-fatal-frozen"
        assert blocked_recovery_action("RECOVERY_VERIFYING", "failed",
                                   last_root_cause="unknown") == "recovery-fatal-frozen"
        assert blocked_recovery_action("RECOVERY_VERIFYING", "completed") == "recovery-verifying-wait"
        assert blocked_recovery_action("RECOVERING", "completed",
                                   attempts_used=9, attempts_total=3) == "recovery-verify-advanced"
        assert blocked_recovery_action("RECOVERING", "failed",
                                   attempts_used=1, attempts_total=3) == "recovery-orphan-recorded"
        assert blocked_recovery_action("RECOVERING", None,
                                   attempts_used=3, attempts_total=3) == "recovery-orphan-exhausted"
        assert blocked_recovery_action("RECOVERING", "failed") == "recovery-orphan-recorded"
        for status in ("running", "queued", "waiting-approval", "interrupted"):
            assert blocked_recovery_action("RECOVERING", status) == "recovery-inflight-wait"
