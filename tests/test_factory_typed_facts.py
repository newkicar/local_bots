"""#75 Event Ledger 类型化 Fact 测试：init() 迁移幂等 + 列写入 + facts_for 快照 +
task_map（ADR-0009；reader 切换属 #76，回填 shim 删除属 #77）。

接缝：FactoryStore 公共 async API（producer 写列的端到端断言分布在
test_factory_scheduler / test_factory_merge_controller /
test_factory_integration_breaker / test_factory_retry_snapshot 既有流程里）。
按项目约定禁用 tmp_path / tempfile.mkdtemp（WinError 5 中毒），
使用 tests/tmp_workspace/factory_typed_facts/ 下真实 SQLite 库（gitignore）。
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path

import aiosqlite
import pytest

from app.factory.store import FACT_KEYS, FactoryStore

REPO = "newkicar/local-dots-factory-facts-test"
BASE = Path(__file__).parent / "tmp_workspace" / "factory_typed_facts"

TASK_A = "T" + "a1" * 6          # T + 12 位小写 hex（与 TaskManager 生成格式一致）
TASK_B = "T" + "b2" * 6
TASK_C = "T" + "c3" * 6
RUN_A = "R" + "d4" * 6
RUN_B = "R" + "e5" * 6
HEAD_1 = "f0" * 20
MERGED_SHA = "merged-commit-sha-0001"
PR_NUM = 7


@pytest.fixture
async def store():
    os.makedirs(BASE, exist_ok=True)
    db = BASE / f"factory-{uuid.uuid4().hex[:8]}.db"
    s = FactoryStore(db)
    await s.init()
    yield s
    await s.close()
    if db.exists():
        db.unlink()


async def _issue(s: FactoryStore, gh: int = 42) -> str:
    await s.upsert_project(
        REPO, name="facts-test", default_branch="master",
        local_clone_path="D:/clone", worktree_root="D:/wt", base_ref="master")
    req = await s.create_request(REPO, "batch", spec_ref="spec.md",
                                 idem_key=f"req:{gh}")
    row = await s.register_issue(REPO, req["request_id"], gh,
                                 idem_key=f"issue:{gh}")
    return row["issue_id"]


# ---------- init() 迁移幂等 ----------

_OLD_EVENT_DDL = """
CREATE TABLE factory_event(
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    object_id TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT NOT NULL,
    result TEXT,
    retry_at TEXT,
    idem_key TEXT,
    ts TEXT NOT NULL
);
"""

_OLD_MERGE_DDL = """
CREATE TABLE factory_merge(
    merge_id TEXT PRIMARY KEY,
    repo_id TEXT NOT NULL,
    base_ref TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'created',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(repo_id, pr_number, head_sha)
);
"""


async def _columns(db: Path, table: str) -> set[str]:
    async with (aiosqlite.connect(db) as conn,
                conn.execute(f"PRAGMA table_info({table})") as cur):
        return {r[1] for r in await cur.fetchall()}


async def test_init_migrates_old_schema_idempotently():
    """旧库（无 Fact 列）→ init() 补齐；重复 init 零副作用，旧行原样保留。"""
    os.makedirs(BASE, exist_ok=True)
    db = BASE / f"old-{uuid.uuid4().hex[:8]}.db"
    async with aiosqlite.connect(db) as conn:
        await conn.executescript(_OLD_EVENT_DDL + _OLD_MERGE_DDL)
        await conn.execute(
            "INSERT INTO factory_event(kind, object_id, to_state, result, ts)"
            " VALUES('task_created','ISS-legacy','DEVELOPING','task_id=x',"
            " '2026-12-01T00:00:00+00:00')")
        await conn.execute(
            "INSERT INTO factory_merge(merge_id, repo_id, base_ref,"
            " pr_number, head_sha, state, created_at, updated_at)"
            " VALUES('MG-legacy','r/o','master',1,'abc','merged',"
            " '2026-12-01T00:00:00+00:00','2026-12-01T00:00:00+00:00')")
        await conn.commit()
    s: FactoryStore | None = None
    s2: FactoryStore | None = None
    try:
        s = FactoryStore(db)
        await s.init()
        assert {"task_id", "run_id", "pr_number", "head_sha"} <= \
            await _columns(db, "factory_event")
        assert {"issue_id", "merged_sha"} <= await _columns(db, "factory_merge")
        # 旧行原样保留，新列为 NULL
        async with s.db.execute(
                "SELECT result, task_id FROM factory_event "
                "WHERE object_id='ISS-legacy'") as cur:
            row = await cur.fetchone()
        assert row == ("task_id=x", None)
        # 重复 init（新实例 = 模拟重启）：零副作用
        await s.close()
        s = None
        s2 = FactoryStore(db)
        await s2.init()
        await s2.init()
        async with s2.db.execute(
                "SELECT COUNT(*) FROM factory_event") as cur:
            assert (await cur.fetchone())[0] == 1
        async with s2.db.execute(
                "SELECT merged_sha, issue_id FROM factory_merge "
                "WHERE merge_id='MG-legacy'") as cur:
            assert await cur.fetchone() == (None, None)
        await s2.close()
        s2 = None
    finally:
        # 失败路径也必须关连接：aiosqlite 工作线程非 daemon，
        # 漏关会让解释器退出挂起（测试失败变进程挂起）。
        if s is not None:
            await s.close()
        if s2 is not None:
            await s2.close()
        if db.exists():
            db.unlink()


async def test_init_fresh_db_idempotent():
    """新库 init 幂等：同实例早退 + 新实例重跑（CREATE IF NOT EXISTS +
    ALTER 守卫）均零副作用。"""
    os.makedirs(BASE, exist_ok=True)
    db = BASE / f"fresh-{uuid.uuid4().hex[:8]}.db"
    s: FactoryStore | None = None
    s2: FactoryStore | None = None
    try:
        s = FactoryStore(db)
        await s.init()
        await s.init()  # 同实例：_db 已开 → 早退
        await s.close()
        s = None
        s2 = FactoryStore(db)  # 新实例对同一文件重放全部迁移
        await s2.init()
        assert {"task_id", "run_id", "pr_number", "head_sha"} <= \
            await _columns(db, "factory_event")
        assert {"issue_id", "merged_sha"} <= await _columns(db, "factory_merge")
        await s2.close()
        s2 = None
    finally:
        if s is not None:
            await s.close()
        if s2 is not None:
            await s2.close()
        if db.exists():
            db.unlink()


# ---------- 列写入（append_event / record_merge / set_merge_state） ----------

async def test_append_event_typed_columns_roundtrip(store):
    iid = await _issue(store)
    ok = await store.append_event(
        "task_created", iid, "CLAIMED", "DEVELOPING",
        idem_key="tc:1", result="task_id=Txxx;run_id=Rxxx",
        task_id=TASK_A, run_id=RUN_A)
    assert ok is True
    evs = await store.events("task_created", iid)
    assert len(evs) == 1
    assert evs[0]["task_id"] == TASK_A
    assert evs[0]["run_id"] == RUN_A
    assert evs[0]["pr_number"] is None
    assert evs[0]["head_sha"] is None
    assert evs[0]["result"] == "task_id=Txxx;run_id=Rxxx"  # prose 照常写入
    # 幂等重放：不重写、列不漂移
    assert await store.append_event(
        "task_created", iid, "CLAIMED", "DEVELOPING",
        idem_key="tc:1", result="other", task_id=TASK_B) is False
    evs = await store.events("task_created", iid)
    assert len(evs) == 1 and evs[0]["task_id"] == TASK_A


async def test_record_merge_issue_id_and_merged_sha(store):
    iid = await _issue(store)
    m = await store.record_merge(REPO, "master", PR_NUM, HEAD_1,
                                 issue_id=iid, idem_key="m:1")
    assert m["issue_id"] == iid
    assert m["merged_sha"] is None
    got = await store.set_merge_state(
        m["merge_id"], "merged", idem_key="m:merged", merged_sha=MERGED_SHA)
    assert got["state"] == "merged"
    assert got["merged_sha"] == MERGED_SHA
    # 幂等重放：返回当前行，merged_sha 不漂移、事件不重复
    again = await store.set_merge_state(
        m["merge_id"], "merged", idem_key="m:merged", merged_sha="drift")
    assert again["merged_sha"] == MERGED_SHA
    # record_merge 写 created 事件 + set_merge_state 写迁出事件；
    # 重放不新增事件（按幂等键计数）
    evs = [e for e in await store.events("merge", m["merge_id"])
           if e["idem_key"] == "m:merged"]
    assert len(evs) == 1
    # 不带 merged_sha 的推进不触碰该列
    got2 = await store.set_merge_state(m["merge_id"], "merged")
    assert got2["merged_sha"] == MERGED_SHA


# ---------- facts_for 快照 ----------

async def test_facts_for_full_snapshot(store):
    iid = await _issue(store)
    await store.append_event(
        "task_created", iid, "CLAIMED", "DEVELOPING", idem_key="tc",
        result=f"task_id={TASK_A};run_id={RUN_A};branch=b;worktree=w",
        task_id=TASK_A, run_id=RUN_A)
    await store.append_event(
        "task_retry", iid, "DEVELOPING", "DEVELOPING", idem_key="tr:1",
        result=f"task_id={TASK_B};retry=1", task_id=TASK_B, run_id=RUN_B)
    await store.append_event(
        "task_retry", iid, "DEVELOPING", "DEVELOPING", idem_key="tr:2",
        result=f"task_id={TASK_C};retry=2", task_id=TASK_C)
    await store.append_event(
        "pr_open", iid, "PR_OPEN", "PR_OPEN", idem_key="po",
        result=f"pr=https://github.com/x/y/pull/{PR_NUM};number={PR_NUM}",
        pr_number=PR_NUM)
    await store.append_event(
        "review_task_created", iid, "PR_OPEN", "REVIEWING", idem_key="rc",
        result=f"review_task_id={TASK_B};pr_number={PR_NUM};head_sha={HEAD_1}",
        task_id=TASK_B,  # #76：producer 与 prose 同点写评审任务 ID 列
        pr_number=PR_NUM, head_sha=HEAD_1)
    await store.append_event(
        "review_passed", iid, "REVIEWING", "WAITING_CI", idem_key="rp",
        result=f"head_sha={HEAD_1};lgtm", pr_number=PR_NUM, head_sha=HEAD_1)
    m = await store.record_merge(REPO, "master", PR_NUM, HEAD_1,
                                 issue_id=iid, idem_key="m:1")
    await store.set_merge_state(m["merge_id"], "merged",
                                idem_key="m:merged", merged_sha=MERGED_SHA)

    facts = await store.facts_for(iid)
    assert set(facts) == set(FACT_KEYS)  # 固定键集（词表代码化）
    assert facts["task_id"] == TASK_C        # latest-wins：最后一次 retry
    assert facts["run_id"] is None           # 该 retry 事件未带 run_id 列
    assert facts["retry_count"] == 2
    assert facts["pr_number"] == PR_NUM
    assert facts["review_head"] == HEAD_1
    assert facts["merge_id"] == m["merge_id"]
    assert facts["merge_state"] == "merged"
    assert facts["merged_sha"] == MERGED_SHA
    assert facts["merge_head_sha"] == HEAD_1  # 台账 head_sha = PR head（两 SHA 纪律）


async def test_facts_for_run_id_latest_task_event(store):
    """最新任务事件带 run_id 时随快照读出（新 producer 路径）。"""
    iid = await _issue(store, gh=43)
    await store.append_event(
        "task_created", iid, "CLAIMED", "DEVELOPING", idem_key="tc",
        result="x", task_id=TASK_A, run_id=RUN_A)
    facts = await store.facts_for(iid)
    assert facts["task_id"] == TASK_A
    assert facts["run_id"] == RUN_A


async def test_facts_for_empty_issue_all_keys_none(store):
    iid = await _issue(store, gh=44)
    facts = await store.facts_for(iid)
    assert set(facts) == set(FACT_KEYS)
    assert facts["retry_count"] == 0
    assert all(v is None for k, v in facts.items() if k != "retry_count")


# ---------- task_map ----------

async def test_task_map_maps_task_ids_to_issues(store):
    i1 = await _issue(store, gh=50)
    i2 = await _issue(store, gh=51)
    await store.append_event(
        "task_created", i1, "CLAIMED", "DEVELOPING", idem_key="tc1",
        result="x", task_id=TASK_A)
    await store.append_event(
        "task_retry", i1, "DEVELOPING", "DEVELOPING", idem_key="tr1",
        result="x", task_id=TASK_B)
    await store.append_event(
        "task_created", i2, "CLAIMED", "DEVELOPING", idem_key="tc2",
        result="x", task_id=TASK_C)
    # 无 task_id 列的事件不进映射
    await store.append_event("pr_open", i1, "PR_OPEN", "PR_OPEN",
                             idem_key="po1", result="x", pr_number=PR_NUM)
    # #76 kind 过滤：review_task_created 也携带类型化 task_id（评审任务
    # ID），但评审任务不得进入开发路由表（否则 on_task_state 会把评审
    # 终态误路由到开发收尾链）
    await store.append_event(
        "review_task_created", i1, "PR_OPEN", "REVIEWING", idem_key="rc1",
        result="x", task_id="T" + "d9" * 6, pr_number=PR_NUM)
    assert await store.task_map() == {TASK_A: i1, TASK_B: i1, TASK_C: i2}
