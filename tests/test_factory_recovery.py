"""工单 #35 工厂恢复子状态测试：machine_transition CAS 台账 + 恢复子状态机。

接缝：FactoryStore 公共 async API（machine_transition / transition_issue /
human_transition / events / get_issue）。
按项目约定禁用 tmp_path / tempfile.mkdtemp（WinError 5 中毒），
使用 tests/tmp_workspace/factory_recovery/ 下真实 SQLite 库（gitignore）。
每个测试共享同一 factory.db 目录但逐测重建（fixture unlink），必须串行
执行（不支持 pytest-xdist 并行）。

子状态机（ADR-0008，_RECOVERY_TRANSITIONS）：
  NULL -(enter-recovering)-> RECOVERING
  RECOVERING -(recover-verify)-> RECOVERY_VERIFYING
  RECOVERY_VERIFYING -(verify-rerun)-> RECOVERING
  NULL/RECOVERING/RECOVERY_VERIFYING -(budget-exhausted |
      root-cause-fatal | verify-failed | restart-orphan-exhausted)-> WAITING_HUMAN
  WAITING_HUMAN -> 终态，无任何机器出口
machine_transition 仅主态 BLOCKED 可调用；台账字段白名单
（attempts_used/attempts_total/last_attempt_ts/last_root_cause）；
幂等键命中时原样返回当前行、不写新事件。
"""
from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.factory.github import GitHubGateway
from app.factory.recovery import RecoveryOrchestrator, classify_root_cause
from app.factory.routing import BlockedIssueRouter
from app.factory.scheduler import FactoryScheduler
from app.factory.store import FactoryStore, IllegalTransition
from app.factory.worktrees import WorktreeManager
from app.task_manager import TaskManager
from tests.factory_seam import make_submission
from tests.test_factory_scheduler import CLONE, WTS, FakeGh, FakeGit

REPO = "newkicar/local-dots-factory-test"
BASE = Path(__file__).parent / "tmp_workspace" / "factory_recovery"

BUDGET_KEYS = (
    "attempts_used", "attempts_total", "last_attempt_ts", "last_root_cause",
)


@pytest.fixture
async def store() -> FactoryStore:
    os.makedirs(BASE, exist_ok=True)
    db = BASE / "factory.db"
    if db.exists():
        db.unlink()
    s = FactoryStore(db)
    await s.init()
    yield s
    await s.close()


async def _issue_in(
    s: FactoryStore, target_state: str, *, gh: int = 35,
) -> dict:
    """注册 issue 并推进到 target_state（PLANNING / READY / BLOCKED）。"""
    await s.upsert_project(
        repo_id=REPO, name="factory-test", default_branch="master",
        local_clone_path="D:/clone", worktree_root="D:/wt", base_ref="master",
    )
    # #71：人决策档固定（保持 #36 既有升级语义 = 回归基线）
    await s.set_autonomy_config(REPO, tier="human")
    req = await s.create_request(
        REPO, "batch", spec_ref="spec.md", idem_key=f"req:{gh}")
    issue = await s.register_issue(
        REPO, req["request_id"], gh, idem_key=f"issue:{gh}")
    if target_state != "PLANNING":
        await s.transition_issue(issue["issue_id"], "READY",
                                 idem_key=f"ready:{gh}")
    if target_state == "BLOCKED":
        await s.transition_issue(issue["issue_id"], "BLOCKED",
                                 idem_key=f"blocked:{gh}")
    got = await s.get_issue(issue["issue_id"])
    assert got is not None
    return got


async def _mt(s: FactoryStore, iid: str, to_sub: str, rule: str,
              *, fields: dict | None = None, idem: str) -> dict:
    out = await s.machine_transition(
        iid, recovery_state=to_sub, reason_rule=rule,
        recovery_fields=fields, idem_key=idem)
    assert out is not None
    return out


# 1. 恢复台账列默认值

async def test_recovery_columns_default_null(store):
    i = await _issue_in(store, "BLOCKED", gh=101)
    for k in ("recovery_state", *BUDGET_KEYS):
        assert i[k] is None, f"{k} 默认应为 NULL，实得 {i[k]!r}"
    assert i["state"] == "BLOCKED"


# 2. 主态门禁：仅 BLOCKED 可走机器恢复线

async def test_machine_transition_requires_blocked(store):
    i = await _issue_in(store, "READY", gh=102)
    with pytest.raises(ValueError, match="requires state=BLOCKED"):
        await _mt(store, i["issue_id"], "RECOVERING", "enter-recovering",
                   idem="mt:ready")
    # 主态未被污染
    got = await store.get_issue(i["issue_id"])
    assert got is not None
    assert got["state"] == "READY" and got["recovery_state"] is None


async def test_machine_transition_unknown_issue(store):
    with pytest.raises(KeyError):
        await _mt(store, "ISS-nope", "RECOVERING", "enter-recovering",
                   idem="mt:404")


# 3. 入口 + 台账字段写入

async def test_enter_recovering_writes_budget_fields(store):
    i = await _issue_in(store, "BLOCKED", gh=103)
    out = await _mt(store, i["issue_id"], "RECOVERING", "enter-recovering",
                    fields={"attempts_used": 1, "attempts_total": 3,
                            "last_root_cause": "orphan-task"},
                    idem="mt:enter-103")
    assert out["state"] == "BLOCKED"
    assert out["recovery_state"] == "RECOVERING"
    assert out["attempts_used"] == 1
    assert out["attempts_total"] == 3
    assert out["last_root_cause"] == "orphan-task"
    got = await store.get_issue(i["issue_id"])
    assert got is not None
    assert got["recovery_state"] == "RECOVERING"


# 4. 子状态快乐路径（含重试环）

async def test_substate_happy_path_with_retry(store):
    i = await _issue_in(store, "BLOCKED", gh=104)
    iid = i["issue_id"]
    out = await _mt(store, iid, "RECOVERING", "enter-recovering",
                    fields={"attempts_used": 1, "attempts_total": 3},
                    idem="mt:104-a")
    assert out["recovery_state"] == "RECOVERING"
    out = await _mt(store, iid, "RECOVERY_VERIFYING", "recover-verify",
                    fields={"attempts_used": 2,
                            "last_attempt_ts": "2026-12-24T00:00:00Z"},
                    idem="mt:104-b")
    assert out["recovery_state"] == "RECOVERY_VERIFYING"
    assert out["attempts_used"] == 2
    out = await _mt(store, iid, "RECOVERING", "verify-rerun",
                    fields={"attempts_used": 2}, idem="mt:104-c")
    assert out["recovery_state"] == "RECOVERING"
    out = await _mt(store, iid, "WAITING_HUMAN", "budget-exhausted",
                    fields={"last_root_cause": "budget-exhausted"},
                    idem="mt:104-d")
    assert out["recovery_state"] == "WAITING_HUMAN"


# 5. 终态：WAITING_HUMAN 无机器出口

async def test_waiting_human_is_terminal(store):
    i = await _issue_in(store, "BLOCKED", gh=105)
    iid = i["issue_id"]
    await _mt(store, iid, "WAITING_HUMAN", "root-cause-fatal",
              idem="mt:105-a")
    with pytest.raises(IllegalTransition, match="illegal recovery"):
        await _mt(store, iid, "RECOVERING", "enter-recovering",
                  idem="mt:105-b")
    with pytest.raises(IllegalTransition, match="illegal recovery"):
        await _mt(store, iid, "WAITING_HUMAN", "budget-exhausted",
                  idem="mt:105-c")
    got = await store.get_issue(iid)
    assert got is not None
    assert got["recovery_state"] == "WAITING_HUMAN"


# 6. 子状态跳跃拦截（规则合法但子状态图不允许）

async def test_illegal_substate_jump_blocked(store):
    i = await _issue_in(store, "BLOCKED", gh=106)
    with pytest.raises(IllegalTransition, match="illegal recovery"):
        await _mt(store, i["issue_id"], "RECOVERY_VERIFYING",
                  "recover-verify", idem="mt:106")


# 7. 参数校验（未知规则 / 未知子状态 / 台账字段越权）

async def test_unknown_rule_rejected(store):
    i = await _issue_in(store, "BLOCKED", gh=107)
    with pytest.raises(ValueError, match="unknown machine rule"):
        await _mt(store, i["issue_id"], "RECOVERING", "bogus-rule",
                  idem="mt:107")


async def test_unknown_recovery_state_rejected(store):
    i = await _issue_in(store, "BLOCKED", gh=108)
    with pytest.raises(ValueError, match="unknown recovery state"):
        await _mt(store, i["issue_id"], "BOGUS_SUB", "enter-recovering",
                  idem="mt:108")


async def test_recovery_fields_whitelist_enforced(store):
    i = await _issue_in(store, "BLOCKED", gh=109)
    with pytest.raises(ValueError, match="unknown recovery fields"):
        await _mt(store, i["issue_id"], "RECOVERING", "enter-recovering",
                  fields={"not_a_ledger_key": 1}, idem="mt:109")


# 8. 幂等键：重复回放原样返回，不推进子状态、不写新事件

async def test_idempotent_replay_does_not_advance(store):
    i = await _issue_in(store, "BLOCKED", gh=110)
    iid = i["issue_id"]
    out = await _mt(store, iid, "RECOVERING", "enter-recovering",
                    idem="mt:110")
    assert out["recovery_state"] == "RECOVERING"
    # 同一幂等键携带不同目标回放：必须原样返回当前行
    replay = await _mt(store, iid, "RECOVERY_VERIFYING", "recover-verify",
                       idem="mt:110")
    assert replay["recovery_state"] == "RECOVERING"
    evs = await store.events("machine_transition", iid)
    assert len(evs) == 1


# 9. 人工兜底线逃生：离开 BLOCKED 同步清零恢复台账（子状态仅 BLOCKED 场内）

async def test_human_escape_clears_recovery_ledger(store):
    i = await _issue_in(store, "BLOCKED", gh=111)
    iid = i["issue_id"]
    await _mt(store, iid, "WAITING_HUMAN", "root-cause-fatal",
              idem="mt:111-a")
    out = await store.human_transition(
        iid, "READY", actor="ops", reason="人工复核放行",
        idem_key="ht:111")
    assert out["state"] == "READY"
    # 设计（factory-recovery-design.md §1 场内分区 + ADR-0008）：
    # 人工线迁出 BLOCKED 时，recovery_state 与 4 个台账字段整体清零
    for k in ("recovery_state", *BUDGET_KEYS):
        assert out[k] is None, f"{k} 应随 BLOCKED 迁出清零，实得 {out[k]!r}"


# ============================================================
# 工单 #36：RecoveryOrchestrator 恢复编排器
# ============================================================


class FakeGatewayProbe:
    """假网关探针：check() 无参返回 {"up": bool}（与 recovery 调用约定一致）。"""

    def __init__(self, up: bool = True) -> None:
        self.up = up

    async def check(self, max_age_s: float | None = None) -> dict:
        return {"up": self.up}


class FakeReporter:
    """假升级报告器：记录 report_issue 调用，恒返回 True。"""

    def __init__(self) -> None:
        self.reported: list[str] = []

    async def report_issue(self, issue_id: str) -> bool:
        self.reported.append(issue_id)
        return True


@pytest.fixture
async def env36():
    """#36 编排环境：独立目录 + store/task_manager/scheduler/router 全套。"""
    d = BASE / "orch" / uuid.uuid4().hex[:12]
    os.makedirs(d, exist_ok=True)
    s = FactoryStore(d / "factory.db")
    await s.init()
    t = TaskManager(d / "tasks.db")
    await t.open()
    gh = FakeGh()
    gw = GitHubGateway(runner=gh)
    git = FakeGit()
    wtm = WorktreeManager(s, git)
    sched = FactoryScheduler(s, gw, wtm, t, git_runner=git, submission=make_submission(t))
    # #89：编排器注入命名路由表（原 unblock= 私入参数退役）
    router = BlockedIssueRouter(s, sched)
    probe = FakeGatewayProbe()
    reporter = FakeReporter()
    orch = RecoveryOrchestrator(
        s, sched, router=router, gateway_probe=probe,
        attempts_total=3, concurrency_cap=2, cooldown_s=0,
        gateway_window_s=600, reporter=reporter,
    )
    yield SimpleNamespace(
        store=s, tm=t, gh=gh, gw=gw, git=git, wtm=wtm, sched=sched,
        router=router, probe=probe, reporter=reporter, orch=orch,
    )
    await t.close()
    await s.close()


async def _blocked_dev_issue(env, *, gh: int, with_task: bool = False,
                             task_state: str = "failed",
                             error: str = "stream disconnected"):
    """建 DEVELOPING→BLOCKED 的 issue（可选挂一个开发任务），返回 (iid, tid)。"""
    s = env.store
    await s.upsert_project(REPO, name="orch-test", default_branch="master",
                           local_clone_path=CLONE, worktree_root=WTS,
                           base_ref="master")
    await s.set_feature_flags(REPO, enabled=True, issue_discovery=False)
    # #71：人决策档固定（保持 #36 既有升级语义 = 回归基线）
    await s.set_autonomy_config(REPO, tier="human")
    req = await s.create_request(REPO, "batch", spec_ref="spec.md",
                                 idem_key=f"orch-req:{gh}")
    issue = await s.register_issue(REPO, req["request_id"], gh,
                                   idem_key=f"orch-issue:{gh}")
    iid = issue["issue_id"]
    await s.transition_issue(iid, "READY", idem_key=f"orch-ready:{gh}")
    await s.transition_issue(iid, "CLAIMED", idem_key=f"orch-claimed:{gh}")
    await s.transition_issue(iid, "DEVELOPING",
                             idem_key=f"orch-developing:{gh}")
    tid = None
    if with_task:
        task = await env.tm.create_task(instruction="dev work",
                                        engine="codex", workspace=WTS)
        tid = task["task_id"]
        if task_state == "failed":
            await env.tm.transition_task(tid, "failed", error=error)
        elif task_state == "completed":
            await env.tm.transition_task(tid, "running")
            await env.tm.transition_task(tid, "completed")
        # queued：保持原状（在途任务）
    if tid:
        # #76：类型化 task_id 列（_last_dev_task 已切 facts_for 读取）
        await s.append_event("task_created", iid, "DEVELOPING",
                             "DEVELOPING", idem_key=f"orch-task-created:{gh}",
                             result=f"task_id={tid}", task_id=tid)
    await s.transition_issue(iid, "BLOCKED", idem_key=f"orch-blocked:{gh}")
    return iid, tid


async def _fail_entry(env, iid: str, *, kind: str = "task_failed",
                      result: str = "stream disconnected",
                      gh: int) -> int:
    """写一条 to_state=BLOCKED 的入口事件，返回其 event_id。"""
    await env.store.append_event(kind, iid, "DEVELOPING", "BLOCKED",
                                 idem_key=f"orch-entry:{gh}", result=result)
    events = await env.store.events(kind, iid)
    return events[-1]["event_id"]


@pytest.mark.parametrize(
    "entry_kind,error_text,gateway_up,expected",
    [
        ("pr_identity_rejected", "stream disconnected", True,
         "fatal-security"),
        ("task_reconcile_fatal", "connection reset by peer", False,
         "fatal-security"),
        ("task_retry_exhausted", "stream disconnected", False,
         "retry-exhausted"),
        ("worktree_failed", "apply_patch rejected: incompatible payload",
         None, "fatal-security"),
        ("worktree_failed", "stream disconnected", True,
         "transient-network"),
        ("worktree_failed", "stream disconnected", False,
         "transient-gateway"),
        ("worktree_failed", "bad gateway", False, "transient-gateway"),
        ("restart_recovery_orphan", "weird opaque failure", None,
         "restart-orphan"),
        ("worktree_failed", "opaque controller malfunction", None,
         "unknown"),
        ("worktree_failed", None, None, "unknown"),
    ],
)
def test_classify_root_cause_matrix(entry_kind, error_text, gateway_up,
                                    expected):
    """#36 根因判定：规则表优先级 + fail-closed（纯函数）。"""
    out = classify_root_cause(entry_kind=entry_kind, error_text=error_text,
                              gateway_up=gateway_up)
    assert out == expected


async def test_fatal_entry_escalates_immediately(env36):
    """#36-201：致命入口（PR 身份不符）→ 立即 WAITING_HUMAN + 报告。"""
    env = env36
    iid, _ = await _blocked_dev_issue(env, gh=201)
    await _fail_entry(env, iid, kind="pr_identity_rejected",
                      result="pr identity mismatch", gh=201)
    results = await asyncio.wait_for(env.orch.run_cycle(), timeout=20)
    assert len(results) == 1
    r = results[0]
    assert r["action"] == "escalated"
    assert r["reason"] == "root-cause-fatal"
    assert r["cause"] == "fatal-security"
    assert r["reported"] is True
    assert r["recovery_state"] == "WAITING_HUMAN"
    row = await env.store.get_issue(iid)
    assert row["state"] == "BLOCKED"
    assert row["recovery_state"] == "WAITING_HUMAN"
    assert row["last_root_cause"] == "fatal-security"
    assert env.reporter.reported == [iid]
    attempts = await env.store.list_events(object_ids=[iid],
                                           kinds=["recovery_attempt"],
                                           limit=10)
    assert attempts == []


async def test_unknown_entry_escalates_fail_closed(env36):
    """#36-202：不透明错误 → unknown → fail-closed 升级 WAITING_HUMAN。"""
    env = env36
    iid, _ = await _blocked_dev_issue(env, gh=202)
    await _fail_entry(env, iid, kind="worktree_failed",
                      result="opaque controller malfunction", gh=202)
    results = await asyncio.wait_for(env.orch.run_cycle(), timeout=20)
    assert len(results) == 1
    assert results[0]["action"] == "escalated"
    assert results[0]["cause"] == "unknown"
    row = await env.store.get_issue(iid)
    assert row["recovery_state"] == "WAITING_HUMAN"


async def test_gateway_down_waits_without_db_write(env36):
    """#36-203：网关未恢复 → 等待窗口，不写恢复子态。"""
    env = env36
    env.probe.up = False
    iid, _ = await _blocked_dev_issue(env, gh=203)
    await _fail_entry(env, iid, kind="worktree_failed", gh=203)
    results = await asyncio.wait_for(env.orch.run_cycle(), timeout=20)
    assert len(results) == 1
    assert results[0]["action"] == "waiting"
    assert results[0]["reason"] == "transient-gateway"
    assert results[0]["cause"] == "transient-gateway"
    row = await env.store.get_issue(iid)
    assert row["recovery_state"] is None


async def test_gateway_window_exhausted_escalates(env36):
    """#36-204：等待窗口为 0 → 立即按预算耗尽升级（fail-closed）。"""
    env = env36
    env.probe.up = False
    orch = RecoveryOrchestrator(
        env.store, env.sched, router=env.router, gateway_probe=env.probe,
        attempts_total=3, concurrency_cap=2, cooldown_s=0,
        gateway_window_s=0, reporter=env.reporter,
    )
    iid, _ = await _blocked_dev_issue(env, gh=204)
    await _fail_entry(env, iid, kind="worktree_failed", gh=204)
    results = await asyncio.wait_for(orch.run_cycle(), timeout=20)
    assert len(results) == 1
    assert results[0]["action"] == "escalated"
    assert results[0]["reason"] == "gateway-window-exhausted"
    assert results[0]["cause"] == "transient-gateway"
    assert results[0]["reported"] is True
    row = await env.store.get_issue(iid)
    assert row["recovery_state"] == "WAITING_HUMAN"
    assert row["last_root_cause"] == "transient-gateway"


async def test_transient_network_redispatches_new_task(env36):
    """#36-205：瞬时网络根因（无历史任务）→ RECOVERING + dispatch 链。"""
    env = env36
    iid, _ = await _blocked_dev_issue(env, gh=205)
    eid = await _fail_entry(env, iid, kind="worktree_failed", gh=205)
    results = await asyncio.wait_for(env.orch.run_cycle(), timeout=20)
    assert len(results) == 1
    r = results[0]
    assert r["action"] == "recovering"
    assert r["cause"] == "transient-network"
    assert r["attempt"] == 1
    assert r["dispatch"]["chain"] == "dispatch"
    assert r["dispatch"]["dispatched"] is False
    assert r["recovery_state"] == "RECOVERING"
    row = await env.store.get_issue(iid)
    assert row["recovery_state"] == "RECOVERING"
    assert row["attempts_used"] == 1
    assert row["attempts_total"] == 3
    assert row["last_root_cause"] == "transient-network"
    events = await env.store.events("recovery_attempt", iid)
    assert len(events) == 1
    assert events[0]["idem_key"] == f"recovery-attempt:{iid}:ev{eid}:n1"
    assert events[0]["result"] == "cause=transient-network;n=1"


async def test_failed_task_retries_dev_chain(env36):
    """#36-206：失败开发任务 → dev-retry 链（快照新建任务）。"""
    env = env36
    iid, tid = await _blocked_dev_issue(env, gh=206, with_task=True,
                                        task_state="failed")
    await _fail_entry(env, iid, kind="task_failed", gh=206)
    results = await asyncio.wait_for(env.orch.run_cycle(), timeout=20)
    assert len(results) == 1
    r = results[0]
    assert r["action"] == "recovering"
    assert r["cause"] == "transient-network"
    assert r["dispatch"]["chain"] == "dev-retry"
    assert r["dispatch"]["dispatched"] is True
    assert r["dispatch"]["result"]["result"] == "retry-1"
    retries = await env.store.events("task_retry", iid)
    assert len(retries) == 1
    assert retries[0]["idem_key"] == f"task-retry:{iid}:1"
    res = retries[0]["result"]
    assert res.startswith("task_id=T")
    assert "retry=1" in res
    assert "path=new-task" in res
    new_id = res.split(";")[0].removeprefix("task_id=")
    assert new_id != tid


async def test_episode_budget_exhausts_and_escalates(env36):
    """#36-207：episode 内预算（事件计数权威）→ 第 3 次后升级。"""
    env = env36
    iid, _ = await _blocked_dev_issue(env, gh=207)
    eid = await _fail_entry(env, iid, kind="task_failed", gh=207)
    for n in (1, 2):
        await env.store.append_event(
            "recovery_attempt", iid, "BLOCKED", "BLOCKED",
            idem_key=f"recovery-attempt:{iid}:ev{eid}:n{n}",
            result=f"cause=transient-network;n={n}",
            episode_id=eid, attempt_no=n,
        )
    await env.store.machine_transition(
        iid, recovery_state="RECOVERING",
        recovery_fields={"attempts_used": 2, "attempts_total": 3,
                         "last_root_cause": "transient-network"},
        reason_rule="enter-recovering", idem_key=f"orch-seed:{iid}",
    )
    results = await asyncio.wait_for(env.orch.run_cycle(), timeout=20)
    assert len(results) == 1
    assert results[0]["action"] == "recovering"
    assert results[0]["attempt"] == 3
    row = await env.store.get_issue(iid)
    assert row["attempts_used"] == 2, "orphan-recorded 不更新台账（事件为准）"
    results = await asyncio.wait_for(env.orch.run_cycle(), timeout=20)
    assert len(results) == 1
    assert results[0]["action"] == "escalated"
    assert results[0]["reason"] == "budget-exhausted"
    assert results[0]["attempt"] == 3
    assert results[0]["reported"] is True
    row = await env.store.get_issue(iid)
    assert row["recovery_state"] == "WAITING_HUMAN"
    assert row["attempts_used"] == 3
    assert env.reporter.reported == [iid]


async def test_cooldown_skips_retry_within_window(env36):
    """#36-208：冷却窗口内不再派发（episode 门同样受冷却约束）。"""
    env = env36
    orch = RecoveryOrchestrator(
        env.store, env.sched, router=env.router, gateway_probe=env.probe,
        attempts_total=3, concurrency_cap=2, cooldown_s=600,
        gateway_window_s=600, reporter=env.reporter,
    )
    iid, _ = await _blocked_dev_issue(env, gh=208)
    await _fail_entry(env, iid, kind="worktree_failed", gh=208)
    results = await asyncio.wait_for(orch.run_cycle(), timeout=20)
    assert len(results) == 1
    assert results[0]["action"] == "recovering"
    assert results[0]["attempt"] == 1
    results = await asyncio.wait_for(orch.run_cycle(), timeout=20)
    assert len(results) == 1
    assert results[0]["action"] == "skipped"
    assert results[0]["reason"] == "cooldown"
    assert results[0]["attempt"] == 1


async def test_concurrency_cap_bounds_recovering(env36):
    """#36-209/210：并发 cap=1 → 每轮至多一个 issue 进入 RECOVERING。"""
    env = env36
    orch = RecoveryOrchestrator(
        env.store, env.sched, router=env.router, gateway_probe=env.probe,
        attempts_total=3, concurrency_cap=1, cooldown_s=0,
        gateway_window_s=600, reporter=env.reporter,
    )
    iid_a, _ = await _blocked_dev_issue(env, gh=209)
    await _fail_entry(env, iid_a, kind="worktree_failed", gh=209)
    iid_b, _ = await _blocked_dev_issue(env, gh=210)
    await _fail_entry(env, iid_b, kind="worktree_failed", gh=210)
    results = await asyncio.wait_for(orch.run_cycle(), timeout=20)
    assert sorted(r["action"] for r in results) == ["recovering", "skipped"]
    skipped = [r for r in results if r["action"] == "skipped"]
    assert skipped[0]["reason"] == "concurrency-cap"
    recovering = []
    for iid in (iid_a, iid_b):
        row = await env.store.get_issue(iid)
        if row["recovery_state"] == "RECOVERING":
            recovering.append(iid)
    assert len(recovering) == 1
    results = await asyncio.wait_for(orch.run_cycle(), timeout=20)
    assert sorted(r["action"] for r in results) == ["recovering", "skipped"]


async def test_inflight_task_waits_for_completion(env36):
    """#36-211：恢复任务在途（queued）→ 等待，不重复派发。"""
    env = env36
    iid, _ = await _blocked_dev_issue(env, gh=211, with_task=True,
                                      task_state="queued")
    await _fail_entry(env, iid, kind="task_failed", gh=211)
    await env.store.machine_transition(
        iid, recovery_state="RECOVERING", reason_rule="enter-recovering",
        idem_key=f"orch-seed-inflight:{iid}",
    )
    results = await asyncio.wait_for(env.orch.run_cycle(), timeout=20)
    assert len(results) == 1
    assert results[0]["action"] == "waiting"
    assert results[0]["reason"] == "recovery-inflight"
    assert results[0]["attempt"] == 0
    row = await env.store.get_issue(iid)
    assert row["recovery_state"] == "RECOVERING"


async def test_completed_task_advances_to_verifying(env36):
    """#36-212：恢复任务 completed → RECOVERY_VERIFYING；#37 起第二轮进入验证门。"""
    env = env36
    iid, _ = await _blocked_dev_issue(env, gh=212, with_task=True, task_state="completed")
    await _fail_entry(env, iid, kind="task_failed", gh=212)
    await env.store.machine_transition(iid, recovery_state="RECOVERING",
                                        reason_rule="enter-recovering", idem_key=f"orch-seed-verify:{iid}")
    results = await asyncio.wait_for(env.orch.run_cycle(), timeout=20)
    assert len(results) == 1
    assert results[0]["action"] == "verifying"
    assert results[0]["attempt"] == 0
    row = await env.store.get_issue(iid)
    assert row["recovery_state"] == "RECOVERY_VERIFYING"
    again = await asyncio.wait_for(env.orch.run_cycle(), timeout=20)
    # #37 语义变更：第二轮进入 _verify_gate 放行通道（无 PR → Case B），
    # 放行回 DEVELOPING 续跑常规收尾链；放行链在 FakeGh 下因 PR 身份复读
    # 失败而 skipped（fail-closed），但全程不得新增恢复 attempt。
    assert len(again) == 1
    assert again[0]["action"] in {"skipped", "released"}
    assert await env.store.events("recovery_attempt", iid) == []
    row2 = await env.store.get_issue(iid)
    assert row2["recovery_state"] is None
    assert row2["state"] == "BLOCKED"


async def test_recovery_tick_without_orchestrator_returns_empty(env36):
    """未挂载编排器时 recovery_tick 恒空列表（不抛错）。"""
    env = env36
    assert await env.sched.recovery_tick() == []


async def test_recovery_tick_runs_attached_orchestrator(env36):
    """#36-213：挂载后 recovery_tick 即一轮恢复编排。"""
    env = env36
    env.sched.attach_recovery(env.orch)
    iid, _ = await _blocked_dev_issue(env, gh=213)
    await _fail_entry(env, iid, kind="worktree_failed", gh=213)
    results = await asyncio.wait_for(env.sched.recovery_tick(), timeout=20)
    assert len(results) == 1
    assert results[0]["action"] == "recovering"


async def test_recovery_tick_dev_retry_without_deadlock(env36):
    """#36-214：recovery_tick 走 dev-retry（含 poll 锁路径）不死锁。"""
    env = env36
    env.sched.attach_recovery(env.orch)
    iid, _ = await _blocked_dev_issue(env, gh=214, with_task=True,
                                      task_state="failed",
                                      error="connection reset by peer")
    await _fail_entry(env, iid, kind="task_failed",
                      result="connection reset by peer", gh=214)
    results = await asyncio.wait_for(env.sched.recovery_tick(), timeout=20)
    assert len(results) == 1
    r = results[0]
    assert r["action"] == "recovering"
    assert r["dispatch"]["chain"] == "dev-retry"
    assert r["dispatch"]["dispatched"] is True


class FakeRouter:
    """#89 验收：假路由表——recovery 只经命名公共接口消费路由能力。"""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def pre_blocked_state(self, issue_id: str) -> str:
        self.calls.append(("pre_blocked_state", issue_id))
        return "DEVELOPING"

    async def route_redispatch(self, issue_id: str, pre: str,
                               target: str) -> dict:
        self.calls.append(("route_redispatch", issue_id, pre, target))
        return {"dispatched": False, "chain": None, "note": "fake-router"}


async def test_recovery_consumes_router_named_interface(env36):
    """#89：编排器注入 fake 路由——恢复链只打命名接口，零私入。"""
    env = env36
    fake = FakeRouter()
    orch = RecoveryOrchestrator(
        env.store, env.sched, router=fake, gateway_probe=env.probe,
        attempts_total=3, concurrency_cap=2, cooldown_s=0,
        gateway_window_s=600, reporter=env.reporter,
    )
    iid, _ = await _blocked_dev_issue(env, gh=221)
    await _fail_entry(env, iid, kind="task_failed", gh=221)
    results = await asyncio.wait_for(orch.run_cycle(), timeout=20)
    assert results[0]["action"] == "recovering"
    names = [c[0] for c in fake.calls]
    assert "pre_blocked_state" in names
    assert "route_redispatch" in names
    # route 调用携带前态解析结果（同一张表的两个入参）
    route = next(c for c in fake.calls if c[0] == "route_redispatch")
    assert route[2] == "DEVELOPING" and route[3] == "DEVELOPING"
