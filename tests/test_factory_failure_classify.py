"""#19 失败三分类（瞬时/致命/未知）与 run 级有界重试——单测。

覆盖：
- classify_failure 全模式表（fatal / transient / unknown）与 fail-closed
  重叠规则（致命先判，重叠时致命胜）；None/空文本归 unknown；
- reconcile_action 映射（fatal→block，其余 retry）；
- 常量 DEFAULT_RETRY_CAP / DEFAULT_RETRY_BACKOFF_S；
- 调度器 _backoff_seconds 截断语义（默认/可配置/空序列）；
- on_task_failed 三分类路由：瞬时不消耗 issue 级 BLOCKED（保持 DEVELOPING，
  排程可取消）；致命/未知直接 BLOCKED + 事件 class 标记；
- 瞬时重试耗尽（retries >= cap）降级 BLOCKED + task_retry_exhausted 事件；
- 瞬时 backoff 到期触发 _retry_dev_task（task_retry 事件携带
  class/backoff 附加段，格式无粘连）；
- 孤儿核对通道：前置失败为 fatal 时 _reconcile_dev_task 直接 BLOCKED
  （task_reconcile_fatal）；transient 走既有 T15 重试/耗尽链。

纪律：禁用 tmp_path / tempfile.mkdtemp（本机 pytest 临时目录 WinError 5
中毒），os.makedirs 自建 tests/tmp_workspace/（gitignore）。
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any

import pytest

from app.factory.failure_classify import (
    DEFAULT_RETRY_BACKOFF_S,
    DEFAULT_RETRY_CAP,
    classify_failure,
    reconcile_action,
)
from app.factory.github import GhResult, GitHubGateway
from app.factory.scheduler import FactoryScheduler
from app.factory.store import FactoryStore
from app.factory.worktrees import GitResult, WorktreeManager
from app.task_manager import TaskManager
from tests.factory_seam import make_submission

REPO = "newkicar/local-dots-factory-test"
CLONE = r"C:\clones\test"
WTS = r"C:\clones\test\wts"


# ============================================================
# Fakes（最小形态：on_task_failed 路由链不调用网关/git 写面）
# ============================================================


class FakeGh:
    """记录 argv；全部成功（分类路由不需要网关结果）。"""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def run(self, args: list[str], *, timeout: float = 60.0) -> GhResult:
        self.calls.append(tuple(args))
        return GhResult(True, 0, "", "")


class FakeGit:
    """队列式 git runner；默认成功（快照三节全成功 → snapshot=ok）。"""

    def __init__(self, queues: dict[str, list] | None = None) -> None:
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
    base = Path(__file__).resolve().parent / "tmp_workspace" / "failure_classify"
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


def _scheduler(store, tm: TaskManager, **kw) -> FactoryScheduler:
    return FactoryScheduler(
        store,
        GitHubGateway(runner=FakeGh()),
        WorktreeManager(store, FakeGit()),
        tm,
        git_runner=FakeGit(),
        submission=make_submission(tm),
        **kw,
    )


async def _make_developing_issue(store: FactoryStore, gh_no: int = 1) -> str:
    """登记项目 + issue，沿合法链推进到 DEVELOPING；返回 issue_id。"""
    await store.upsert_project(REPO, name="test-repo", default_branch="main",
                               local_clone_path=CLONE, worktree_root=WTS,
                               base_ref="main")
    await store.set_feature_flags(REPO, enabled=True, issue_discovery=False)
    issue = await store.register_issue(REPO, None, gh_no)
    i = issue["issue_id"]
    for state in ("READY", "CLAIMED", "DEVELOPING"):
        await store.transition_issue(i, state)
    return i


async def _seed_failed_dev_task(store: FactoryStore, tm: TaskManager,
                                issue_id: str, error: str) -> str:
    """造一个 failed 的开发任务 + task_created 流水；返回 task_id。"""
    task = await tm.create_task(instruction="dev", engine="codex",
                                 writes_authorized=True, agent_id="captain")
    task_id = task["task_id"]
    assert await tm.transition_task(task_id, "running")
    assert await tm.transition_task(task_id, "failed", error=error)
    # #76：类型化列与生产 producer 同形（_last_dev_task 已切 facts_for）
    await store.append_event(
        "task_created", issue_id, "DEVELOPING", "DEVELOPING",
        idem_key=f"task-created-seed:{issue_id}",
        result=(f"task_id={task_id};run_id={task['runs'][0]['run_id']};"
                f"branch=factory/issue-1;worktree=issue-1"),
        task_id=task_id, run_id=task["runs"][0]["run_id"])
    return task_id


# ============================================================
# 1. classify_failure 全模式表
# ============================================================


class TestClassifyFatal:
    @pytest.mark.parametrize("text", [
        "apply_patch failed: tool error",
        "apply_patch incompatible payload (drift)",
        "INCOMPATIBLE PAYLOAD detected",
        "tool schema validation error: unknown field",
        "schema mismatch in tool arguments",
        "schema error on apply_patch",
        "schema invalid: missing required key",
        "Invalid schema: bad json",
        "unknown tool: rm_rf",
        "unknown argument: --verbose",
        "CI failed: 2 tests red",
        "ci failure on main",
        "checks failed: lint",
        "checks failure: build",
        "merge conflict in app/main.py",
        "Merge Conflict while rebasing",
    ])
    def test_fatal_patterns(self, text: str) -> None:
        assert classify_failure(text) == "fatal"


class TestClassifyTransient:
    @pytest.mark.parametrize("text", [
        "stream disconnected during run",
        "stream closed unexpectedly",
        "stream interrupted",
        "stream lost mid-response",
        "stream dropped",
        "stream error 1006",
        "connection closed by peer",
        "connection reset by peer",
        "connection refused",
        "connection aborted",
        "connection lost",
        "connection dropped",
        "socket hang detected",
        "socket close",
        "socket error",
        "reconnect attempt failed",
        "gateway error 502",
        "gateway timeout",
        "gateway unavailable",
        "gateway refused",
        "bad gateway from upstream",
        "service unavailable",
        "status code 502",
        "status code 503",
        "status code 504",
        "mcp tool server unavailable",
        "mcp call failed: timeout",
        "mcp request failure",
        "temporary network failure",
        "temporarily unavailable",
    ])
    def test_transient_patterns(self, text: str) -> None:
        assert classify_failure(text) == "transient"


class TestClassifyFailClosed:
    """致命与瞬时模式重叠时致命胜（fail-closed）。"""

    @pytest.mark.parametrize("text", [
        "apply_patch failed: connection closed",
        "CI failed: gateway timeout on upload",
        "merge conflict after stream disconnected",
        "unknown tool: reconnect_helper",
    ])
    def test_overlap_fatal_wins(self, text: str) -> None:
        assert classify_failure(text) == "fatal"


class TestClassifyUnknown:
    @pytest.mark.parametrize("text", [
        None,
        "",
        "AssertionError: 1 == 2",
        "task crashed with segfault",
        "no matching rule at all",
    ])
    def test_none_empty_and_unmatched(self, text: Any) -> None:
        assert classify_failure(text) == "unknown"


class TestReconcileAction:
    def test_fatal_blocks(self) -> None:
        assert reconcile_action("fatal") == "block"

    @pytest.mark.parametrize("cls", ("transient", "unknown"))
    def test_non_fatal_retries(self, cls: str) -> None:
        """unknown 维持 T15 遗留行为：reconcile 通道仍可重试。"""
        assert reconcile_action(cls) == "retry"


class TestConstants:
    def test_defaults(self) -> None:
        assert DEFAULT_RETRY_CAP == 3
        assert DEFAULT_RETRY_BACKOFF_S == (30, 120, 600)


# ============================================================
# 2. _backoff_seconds 截断语义
# ============================================================


class TestBackoffSeconds:
    async def test_default_sequence_truncates(self, store, tm) -> None:
        sched = _scheduler(store, tm)
        assert [sched._backoff_seconds(n) for n in (1, 2, 3, 9)] == [
            30, 120, 600, 600]

    async def test_custom_sequence_truncates(self, store, tm) -> None:
        sched = _scheduler(store, tm, retry_backoff_s=(5, 10))
        assert [sched._backoff_seconds(n) for n in (1, 2, 99)] == [5, 10, 10]

    async def test_empty_sequence_zero(self, store, tm) -> None:
        sched = _scheduler(store, tm, retry_backoff_s=())
        assert sched._backoff_seconds(4) == 0

    async def test_retry_cap_override(self, store, tm) -> None:
        assert _scheduler(store, tm)._retry_cap == DEFAULT_RETRY_CAP
        assert _scheduler(store, tm, retry_cap=5)._retry_cap == 5


# ============================================================
# 3. on_task_failed 三分类路由
# ============================================================


class TestOnTaskFailedRouting:
    async def test_transient_keeps_developing_and_schedules(
            self, store, tm) -> None:
        """瞬时失败不消耗 issue 级 BLOCKED：保持 DEVELOPING + 排程事件。"""
        i = await _make_developing_issue(store, gh_no=1)
        # backoff 取 300s 保证计时器处于"已排程未触发"态；cancel 后无挂起任务
        sched = _scheduler(store, tm, retry_backoff_s=(300,))

        await sched.on_task_failed(i, "T-x", "gateway timeout")
        assert (await store.get_issue(i))["state"] == "DEVELOPING"
        failed = await store.events("task_failed", i)
        assert len(failed) == 1
        assert "class=transient" in failed[0]["result"]
        sched_evts = await store.events("task_retry_scheduled", i)
        assert len(sched_evts) == 1
        assert "class=transient" in sched_evts[0]["result"]
        assert "retry=1" in sched_evts[0]["result"]

        # 收尾：取消未触发计时器（不遗留挂起任务）
        assert await sched.cancel_pending_retries() == 1
        assert await sched.cancel_pending_retries() == 0
        assert (await store.get_issue(i))["state"] == "DEVELOPING"

    async def test_fatal_blocks_with_class_tag(self, store, tm) -> None:
        i = await _make_developing_issue(store, gh_no=2)
        sched = _scheduler(store, tm)

        await sched.on_task_failed(i, "T-y", "apply_patch: schema validation error")
        assert (await store.get_issue(i))["state"] == "BLOCKED"
        evts = await store.events("task_failed", i)
        assert len(evts) == 1
        assert evts[0]["result"].startswith("class=fatal;")
        assert "schema validation error" in evts[0]["result"]

    async def test_unknown_blocks_with_class_tag(self, store, tm) -> None:
        i = await _make_developing_issue(store, gh_no=3)
        sched = _scheduler(store, tm)

        await sched.on_task_failed(i, "T-z", "weird assertion mismatch")
        assert (await store.get_issue(i))["state"] == "BLOCKED"
        evts = await store.events("task_failed", i)
        assert evts[0]["result"].startswith("class=unknown;")

    async def test_non_developing_issue_noop(self, store, tm) -> None:
        i = await _make_developing_issue(store, gh_no=4)
        await store.transition_issue(i, "BLOCKED")
        sched = _scheduler(store, tm)

        await sched.on_task_failed(i, "T-w", "gateway timeout")
        assert await store.events("task_failed", i) == []
        assert await sched.cancel_pending_retries() == 0


# ============================================================
# 4. 瞬时重试耗尽 → BLOCKED（retry-exhausted）
# ============================================================


class TestRetryExhausted:
    async def test_exhausted_blocks(self, store, tm) -> None:
        """retries >= cap：降级 BLOCKED + task_retry_exhausted 事件。"""
        i = await _make_developing_issue(store, gh_no=5)
        sched = _scheduler(store, tm)  # 默认 cap = 3
        for n in (1, 2, 3):
            await store.append_event(
                "task_retry", i, "DEVELOPING", "DEVELOPING",
                idem_key=f"task-retry:{i}:{n}",
                result=f"retry={n};seeded")

        await sched.on_task_failed(i, "T-e", "connection reset")
        assert (await store.get_issue(i))["state"] == "BLOCKED"
        exh = await store.events("task_retry_exhausted", i)
        assert len(exh) == 1
        assert "3" in exh[0]["result"]  # 耗尽次数入事件（监控可见）
        assert await sched.cancel_pending_retries() == 0


# ============================================================
# 5. backoff 到期触发 _retry_dev_task（瞬时自动重试）
# ============================================================


class TestTransientRetryFires:
    async def test_timer_fires_retry_with_class_tag(self, store, tm) -> None:
        """backoff 到期 → 同任务链自动重试；task_retry 事件附加段无粘连。"""
        i = await _make_developing_issue(store, gh_no=6)
        task_id = await _seed_failed_dev_task(store, tm, i, "gateway timeout")
        sched = _scheduler(store, tm, retry_backoff_s=(0,))

        await sched.on_task_failed(i, task_id, "gateway timeout")
        assert (await store.get_issue(i))["state"] == "DEVELOPING"
        rec = sched._pending_retries[i]
        assert rec["retry_no"] == 1
        await rec["timer"]  # backoff=0：等到期触发完成

        assert i not in sched._pending_retries
        assert (await store.get_issue(i))["state"] == "DEVELOPING"
        retry_evts = await store.events("task_retry", i)
        assert len(retry_evts) == 1
        result = retry_evts[0]["result"]
        assert ";class=transient" in result  # 前段以分号收尾，无粘连
        assert result.endswith("class=transient;backoff=0s")
        assert f"task-retry:{i}:1" == retry_evts[0]["idem_key"]

        # 新任务创建（resume 不可用 → new-task 链）并登记 task→issue 映射
        new_task_id = retry_evts[0]["result"].split("task_id=")[1].split(";")[0]
        new_task = await tm.get_task(new_task_id)
        assert new_task is not None
        assert new_task["status"] == "queued"
        effects = [e for e in new_task["runs"][-1].get("side_effects") or []
                   if e.get("kind") == "retry_snapshot"]
        assert effects and effects[0]["path"] == "new-task"


# ============================================================
# 6. 孤儿核对通道：前置失败 fatal 直接 BLOCKED
# ============================================================


class TestReconcileFatal:
    async def test_fatal_prev_failure_blocks_on_reconcile(self, store, tm) -> None:
        i = await _make_developing_issue(store, gh_no=7)
        await _seed_failed_dev_task(
            store, tm, i, "apply_patch incompatible payload")
        sched = _scheduler(store, tm)

        out = await sched._reconcile_dev_task(await store.get_issue(i))
        assert out == "blocked"
        assert (await store.get_issue(i))["state"] == "BLOCKED"
        evts = await store.events("task_reconcile_fatal", i)
        assert len(evts) == 1
        assert "class=fatal" in evts[0]["result"]

    async def test_transient_prev_failure_walks_legacy_chain(
            self, store, tm) -> None:
        """transient 前置失败走既有 T15 链：重试耗尽 → task_retry_exhausted。"""
        i = await _make_developing_issue(store, gh_no=8)
        await _seed_failed_dev_task(store, tm, i, "gateway timeout")
        for n in (1, 2, 3):  # 耗尽既有 T15 上限（_MAX_DEV_RETRIES=3）
            await store.append_event(
                "task_retry", i, "DEVELOPING", "DEVELOPING",
                idem_key=f"task-retry:{i}:{n}", result=f"retry={n};seeded")
        sched = _scheduler(store, tm)

        out = await sched._reconcile_dev_task(await store.get_issue(i))
        assert out == "blocked"
        assert (await store.get_issue(i))["state"] == "BLOCKED"
        assert len(await store.events("task_retry_exhausted", i)) == 1
        assert await store.events("task_reconcile_fatal", i) == []

    async def test_missing_task_blocks(self, store, tm) -> None:
        i = await _make_developing_issue(store, gh_no=9)
        sched = _scheduler(store, tm)
        out = await sched._reconcile_dev_task(await store.get_issue(i))
        assert out == "blocked"
        assert len(await store.events("task_missing", i)) == 1
