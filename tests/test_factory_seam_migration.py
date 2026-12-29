"""#87 验收：工厂四类任务全走提交接缝——快照 + decision 回填 + 迁移对位。

覆盖（票面验收第 4 条 + 协调者对位要求）：
- captain：scheduler.dispatch → 任务带 <engine>:captain 快照 + routing_decision
  回填（可写；workspace/sandbox_root 与迁移前逐字一致）；
- reviewer：_dispatch_review → <engine>:reviewer 快照 + decision（不授权写）；
- planner：IntakeService 挂接 → <engine>:planner 快照 + decision（不授权写）；
- triage：EngineTriage.classify → <engine>:triage 快照 + decision（不授权写；
  #99 对位——引擎未挂载时接缝 EngineNotMountedError 折入 TriageUnavailable，
  不裸穿破坏 recovery 审计分流）；
- 重试 new-task 兜底：新任务同样带快照 + decision（captain 身份）；
- 引擎跟随：非 codex 工厂引擎下身份/快照/decision 全跟随 <engine>:<role>；
- 路由交叉校验：接缝把工厂引擎钉死送 router（EchoRouter 入参断言）。

纪律：不 import 任何真实引擎模块；探针经 make_submission 注入（缺省恒挂载，
fail-closed 用例显式注入不可用探针）；临时目录走 tests/tmp_workspace
（禁 tmp_path / tempfile.mkdtemp，WinError 5）。
"""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

import pytest

from app.factory.github import GitHubGateway
from app.factory.intake import IntakeService
from app.factory.scheduler import FactoryScheduler, compute_sandbox_root
from app.factory.store import FactoryStore
from app.factory.triage import EngineTriage, TriageUnavailable
from app.factory.worktrees import WorktreeManager
from app.submission import EngineNotMountedError
from app.task_manager import TaskManager
from tests.factory_seam import EchoRouter, make_submission
from tests.test_factory_scheduler import (
    CLONE,
    REPO,
    REVIEWER_SHA,
    WTS,
    FakeGh,
    FakeGit,
    _make_ready_issue,
)

VERDICT = {"root_cause": "transient-network", "confidence": 0.9,
           "action": "retry", "reason": "瞬时"}


@pytest.fixture
def tmp_dir():
    base = Path(__file__).resolve().parent / "tmp_workspace" / "seam_migration"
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


class _CompletedTM(TaskManager):
    """真实 TaskManager + 终态门面：queued 任务的读视图报 completed。

    classify 需有界轮询到终态；真实任务停在 queued（无 Dispatcher）。门面
    只改读视图——落库行仍是接缝真实产物，快照/decision 断言经 list_tasks
    （未覆写）读真实行。
    """

    def __init__(self, *args: Any, result_payload: str = "{}", **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.result_payload = result_payload

    async def get_task(self, task_id: str) -> dict[str, Any] | None:
        row = await super().get_task(task_id)
        if row is not None and row["status"] == "queued":
            row = {**row, "status": "completed",
                   "result": self.result_payload}
        return row


def _sched(store, tm, *, gh=None, git=None, engine=None,
           engine_probe=None, router=None) -> FactoryScheduler:
    gh = gh or FakeGh()
    gh.pr_head_sha = REVIEWER_SHA
    git = git or FakeGit()
    gw = GitHubGateway(runner=gh)
    wtm = WorktreeManager(store, git)
    submission = make_submission(tm, engine_probe=engine_probe, router=router)
    return FactoryScheduler(store, gw, wtm, tm, git_runner=git,
                            submission=submission, engine=engine)


def _snapshot_of(task: dict[str, Any]) -> dict[str, Any]:
    return task["agent_snapshot"] or {}


def _decision_of(task: dict[str, Any]) -> dict[str, Any]:
    return task["routing_decision"] or {}


# ============================================================
# captain：派发主链
# ============================================================

async def test_captain_dispatch_carries_snapshot_and_decision(store, tm):
    issue_id = await _make_ready_issue(store, gh_no=2001)
    router = EchoRouter()
    sched = _sched(store, tm, router=router)
    r = await sched.dispatch(issue_id)
    assert r["dispatched"] is True
    task = await tm.get_task(r["task_id"])
    # 身份 + 快照（freeze_snapshot 契约字段）
    assert task["agent_id"] == "codex:captain"
    snap = _snapshot_of(task)
    assert snap["agent_id"] == "codex:captain"
    assert snap["engine"] == "codex"
    assert snap["source_scope"] == "builtin"
    assert snap["invocation_mode"] == "direct"
    # decision 回填 + 引擎交叉校验钉死工厂引擎
    dec = _decision_of(task)
    assert dec["selected_agent_id"] == "codex:captain"
    assert dec["engine"] == "codex"
    assert router.resolve_args[-1] == {"agent_id": "codex:captain",
                                       "engine": "codex", "project_id": None}
    # parity：授权/工作区/沙箱根与迁移前逐字一致
    assert task["writes_authorized"] is True
    assert task["engine"] == "codex"
    assert task["workspace"].replace("\\", "/").endswith("issue-2001")
    assert task["sandbox_root"] == compute_sandbox_root(CLONE, WTS)


async def test_captain_engine_follows_factory_engine(store, tm):
    issue_id = await _make_ready_issue(store, gh_no=2002)
    sched = _sched(store, tm, engine="opencode")
    r = await sched.dispatch(issue_id)
    assert r["dispatched"] is True
    task = await tm.get_task(r["task_id"])
    assert task["agent_id"] == "opencode:captain"
    assert _snapshot_of(task)["engine"] == "opencode"
    assert _decision_of(task)["engine"] == "opencode"


async def test_captain_dispatch_fail_closed_via_seam_probe(store, tm):
    # 探针不可用 → 认领前拒绝（issue 滞留 READY、零任务）——政策在接缝，
    # scheduler 认领前预检经 engine_mounted() 复用同一探针
    issue_id = await _make_ready_issue(store, gh_no=2003)
    sched = _sched(store, tm, engine="opencode",
                   engine_probe=lambda n: False)
    r = await sched.dispatch(issue_id)
    assert r["dispatched"] is False
    assert "engine unavailable" in r["reason"]
    issue = await store.get_issue(issue_id)
    assert issue["state"] == "READY"
    assert await tm.queued_count() == 0


# ============================================================
# reviewer：评审派发
# ============================================================

async def test_reviewer_task_carries_snapshot_and_decision(store, tm):
    gh = FakeGh()
    gh.pr_results.append(
        {"url": f"https://github.com/{REPO}/pull/2010", "number": 2010})
    gh.pr_head_sha = REVIEWER_SHA
    issue_id = await _make_ready_issue(store, gh_no=2010)
    sched = _sched(store, tm, gh=gh)
    r = await sched.dispatch(issue_id)
    assert r["dispatched"] is True
    await store.transition_issue(issue_id, "PR_OPEN",
                                 idem_key=f"test-pr-open:{issue_id}")
    out = await sched._dispatch_review(issue_id, r["task_id"], 2010)
    assert out.get("review_task_id"), out
    review = await tm.get_task(out["review_task_id"])
    assert review["agent_id"] == "codex:reviewer"
    snap = _snapshot_of(review)
    assert snap["agent_id"] == "codex:reviewer"
    assert snap["engine"] == "codex"
    dec = _decision_of(review)
    assert dec["selected_agent_id"] == "codex:reviewer"
    # parity：只读不授权写
    assert review["writes_authorized"] is False


# ============================================================
# planner：intake 挂接
# ============================================================

class _FakeDispatcher:
    async def cancel_task(self, task_id: str) -> None:
        raise KeyError(task_id)


class _FakeGateway:
    """挂接路径不触网关（预取在 submit 路径）。"""


async def _attach_planner(store, tm, *, engine=None, engine_probe=None):
    await store.upsert_project(REPO, name="test-repo", default_branch="main",
                               local_clone_path=CLONE, worktree_root=WTS,
                               base_ref="main")
    row = await store.create_request(
        REPO, "intake", spec_ref="验收描述",
        idem_key=f"intake-seam-{uuid.uuid4().hex[:6]}")
    svc = IntakeService(store=store, gateway=_FakeGateway(),
                        task_manager=tm, dispatcher=_FakeDispatcher(),
                        submission=make_submission(tm, engine_probe=engine_probe),
                        engine=engine)
    proj = {"local_clone_path": CLONE}
    fresh = await svc._ensure_planner_attached(row, proj, REPO, "验收描述", [])
    tid = fresh["planner_task_id"]
    assert tid is not None
    return await tm.get_task(tid)


async def test_planner_task_carries_snapshot_and_decision(store, tm):
    task = await _attach_planner(store, tm)
    assert task["agent_id"] == "codex:planner"
    snap = _snapshot_of(task)
    assert snap["agent_id"] == "codex:planner"
    assert snap["engine"] == "codex"
    dec = _decision_of(task)
    assert dec["selected_agent_id"] == "codex:planner"
    # parity：只读 + 克隆目录即工作区/沙箱根（与迁移前一致）
    assert task["writes_authorized"] is False
    assert task["workspace"] == CLONE
    assert task["sandbox_root"] == CLONE


async def test_planner_engine_unmounted_fail_closed(store, tm):
    # #86 接缝政策外溢到 planner 入口（迁移前无此检查——PR 对照表披露）：
    # 引擎未挂载 → EngineNotMountedError 上抛，绝不建任务
    await store.upsert_project(REPO, name="test-repo", default_branch="main",
                               local_clone_path=CLONE, worktree_root=WTS,
                               base_ref="main")
    row = await store.create_request(
        REPO, "intake", spec_ref="验收描述",
        idem_key=f"intake-seam-fc-{uuid.uuid4().hex[:6]}")
    svc = IntakeService(store=store, gateway=_FakeGateway(),
                        task_manager=tm, dispatcher=_FakeDispatcher(),
                        submission=make_submission(tm,
                                                   engine_probe=lambda n: False))
    with pytest.raises(EngineNotMountedError):
        await svc._ensure_planner_attached(
            row, {"local_clone_path": CLONE}, REPO, "验收描述", [])
    assert await tm.queued_count() == 0


# ============================================================
# triage：恢复分诊（#99 对位）
# ============================================================

async def test_triage_task_carries_snapshot_and_decision(store, tmp_dir):
    tm = _CompletedTM(tmp_dir / "tasks_triage.db",
                      result_payload=json.dumps(VERDICT))
    await tm.open()
    try:
        tri = EngineTriage(tm, submission=make_submission(tm),
                           engine="codex", timeout_s=5, poll_s=0.05)
        v = await tri.classify(repo_id=REPO, gh_issue_number=2020,
                               entry_kind="task_failed", cause="unknown",
                               error_text="x", workspace=WTS)
        assert v is not None and v.action == "retry"
        # 落库真实行（list_tasks 未覆写）：快照 + decision + 只读
        rows = await tm.list_tasks()
        assert len(rows) == 1
        task = rows[0]
        assert task["agent_id"] == "codex:triage"
        snap = _snapshot_of(task)
        assert snap["agent_id"] == "codex:triage"
        assert snap["engine"] == "codex"
        dec = _decision_of(task)
        assert dec["selected_agent_id"] == "codex:triage"
        # parity：只读不授权写 + 任务级 workspace
        assert task["writes_authorized"] is False
        assert task["workspace"] == WTS
    finally:
        await tm.close()


async def test_triage_engine_unmounted_folds_into_unavailable(store, tmp_dir):
    # #99 对位：引擎未挂载 → 接缝 EngineNotMountedError 折入
    # TriageUnavailable("task-create-failed: ...")，不裸穿——recovery 只捕获
    # TriageUnavailable，审计分流（triage-unavailable → 人兜底）不破
    tm = _CompletedTM(tmp_dir / "tasks_triage_fc.db")
    await tm.open()
    try:
        tri = EngineTriage(tm, submission=make_submission(
            tm, engine_probe=lambda n: False),
            engine="codex", timeout_s=5, poll_s=0.05)
        with pytest.raises(TriageUnavailable, match="task-create-failed"):
            await tri.classify(repo_id=REPO, gh_issue_number=2021,
                               entry_kind="task_failed", cause="unknown",
                               error_text="x", workspace=WTS)
        assert await tm.queued_count() == 0
    finally:
        await tm.close()


# ============================================================
# 重试 new-task 兜底
# ============================================================

async def test_retry_new_task_carries_snapshot_and_decision(store, tm):
    issue_id = await _make_ready_issue(store, gh_no=2030)
    sched = _sched(store, tm)
    r = await sched.dispatch(issue_id)
    dev = r["task_id"]
    assert await tm.transition_task(dev, "running")
    assert await tm.transition_task(dev, "failed", error="boom-87")
    out = await sched.retry_dev_task(issue_id)
    assert out["redispatched"] is True
    res = (await store.events("task_retry", issue_id))[0]["result"]
    new_id = res.split(";")[0].removeprefix("task_id=")
    assert new_id != dev, "无 thread 应回退新建任务"
    task = await tm.get_task(new_id)
    assert task["agent_id"] == "codex:captain"
    snap = _snapshot_of(task)
    assert snap["agent_id"] == "codex:captain"
    dec = _decision_of(task)
    assert dec["selected_agent_id"] == "codex:captain"
    assert task["writes_authorized"] is True
