"""工单 #89：blocked-issue 路由表 / 分支名 / 恢复幂等键契约测试。

覆盖（票面四条范围的回归钉桩）：
1. BlockedIssueRouter：前阻塞状态查询回退、解阻目标态规则、重派路由表
   五链 + 无链 note——只复用调度器既有链，fake scheduler 钉桩；
2. RecoveryOrchestrator 经 router= 命名接口注入（验收：恢复测试可注入
   假路由；原 unblock 私入参数已退役）；
3. 幂等键构造器与遗留键面解析器（持久化契约字节兼容 + 迁移回填语义）；
4. store 迁移：旧库 factory_event 补 episode_id / attempt_no 列并对历史
   恢复事件一次性回填（ADR-0009「列是事实」；dashboard 读列不解析键面）；
5. branch_names：issue 分支名构造 / 全匹配判定单一 owner。

测试使用 tests/tmp_workspace 下的真实 SQLite 库，避免 Windows pytest
临时目录 WinError 5 问题；不访问其他 worktree，不调用真实 GitHub。
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path
from types import SimpleNamespace

import aiosqlite
import pytest

from app.factory.branch_names import ISSUE_BRANCH_RE, is_issue_branch, issue_branch
from app.factory.recovery import RecoveryOrchestrator
from app.factory.routing import (
    BlockedIssueRouter,
    blocked_recovery_action,
    budget_exhausted_key,
    classify_root_cause,
    gateway_window_exhausted_key,
    parse_legacy_recovery_idem,
    recover_verify_key,
    recovery_attempt_key,
    root_cause_fatal_key,
    verify_failed_key,
    verify_release_key,
)
from app.factory.store import FactoryStore

BASE = Path(__file__).parent / "tmp_workspace" / "routing89"


# ============================================================
# 假件（纯内存钉桩：路由表只依赖 store.events 与调度器四方法）
# ============================================================

class FakeStore:
    """按 (kind → 事件列表) 回放的假 store（events 契约同 FactoryStore）。"""

    def __init__(self, by_kind: dict[str, list[dict]]) -> None:
        self._by_kind = by_kind

    async def events(self, kind: str, object_id: str) -> list[dict]:
        return list(self._by_kind.get(kind, []))


class FakeScheduler:
    """调度器假件：记录调用并返回预设结果（路由表五链钉桩）。"""

    def __init__(self, *, last_task: dict | None = None) -> None:
        self.last_task = last_task
        self.calls: list[tuple[str, str]] = []

    async def last_dev_task(self, issue_id: str) -> dict | None:
        self.calls.append(("last_dev_task", issue_id))
        return self.last_task

    async def dispatch(self, issue_id: str) -> dict:
        self.calls.append(("dispatch", issue_id))
        return {"dispatched": True}

    async def retry_dev_task(self, issue_id: str) -> dict:
        self.calls.append(("retry_dev_task", issue_id))
        return {"redispatched": True, "result": "retry-1"}

    async def redispatch_review(self, issue_id: str) -> dict:
        self.calls.append(("redispatch_review", issue_id))
        return {"result": "review-redispatched"}

    async def redispatch_stale_reviews(self) -> list[dict]:
        self.calls.append(("redispatch_stale_reviews", ""))
        return [{"issue_id": "I-other", "redispatched": True},
                {"issue_id": "I-1", "redispatched": True}]


def _blocked_events(*from_states: str) -> FakeStore:
    """构造 to_state==BLOCKED 的 issue 事件流（event_id 递增）。"""
    evs = [{"event_id": i + 1, "from_state": fs, "to_state": "BLOCKED"}
           for i, fs in enumerate(from_states)]
    return FakeStore({"issue": evs, "human_transition": []})


# ============================================================
# BlockedIssueRouter：前阻塞状态查询
# ============================================================

async def test_pre_blocked_state_last_blocked_wins() -> None:
    store = _blocked_events("DEVELOPING", "PR_OPEN", "REVIEWING")
    router = BlockedIssueRouter(store, FakeScheduler())
    assert await router.pre_blocked_state("I-1") == "REVIEWING"


async def test_pre_blocked_state_no_history_falls_back_ready() -> None:
    router = BlockedIssueRouter(FakeStore({}), FakeScheduler())
    assert await router.pre_blocked_state("I-1") == "READY"


async def test_pre_blocked_state_unknown_from_state_falls_back_ready() -> None:
    # 表外状态（历史脏数据）→ READY 重排队，绝不猜现场态
    store = _blocked_events("TELEPORTED")
    router = BlockedIssueRouter(store, FakeScheduler())
    assert await router.pre_blocked_state("I-1") == "READY"


async def test_pre_blocked_state_reads_human_transition_history() -> None:
    # 人工通道写入的 BLOCKED 史同样参与回放
    store = FakeStore({
        "issue": [],
        "human_transition": [
            {"event_id": 3, "from_state": "WAITING_CI",
             "to_state": "BLOCKED"},
        ],
    })
    router = BlockedIssueRouter(store, FakeScheduler())
    assert await router.pre_blocked_state("I-1") == "WAITING_CI"


# ============================================================
# BlockedIssueRouter：解阻目标态（dev 前态无任务史 → READY）
# ============================================================

async def test_unblock_target_dev_prestate_without_task_history() -> None:
    router = BlockedIssueRouter(FakeStore({}), FakeScheduler())
    target = await router.unblock_target("I-1", "DEVELOPING",
                                         redispatch=True)
    assert target == "READY"


async def test_unblock_target_dev_prestate_with_task_history() -> None:
    router = BlockedIssueRouter(
        FakeStore({}), FakeScheduler(last_task={"task_id": "T-1"}))
    target = await router.unblock_target("I-1", "NEEDS_FIX",
                                         redispatch=True)
    assert target == "NEEDS_FIX"


async def test_unblock_target_without_redispatch_keeps_pre() -> None:
    # 仅解除不派发：恒回前态（即使 dev 前态无任务史）
    router = BlockedIssueRouter(FakeStore({}), FakeScheduler())
    assert await router.unblock_target("I-1", "DEVELOPING",
                                       redispatch=False) == "DEVELOPING"


# ============================================================
# BlockedIssueRouter：重派路由表（五链 + 无链 note）
# ============================================================

async def test_route_dev_prestate_with_task_uses_retry_chain() -> None:
    sched = FakeScheduler(last_task={"task_id": "T-1"})
    router = BlockedIssueRouter(FakeStore({}), sched)
    out = await router.route_redispatch("I-1", "DEVELOPING", "DEVELOPING")
    assert out == {"dispatched": True, "chain": "dev-retry",
                   "result": {"redispatched": True, "result": "retry-1"}}
    assert ("retry_dev_task", "I-1") in sched.calls


async def test_route_dev_prestate_without_task_uses_dispatch() -> None:
    sched = FakeScheduler()
    router = BlockedIssueRouter(FakeStore({}), sched)
    out = await router.route_redispatch("I-1", "CLAIMED", "READY")
    assert out["chain"] == "dispatch" and out["dispatched"] is True
    assert ("dispatch", "I-1") in sched.calls


async def test_route_ready_target_uses_dispatch() -> None:
    sched = FakeScheduler()
    router = BlockedIssueRouter(FakeStore({}), sched)
    out = await router.route_redispatch("I-1", "PLANNING", "READY")
    assert out["chain"] == "dispatch"
    assert ("dispatch", "I-1") in sched.calls


async def test_route_review_prestate_uses_review_chain() -> None:
    sched = FakeScheduler()
    router = BlockedIssueRouter(FakeStore({}), sched)
    out = await router.route_redispatch("I-1", "PR_OPEN", "PR_OPEN")
    assert out == {"dispatched": True, "chain": "review-redispatch",
                   "result": {"result": "review-redispatched"}}


async def test_route_finish_reentered_counts_as_dispatched() -> None:
    # #55：PR_OPEN 无 pr_open 事件时重入收尾链，同属已派发
    class Sched(FakeScheduler):
        async def redispatch_review(self, issue_id: str) -> dict:
            self.calls.append(("redispatch_review", issue_id))
            return {"result": "finish-reentered"}

    sched = Sched()
    router = BlockedIssueRouter(FakeStore({}), sched)
    out = await router.route_redispatch("I-1", "REVIEWING", "REVIEWING")
    assert out["dispatched"] is True


async def test_route_waiting_ci_filters_own_issue() -> None:
    sched = FakeScheduler()
    router = BlockedIssueRouter(FakeStore({}), sched)
    out = await router.route_redispatch("I-1", "WAITING_CI", "WAITING_CI")
    assert out["chain"] == "ci-redispatch" and out["dispatched"] is True
    assert out["result"] == {"issue_id": "I-1", "redispatched": True}


async def test_route_without_existing_chain_notes_only() -> None:
    sched = FakeScheduler()
    router = BlockedIssueRouter(FakeStore({}), sched)
    out = await router.route_redispatch("I-1", "PAUSED", "PAUSED")
    assert out["dispatched"] is False and out["chain"] is None
    assert "PAUSED" in out["note"]
    # 无链前态绝不触碰任何派发方法
    assert not [c for c in sched.calls
                if c[0] in ("dispatch", "retry_dev_task",
                            "redispatch_review", "redispatch_stale_reviews")]


# ============================================================
# RecoveryOrchestrator：router 命名接口注入（验收：可注入假路由）
# ============================================================

class FakeRouter:
    """假路由：记录编排器的消费调用（证明只经命名接口，无私入）。"""

    def __init__(self, pre: str = "DEVELOPING") -> None:
        self.pre = pre
        self.calls: list[tuple[str, object]] = []

    async def pre_blocked_state(self, issue_id: str) -> str:
        self.calls.append(("pre_blocked_state", issue_id))
        return self.pre

    async def route_redispatch(self, issue_id: str, pre: str,
                               target: str) -> dict:
        self.calls.append(("route_redispatch", (issue_id, pre, target)))
        return {"dispatched": True, "chain": "dispatch", "result": {}}


def _orch_with_router(router) -> RecoveryOrchestrator:
    return RecoveryOrchestrator(SimpleNamespace(), SimpleNamespace(),
                                router=router)


async def test_orchestrator_redispatch_uses_injected_router() -> None:
    fake = FakeRouter(pre="PR_OPEN")
    orch = _orch_with_router(fake)
    out = await orch._redispatch("I-1")
    assert out["chain"] == "dispatch"
    assert fake.calls == [("pre_blocked_state", "I-1"),
                          ("route_redispatch", ("I-1", "PR_OPEN",
                                                "PR_OPEN"))]


async def test_orchestrator_rejects_unblock_kwarg() -> None:
    # 原 unblock= 私入参数已退役：误用必须立即 TypeError（防回潮）
    with pytest.raises(TypeError):
        RecoveryOrchestrator(SimpleNamespace(), SimpleNamespace(),
                             unblock=object())


def test_orchestrator_default_router_built_from_deps() -> None:
    # 缺省注入：内部构建 BlockedIssueRouter(store, scheduler)
    orch = RecoveryOrchestrator(SimpleNamespace(), SimpleNamespace())
    assert isinstance(orch._router, BlockedIssueRouter)


# ============================================================
# 幂等键构造器（持久化契约：字节兼容既有格式）
# ============================================================

def test_idempotency_key_builders_format_pinned() -> None:
    # 格式钉桩：历史台账可读 + unique index 去重语义不变（#89 只迁 owner）
    assert recovery_attempt_key("I-1", 7, 2) == "recovery-attempt:I-1:ev7:n2"
    assert root_cause_fatal_key("I-1", 7) == "root-cause-fatal:I-1:ev7"
    assert (gateway_window_exhausted_key("I-1", 7)
            == "gateway-window-exhausted:I-1:ev7")
    assert budget_exhausted_key("I-1", 7) == "budget-exhausted:I-1:ev7"
    assert recover_verify_key("I-1", 7, "T-1") == "recover-verify:I-1:ev7:tT-1"
    assert recover_verify_key("I-1", 7, None) == "recover-verify:I-1:ev7:tnone"
    assert verify_release_key("I-1", 7) == "verify-release:I-1:ev7"
    assert (verify_failed_key("I-1", 7, "checks-failed")
            == "verify-failed:I-1:ev7:checks-failed")


def test_legacy_idem_parser_semantics() -> None:
    # 与原 dashboard._EPISODE_RE / _ATTEMPT_N_RE 字节一致的解析语义：
    # :ev 段要求尾冒号（无尾冒号键历史上即 orphan），:n 段锚定行尾
    assert parse_legacy_recovery_idem("recovery-attempt:I:ev7:n2") == (7, 2)
    assert parse_legacy_recovery_idem("recover-verify:I:ev7:tT1") == (7, None)
    assert parse_legacy_recovery_idem("verify-failed:I:ev7:token:n9") == (7, 9)
    assert parse_legacy_recovery_idem("root-cause-fatal:I:ev7") == (None, None)
    assert parse_legacy_recovery_idem("orch-seed:I") == (None, None)
    assert parse_legacy_recovery_idem(None) == (None, None)
    assert parse_legacy_recovery_idem("") == (None, None)


# ============================================================
# 分类函数 owner 迁移（recovery / scheduler 旧 import 点仍解析）
# ============================================================

def test_classification_owners_reexported() -> None:
    # 旧 import 点（recovery.classify_root_cause / scheduler 内部消费）
    # 经 re-export 继续解析——迁移不改调用方形态
    from app.factory import recovery, scheduler
    assert recovery.classify_root_cause is classify_root_cause
    assert scheduler.blocked_recovery_action is blocked_recovery_action


def test_classify_root_cause_fail_closed_matrix() -> None:
    assert classify_root_cause(entry_kind="pr_identity_rejected",
                               error_text="stream disconnected",
                               gateway_up=True) == "fatal-security"
    assert classify_root_cause(entry_kind="task_retry_exhausted",
                               error_text=None,
                               gateway_up=False) == "retry-exhausted"
    assert classify_root_cause(entry_kind="task_failed",
                               error_text="stream disconnected",
                               gateway_up=True) == "transient-network"
    assert classify_root_cause(entry_kind="task_failed",
                               error_text="stream disconnected",
                               gateway_up=False) == "transient-gateway"
    assert classify_root_cause(entry_kind="restart_recovery_orphan",
                               error_text=None,
                               gateway_up=True) == "restart-orphan"
    assert classify_root_cause(entry_kind="task_failed", error_text=None,
                               gateway_up=True) == "unknown"


# ============================================================
# branch_names：issue 分支名单一 owner
# ============================================================

def test_issue_branch_constructs_pinned_format() -> None:
    assert issue_branch(42) == "factory/issue-42"


def test_issue_branch_predicate_fullmatch_only() -> None:
    assert is_issue_branch("factory/issue-42") is True
    # 前缀/后缀漂移、空值一律拒绝（rebase 推送门 / janitor 删除门 fail-closed）
    assert is_issue_branch("factory/issue-42-x") is False
    assert is_issue_branch("origin/factory/issue-42") is False
    assert is_issue_branch("factory/issue-") is False
    assert is_issue_branch(None) is False
    assert is_issue_branch("") is False


def test_issue_branch_regex_matches_predicate() -> None:
    assert ISSUE_BRANCH_RE.fullmatch(issue_branch(7)) is not None
    assert ISSUE_BRANCH_RE.fullmatch("factory/issue-7 ") is None


# ============================================================
# store 迁移：旧库补列 + 历史行一次性回填
# ============================================================

_LEGACY_EVENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS factory_event(
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    object_id TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT NOT NULL,
    result TEXT,
    retry_at TEXT,
    idem_key TEXT,
    ts TEXT NOT NULL,
    task_id TEXT,
    run_id TEXT,
    pr_number INTEGER,
    head_sha TEXT
);
"""


async def _seed_legacy_db(path: Path) -> None:
    """手工构造 #89 之前的旧库：factory_event 无类型化列 + 遗留幂等键行。"""
    async with aiosqlite.connect(path) as db:
        await db.executescript(_LEGACY_EVENT_SCHEMA)
        rows = [
            # (kind, object_id, idem_key) —— ts 由默认值占位
            ("recovery_attempt", "I-1", "recovery-attempt:I-1:ev7:n2"),
            ("machine_transition", "I-1", "recover-verify:I-1:ev7:tT1"),
            ("machine_release", "I-1", "verify-release:I-1:ev7"),
            # 无尾冒号键：历史上即 orphan（回填保持 NULL，呈现语义不变）
            ("machine_transition", "I-1", "root-cause-fatal:I-1:ev7"),
            # 非恢复泳道 kind：不回填
            ("task_retry", "I-1", "recovery-attempt:I-1:ev9:n1"),
            # 无键行：不动
            ("recovery_attempt", "I-2", None),
        ]
        await db.executemany(
            "INSERT INTO factory_event(kind, object_id, from_state, to_state,"
            " idem_key, ts) VALUES(?,?,?,?,?,?)",
            [(k, o, "BLOCKED", "BLOCKED", idem,
              "2026-12-28T00:00:00+00:00") for k, o, idem in rows])
        await db.commit()


async def test_migration_adds_columns_and_backfills_legacy_rows() -> None:
    os.makedirs(BASE, exist_ok=True)
    db_path = BASE / f"legacy-{uuid.uuid4().hex[:12]}.db"
    await _seed_legacy_db(db_path)
    store = FactoryStore(db_path)
    await store.init()
    try:
        rows = {r["idem_key"]: r for r in
                await store.list_events(limit=50)}
        # 遗留键行：episode/attempt 回填（解析语义与原 dashboard 正则一致）
        attempt = rows["recovery-attempt:I-1:ev7:n2"]
        assert attempt["episode_id"] == 7 and attempt["attempt_no"] == 2
        verify = rows["recover-verify:I-1:ev7:tT1"]
        assert verify["episode_id"] == 7 and verify["attempt_no"] is None
        # 无尾冒号键（verify-release / root-cause-fatal 族）：遗留正则
        # `:ev(\d+):` 要求尾冒号——历史上即 orphan 并入当前 episode，
        # 回填保持 NULL，呈现语义字节一致（routing.py docstring 同述）
        release = rows["verify-release:I-1:ev7"]
        assert release["episode_id"] is None and release["attempt_no"] is None
        fatal = rows["root-cause-fatal:I-1:ev7"]
        assert fatal["episode_id"] is None
        # 非恢复泳道 kind 不回填
        retry = rows["task_retry:I-1" ] if "task_retry:I-1" in rows else \
            next(r for r in rows.values() if r["kind"] == "task_retry")
        assert retry["episode_id"] is None
        # 无键行：不动
        orphan = next(r for r in rows.values()
                      if r["kind"] == "recovery_attempt"
                      and r["idem_key"] is None)
        assert orphan["episode_id"] is None
        # 回填幂等：再次 init 不重复、不报错
        await store._backfill_recovery_episode_columns()
        again = {r["idem_key"]: r for r in await store.list_events(limit=50)}
        assert again["recovery-attempt:I-1:ev7:n2"]["episode_id"] == 7
    finally:
        await store.close()
