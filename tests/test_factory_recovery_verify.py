"""工单 #37：恢复后独立验证链测试。

覆盖 Case B（无 PR）与 Case C（有 PR）的验证、放行、等待和升级路径。
测试使用 tests/tmp_workspace 下的真实 SQLite 库，避免 Windows pytest
临时目录 WinError 5 问题；不访问其他 worktree，不调用真实 GitHub。
"""
from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.factory.github import GhError, GitHubGateway
from app.factory.recovery import RecoveryOrchestrator
from app.factory.routing import BlockedIssueRouter
from app.factory.scheduler import FactoryScheduler
from app.factory.store import FactoryStore, IllegalTransition
from app.factory.unblock import UnblockConflictError, UnblockService
from app.factory.worktrees import WorktreeManager
from app.task_manager import TaskManager
from tests.factory_seam import make_submission
from tests.test_factory_scheduler import CLONE, WTS, FakeGh, FakeGit

REPO = "newkicar/local-dots-factory-test"
BASE = Path(__file__).parent / "tmp_workspace" / "factory_recovery_verify"
BUDGET_KEYS = (
    "attempts_used",
    "attempts_total",
    "last_attempt_ts",
    "last_root_cause",
)


class FakeGateway37:
    """验证链假网关，仅提供 read_pr/read_checks 并支持失败开关。"""

    def __init__(self, pr_obj=None, check_runs=None) -> None:
        self.pr_obj = pr_obj
        self.check_runs = list(check_runs or [])
        self.pr_fail = False
        self.checks_fail = False
        self.read_pr_calls: list[tuple[str, int]] = []
        self.read_checks_calls: list[tuple[str, str]] = []

    async def read_pr(self, repo: str, number: int):
        self.read_pr_calls.append((repo, number))
        if self.pr_fail:
            raise GhError("pr read boom")
        return self.pr_obj

    async def read_checks(self, repo: str, ref: str):
        self.read_checks_calls.append((repo, ref))
        if self.checks_fail:
            raise GhError("checks read boom")
        return self.check_runs


class FakeMerges:
    """假合并控制器，记录 release_after_verify 调用。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def release_after_verify(self, issue_id: str) -> bool:
        self.calls.append(issue_id)
        return True


class FakeReporter37:
    """假报告器，记录常规升级和验证失败升级。"""

    def __init__(self) -> None:
        self.reported: list[str] = []
        self.verify_reports: list[tuple[str, str]] = []

    async def report_issue(self, issue_id: str) -> bool:
        self.reported.append(issue_id)
        return True

    async def report_recovery_verify_failed(
        self,
        issue_id: str,
        detail: str,
    ) -> bool:
        self.verify_reports.append((issue_id, detail))
        return True


class FakeGatewayProbe:
    """假网关探针，保持与 recovery 调用约定一致。"""

    def __init__(self, up: bool = True) -> None:
        self.up = up

    async def check(self, max_age_s: float | None = None) -> dict:
        return {"up": self.up}


@pytest.fixture
async def store() -> FactoryStore:
    os.makedirs(BASE, exist_ok=True)
    db = BASE / "factory.db"
    if db.exists():
        db.unlink()
    instance = FactoryStore(db)
    await instance.init()
    yield instance
    await instance.close()


async def _issue_in(
    instance: FactoryStore,
    target_state: str,
    *,
    gh: int = 35,
) -> dict:
    """注册 issue 并推进到 PLANNING / READY / BLOCKED。"""
    await instance.upsert_project(
        repo_id=REPO,
        name="factory-test",
        default_branch="master",
        local_clone_path="D:/clone",
        worktree_root="D:/wt",
        base_ref="master",
    )
    # #71：人决策档 = 本文件既有行为的回归基线（默认档 full 会自主终止）
    await instance.set_autonomy_config(REPO, tier="human")
    request = await instance.create_request(
        REPO,
        "batch",
        spec_ref="spec.md",
        idem_key=f"req:{gh}",
    )
    issue = await instance.register_issue(
        REPO,
        request["request_id"],
        gh,
        idem_key=f"issue:{gh}",
    )
    issue_id = issue["issue_id"]
    if target_state != "PLANNING":
        await instance.transition_issue(
            issue_id,
            "READY",
            idem_key=f"ready:{gh}",
        )
    if target_state == "BLOCKED":
        await instance.transition_issue(
            issue_id,
            "BLOCKED",
            idem_key=f"blocked:{gh}",
        )
    result = await instance.get_issue(issue_id)
    assert result is not None
    return result


async def _mt(
    instance: FactoryStore,
    issue_id: str,
    to_state: str,
    rule: str,
    *,
    fields: dict | None = None,
    idem: str,
) -> dict:
    result = await instance.machine_transition(
        issue_id,
        recovery_state=to_state,
        reason_rule=rule,
        recovery_fields=fields,
        idem_key=idem,
    )
    assert result is not None
    return result


@pytest.fixture
async def env37():
    """#37 编排环境：独立目录并注入完整依赖。"""
    directory = BASE / "orch" / uuid.uuid4().hex[:12]
    os.makedirs(directory, exist_ok=True)
    instance = FactoryStore(directory / "factory.db")
    await instance.init()
    tasks = TaskManager(directory / "tasks.db")
    await tasks.open()
    fake_gh = FakeGh()
    gateway = GitHubGateway(runner=fake_gh)
    fake_git = FakeGit()
    worktrees = WorktreeManager(instance, fake_git)
    scheduler = FactoryScheduler(instance, gateway, worktrees, tasks, git_runner=fake_git, submission=make_submission(tasks),
    )
    # #89：路由表共享注入（编排器经命名接口消费；人工解阻同一张表）
    router = BlockedIssueRouter(instance, scheduler)
    unblock = UnblockService(instance, scheduler, router=router)
    probe = FakeGatewayProbe()
    verify_gateway = FakeGateway37()
    merges = FakeMerges()
    reporter = FakeReporter37()
    orchestrator = RecoveryOrchestrator(
        instance,
        scheduler,
        router=router,
        gateway_probe=probe,
        gateway=verify_gateway,
        merges=merges,
        attempts_total=3,
        concurrency_cap=2,
        cooldown_s=0,
        gateway_window_s=600,
        reporter=reporter,
    )
    yield SimpleNamespace(
        store=instance,
        tm=tasks,
        gh=fake_gh,
        gw=gateway,
        git=fake_git,
        wtm=worktrees,
        sched=scheduler,
        router=router,
        unblock=unblock,
        probe=probe,
        gateway=verify_gateway,
        merges=merges,
        reporter=reporter,
        orch=orchestrator,
    )
    await tasks.close()
    await instance.close()


@pytest.fixture
async def env37_nogw():
    """不注入 gateway/merges 的环境，用于验证依赖不可用分支。"""
    directory = BASE / "orch-nogw" / uuid.uuid4().hex[:12]
    os.makedirs(directory, exist_ok=True)
    instance = FactoryStore(directory / "factory.db")
    await instance.init()
    tasks = TaskManager(directory / "tasks.db")
    await tasks.open()
    fake_gh = FakeGh()
    gateway = GitHubGateway(runner=fake_gh)
    fake_git = FakeGit()
    worktrees = WorktreeManager(instance, fake_git)
    scheduler = FactoryScheduler(instance, gateway, worktrees, tasks, git_runner=fake_git, submission=make_submission(tasks),
    )
    # #89：路由表命名注入（无网关环境同样经公共接口）
    router = BlockedIssueRouter(instance, scheduler)
    unblock = UnblockService(instance, scheduler, router=router)
    reporter = FakeReporter37()
    orchestrator = RecoveryOrchestrator(
        instance,
        scheduler,
        router=router,
        gateway_probe=FakeGatewayProbe(),
        attempts_total=3,
        concurrency_cap=2,
        cooldown_s=0,
        gateway_window_s=600,
        reporter=reporter,
    )
    yield SimpleNamespace(
        store=instance,
        tm=tasks,
        gh=fake_gh,
        gw=gateway,
        git=fake_git,
        wtm=worktrees,
        sched=scheduler,
        router=router,
        unblock=unblock,
        reporter=reporter,
        orch=orchestrator,
    )
    await tasks.close()
    await instance.close()


async def _blocked_dev_issue(
    env,
    *,
    gh: int,
    with_task: bool = False,
    task_state: str = "failed",
    error: str = "stream disconnected",
):
    """建立 DEVELOPING→BLOCKED 的 issue，可选挂开发任务。"""
    instance = env.store
    await instance.upsert_project(
        repo_id=REPO,
        name="orch-test",
        default_branch="master",
        local_clone_path=CLONE,
        worktree_root=WTS,
        base_ref="master",
    )
    await instance.set_feature_flags(
        REPO,
        enabled=True,
        issue_discovery=False,
    )
    # #71：人决策档 = 本文件既有行为的回归基线（默认档 full 会自主终止）
    await instance.set_autonomy_config(REPO, tier="human")
    request = await instance.create_request(
        REPO,
        "batch",
        spec_ref="spec.md",
        idem_key=f"orch-req:{gh}",
    )
    issue = await instance.register_issue(
        REPO,
        request["request_id"],
        gh,
        idem_key=f"orch-issue:{gh}",
    )
    issue_id = issue["issue_id"]
    await instance.transition_issue(
        issue_id,
        "READY",
        idem_key=f"orch-ready:{gh}",
    )
    await instance.transition_issue(
        issue_id,
        "CLAIMED",
        idem_key=f"orch-claimed:{gh}",
    )
    await instance.transition_issue(
        issue_id,
        "DEVELOPING",
        idem_key=f"orch-developing:{gh}",
    )
    task_id = None
    if with_task:
        task = await env.tm.create_task(
            instruction="dev work",
            engine="codex",
            workspace=WTS,
        )
        task_id = task["task_id"]
        if task_state == "failed":
            await env.tm.transition_task(task_id, "failed", error=error)
        elif task_state == "completed":
            await env.tm.transition_task(task_id, "running")
            await env.tm.transition_task(task_id, "completed")
    if task_id:
        # #76：类型化 task_id 列（_last_dev_task 已切 facts_for 读取）
        await instance.append_event(
            "task_created",
            issue_id,
            "DEVELOPING",
            "DEVELOPING",
            idem_key=f"orch-task-created:{gh}",
            result=f"task_id={task_id}",
            task_id=task_id,
        )
    await instance.transition_issue(
        issue_id,
        "BLOCKED",
        idem_key=f"orch-blocked:{gh}",
    )
    return issue_id, task_id


async def _fail_entry(
    env,
    issue_id: str,
    *,
    kind: str = "task_failed",
    result: str = "stream disconnected",
    gh: int,
) -> int:
    """写一条 to_state=BLOCKED 的入口事件并返回 event_id。"""
    await env.store.append_event(
        kind,
        issue_id,
        "DEVELOPING",
        "BLOCKED",
        idem_key=f"orch-entry:{gh}",
        result=result,
    )
    events = await env.store.events(kind, issue_id)
    return events[-1]["event_id"]


async def _mark_verifying(
    env,
    issue_id: str,
    *,
    gh: int,
    entry: bool = True,
    with_task: bool = False,
    task_state: str = "completed",
    error: str = "stream disconnected",
) -> int:
    """手工将 issue 置为 RECOVERY_VERIFYING，避开故障分类依赖。"""
    if entry:
        event_id = await _fail_entry(env, issue_id, gh=gh)
    else:
        events = await env.store.events("task_failed", issue_id)
        event_id = events[-1]["event_id"] if events else 0
    await _mt(
        env.store,
        issue_id,
        "RECOVERING",
        "enter-recovering",
        idem=f"verify-enter:{gh}",
    )
    await _mt(
        env.store,
        issue_id,
        "RECOVERY_VERIFYING",
        "recover-verify",
        idem=f"verify-advance:{gh}",
    )
    return event_id


async def _case_c_setup(
    env,
    *,
    gh: int,
    check_runs=None,
    pr_obj=None,
    required_checks=None,
):
    """构造 Case C 所需 PR、检查配置、任务和恢复子态。"""
    issue_id, task_id = await _blocked_dev_issue(
        env,
        gh=gh,
        with_task=True,
        task_state="completed",
    )
    # #76：类型化 pr_number 列（_verify_gate 已切 facts_for 读取）
    await env.store.append_event(
        "pr_open",
        issue_id,
        "DEVELOPING",
        "PR_OPEN",
        idem_key=f"orch-pr-open:{gh}",
        result=f"number={gh}",
        pr_number=gh,
    )
    await env.store.set_required_checks(
        REPO,
        pre_merge=(
            [{"name": "ci", "app_id": "1234"}]
            if required_checks is None
            else required_checks
        ),
    )
    env.gateway.pr_obj = (
        {
            "state": "open",
            "base": {
                "ref": "master",
                "repo": {"full_name": REPO},
            },
            "head": {
                "ref": f"factory/issue-{gh}",
                "repo": {"full_name": REPO},
                "sha": "abc123",
            },
        }
        if pr_obj is None
        else pr_obj
    )
    env.gateway.check_runs = (
        [
            {
                "name": "ci",
                "conclusion": "success",
                "head_sha": "abc123",
                "completed_at": "2026-01-01T00:00:00Z",
                "app": {"id": 1234},
            }
        ]
        if check_runs is None
        else list(check_runs)
    )
    await _mark_verifying(env, issue_id, gh=gh)
    return issue_id, task_id


async def _assert_escalated(env, issue_id: str, token: str) -> dict:
    """断言验证失败会升级、迁移且只写一条失败事件。"""
    results = await asyncio.wait_for(env.orch.run_cycle(), timeout=20)
    assert len(results) == 1
    result = results[0]
    assert result["action"] == "escalated"
    assert result["reason"] == "verify-failed"
    assert result["detail"].startswith(token)
    issue = await env.store.get_issue(issue_id)
    assert issue is not None
    assert issue["state"] == "BLOCKED"
    assert issue["recovery_state"] == "WAITING_HUMAN"
    events = await env.store.events("recovery_verify_failed", issue_id)
    assert len(events) == 1
    assert events[0]["result"].startswith(token)
    assert env.reporter.verify_reports == [(issue_id, token)]
    return result


async def _run(env):
    return await asyncio.wait_for(env.orch.run_cycle(), timeout=20)




async def _blocked_from_ready(env, *, gh: int) -> str:
    """Build a BLOCKED issue whose pre-block state is READY.

    Case B rejects every pre-state outside the CLAIMED/DEVELOPING/NEEDS_FIX
    whitelist, so this exercises the verify-prestate-unsupported token.
    """
    st = env.store
    await st.upsert_project(
        REPO,
        name="orch-test",
        default_branch="master",
        local_clone_path=CLONE,
        worktree_root=WTS,
        base_ref="master",
    )
    await st.set_feature_flags(REPO, enabled=True, issue_discovery=False)
    # #71：人决策档 = 本文件既有行为的回归基线（默认档 full 会自主终止）
    await st.set_autonomy_config(REPO, tier="human")
    request = await st.create_request(
        REPO, "batch", spec_ref="spec.md", idem_key=f"rr-req:{gh}"
    )
    issue = await st.register_issue(
        REPO, request["request_id"], gh, idem_key=f"rr-issue:{gh}"
    )
    issue_id = issue["issue_id"]
    await st.transition_issue(issue_id, "READY", idem_key=f"rr-ready:{gh}")
    await st.transition_issue(issue_id, "BLOCKED", idem_key=f"rr-blocked:{gh}")
    await st.append_event(
        "task_failed",
        issue_id,
        "READY",
        "BLOCKED",
        idem_key=f"rr-entry:{gh}",
        result="stream disconnected",
    )
    await _mt(
        st, issue_id, "RECOVERING", "enter-recovering", idem=f"rr-enter:{gh}"
    )
    await _mt(
        st,
        issue_id,
        "RECOVERY_VERIFYING",
        "recover-verify",
        idem=f"rr-adv:{gh}",
    )
    return issue_id


async def _assert_escalated_prefix(env, issue_id, prefix):
    """Run one cycle and assert escalation whose detail starts with prefix."""
    results = await _run(env)
    assert len(results) == 1
    item = results[0]
    assert item["action"] == "escalated"
    assert item["reason"] == "verify-failed"
    assert item["detail"].startswith(prefix)
    issue = await env.store.get_issue(issue_id)
    assert issue["state"] == "BLOCKED"
    assert issue["recovery_state"] == "WAITING_HUMAN"
    assert len(env.reporter.verify_reports) == 1
    evs = await env.store.events("recovery_verify_failed", issue_id)
    assert len(evs) == 1
    assert evs[0]["result"].startswith(prefix)
    return item


async def test_case_b_release_chain_failed_skips(env37):
    gh = 41
    issue_id, _ = await _blocked_dev_issue(
        env37, gh=gh, with_task=True, task_state="completed"
    )
    await _mark_verifying(env37, issue_id, gh=gh)
    results = await _run(env37)
    assert len(results) == 1
    assert results[0]["action"] == "skipped"
    assert results[0]["reason"] == "release-chain-failed"
    issue = await env37.store.get_issue(issue_id)
    assert issue["state"] == "BLOCKED"
    assert issue["recovery_state"] is None
    evs = await env37.store.events("machine_release", issue_id)
    assert len(evs) == 1
    assert evs[0]["to_state"] == "DEVELOPING"


async def test_case_b_verify_task_missing_escalates(env37):
    gh = 42
    issue_id, _ = await _blocked_dev_issue(env37, gh=gh)
    await _mark_verifying(env37, issue_id, gh=gh)
    await _assert_escalated(env37, issue_id, "verify-task-missing")


async def test_case_b_verify_release_rejected_escalates(env37, monkeypatch):
    gh = 43
    issue_id, _ = await _blocked_dev_issue(
        env37, gh=gh, with_task=True, task_state="completed"
    )
    await _mark_verifying(env37, issue_id, gh=gh)

    async def boom(*args, **kwargs):
        raise IllegalTransition("boom")

    monkeypatch.setattr(env37.store, "machine_release", boom)
    await _assert_escalated(env37, issue_id, "verify-release-rejected:boom")


async def test_case_b_prestate_unsupported_escalates(env37):
    gh = 44
    issue_id = await _blocked_from_ready(env37, gh=gh)
    await _mark_verifying(env37, issue_id, gh=gh)
    await _assert_escalated(
        env37, issue_id, "verify-prestate-unsupported:READY"
    )


async def test_case_c_verify_all_green_advances_issue(env37):
    gh = 51
    issue_id, _ = await _case_c_setup(env37, gh=gh)
    results = await _run(env37)
    assert len(results) == 1
    assert results[0]["action"] == "released"
    assert results[0]["reason"] == "verify-passed"
    assert env37.merges.calls == [issue_id]
    issue = await env37.store.get_issue(issue_id)
    assert issue["state"] != "BLOCKED"
    assert issue["recovery_state"] is None


async def test_case_c_checks_failed_escalates(env37):
    gh = 52
    check_runs = [
        {
            "name": "ci",
            "conclusion": "failure",
            "head_sha": "abc123",
            "completed_at": "2026-01-01T00:00:00Z",
            "app": {"id": 1234},
        }
    ]
    issue_id, _ = await _case_c_setup(env37, gh=gh, check_runs=check_runs)
    await _assert_escalated_prefix(env37, issue_id, "checks-failed")


async def test_restart_reconcile_does_not_repeat_attempt_or_exceed_budget(env37):
    gh = 53
    issue_id, _ = await _case_c_setup(env37, gh=gh)
    await _run(env37)
    issue_mid = await env37.store.get_issue(issue_id)
    used_mid = issue_mid[BUDGET_KEYS[0]]
    failed_events_mid = len(
        await env37.store.events("recovery_verify_failed", issue_id)
    )
    orch2 = RecoveryOrchestrator(
        env37.store,
        env37.sched,
        router=env37.router,
        gateway_probe=env37.probe,
        gateway=env37.gateway,
        merges=env37.merges,
        attempts_total=3,
        concurrency_cap=2,
        cooldown_s=0,
        gateway_window_s=600,
        reporter=env37.reporter,
    )
    await asyncio.wait_for(orch2.run_cycle(), timeout=20)
    issue = await env37.store.get_issue(issue_id)
    used = issue[BUDGET_KEYS[0]]
    assert used in (None, used_mid)
    if used is not None:
        assert used <= 3 and used == used_mid
    assert (
        len(await env37.store.events("recovery_verify_failed", issue_id))
        == failed_events_mid
    )


async def test_waiting_human_visible_and_unblockable(env37):
    gh = 45
    check_runs = [
        {
            "name": "ci",
            "conclusion": "failure",
            "head_sha": "abc123",
            "completed_at": "2026-01-01T00:00:00Z",
            "app": {"id": 1234},
        }
    ]
    issue_id, _ = await _case_c_setup(env37, gh=gh, check_runs=check_runs)
    await _assert_escalated_prefix(env37, issue_id, "checks-failed")
    res = await env37.unblock.unblock(issue_id, reason="human ok")
    assert res["from_state"] == "BLOCKED"
    assert res["actor"] == "web-ui"
    assert res["redispatch"] == {"requested": False}
    row = await env37.store.get_issue(issue_id)
    assert row["state"] != "BLOCKED"
    assert res["to_state"] == row["state"]
    with pytest.raises(UnblockConflictError):
        await env37.unblock.unblock(issue_id, reason="again")
