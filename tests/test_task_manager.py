"""TaskManager 状态机与持久化单元测试（异步，直接驱动 TM）。"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3

from app.task_manager import InvalidTransition, TaskManager

BASE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests", "tmp_workspace")


def _dir(name: str) -> str:
    d = os.path.join(BASE, name)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    return d


async def _tm(name: str, **kw):
    tm = TaskManager(os.path.join(_dir(name), "unit_tm.db"), **kw)
    await tm.open()
    return tm


async def test_transition_with_empty_from_states_raises():
    tm = await _tm("guard")
    t = await tm.create_task(instruction="x")
    try:
        await tm.transition_task(t["task_id"], "running", from_states=set())
        raise AssertionError("应当抛出 InvalidTransition")
    except InvalidTransition:
        pass
    finally:
        await tm.close()


async def test_lifecycle_guards():
    tm = await _tm("lifecycle")
    t = await tm.create_task(instruction="x")
    tid = t["task_id"]
    run = t["runs"][0]
    assert await tm.transition_task(tid, "running") is True
    assert await tm.transition_task(tid, "running") is False  # 守卫拦截
    rid = run["run_id"]
    assert await tm.transition_run(rid, "running", started_at="t0") is True
    assert await tm.transition_run(rid, "completed", result="ok", finished_at="t1") is True
    assert await tm.transition_task(tid, "completed", result="ok") is True
    assert await tm.transition_task(tid, "reported") is True
    assert await tm.transition_task(tid, "running") is False  # reported 不能回 running
    await tm.close()


async def test_fifo_next_queued_run_with_exclude():
    tm = await _tm("fifo")
    t1 = await tm.create_task(instruction="first")
    t2 = await tm.create_task(instruction="second")
    r1 = t1["runs"][0]
    r2 = t2["runs"][0]
    nxt = await tm.next_queued_run(set())
    assert nxt["run_id"] == r1["run_id"]
    nxt = await tm.next_queued_run({t1["task_id"]})
    assert nxt["run_id"] == r2["run_id"]
    assert await tm.next_queued_run({t1["task_id"], t2["task_id"]}) is None
    await tm.close()


async def test_followup_new_run_not_overwrite():
    tm = await _tm("followup")
    t = await tm.create_task(instruction="v1")
    tid = t["task_id"]
    first_run = t["runs"][0]
    try:
        await tm.followup_task(tid, "v2")
        raise AssertionError("活跃任务追问应抛 InvalidTransition")
    except InvalidTransition:
        pass
    await tm.transition_task(tid, "failed", error="boom")
    assert tid and tm.get_task is not None
    t2 = await tm.followup_task(tid, "v2")
    runs = t2["runs"]
    assert [r["origin"] for r in runs] == ["submitted", "followup"]
    assert [r["attempt"] for r in runs] == [1, 2]
    assert runs[0]["run_id"] == first_run["run_id"]
    assert runs[0]["run_id"] != runs[1]["run_id"]
    assert t2["status"] == "queued"
    await tm.close()


async def test_side_effect_ledger_appends_and_persists():
    tm = await _tm("ledger")
    t = await tm.create_task(instruction="x")
    rid = t["runs"][0]["run_id"]
    ledger = await tm.append_side_effect(rid, {"kind": "codex_exec", "detail": "run1"})
    assert len(ledger) == 1
    ledger = await tm.append_side_effect(rid, {"kind": "codex_exec", "detail": "run2", "path": "D:\\x"})
    assert len(ledger) == 2
    persisted = await tm.get_run(rid)
    assert persisted["side_effects"] == ledger
    await tm.close()


async def test_suspend_and_resume_merge_approved_paths():
    tm = await _tm("suspend")
    t = await tm.create_task(instruction="x")
    tid, rid = t["task_id"], t["runs"][0]["run_id"]
    await tm.transition_task(tid, "running")
    await tm.transition_run(rid, "running")
    await tm.suspend_run(rid, wait_reason="blacklist",
                          pending_op={"kind": "write", "path": "C:\\a"},
                          approved_paths=["C:\\a"])
    run = await tm.get_run(rid)
    assert run["state"] == "waiting-approval"
    # #84：扁平两列——pending_op 回归真实操作，approved_paths 独立列
    assert run["pending_op"] == {"kind": "write", "path": "C:\\a"}
    assert run["approved_paths"] == ["C:\\a"]
    await tm.resume_wait_for_approved_path(rid, ["C:\\b", "C:\\a"])
    run = await tm.get_run(rid)
    assert sorted(run["approved_paths"]) == ["C:\\a", "C:\\b"]
    assert run["pending_op"] == {"kind": "write", "path": "C:\\a"}  # 合并不触碰操作列
    await tm.close()


async def test_suspend_null_op_writes_flat_columns():
    """#84 写侧：无真实操作 → pending_op 列 NULL，approved_paths 列独立存 '[]'。"""
    tm = await _tm("suspend-null")
    t = await tm.create_task(instruction="x")
    tid, rid = t["task_id"], t["runs"][0]["run_id"]
    await tm.transition_task(tid, "running")
    await tm.transition_run(rid, "running")
    await tm.suspend_run(rid, wait_reason="x", pending_op=None, approved_paths=[])
    run = await tm.get_run(rid)
    assert run["pending_op"] is None
    assert run["approved_paths"] == []
    await tm.close()


# ---------- #84 信封压平：旧库升级（ALTER + 一次性回填） ----------

_LEGACY_TASKS_SCHEMA = """
CREATE TABLE tasks(
    task_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL UNIQUE,
    engine TEXT NOT NULL DEFAULT 'jarvis',
    engine_thread_id TEXT,
    workspace TEXT,
    writes_authorized INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'queued',
    parent_task_id TEXT,
    instruction TEXT,
    result TEXT,
    error TEXT,
    reject_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

#: #84 前形态：runs 表无 approved_paths 列，pending_op 列存信封
_LEGACY_RUNS_SCHEMA = """
CREATE TABLE runs(
    run_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    state TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'submitted',
    queue_position INTEGER,
    started_at TEXT,
    finished_at TEXT,
    result TEXT,
    error TEXT,
    side_effects TEXT NOT NULL DEFAULT '[]',
    pending_op TEXT,
    wait_reason TEXT,
    wait_requested_at TEXT,
    decision TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY(task_id) REFERENCES tasks(task_id)
);
"""


def _seed_legacy_runs_db(db: str) -> None:
    """手工造旧库（#84 前形态）：无 approved_paths 列 + 5 种历史行形态。"""
    conn = sqlite3.connect(db)
    conn.executescript(_LEGACY_TASKS_SCHEMA + _LEGACY_RUNS_SCHEMA)
    conn.execute(
        r"INSERT INTO tasks(task_id, seq, engine, workspace, status, instruction,"
        r" created_at, updated_at) VALUES('T-legacy', 1, 'jarvis', 'C:\ws',"
        r" 'waiting-approval', 'legacy', 't', 't')")
    envelope = json.dumps({"pending_op": {"kind": "write", "path": "C:\\a"},
                           "approved_paths": ["C:\\a"]}, ensure_ascii=False)
    envelope_null_op = json.dumps({"pending_op": None,
                                   "approved_paths": ["C:\\b"]})
    flat_op = json.dumps({"kind": "restart_check", "path": "C:\\ws"})
    rows = [
        # 旧信封（标准形态）：拆两列
        ("R-env", "waiting-approval", envelope),
        # 旧信封内层操作为 null：pending_op 落 NULL，路径保留
        ("R-env-null", "waiting-approval", envelope_null_op),
        # 已扁平（信封前历史形态）：pending_op 即真实操作，只补 approved_paths
        ("R-flat", "waiting-approval", flat_op),
        # 从未挂起：pending_op NULL → 回填不触碰
        ("R-null", "queued", None),
        # 坏 JSON → fail-soft 跳过，原样保留
        ("R-bad", "waiting-approval", "{not json"),
    ]
    conn.executemany(
        "INSERT INTO runs(run_id, task_id, attempt, state, side_effects, pending_op,"
        " created_at) VALUES(?, 'T-legacy', 1, ?, '[]', ?, 't')", rows)
    conn.commit()
    conn.close()


async def test_backfill_pending_op_envelope_and_idempotent():
    """#84：旧库升级 → ALTER approved_paths + 信封拆两列；重复 open 幂等。

    旧信封与已扁平两种形态都覆盖；NULL / 坏 JSON fail-soft 不触碰
    （手造旧库范式照 #96 test_agent_catalog._seed_old_db / #75 回填 shim）。
    """
    db = os.path.join(_dir("backfill-envelope"), "legacy.db")
    _seed_legacy_runs_db(db)
    tm = TaskManager(db)
    await tm.open()
    try:
        # 旧信封 → 拆两列（pending_op 回归真实操作）
        env = await tm.get_run("R-env")
        assert env["pending_op"] == {"kind": "write", "path": "C:\\a"}
        assert env["approved_paths"] == ["C:\\a"]
        # 旧信封内层 null → pending_op NULL，路径保留
        env_null = await tm.get_run("R-env-null")
        assert env_null["pending_op"] is None
        assert env_null["approved_paths"] == ["C:\\b"]
        # 已扁平 → pending_op 不动，只补 approved_paths='[]'
        flat = await tm.get_run("R-flat")
        assert flat["pending_op"] == {"kind": "restart_check", "path": "C:\\ws"}
        assert flat["approved_paths"] == []
        # 从未挂起 → 回填不触碰（读侧默认 []）
        never = await tm.get_run("R-null")
        assert never["pending_op"] is None
        assert never["approved_paths"] == []
        # 坏 JSON fail-soft：原样保留、approved_paths 仍 NULL
        #（读侧对坏 JSON 无防御属既有暴露，不属本单）
        async with tm.db.execute(
                "SELECT pending_op, approved_paths FROM runs WHERE run_id='R-bad'") as cur:
            po_raw, ap_raw = await cur.fetchone()
        assert po_raw == "{not json" and ap_raw is None
    finally:
        await tm.close()

    tm2 = TaskManager(db)
    await tm2.open()  # 重复 open：ALTER 跳过、回填无 NULL 信封可填（幂等）
    try:
        env = await tm2.get_run("R-env")
        assert env["pending_op"] == {"kind": "write", "path": "C:\\a"}
        assert env["approved_paths"] == ["C:\\a"]
        flat = await tm2.get_run("R-flat")
        assert flat["pending_op"] == {"kind": "restart_check", "path": "C:\\ws"}
        assert flat["approved_paths"] == []
        async with tm2.db.execute(
                "SELECT pending_op, approved_paths FROM runs WHERE run_id='R-bad'") as cur:
            po_raw, ap_raw = await cur.fetchone()
        assert po_raw == "{not json" and ap_raw is None  # fail-soft 行重复回填仍不触碰
    finally:
        await tm2.close()


async def test_incomplete_tasks_lists_active_states():
    tm = await _tm("incomplete")
    t1 = await tm.create_task(instruction="a")
    t2 = await tm.create_task(instruction="b")
    t3 = await tm.create_task(instruction="c")
    for tid, to_state, run_to in ((t1["task_id"], "running", "running"),
                                   (t2["task_id"], "waiting-approval", None)):
        assert await tm.transition_task(tid, to_state)
        if run_to:
            assert await tm.transition_run(t1["runs"][0]["run_id"], run_to)
    await tm.transition_task(t3["task_id"], "failed", error="x")
    incomplete = await tm.incomplete_tasks()
    ids = {t["task_id"] for t in incomplete}
    assert ids == {t1["task_id"], t2["task_id"]}
    assert t3["task_id"] not in ids
    await tm.close()


async def test_active_task_ids_reflects_running_and_waiting():
    tm = await _tm("active_ids")
    t1 = await tm.create_task(instruction="a")
    t2 = await tm.create_task(instruction="b")
    assert await tm.active_task_ids() == set()
    await tm.transition_run(t1["runs"][0]["run_id"], "running")
    assert await tm.active_task_ids() == {t1["task_id"]}
    await tm.transition_run(t2["runs"][0]["run_id"], "waiting-approval")
    assert await tm.active_task_ids() == {t1["task_id"], t2["task_id"]}
    await tm.transition_run(t1["runs"][0]["run_id"], "completed", result="done")
    assert await tm.active_task_ids() == {t2["task_id"]}
    await tm.close()
