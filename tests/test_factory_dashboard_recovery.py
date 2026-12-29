"""工单 #38（子单 D）：恢复呈现 / 面板 / 重启幂等 e2e 验收测试。

覆盖（设计契约 docs/factory-recovery-design.md §6/§7/§8-D）：
- recovery_view 纯函数：episode 分组、attempt 历史重建、建议动作、
  脱敏纪律（验收 3：只含规则表枚举词，不泄露原始错误全文与凭据）
- dashboard 接线：issue_brief / snapshot repos blocked_issues /
  timeline 恢复泳道（lane 标记）
- /api/factory/status blocked_issues[].recovery 数据契约（main.py 同形）
- e2e 两条路径（验收 1）：
  路径 1 自动恢复 → 验证放行 → 交还既有链续跑（至 REVIEWING）+ 重启幂等；
  路径 2 预算耗尽 → 升级人工 → 面板机器诊断可见（验收 2）→ 一键解除
  → 既有链接管；事件台账有序可回放（审计）。

测试使用 tests/tmp_workspace 下的真实 SQLite 库，避免 Windows pytest
临时目录 WinError 5 问题；不访问其他 worktree，不调用真实 GitHub。
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.factory.dashboard import (
    RECOVERY_EVENT_KINDS,
    FactoryDashboard,
    recovery_view,
)
from app.factory.github import GitHubGateway
from app.factory.recovery import RecoveryOrchestrator
from app.factory.routing import BlockedIssueRouter
from app.factory.scheduler import FactoryScheduler
from app.factory.store import FactoryStore
from app.factory.unblock import UnblockService
from app.factory.worktrees import WorktreeManager
from app.task_manager import TaskManager
from tests.factory_seam import make_submission
from tests.test_factory_dashboard import FakeGate, FakeTaskManager
from tests.test_factory_recovery_verify import (
    REPO,
    FakeGateway37,
    FakeGatewayProbe,
    FakeMerges,
    FakeReporter37,
    _blocked_dev_issue,
    _fail_entry,
    _issue_in,
)
from tests.test_factory_scheduler import FakeGh, FakeGit

BASE = Path(__file__).parent / "tmp_workspace" / "factory_dashboard_recovery"


# ---------- 测试脚手架 ----------

def _fake_tm() -> FakeTaskManager:
    return FakeTaskManager({"tasks": {}, "active": set(), "queued": 0})


def _fake_gate() -> FakeGate:
    return FakeGate({"pending": []})


class _NoGate:
    """e2e 用最小审批门 stub（dashboard 只读 list_pending）。"""

    async def list_pending(self) -> list[dict]:
        return []


def _ev(eid: int, kind: str, idem: str | None, result: str,
        ts: str = "2026-12-28T00:00:00+00:00", *,
        episode_id: int | None = None,
        attempt_no: int | None = None) -> dict:
    """手工事件行（与 factory_event 列同形）。

    #89：episode_id / attempt_no 为类型化列（dashboard 呈现的事实源）；
    幂等键仅作去重契约保留在行内，不再承担呈现语义。
    """
    return {"event_id": eid, "kind": kind, "object_id": "ISS-abc",
            "from_state": "BLOCKED", "to_state": "BLOCKED",
            "idem_key": idem, "result": result, "ts": ts,
            "episode_id": episode_id, "attempt_no": attempt_no}


def _issue_row(**kw) -> dict:
    row = {"recovery_state": None, "attempts_used": None,
           "attempts_total": None, "last_attempt_ts": None,
           "last_root_cause": None}
    row.update(kw)
    return row


def _has_subsequence(outer: list, inner: list) -> bool:
    """outer 是否包含 inner 为有序子序列（台账可回放判定）。"""
    it = iter(outer)
    return all(item in it for item in inner)


async def _ledger_asc(store: FactoryStore, iid: str) -> list[dict]:
    """issue 全量事件台账（event_id 升序，审计回放顺序）。"""
    rows = await store.list_events(object_ids=[iid], limit=500)
    rows.sort(key=lambda e: e["event_id"])
    return rows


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


@pytest.fixture
async def env38():
    """#38 编排环境：与 #37 env37 同构（真实 store + 假 gh/git）。"""
    directory = BASE / "orch" / uuid.uuid4().hex[:12]
    os.makedirs(directory, exist_ok=True)
    instance = FactoryStore(directory / "factory.db")
    await instance.init()
    tasks = TaskManager(directory / "tasks.db")
    await tasks.open()
    fake_gh = FakeGh()
    # PR 身份复读门禁（#7）依赖 head.sha 非空；其余身份字段 FakeGh
    # 从最近 pr create 的 --head/--base 推导（last_head/last_base）
    fake_gh.pr_head_sha = "abc123"
    gateway = GitHubGateway(runner=fake_gh)
    fake_git = FakeGit()
    worktrees = WorktreeManager(instance, fake_git)
    scheduler = FactoryScheduler(instance, gateway, worktrees, tasks, git_runner=fake_git, submission=make_submission(tasks))
    # #89：路由表共享注入（编排器经命名接口；人工解除同一张表）
    router = BlockedIssueRouter(instance, scheduler)
    unblock = UnblockService(instance, scheduler, router=router)
    probe = FakeGatewayProbe()
    verify_gateway = FakeGateway37()
    merges = FakeMerges()
    reporter = FakeReporter37()
    orchestrator = RecoveryOrchestrator(
        instance, scheduler, router=router, gateway_probe=probe,
        gateway=verify_gateway, merges=merges,
        attempts_total=3, concurrency_cap=2, cooldown_s=0,
        gateway_window_s=600, reporter=reporter)
    yield SimpleNamespace(
        store=instance, tm=tasks, gh=fake_gh, gw=gateway, git=fake_git,
        wtm=worktrees, sched=scheduler, router=router, unblock=unblock,
        probe=probe,
        gateway=verify_gateway, merges=merges, reporter=reporter,
        orch=orchestrator)
    await tasks.close()
    await instance.close()


# ---------- recovery_view 纯函数（脱敏纪律 = 验收 3） ----------

def test_recovery_view_empty_issue() -> None:
    view = recovery_view(_issue_row(), [])
    assert view["state"] is None
    assert view["episode"] is None
    assert view["attempts"] == []
    assert view["suggested_action"] == "none"
    assert view["budget"] == {"attempts_used": None, "attempts_total": None,
                              "last_attempt_ts": None,
                              "last_root_cause": None}


def test_recovery_view_released_episode() -> None:
    iid = "ISS-abc"
    # 池为 event_id 降序（_issue_events 同形）；视图内部自排序
    pool = [
        _ev(9, "machine_release", f"verify-release:{iid}:ev7",
            "actor=machine;rule=verify-passed;to=PR_OPEN",
            episode_id=7),
        _ev(8, "machine_transition", f"recover-verify:{iid}:ev7:tT1",
            "actor=machine;rule=recover-verify;target=RECOVERY_VERIFYING",
            episode_id=7),
        _ev(7, "recovery_attempt", f"recovery-attempt:{iid}:ev7:n1",
            "cause=transient-network;n=1", episode_id=7, attempt_no=1),
    ]
    view = recovery_view(_issue_row(), pool)
    assert view["episode"] == 7
    assert len(view["attempts"]) == 1
    a = view["attempts"][0]
    assert a["n"] == 1
    assert a["cause"] == "transient-network"
    assert a["outcome"] == "released"
    assert a["verify"] == "verify-passed"
    assert a["to_state"] == "PR_OPEN"
    assert a["verify_started"] is True


def test_recovery_view_budget_escalation() -> None:
    iid = "ISS-abc"
    pool = [
        _ev(13, "machine_transition", f"budget-exhausted:{iid}:ev7",
            "actor=machine;rule=budget-exhausted;target=WAITING_HUMAN",
            episode_id=7),
        _ev(12, "recovery_attempt", f"recovery-attempt:{iid}:ev7:n3",
            "cause=transient-network;n=3", episode_id=7, attempt_no=3),
        _ev(11, "recovery_attempt", f"recovery-attempt:{iid}:ev7:n2",
            "cause=transient-network;n=2", episode_id=7, attempt_no=2),
        _ev(10, "recovery_attempt", f"recovery-attempt:{iid}:ev7:n1",
            "cause=transient-network;n=1", episode_id=7, attempt_no=1),
    ]
    issue = _issue_row(recovery_state="WAITING_HUMAN", attempts_used=3,
                       attempts_total=3,
                       last_attempt_ts="2026-12-28T00:00:00+00:00",
                       last_root_cause="transient-network")
    view = recovery_view(issue, pool)
    assert view["state"] == "WAITING_HUMAN"
    assert view["suggested_action"] == "human-intervention"
    assert view["budget"]["attempts_used"] == 3
    assert view["budget"]["last_root_cause"] == "transient-network"
    assert [a["n"] for a in view["attempts"]] == [1, 2, 3]
    assert all(a["outcome"] == "in-flight" for a in view["attempts"][:2])
    last = view["attempts"][-1]
    assert last["outcome"] == "escalated"
    assert last["escalation_rule"] == "budget-exhausted"


def test_recovery_view_verify_failed_token_and_redaction() -> None:
    iid = "ISS-abc"
    token = "identity-rejected:head-mismatch;token=sk-SECRET123"
    pool = [
        _ev(12, "recovery_verify_failed",
            f"verify-failed:{iid}:ev7:{token}", token, episode_id=7),
        _ev(11, "machine_transition", f"verify-failed:{iid}:ev7:{token}",
            "actor=machine;rule=verify-failed;target=WAITING_HUMAN",
            episode_id=7),
        _ev(10, "recovery_attempt", f"recovery-attempt:{iid}:ev7:n1",
            "cause=retry-exhausted;n=1", episode_id=7, attempt_no=1),
    ]
    issue = _issue_row(recovery_state="WAITING_HUMAN", attempts_used=1,
                       attempts_total=3, last_root_cause="retry-exhausted")
    view = recovery_view(issue, pool)
    a = view["attempts"][-1]
    assert a["verify"] == "identity-rejected"  # 只取枚举前缀
    assert a["outcome"] == "escalated"
    blob = json.dumps(view, ensure_ascii=False)
    # 验收 3：凭据与原始错误细节不泄露（幂等键里的 token 也不外泄）
    assert "SECRET123" not in blob
    assert "head-mismatch" not in blob


def test_recovery_view_unknown_values_downgraded() -> None:
    iid = "ISS-abc"
    pool = [
        _ev(11, "machine_transition", f"whatever:{iid}:ev7",
            "actor=machine;rule=made-up-rule;target=WAITING_HUMAN",
            episode_id=7),
        _ev(10, "recovery_attempt", f"recovery-attempt:{iid}:ev7:n1",
            "cause=boom-secret-token;n=1", episode_id=7, attempt_no=1),
    ]
    issue = _issue_row(recovery_state="WAITING_HUMAN", attempts_used=1,
                       attempts_total=3, last_root_cause="boom-secret-token")
    view = recovery_view(issue, pool)
    assert view["budget"]["last_root_cause"] == "unknown"
    a = view["attempts"][0]
    assert a["cause"] == "unknown"
    assert a["escalation_rule"] is None  # 表外规则不呈现
    blob = json.dumps(view, ensure_ascii=False)
    assert "boom-secret-token" not in blob
    assert "made-up-rule" not in blob


def test_recovery_view_unknown_verify_token_falls_back() -> None:
    iid = "ISS-abc"
    pool = [
        _ev(12, "recovery_verify_failed", f"verify-failed:{iid}:ev7:n1",
            "brand-new-token:detail", episode_id=7),
        _ev(11, "recovery_attempt", f"recovery-attempt:{iid}:ev7:n1",
            "cause=transient-network;n=1", episode_id=7, attempt_no=1),
    ]
    view = recovery_view(_issue_row(recovery_state="WAITING_HUMAN"), pool)
    assert view["attempts"][-1]["verify"] == "verify-failed"  # 通用词兜底


def test_recovery_view_episode_grouping() -> None:
    iid = "ISS-abc"
    pool = [
        # 新事故 ev9：attempt 在途
        _ev(21, "recovery_attempt", f"recovery-attempt:{iid}:ev9:n1",
            "cause=transient-network;n=1", episode_id=9, attempt_no=1),
        # 旧事故 ev7：已放行（历史台账不混入）
        _ev(9, "machine_release", f"verify-release:{iid}:ev7",
            "actor=machine;rule=verify-passed;to=DEVELOPING",
            episode_id=7),
        _ev(8, "recovery_attempt", f"recovery-attempt:{iid}:ev7:n1",
            "cause=retry-exhausted;n=1", episode_id=7, attempt_no=1),
    ]
    issue = _issue_row(recovery_state="RECOVERING", attempts_used=1,
                       attempts_total=3, last_root_cause="transient-network")
    view = recovery_view(issue, pool)
    assert view["episode"] == 9
    assert [a["n"] for a in view["attempts"]] == [1]
    assert view["attempts"][0]["cause"] == "transient-network"
    assert view["attempts"][0]["outcome"] == "in-flight"


def test_recovery_view_orphan_events_attach_to_current() -> None:
    # 防御：episode_id 为 NULL 的事件（非编排器生成）并入当前 episode
    iid = "ISS-abc"
    pool = [
        _ev(12, "machine_transition", None,
            "actor=machine;rule=verify-failed;target=WAITING_HUMAN"),
        _ev(11, "recovery_attempt", f"recovery-attempt:{iid}:ev7:n1",
            "cause=transient-network;n=1", episode_id=7, attempt_no=1),
    ]
    view = recovery_view(_issue_row(recovery_state="WAITING_HUMAN"), pool)
    a = view["attempts"][-1]
    assert a["outcome"] == "escalated"
    assert a["escalation_rule"] == "verify-failed"


def test_recovery_view_fatal_without_attempt() -> None:
    # 根因 fatal 直接升级：无 recovery_attempt → attempts 空（机器没试过）
    iid = "ISS-abc"
    pool = [
        _ev(11, "machine_transition", f"root-cause-fatal:{iid}:ev7",
            "actor=machine;rule=root-cause-fatal;target=WAITING_HUMAN",
            episode_id=7),
    ]
    issue = _issue_row(recovery_state="WAITING_HUMAN",
                       last_root_cause="fatal-security")
    view = recovery_view(issue, pool)
    assert view["attempts"] == []
    assert view["budget"]["last_root_cause"] == "fatal-security"
    assert view["suggested_action"] == "human-intervention"


def test_recovery_view_verify_rerun_resets_flag() -> None:
    iid = "ISS-abc"
    pool = [
        _ev(12, "machine_transition", f"verify-rerun:{iid}:ev7:tT2",
            "actor=machine;rule=verify-rerun;target=RECOVERING",
            episode_id=7),
        _ev(11, "machine_transition", f"recover-verify:{iid}:ev7:tT1",
            "actor=machine;rule=recover-verify;target=RECOVERY_VERIFYING",
            episode_id=7),
        _ev(10, "recovery_attempt", f"recovery-attempt:{iid}:ev7:n1",
            "cause=transient-network;n=1", episode_id=7, attempt_no=1),
    ]
    view = recovery_view(_issue_row(recovery_state="RECOVERING"), pool)
    a = view["attempts"][0]
    assert a["verify_started"] is False
    assert a["outcome"] == "in-flight"


@pytest.mark.parametrize("state,expected", [
    (None, "none"),
    ("RECOVERING", "machine-working"),
    ("RECOVERY_VERIFYING", "machine-working"),
    ("WAITING_HUMAN", "human-intervention"),
])
def test_suggested_action_mapping(state: str | None,
                                  expected: str) -> None:
    assert recovery_view(_issue_row(recovery_state=state),
                         [])["suggested_action"] == expected


# ---------- dashboard 接线（真实 store） ----------

async def test_issue_detail_brief_recovery_fields(store) -> None:
    issue = await _issue_in(store, "BLOCKED", gh=301)
    iid = issue["issue_id"]
    await store.machine_transition(
        iid, recovery_state="WAITING_HUMAN",
        recovery_fields={"attempts_used": 3, "attempts_total": 3,
                         "last_attempt_ts": "2026-12-28T00:00:00+00:00",
                         "last_root_cause": "transient-network"},
        reason_rule="budget-exhausted",
        idem_key=f"budget-exhausted:{iid}:ev1")
    dash = FactoryDashboard(store, _fake_tm(), _fake_gate())
    detail = await dash.issue_detail(iid)
    assert detail is not None
    rec = detail["issue"]["recovery"]
    assert rec["state"] == "WAITING_HUMAN"
    assert rec["budget"]["attempts_used"] == 3
    assert rec["budget"]["last_root_cause"] == "transient-network"
    assert rec["suggested_action"] == "human-intervention"
    # 恢复泳道：machine_transition 事件带 lane 标记，普通事件不带
    lanes = {e["kind"]: e["lane"] for e in detail["events"]}
    assert lanes["machine_transition"] == "recovery"
    assert lanes["issue"] is None


async def test_snapshot_repos_blocked_recovery(store) -> None:
    issue = await _issue_in(store, "BLOCKED", gh=302)
    iid = issue["issue_id"]
    await store.machine_transition(
        iid, recovery_state="RECOVERING",
        recovery_fields={"attempts_used": 1, "attempts_total": 3,
                         "last_attempt_ts": "2026-12-28T00:00:00+00:00",
                         "last_root_cause": "transient-network"},
        reason_rule="enter-recovering",
        idem_key=f"enter-recovering:{iid}:ev1")
    await store.append_event(
        "recovery_attempt", iid, "BLOCKED", "BLOCKED",
        idem_key=f"recovery-attempt:{iid}:ev1:n1",
        result="cause=transient-network;n=1")
    dash = FactoryDashboard(store, _fake_tm(), _fake_gate())
    snap = await dash.snapshot()
    row = next(r for r in snap["repos"] if r["repo_id"] == REPO)
    blocked = row["blocked_issues"]
    assert len(blocked) == 1
    assert blocked[0]["recovery_state"] == "RECOVERING"
    rec = blocked[0]["recovery"]
    assert rec["state"] == "RECOVERING"
    assert rec["suggested_action"] == "machine-working"
    assert rec["attempts"][0]["n"] == 1
    assert rec["attempts"][0]["cause"] == "transient-network"
    assert rec["attempts"][0]["outcome"] == "in-flight"


async def test_timeline_recovery_lane(store) -> None:
    issue = await _issue_in(store, "BLOCKED", gh=303)
    iid = issue["issue_id"]
    await store.machine_transition(
        iid, recovery_state="WAITING_HUMAN",
        recovery_fields={"last_root_cause": "fatal-security"},
        reason_rule="root-cause-fatal",
        idem_key=f"root-cause-fatal:{iid}:ev1")
    dash = FactoryDashboard(store, _fake_tm(), _fake_gate())
    page = await dash.timeline(issue_id=iid, limit=50)
    lanes = {e["kind"]: e["lane"] for e in page["events"]}
    assert lanes["machine_transition"] == "recovery"
    assert lanes["issue"] is None


async def test_factory_status_blocked_recovery_contract(store) -> None:
    """main.py /api/factory/status 的 blocked_issues[].recovery 数据契约。"""
    issue = await _issue_in(store, "BLOCKED", gh=304)
    iid = issue["issue_id"]
    await store.machine_transition(
        iid, recovery_state="RECOVERING",
        recovery_fields={"attempts_used": 1, "attempts_total": 3,
                         "last_attempt_ts": "2026-12-28T00:00:00+00:00",
                         "last_root_cause": "transient-network"},
        reason_rule="enter-recovering",
        idem_key=f"enter-recovering:{iid}:ev1")
    await store.append_event(
        "recovery_attempt", iid, "BLOCKED", "BLOCKED",
        idem_key=f"recovery-attempt:{iid}:ev1:n1",
        result="cause=transient-network;n=1")
    # 与 factory_status 端点同款查询（kinds 过滤恢复泳道事件）
    evs = await store.list_events(
        object_ids=[iid], kinds=sorted(RECOVERY_EVENT_KINDS), limit=200)
    row = await store.get_issue(iid)  # 迁移后的最新行（含恢复台账 5 列）
    view = recovery_view(row, evs)
    assert view["state"] == "RECOVERING"
    assert view["attempts"][0]["outcome"] == "in-flight"
    assert view["suggested_action"] == "machine-working"


# ---------- e2e 两条验收路径（验收 1）+ 面板可见（验收 2） ----------

async def test_e2e_path1_auto_recovery_to_chain_handoff(env38) -> None:
    """路径 1：瞬时故障自动恢复 → 验证放行 → 交还既有链续跑至 REVIEWING。

    合并完成段由既有受控链（merge_controller）承接（设计 §9 非目标：
    不自动合 PR）；本用例断言恢复链把 issue 交还既有链 + 台账有序可回放。
    cycle 2/3 用全新编排器实例 = 重启幂等（不重复 attempt、不超预算）。
    """
    env = env38
    iid, task_id = await _blocked_dev_issue(
        env, gh=601, with_task=True, task_state="failed",
        error="stream disconnected")
    await _fail_entry(env, iid, kind="task_failed", gh=601)
    # cycle 1：transient-network → RECOVERING n=1 + dev-retry 新任务
    r1 = await asyncio.wait_for(env.orch.run_cycle(), timeout=20)
    assert len(r1) == 1
    assert r1[0]["action"] == "recovering"
    assert r1[0]["cause"] == "transient-network"
    assert r1[0]["attempt"] == 1
    # 模拟恢复任务完成（重启：新编排器实例接管）
    new_task = await env.sched.last_dev_task(iid)
    assert new_task is not None and new_task["task_id"] != task_id
    await env.tm.transition_task(new_task["task_id"], "running")
    await env.tm.transition_task(new_task["task_id"], "completed")
    orch2 = RecoveryOrchestrator(
        env.store, env.sched, router=env.router, gateway_probe=env.probe,
        gateway=env.gateway, merges=env.merges,
        attempts_total=3, concurrency_cap=2, cooldown_s=0,
        gateway_window_s=600, reporter=env.reporter)
    # cycle 2（重启后）：任务 completed → 推验证
    r2 = await asyncio.wait_for(orch2.run_cycle(), timeout=20)
    assert len(r2) == 1
    assert r2[0]["action"] == "verifying"
    # cycle 3：Case B 验证全过 → 放行回 DEVELOPING + finish_dev_task 续链
    r3 = await asyncio.wait_for(orch2.run_cycle(), timeout=20)
    assert len(r3) == 1
    assert r3[0]["action"] == "released"
    assert r3[0]["reason"] == "verify-passed"
    assert r3[0]["to_state"] == "DEVELOPING"
    row = await env.store.get_issue(iid)
    # 交还既有链：PR 开好后评审派发一步到位（PR_OPEN→REVIEWING）
    assert row["state"] == "REVIEWING"
    assert row["recovery_state"] is None  # 放行清恢复台账
    assert row["attempts_used"] is None
    # 重启幂等：已放行 issue 不再被编排（无重复处理、无重复事件）
    again = await asyncio.wait_for(orch2.run_cycle(), timeout=20)
    assert again == []
    att = await env.store.events("recovery_attempt", iid)
    assert len(att) == 1  # 重启不重复 attempt
    # 台账审计（验收 1：端到端可回放）：入口 → 恢复 → 验证 → 放行 → PR
    ledger = await _ledger_asc(env.store, iid)
    kinds = [e["kind"] for e in ledger]
    assert _has_subsequence(
        kinds,
        ["task_failed", "machine_transition", "recovery_attempt",
         "task_retry", "machine_transition", "machine_release", "pr_open"])
    mt = [e for e in ledger if e["kind"] == "machine_transition"]
    assert [e["to_state"] for e in mt] == ["RECOVERING",
                                           "RECOVERY_VERIFYING"]
    # 面板视角：放行后恢复台账清空，历史事件仍带恢复泳道标记
    dash = FactoryDashboard(env.store, env.tm, _NoGate())
    detail = await dash.issue_detail(iid)
    assert detail["issue"]["recovery"]["state"] is None
    lanes = {e["kind"]: e["lane"] for e in detail["events"]}
    assert lanes.get("machine_release") == "recovery"
    assert lanes.get("recovery_attempt") == "recovery"


async def test_e2e_path2_budget_exhausted_then_unblock(env38) -> None:
    """路径 2：预算耗尽 → 升级人工 → 面板机器诊断可见 → 一键解除续链。"""
    env = env38
    iid, _ = await _blocked_dev_issue(env, gh=602)
    eid = await _fail_entry(env, iid, kind="task_failed", gh=602)
    # 预置 episode 内 2 次尝试 + RECOVERING 台账（与 #36-207 同形；
    # #89：类型化列 episode_id / attempt_no 与编排器写入同形）
    for n in (1, 2):
        await env.store.append_event(
            "recovery_attempt", iid, "BLOCKED", "BLOCKED",
            idem_key=f"recovery-attempt:{iid}:ev{eid}:n{n}",
            result=f"cause=transient-network;n={n}",
            episode_id=eid, attempt_no=n)
    await env.store.machine_transition(
        iid, recovery_state="RECOVERING",
        recovery_fields={"attempts_used": 2, "attempts_total": 3,
                         "last_root_cause": "transient-network"},
        reason_rule="enter-recovering", idem_key=f"orch-seed:{iid}")
    # 第 3 次尝试（orphan-recorded）→ 预算耗尽升级
    r1 = await asyncio.wait_for(env.orch.run_cycle(), timeout=20)
    assert r1[0]["action"] == "recovering"
    assert r1[0]["attempt"] == 3
    r2 = await asyncio.wait_for(env.orch.run_cycle(), timeout=20)
    assert r2[0]["action"] == "escalated"
    assert r2[0]["reason"] == "budget-exhausted"
    row = await env.store.get_issue(iid)
    assert row["recovery_state"] == "WAITING_HUMAN"
    assert row["attempts_used"] == 3
    # 验收 2：面板可见机器诊断（3 次尝试 + 根因 + 升级规则 + 建议动作）
    dash = FactoryDashboard(env.store, env.tm, _NoGate())
    detail = await dash.issue_detail(iid)
    rec = detail["issue"]["recovery"]
    assert rec["state"] == "WAITING_HUMAN"
    assert rec["suggested_action"] == "human-intervention"
    assert rec["budget"]["attempts_used"] == 3
    assert rec["budget"]["last_root_cause"] == "transient-network"
    assert [a["n"] for a in rec["attempts"]] == [1, 2, 3]
    assert rec["attempts"][-1]["outcome"] == "escalated"
    assert rec["attempts"][-1]["escalation_rule"] == "budget-exhausted"
    # 验收 3（脱敏）：视图不含原始错误文本
    blob = json.dumps(rec, ensure_ascii=False)
    assert "stream disconnected" not in blob
    # 重启幂等：WAITING_HUMAN 为终态子态，重启后不再派发
    orch2 = RecoveryOrchestrator(
        env.store, env.sched, router=env.router, gateway_probe=env.probe,
        gateway=env.gateway, merges=env.merges,
        attempts_total=3, concurrency_cap=2, cooldown_s=0,
        gateway_window_s=600, reporter=env.reporter)
    idle = await asyncio.wait_for(orch2.run_cycle(), timeout=20)
    assert idle == []
    # 一键解除（human_transition，语义不变）→ 既有链接管 + 恢复台账清空
    res = await env.unblock.unblock(iid, reason="human ok", redispatch=True)
    assert res["from_state"] == "BLOCKED"
    assert res["actor"] == "web-ui"
    row = await env.store.get_issue(iid)
    assert row["state"] != "BLOCKED"
    # 无任务史 → 解回 READY 经 dispatch 链重排队派发（既有链，不开新路径）
    assert res["to_state"] == "READY"
    assert res["redispatch"]["chain"] == "dispatch"
    assert res["redispatch"]["dispatched"] is True
    assert row["state"] == "DEVELOPING"
    assert row["recovery_state"] is None  # 人工迁出清恢复台账
    # 台账审计：机器升级在前、人工接手在后，双台账有序可回放
    mt = await env.store.events("machine_transition", iid)
    ht = await env.store.events("human_transition", iid)
    assert [e["to_state"] for e in mt] == ["RECOVERING", "WAITING_HUMAN"]
    assert len(ht) == 1
    assert mt[-1]["event_id"] < ht[0]["event_id"]
