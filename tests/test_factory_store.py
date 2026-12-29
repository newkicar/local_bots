"""工单 05 Factory Store 测试：7 表状态层 + 租约 + 幂等 + issue 状态机 + 功能开关。

接缝：FactoryStore 公共 async API（TDD 预约定接缝，不测内部实现）。
按项目约定禁用 tmp_path / tempfile.mkdtemp（WinError 5 中毒），
使用 tests/tmp_workspace/factory_store/ 下真实 SQLite 库（gitignore）。
全部测试共享同一 factory.db，必须串行执行（不支持 pytest-xdist 并行）。
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from app.factory.store import (
    ConcurrentModificationError,
    FactoryStore,
    IllegalTransition,
)

REPO = "newkicar/local-dots-factory-test"
BASE = Path(__file__).parent / "tmp_workspace" / "factory_store"

LEGAL_FULL_PATH = [
    "READY", "CLAIMED", "DEVELOPING", "PR_OPEN", "REVIEWING", "WAITING_CI",
    "MERGE_READY", "MERGING", "VERIFYING_BASE", "DONE", "CLEANUP_ELIGIBLE", "CLEANED",
]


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


async def _project(s: FactoryStore) -> dict:
    return await s.upsert_project(
        repo_id=REPO, name="factory-test", default_branch="master",
        local_clone_path="D:/clone", worktree_root="D:/wt", base_ref="master",
    )


async def _new_issue(s: FactoryStore, gh: int = 42) -> dict:
    await _project(s)
    req = await s.create_request(REPO, "batch", spec_ref="spec.md", idem_key=f"req:{gh}")
    return await s.register_issue(REPO, req["request_id"], gh, idem_key=f"issue:{gh}")


# 1. 建库 / 迁移幂等

async def test_init_idempotent(store):
    await store.init()
    await store.init()
    names = await store.table_names()
    for t in ("factory_project", "factory_request", "factory_issue",
              "factory_worktree", "factory_merge", "factory_event", "factory_lease"):
        assert t in names


# 2. 项目与功能开关（默认关闭）

async def test_project_upsert_idempotent_and_flags_off_by_default(store):
    p1 = await _project(store)
    p2 = await _project(store)
    assert p1["repo_id"] == p2["repo_id"]
    rows = await store.list_projects()
    assert [r["repo_id"] for r in rows] == [REPO]
    assert await store.is_factory_enabled(REPO) is False
    assert await store.is_factory_enabled("other/repo") is False


async def test_set_feature_flags(store):
    await _project(store)
    await store.set_feature_flags(REPO, enabled=True)
    assert await store.is_factory_enabled(REPO) is True
    flags = await store.get_feature_flags(REPO)
    assert flags["enabled"] is True
    assert flags["auto_merge"] is False


# 3. 请求 / issue 幂等去重

async def test_create_request_idempotent_by_key(store):
    await _project(store)
    r1 = await store.create_request(REPO, "batch", idem_key="req:1")
    r2 = await store.create_request(REPO, "batch", idem_key="req:1")
    assert r1["request_id"] == r2["request_id"]


async def test_register_issue_dedup_by_repo_and_number(store):
    i1 = await _new_issue(store, gh=42)
    i2 = await _new_issue(store, gh=42)
    assert i1["issue_id"] == i2["issue_id"]
    assert (await store.get_issue(i1["issue_id"]))["gh_issue_number"] == 42


# 4. issue 状态机

async def test_issue_legal_full_path_with_event_log(store):
    i = await _new_issue(store)
    for st in LEGAL_FULL_PATH:
        row = await store.transition_issue(i["issue_id"], st, idem_key=f"t:{st}")
        assert row["state"] == st
    ev = await store.events("issue", i["issue_id"])
    pairs = [(e["from_state"], e["to_state"]) for e in ev]
    expect_from = [None, "PLANNING"] + LEGAL_FULL_PATH[:-1]
    expect_to = ["PLANNING"] + LEGAL_FULL_PATH
    assert pairs == list(zip(expect_from, expect_to))


async def test_issue_illegal_transitions_raise(store):
    i = await _new_issue(store)
    await store.transition_issue(i["issue_id"], "READY", idem_key="x1")
    with pytest.raises(IllegalTransition):
        await store.transition_issue(i["issue_id"], "DONE", idem_key="x2")
    with pytest.raises(IllegalTransition):
        await store.transition_issue(i["issue_id"], "PLANNING", idem_key="x3")


async def test_blocked_reachable_from_nonterminal_and_terminal(store):
    i = await _new_issue(store)
    await store.transition_issue(i["issue_id"], "BLOCKED", idem_key="b1")
    assert (await store.get_issue(i["issue_id"]))["state"] == "BLOCKED"
    with pytest.raises(IllegalTransition):
        await store.transition_issue(i["issue_id"], "READY", idem_key="b2")


async def test_integration_failed_is_terminal(store):
    i = await _new_issue(store)
    for st in ("READY", "CLAIMED", "DEVELOPING", "PR_OPEN", "WAITING_CI",
               "MERGE_READY", "MERGING", "VERIFYING_BASE"):
        await store.transition_issue(i["issue_id"], st, idem_key=f"f:{st}")
    await store.transition_issue(i["issue_id"], "INTEGRATION_FAILED", idem_key="f:if")
    with pytest.raises(IllegalTransition):
        await store.transition_issue(i["issue_id"], "DONE", idem_key="f:done")


async def test_pause_preserves_scene_and_resumes(store):
    i = await _new_issue(store)
    for st in ("READY", "CLAIMED", "DEVELOPING"):
        await store.transition_issue(i["issue_id"], st, idem_key=f"p:{st}")
    await store.transition_issue(i["issue_id"], "PAUSED", idem_key="p:pause")
    assert (await store.get_issue(i["issue_id"]))["prior_state"] == "DEVELOPING"
    await store.transition_issue(i["issue_id"], "DEVELOPING", idem_key="p:resume")
    assert (await store.get_issue(i["issue_id"]))["state"] == "DEVELOPING"
    await store.transition_issue(i["issue_id"], "PAUSED", idem_key="p:pause2")
    with pytest.raises(IllegalTransition):
        await store.transition_issue(i["issue_id"], "DONE", idem_key="p:bad")


# 5. 迁移幂等键去重（事件流水不产生重复行）

async def test_transition_same_idem_key_no_duplicate_event(store):
    i = await _new_issue(store)
    await store.transition_issue(i["issue_id"], "READY", idem_key="c1")
    row1 = await store.transition_issue(i["issue_id"], "CLAIMED", idem_key="c2")
    row2 = await store.transition_issue(i["issue_id"], "CLAIMED", idem_key="c2")
    assert row1["state"] == row2["state"] == "CLAIMED"
    ev = await store.events("issue", i["issue_id"])
    assert sum(1 for e in ev if e["idem_key"] == "c2") == 1


# 6. 租约（lease）

async def test_lease_only_holder_can_release(store):
    assert await store.acquire_lease("worktree:D:/wt/1", "run-a", 60) is True
    assert await store.acquire_lease("worktree:D:/wt/1", "run-b", 60) is False
    assert await store.release_lease("worktree:D:/wt/1", "run-b") is False
    assert await store.acquire_lease("worktree:D:/wt/1", "run-b", 60) is False
    assert await store.release_lease("worktree:D:/wt/1", "run-a") is True
    assert await store.acquire_lease("worktree:D:/wt/1", "run-b", 60) is True
    assert await store.lease_holder("worktree:D:/wt/1") == "run-b"


async def test_lease_timeout_stealable(store):
    assert await store.acquire_lease("merge:repo:master", "a", 0.02) is True
    await asyncio.sleep(0.06)
    assert await store.acquire_lease("merge:repo:master", "b", 60) is True
    assert await store.lease_holder("merge:repo:master") == "b"


async def test_lease_reacquire_same_holder_extends(store):
    assert await store.acquire_lease("worktree:X", "a", 0.02) is True
    await asyncio.sleep(0.06)
    assert await store.acquire_lease("worktree:X", "a", 3600) is True
    assert await store.acquire_lease("worktree:X", "b", 3600) is False


# 7. worktree / 合并台账

async def test_record_worktree_dedup_and_state_event(store):
    i = await _new_issue(store)
    w1 = await store.record_worktree(i["issue_id"], "D:/wt/i42", "factory/batch/42", idem_key="w:42")
    w2 = await store.record_worktree(i["issue_id"], "D:/wt/i42", "factory/batch/42", idem_key="w:42")
    assert w1["worktree_id"] == w2["worktree_id"]
    await store.set_worktree_state(i["issue_id"], "D:/wt/i42", "active", idem_key="ws:42")
    ev = await store.events("worktree", w1["worktree_id"])
    assert [e["to_state"] for e in ev] == ["created", "active"]


async def test_record_merge_dedup_and_state_event(store):
    await _project(store)
    m1 = await store.record_merge(REPO, "master", 3, "abc123", idem_key="m:3")
    m2 = await store.record_merge(REPO, "master", 3, "abc123", idem_key="m:3")
    assert m1["merge_id"] == m2["merge_id"]
    await store.set_merge_state(m1["merge_id"], "MERGED", idem_key="ms:3")
    ev = await store.events("merge", m1["merge_id"])
    assert ev and ev[-1]["to_state"] == "MERGED"


# 8. 事件流水（可回放 / 可审计）

async def test_event_append_idempotent_and_ordered(store):
    assert await store.append_event("issue", "i-x", "A", "B", idem_key="e1") is True
    assert await store.append_event("issue", "i-x", "A", "B", idem_key="e1") is False
    ev = await store.events("issue", "i-x")
    assert len(ev) == 1
    assert ev[0]["from_state"] == "A" and ev[0]["to_state"] == "B"
    assert ev[0]["ts"]


# 9. 原子迁移（CAS）与事件 result/retry 字段

async def test_transition_issue_atomic_under_concurrent_writers(store):
    i = await _new_issue(store)
    s2 = FactoryStore(BASE / "factory.db")
    await s2.init()
    results: list[tuple[str, str, str | None]] = []

    async def go(target: str, s: FactoryStore) -> None:
        try:
            row = await s.transition_issue(
                i["issue_id"], target, idem_key=f"cc:{target}")
            results.append(("ok", target, row["state"]))
        except (IllegalTransition, ConcurrentModificationError):
            results.append(("fail", target, None))

    await asyncio.gather(go("BLOCKED", store), go("PAUSED", s2))
    await s2.close()
    ok = [r for r in results if r[0] == "ok"]
    assert len(ok) == 1, results
    assert (await store.get_issue(i["issue_id"]))["state"] == ok[0][2]
    ev = [e for e in await store.events("issue", i["issue_id"])
          if e["from_state"] == "PLANNING"]
    assert len(ev) == 1


async def test_event_carry_result_and_retry_fields(store):
    assert await store.append_event(
        "request", "i-y", None, "created", idem_key="e:rr",
        result="ok", retry_at="2026-12-15T00:00:00+00:00") is True
    ev = await store.events("request", "i-y")
    assert ev[0]["result"] == "ok"
    assert ev[0]["retry_at"] == "2026-12-15T00:00:00+00:00"

# T10 回归：state-only 查询（repo_id=None）必须生成合法 SQL（WHERE 不能缺）
async def test_list_issues_state_only_filter(store):
    await _new_issue(store, 42)
    i43 = await _new_issue(store, 43)
    await store.transition_issue(i43["issue_id"], "READY")
    planning = await store.list_issues(state="PLANNING")
    ready = await store.list_issues(state="READY")
    assert [i["gh_issue_number"] for i in planning] == [42]
    assert [i["gh_issue_number"] for i in ready] == [43]


# T17 run-3：人工决策通道（审计留痕，绕过机器状态机）


async def _advance_to_blocked(s: FactoryStore, issue_id: str) -> None:
    for state in ("READY", "CLAIMED", "DEVELOPING", "PR_OPEN",
                  "REVIEWING", "WAITING_CI", "MERGE_READY", "MERGING",
                  "BLOCKED"):
        await s.transition_issue(issue_id, state)


async def test_human_transition_blocked_to_verifying_base(store):
    i = await _new_issue(store, gh=401)
    await _advance_to_blocked(store, i["issue_id"])
    row = await store.human_transition(
        i["issue_id"], "VERIFYING_BASE",
        actor="test-operator", reason="post-merge reread confirms merge",
        idem_key="ht:401")
    assert row["state"] == "VERIFYING_BASE"
    evs = await store.events("human_transition", i["issue_id"])
    assert len(evs) == 1
    assert evs[0]["from_state"] == "BLOCKED"
    assert evs[0]["to_state"] == "VERIFYING_BASE"
    assert "actor=test-operator" in evs[0]["result"]
    assert "reason=" in evs[0]["result"]


async def test_human_transition_unknown_state_rejected(store):
    i = await _new_issue(store, gh=402)
    with pytest.raises(ValueError):
        await store.human_transition(i["issue_id"], "NOPE",
                                     actor="a", reason="r")
    assert (await store.get_issue(i["issue_id"]))["state"] == "PLANNING"


async def test_human_transition_idempotent_replay(store):
    i = await _new_issue(store, gh=403)
    await _advance_to_blocked(store, i["issue_id"])
    await store.human_transition(i["issue_id"], "VERIFYING_BASE",
                                 actor="a", reason="b", idem_key="ht:403")
    got = await store.human_transition(i["issue_id"], "VERIFYING_BASE",
                                       actor="a", reason="b",
                                       idem_key="ht:403")
    assert got["state"] == "VERIFYING_BASE"
    assert len(await store.events("human_transition", i["issue_id"])) == 1

# #7 Part 2：必需检查条目形态（str 旧式 / dict 携带来源 app id）
REQUIRED_ENTRIES = [
    "ci",
    {"name": "build", "app_id": 43},
    {"name": "lint", "app_id": "44"},
    {"name": "doc"},
]
REQUIRED_NORMALIZED = [
    "ci",
    {"name": "build", "app_id": 43},
    {"name": "lint", "app_id": 44},
    {"name": "doc", "app_id": None},
]


async def _ensure_project(store):
    """store fixture 未注册项目；required-checks 按项目落库（与
    set_feature_flags 一致，未注册抛 KeyError）。"""
    await store.upsert_project(
        REPO, name="factory-test-repo", default_branch="main",
        local_clone_path=r"C:\clones\test",
        worktree_root=r"C:\clones\test\wts", base_ref="main")


async def test_required_checks_roundtrip(store):
    await _ensure_project(store)
    got = await store.set_required_checks(
        REPO, pre_merge=REQUIRED_ENTRIES,
        post_merge=[{"name": "ci", "app_id": None}])
    assert got["pre_merge"] == REQUIRED_NORMALIZED
    assert got["post_merge"] == [{"name": "ci", "app_id": None}]
    assert await store.get_required_checks(REPO) == {
        "pre_merge": REQUIRED_NORMALIZED,
        "post_merge": [{"name": "ci", "app_id": None}]}


async def test_required_checks_invalid_entries_rejected(store):
    await _ensure_project(store)
    await store.set_required_checks(REPO, pre_merge=REQUIRED_ENTRIES,
                                    post_merge=[{"name": "ci"}])
    bad = [
        "",
        {"name": ""},
        {"name": 7},
        {"app_id": 1},
        {"name": "ci", "app_id": True},
        {"name": "ci", "app_id": 4.5},
        {"name": "ci", "app_id": "abc"},
        42,
        ["nested"],
    ]
    for entry in bad:
        with pytest.raises(ValueError):
            await store.set_required_checks(REPO, pre_merge=[entry])
        # 校验先行、一条非法整次拒绝：原值保留
        assert (await store.get_required_checks(REPO))["pre_merge"] == \
            REQUIRED_NORMALIZED


async def test_required_checks_survive_reopen(store):
    await _ensure_project(store)
    await store.set_required_checks(REPO, pre_merge=REQUIRED_ENTRIES,
                                    post_merge=[])
    s2 = FactoryStore(BASE / "factory.db")
    try:
        await s2.init()
        assert await s2.get_required_checks(REPO) == {
            "pre_merge": REQUIRED_NORMALIZED, "post_merge": []}
    finally:
        await s2.close()


async def test_required_checks_unregistered_repo(store):
    with pytest.raises(KeyError):
        await store.set_required_checks("other/repo", pre_merge=["ci"])
    assert await store.get_required_checks("other/repo") == {
        "pre_merge": [], "post_merge": []}


# ---------- #89：恢复 episode/attempt 类型化列（列是事实，ADR-0009 范式） ----------

async def test_recovery_episode_columns_roundtrip(store):
    """machine_transition / append_event / machine_release 类型化列透传读出。"""
    issue = await _new_issue(store, gh=911)
    iid = issue["issue_id"]
    await store.transition_issue(iid, "READY")
    await store.transition_issue(iid, "BLOCKED")
    await store.machine_transition(
        iid, recovery_state="RECOVERING",
        recovery_fields={"attempts_used": 1, "attempts_total": 3,
                         "last_attempt_ts": "2026-12-29T00:00:00+00:00",
                         "last_root_cause": "transient-network"},
        reason_rule="enter-recovering",
        idem_key=f"recovery-attempt:{iid}:ev5:n1",
        episode_id=5, attempt_no=1)
    await store.append_event(
        "recovery_attempt", iid, "BLOCKED", "BLOCKED",
        idem_key=f"recovery-attempt:{iid}:ev5:n1",
        result="cause=transient-network;n=1", episode_id=5, attempt_no=1)
    mt = await store.events("machine_transition", iid)
    assert mt[-1]["episode_id"] == 5 and mt[-1]["attempt_no"] == 1
    att = await store.events("recovery_attempt", iid)
    assert att[-1]["episode_id"] == 5 and att[-1]["attempt_no"] == 1
    # 不传 kwargs 的历史调用形态：列为 NULL（加法变更，旧 reader 不受影响）
    await store.append_event(
        "recovery_attempt", iid, "BLOCKED", "BLOCKED",
        idem_key=f"recovery-attempt:{iid}:ev5:n2",
        result="cause=transient-network;n=2")
    att = await store.events("recovery_attempt", iid)
    assert att[-1]["episode_id"] is None and att[-1]["attempt_no"] is None
    # machine_release 透传（RECOVERING → RECOVERY_VERIFYING → 放行回 READY）
    await store.machine_transition(
        iid, recovery_state="RECOVERY_VERIFYING",
        reason_rule="recover-verify",
        idem_key=f"recover-verify:{iid}:ev5:tT1", episode_id=5)
    await store.machine_release(
        iid, to_state="READY", reason_rule="verify-passed",
        idem_key=f"verify-release:{iid}:ev5", episode_id=5)
    rel = await store.events("machine_release", iid)
    assert rel[-1]["episode_id"] == 5
    assert (await store.get_issue(iid))["state"] == "READY"


async def test_recovery_episode_columns_backfill_legacy_rows():
    """#89 迁移：历史行键面 → 类型化列一次性回填；orphan 键面保持 NULL；幂等。"""
    d = BASE / "backfill"
    os.makedirs(d, exist_ok=True)
    db = d / "factory.db"
    if db.exists():
        db.unlink()
    s = FactoryStore(db)
    await s.init()
    issue = await _new_issue(s, gh=912)
    iid = issue["issue_id"]
    await s.transition_issue(iid, "READY")
    await s.transition_issue(iid, "BLOCKED")
    # 遗留键面（#89 前写入形态：无类型化列）
    await s.append_event(
        "recovery_attempt", iid, "BLOCKED", "BLOCKED",
        idem_key=f"recovery-attempt:{iid}:ev6:n2",
        result="cause=transient-network;n=2")
    await s.append_event(
        "machine_transition", iid, "BLOCKED", "RECOVERING",
        idem_key=f"recovery-attempt:{iid}:ev6:n2",
        result="actor=machine;rule=enter-recovering;target=RECOVERING")
    # orphan 键面（无 :ev 尾冒号段）：历史上即并入当前 episode，回填保持 NULL
    await s.append_event(
        "recovery_attempt", iid, "BLOCKED", "BLOCKED",
        idem_key=f"restart-recover-verify:{iid}", result="cause=x;n=1")
    await s.close()
    s2 = FactoryStore(db)
    try:
        await s2.init()  # 迁移守卫 + 一次性回填
        rows = await s2.list_events(object_ids=[iid], limit=50)
        typed = [e for e in rows
                 if str(e["idem_key"] or "").endswith(":n2")]
        assert len(typed) == 2
        assert all(e["episode_id"] == 6 and e["attempt_no"] == 2
                   for e in typed)
        orphan = next(e for e in rows
                      if e["idem_key"] == f"restart-recover-verify:{iid}")
        assert orphan["episode_id"] is None
        assert orphan["attempt_no"] is None
        # 回填幂等：重复 init 不报错、不双写
        await s2.init()
        rows2 = await s2.list_events(object_ids=[iid], limit=50)
        assert len(rows2) == len(rows)
    finally:
        await s2.close()
