"""票 02 验收：Agent Catalog 持久化 + 状态机 + 内建种子（直连存储，不经 HTTP）。

纪律：本机 pytest 临时目录 WinError-5 中毒——禁用 tmp_path/tempfile.mkdtemp，
自建 tests/tmp_workspace/；pytest asyncio_mode=auto，async 测试直接写。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3

import pytest

from app.agents.catalog import AgentCatalog, InvalidAgentTransition
from app.task_manager import TaskManager

BASE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests", "tmp_workspace")


def _db(name: str) -> str:
    d = os.path.join(BASE, name)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    return os.path.join(d, "tasks.db")


def _desc(agent_id: str, scope: str = "user", *, hash_: str = "h1", version: str = "v1",
          mode: str = "delegated_only", name: str | None = None, desc_text: str | None = None) -> dict:
    return {
        "agent_id": agent_id, "engine": "codex", "engine_profile_id": agent_id.split(":")[-1],
        "name": name or agent_id, "description": desc_text, "source_scope": scope,
        "source_id": agent_id.split(":")[-1], "source_path": None, "capabilities": {},
        "invocation_mode": mode, "profile_version": version, "profile_hash": hash_,
        "metadata": {},
    }


async def test_new_db_seeds_six_builtins_and_idempotent():
    db = _db("cat_seed")
    cat = AgentCatalog(db)
    await cat.open()
    agents = await cat.list_agents()
    assert len(agents) == 6  # #51：jarvis/codex×3 + opencode/cline 各一
    modes = {a["agent_id"]: a["invocation_mode"] for a in agents}
    assert modes == {
        "jarvis:default": "direct",
        "codex:default": "direct",
        "codex:worker": "delegated_only",
        "codex:explorer": "delegated_only",
        "opencode:default": "direct",
        "cline:default": "direct",
    }
    for a in agents:
        assert a["discovery_status"] == "available" and a["trust_state"] == "trusted"
        assert a["source_scope"] == "builtin"
    await cat.close()
    c2 = AgentCatalog(db)
    await c2.open()  # 重复 open 幂等（含内建种子重复 upsert）
    assert len(await c2.list_agents()) == 6
    await c2.close()


async def test_opencode_cline_builtin_seeds_on_old_db_upgrade():
    """#51：旧库（仅 4 内建时代）升级 → 新种子 add-only 插入，旧行不动。"""
    db = _db("cat_seed_upgrade")
    cat = AgentCatalog(db)
    await cat.open()
    # 模拟旧库：删掉 #51 新增的两行后关闭
    await cat.db.execute(
        "DELETE FROM agent_catalog WHERE agent_id IN "
        "('opencode:default', 'cline:default')"
    )
    await cat.db.commit()
    await cat.close()

    c2 = AgentCatalog(db)
    await c2.open()  # 升级：新增种子 insert，旧种子幂等 upsert
    ids = {a["agent_id"] for a in await c2.list_agents()}
    assert ids == {"jarvis:default", "codex:default", "codex:worker",
                   "codex:explorer", "opencode:default", "cline:default"}
    o = await c2.get_agent("opencode:default")
    assert o["discovery_status"] == "available" and o["source_scope"] == "builtin"
    await c2.close()


async def test_old_tasks_db_upgrade_keeps_old_tasks_readable():
    db = _db("cat_upgrade")
    tm = TaskManager(db)
    await tm.open()
    task = await tm.create_task(instruction="legacy-task")
    await tm.close()

    cat = AgentCatalog(db)
    await cat.open()  # 旧 tasks.db 上 add-only 建 agent 表
    got = await cat.get_agent("jarvis:default")
    assert got is not None and got["discovery_status"] == "available"

    tm2 = TaskManager(db)
    await tm2.open()
    row = await tm2.get_task(task["task_id"])
    assert row["instruction"] == "legacy-task"  # 旧任务列语义不变
    await tm2.close()
    await cat.close()


async def test_upsert_initial_status_by_scope_and_auto_flags():
    db = _db("cat_upsert")
    cat = AgentCatalog(db)
    await cat.open()
    a = await cat.upsert_agent(_desc("codex:u1", "user"))
    assert a["discovery_status"] == "pending_review" and a["trust_state"] == "pending"
    p = await cat.upsert_agent(_desc("codex:p1", "project"))
    assert p["discovery_status"] == "pending_review"
    await cat.close()

    cat2 = AgentCatalog(db, auto_enable_user_profiles=True)
    await cat2.open()
    assert (await cat2.upsert_agent(_desc("codex:u2", "user")))["discovery_status"] == "available"
    assert (await cat2.upsert_agent(_desc("codex:p2", "project")))["discovery_status"] == "pending_review"
    await cat2.close()

    cat3 = AgentCatalog(db, auto_enable_project_profiles=True)
    await cat3.open()
    assert (await cat3.upsert_agent(_desc("codex:p3", "project")))["discovery_status"] == "available"
    await cat3.close()


async def test_builtin_upsert_stays_available():
    db = _db("cat_builtin")
    cat = AgentCatalog(db)
    await cat.open()
    b = await cat.upsert_agent(
        {"agent_id": "codex:default", "engine": "codex", "engine_profile_id": "default",
         "name": "Codex 默认", "description": "desc", "source_scope": "builtin",
         "source_id": "default", "source_path": None, "capabilities": {},
         "invocation_mode": "direct", "profile_version": "builtin", "profile_hash": "builtin",
         "metadata": {}})
    assert b["discovery_status"] == "available" and b["trust_state"] == "trusted"
    await cat.close()


async def test_behavior_change_resets_pending_review_metadata_does_not():
    db = _db("cat_behavior")
    cat = AgentCatalog(db, auto_enable_user_profiles=True)
    await cat.open()
    d = _desc("codex:beh", "user")
    assert (await cat.upsert_agent(d))["discovery_status"] == "available"
    # 同 hash + behavior 变更 → 不拉回（仍 metadata 等价）
    assert (await cat.upsert_agent({**d, "profile_version": "v1.1"}, change_kind="behavior"))["discovery_status"] == "available"
    # hash 变化 + behavior → 拉回 pending_review 重新审批
    out = await cat.upsert_agent({**d, "profile_version": "v2", "profile_hash": "h2", "desc_text": "x"},
                                 change_kind="behavior")
    assert out["discovery_status"] == "pending_review"
    await cat.close()


async def test_mark_missing_lowers_status_and_never_deletes_rows():
    db = _db("cat_missing")
    cat = AgentCatalog(db, auto_enable_user_profiles=True)
    await cat.open()
    await cat.upsert_agent(_desc("codex:m1", "user"))
    rows = await cat.mark_missing(["codex:m1", "jarvis:default", "no-such-agent"])
    assert len(rows) == 2  # 未知 id 忽略
    assert (await cat.get_agent("codex:m1"))["discovery_status"] == "stale"      # available → stale
    assert (await cat.get_agent("jarvis:default"))["discovery_status"] == "stale"
    await cat.mark_missing(["codex:m1"])
    assert (await cat.get_agent("codex:m1"))["discovery_status"] == "unavailable"  # stale → unavailable
    await cat.mark_missing(["codex:m1"])
    assert (await cat.get_agent("codex:m1"))["discovery_status"] == "unavailable"   # 已 unavailable 保持
    assert await cat.get_agent("codex:m1") is not None  # 行永不删
    await cat.close()


async def test_transition_guard_and_trust_side_effects():
    db = _db("cat_trans")
    cat = AgentCatalog(db)
    await cat.open()
    with pytest.raises(InvalidAgentTransition):
        await cat.transition_agent("jarvis:default", "discovered")  # available → discovered 非法
    with pytest.raises(InvalidAgentTransition):
        await cat.transition_agent("jarvis:default", "weird")       # 未知状态
    with pytest.raises(KeyError):
        await cat.transition_agent("nope", "available")             # 不存在的 agent
    assert (await cat.transition_agent("jarvis:default", "disabled"))["discovery_status"] == "disabled"
    ok = await cat.transition_agent("jarvis:default", "available")
    assert ok["trust_state"] == "trusted"  # 审批通过即建立信任
    got = await cat.reject_agent("jarvis:default", trust_reject=True)
    assert got["discovery_status"] == "rejected" and got["trust_state"] == "rejected"
    with pytest.raises(InvalidAgentTransition):
        await cat.reject_agent("jarvis:default", trust_reject=True)  # rejected 终态（仅可回 pending_review/available）
    await cat.close()


async def test_override_separated_from_snapshot():
    db = _db("cat_override")
    cat = AgentCatalog(db)
    await cat.open()
    got = await cat.set_override("codex:worker", enabled=False)
    assert got["override"]["enabled"] is False
    assert got["effective_status"] == "disabled"
    assert got["discovery_status"] == "available"  # 快照状态不受 override 影响
    got = await cat.set_override("codex:worker", enabled=True, routing_priority=5, alias="W")
    assert got["effective_status"] == "available"
    assert got["override"]["routing_priority"] == 5 and got["override"]["alias"] == "W"
    with pytest.raises(ValueError):
        await cat.set_override("codex:worker", bad_field=1)
    with pytest.raises(KeyError):
        await cat.set_override("nope", enabled=True)
    await cat.close()


async def test_sync_runs_append_and_readback():
    db = _db("cat_sync")
    cat = AgentCatalog(db)
    await cat.open()
    r1 = await cat.record_sync_run(scope="user", status="ok", discovered=2, changed=1, errors=["e1"])
    r2 = await cat.record_sync_run(scope="project", status="ok")
    assert r1["sync_id"] != r2["sync_id"]
    runs = await cat.sync_runs()
    assert [r["scope"] for r in runs] == ["project", "user"]  # 倒序（最近在前）
    assert runs[0]["errors"] == [] and runs[1]["errors"] == ["e1"]
    assert runs[1]["discovered"] == 2 and runs[1]["changed"] == 1
    await cat.close()


async def test_project_registration_and_trust_states():
    db = _db("cat_proj")
    cat = AgentCatalog(db)
    await cat.open()
    p = await cat.register_project("myproj", r"D:\Projects\myproj")
    assert p["trust_state"] == "pending"
    assert (await cat.set_project_trust(p["project_id"], "trusted"))["trust_state"] == "trusted"
    assert (await cat.set_project_trust(p["project_id"], "revoked"))["trust_state"] == "revoked"
    assert [x["project_id"] for x in await cat.list_projects(trust_state="revoked")] == [p["project_id"]]
    with pytest.raises(ValueError):
        await cat.set_project_trust(p["project_id"], "weird")
    with pytest.raises(KeyError):
        await cat.set_project_trust("Px", "trusted")
    await cat.close()


# ---------- #96：agent_catalog.project_id 列（demote 脱离 LIKE-against-JSON） ----------

_OLD_AGENT_CATALOG_SCHEMA = """
CREATE TABLE agent_catalog(
    agent_id TEXT PRIMARY KEY,
    engine TEXT NOT NULL,
    engine_profile_id TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT,
    source_scope TEXT NOT NULL,
    source_id TEXT NOT NULL,
    source_path TEXT,
    capabilities TEXT NOT NULL DEFAULT '{}',
    invocation_mode TEXT NOT NULL DEFAULT 'direct',
    profile_version TEXT,
    profile_hash TEXT,
    discovery_status TEXT NOT NULL DEFAULT 'discovered',
    trust_state TEXT NOT NULL DEFAULT 'pending',
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(engine, engine_profile_id, source_scope, source_id)
);
"""


async def _project_id_col(cat: AgentCatalog, agent_id: str) -> str | None | bool:
    """直读 project_id 列（不经 get_agent 合并视图）；行不存在返回 False。"""
    async with cat.db.execute(
        "SELECT project_id FROM agent_catalog WHERE agent_id=?", (agent_id,)
    ) as cur:
        r = await cur.fetchone()
    return None if r is None else r["project_id"]


def _seed_old_db(db: str) -> None:
    """手工造旧库：无 project_id 列的 agent_catalog + 5 种形态的历史行。"""
    rows = [
        # 规范 JSON（json.dumps 默认分隔符，旧 LIKE 能匹配的形态）
        ("codex:project:Pa:alpha", "project", "Pa:alpha", "available",
         json.dumps({"project_id": "Pa", "source_file": "alpha.toml"})),
        # 紧凑 JSON（无空格——旧 LIKE 模式匹配不到的格式漂移形态）
        ("codex:project:Pa:beta", "project", "Pa:beta", "available",
         '{"project_id":"Pa"}'),
        ("codex:project:Pb:gamma", "project", "Pb:gamma", "available",
         json.dumps({"project_id": "Pb"})),
        # 非 project scope：metadata 带 project_id 也不回填（scope 过滤）
        ("codex:u1", "user", "u1", "available",
         json.dumps({"project_id": "Px"})),
        # 坏 JSON → 回填跳过，保持 NULL
        ("codex:project:bad:one", "project", "bad:one", "available", "{not json"),
    ]
    conn = sqlite3.connect(db)
    conn.executescript(_OLD_AGENT_CATALOG_SCHEMA)
    conn.executemany(
        "INSERT INTO agent_catalog(agent_id, engine, engine_profile_id, name, source_scope,"
        " source_id, discovery_status, metadata, created_at, updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?)",
        [(aid, "codex", aid.split(":")[-1], aid, scope, sid, st, meta, "t", "t")
         for aid, scope, sid, st, meta in rows],
    )
    conn.commit()
    conn.close()


async def test_old_db_project_id_backfill_idempotent():
    """#96：旧库（无 project_id 列）升级 → ALTER + 回填；重复 open 幂等。

    回填走 json.loads 而非字符串匹配：紧凑 JSON 也解出；坏 JSON / 缺键 /
    非 project scope 保持 NULL。
    """
    db = _db("cat_pid_backfill")
    _seed_old_db(db)
    cat = AgentCatalog(db)
    await cat.open()
    assert await _project_id_col(cat, "codex:project:Pa:alpha") == "Pa"
    assert await _project_id_col(cat, "codex:project:Pa:beta") == "Pa"   # 紧凑 JSON 也解出
    assert await _project_id_col(cat, "codex:project:Pb:gamma") == "Pb"
    assert await _project_id_col(cat, "codex:u1") is None                # 非 project scope 不回填
    assert await _project_id_col(cat, "codex:project:bad:one") is None   # 坏 JSON 保持 NULL
    await cat.close()

    cat2 = AgentCatalog(db)
    await cat2.open()  # 重复 open：ALTER 跳过、回填无 NULL 可填（幂等）
    assert await _project_id_col(cat2, "codex:project:Pa:alpha") == "Pa"
    assert await _project_id_col(cat2, "codex:project:Pa:beta") == "Pa"
    assert await _project_id_col(cat2, "codex:project:Pb:gamma") == "Pb"
    await cat2.close()


async def test_upsert_writes_project_id_column():
    """#96 写入侧：project-scope 注册/同步直接落列；重复 upsert（UPDATE 路径）保持。"""
    db = _db("cat_pid_write")
    cat = AgentCatalog(db)
    await cat.open()
    p = await cat.register_project("wp", r"D:\Projects\wp")
    pid = p["project_id"]
    d = {**_desc("codex:project:wp:a1", "project"), "metadata": {"project_id": pid}}
    await cat.upsert_agent(d)
    assert await _project_id_col(cat, "codex:project:wp:a1") == pid
    await cat.upsert_agent({**d, "profile_version": "v2"})  # UPDATE 路径
    assert await _project_id_col(cat, "codex:project:wp:a1") == pid
    # 非 project scope 不落列（即使 metadata 带 project_id）
    du = {**_desc("codex:u1", "user"), "metadata": {"project_id": pid}}
    await cat.upsert_agent(du)
    assert await _project_id_col(cat, "codex:u1") is None
    await cat.close()


async def test_demote_hits_column_multi_project_isolation():
    """#96：demote 走 project_id 列等值命中；多项目隔离 + 格式漂移行仍命中。

    a4 为手工插入的格式漂移行（metadata 紧凑 JSON——旧 LIKE 匹配不到），
    列已填 → demote 必须命中，证明匹配不再依赖 metadata 序列化形态。
    """
    db = _db("cat_demote_iso")
    cat = AgentCatalog(db)
    await cat.open()
    pa = await cat.register_project("pa", r"D:\Projects\pa")
    pb = await cat.register_project("pb", r"D:\Projects\pb")
    for pid, aid in ((pa["project_id"], "codex:project:a1"),
                     (pa["project_id"], "codex:project:a2"),
                     (pb["project_id"], "codex:project:a3")):
        d = {**_desc(aid, "project"), "metadata": {"project_id": pid}}
        await cat.upsert_agent(d)
        await cat.transition_agent(aid, "available")
    # 格式漂移行：紧凑 metadata + 列已填（绕过 upsert 直接落库，模拟历史形态）
    await cat.db.execute(
        "INSERT INTO agent_catalog(agent_id, engine, engine_profile_id, name, source_scope,"
        " source_id, project_id, discovery_status, trust_state, metadata, created_at, updated_at)"
        " VALUES('codex:project:a4','codex','a4','pa/a4','project','pa:a4',?,"
        " 'available','pending',?,'t','t')",
        (pa["project_id"], '{"project_id":"' + pa["project_id"] + '"}'),
    )
    await cat.db.commit()

    out = await cat.demote_project_agents(pa["project_id"])
    assert {a["agent_id"] for a in out} == {
        "codex:project:a1", "codex:project:a2", "codex:project:a4"}  # 含格式漂移行
    assert all(a["discovery_status"] == "stale" for a in out)
    # 多项目隔离：另一项目的 agent 不受影响
    assert (await cat.get_agent("codex:project:a3"))["discovery_status"] == "available"
    await cat.close()


async def test_demote_query_uses_project_index():
    """#96：demote 的等值查询命中 idx_agent_catalog_project 索引（非全表扫）。"""
    db = _db("cat_demote_idx")
    cat = AgentCatalog(db)
    await cat.open()
    plan = await (await cat.db.execute(
        "EXPLAIN QUERY PLAN SELECT agent_id FROM agent_catalog"
        " WHERE source_scope=? AND project_id=?", ("project", "Px"))).fetchall()
    detail = " ".join(r["detail"] for r in plan)
    assert "idx_agent_catalog_project" in detail
    await cat.close()
