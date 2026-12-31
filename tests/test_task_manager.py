"""TaskManager 状态机与持久化单元测试（异步，直接驱动 TM）。"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3

import pytest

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


# ---------- #169 活动上报（task_activity：append-only 可观测性） ----------

async def test_activity_table_migration_idempotent():
    """旧库（#169 前形态：无 task_activity 表）open() 即升级；重复 open 幂等。"""
    db = os.path.join(_dir("activity-migration"), "legacy.db")
    conn = sqlite3.connect(db)
    conn.executescript(_LEGACY_TASKS_SCHEMA)
    conn.execute(
        "INSERT INTO tasks(task_id, seq, engine, workspace, status,"
        " created_at, updated_at) VALUES('T-old', 1, 'jarvis', 'C:\\ws',"
        " 'queued', '2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00')")
    conn.commit()
    conn.close()
    # 升级前确认旧库确无活动表（迁移前提成立）
    conn = sqlite3.connect(db)
    names = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert "task_activity" not in names
    conn.close()

    tm = TaskManager(db)
    await tm.open()
    conn = sqlite3.connect(db)
    try:
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','index')")}
        assert "task_activity" in names
        assert "idx_activity_task" in names   # (task_id, created_at)
        assert "idx_activity_run" in names    # (run_id, created_at)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(task_activity)")}
        assert cols == {"activity_id", "task_id", "run_id", "kind", "label",
                        "detail", "created_at"}
    finally:
        conn.close()
    # 升级后立即可写可读
    row = await tm.append_activity("T-old", "R-old", "tool", "调用工具")
    assert row is not None and row["kind"] == "tool"
    assert len(await tm.list_activities(task_id="T-old")) == 1
    await tm.close()
    # 重复升级幂等（CREATE TABLE IF NOT EXISTS / CREATE INDEX IF NOT EXISTS；
    # 新实例模拟服务重启再 open）
    tm2 = TaskManager(db)
    await tm2.open()
    assert len(await tm2.list_activities(task_id="T-old")) == 1
    await tm2.close()
    tm3 = TaskManager(db)
    await tm3.open()
    await tm3.close()


async def test_append_activity_basic_and_summary():
    tm = await _tm("activity-basic")
    t = await tm.create_task(instruction="x")
    tid, rid = t["task_id"], t["runs"][0]["run_id"]
    assert await tm.activity_summary(tid) == {
        "latest": None, "latest_action": None,
        "last_heartbeat_at": None, "last_activity_at": None}

    await tm.append_activity(tid, rid, "started", "开始执行")
    await tm.append_activity(tid, rid, "tool", "edit main.py", "main.py")
    await tm.append_activity(tid, rid, "test", "跑 pytest")
    hb = await tm.append_activity(tid, rid, "heartbeat", "运行中（无动作细节）")
    assert hb is not None
    s = await tm.activity_summary(tid)
    assert s["latest"]["kind"] == "heartbeat"          # 任意 kind 最近一条
    assert s["latest_action"]["kind"] == "test"        # 动作类最近一条
    assert s["last_heartbeat_at"] == hb["created_at"]
    assert s["last_activity_at"] == hb["created_at"]
    # list_activities：新→旧 + run 圈定 + limit 上限
    rows = await tm.list_activities(task_id=tid)
    assert [r["kind"] for r in rows] == ["heartbeat", "test", "tool", "started"]
    assert len(await tm.list_activities(run_id=rid, limit=2)) == 2
    assert await tm.list_activities(task_id="T-none") == []
    await tm.close()


async def test_append_activity_kind_and_label_validation():
    tm = await _tm("activity-validate")
    t = await tm.create_task(instruction="x")
    tid, rid = t["task_id"], t["runs"][0]["run_id"]
    with pytest.raises(ValueError):
        await tm.append_activity(tid, rid, "not-a-kind", "x")
    with pytest.raises(ValueError):
        await tm.append_activity(tid, rid, "tool", "   ")  # 清洗后为空
    await tm.close()


async def test_append_activity_truncation():
    tm = await _tm("activity-trunc")
    t = await tm.create_task(instruction="x")
    tid, rid = t["task_id"], t["runs"][0]["run_id"]
    row = await tm.append_activity(tid, rid, "tool", "长" * 5000,
                                   "细" * 5000)
    assert len(row["label"]) == 120 and row["label"].endswith("…")
    assert len(row["detail"]) == 500 and row["detail"].endswith("…")
    stored = (await tm.list_activities(task_id=tid))[0]
    assert len(stored["label"]) == 120
    await tm.close()


async def test_append_activity_sensitive_redaction():
    """敏感字段不落库（#169）：key=value 密钥 / sk- 长密钥 / Bearer 令牌脱敏；
    #169 验证修复补完：JSON 引号键形态、前缀键名形态、好例子不误伤、
    Bearer+JWT 组合顺序陷阱（NOTES-2/3/9）。"""
    tm = await _tm("activity-secret")
    t = await tm.create_task(instruction="x")
    tid, rid = t["task_id"], t["runs"][0]["run_id"]
    secret_kv = "api_key=abc123secretvalue token: deadbeef"
    secret_sk = "sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    secret_bearer = "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig"
    row = await tm.append_activity(tid, rid, "tool", "调用",
                                   f"{secret_kv} {secret_sk} {secret_bearer}")
    assert "abc123secretvalue" not in row["detail"]
    assert "deadbeef" not in row["detail"]
    assert "sk-ant-api03" not in row["detail"]
    assert "eyJhbGciOiJIUzI1NiJ9" not in row["detail"]
    assert row["detail"].count("[redacted]") == 4
    # 换行/大段输出折叠为单空格（挡大段输出块）
    row2 = await tm.append_activity(tid, rid, "tool", "调用", "line1\nline2\n\nline3")
    assert row2["detail"] == "line1 line2 line3"
    # JSON 引号键形态（NOTES-2）：分隔符接受键尾/值头可选引号，值不落库
    row_json = await tm.append_activity(
        tid, rid, "tool", "调用",
        '{"token": "supersecretjson", "api_key": "abcjsonkey"}')
    assert "supersecretjson" not in row_json["detail"]
    assert "abcjsonkey" not in row_json["detail"]
    assert row_json["detail"].count("[redacted]") == 2
    # 前缀键名形态（NOTES-3）：openai_api_key= / OPENAI_API_KEY= 不漏
    # （`_` 与键名首字母间无词边界，\b 只能放整个键前）；前缀保留仅值脱敏
    row_pref = await tm.append_activity(
        tid, rid, "tool", "调用",
        "openai_api_key=prefixedsecret OPENAI_API_KEY=uppersecret")
    assert "prefixedsecret" not in row_pref["detail"]
    assert "uppersecret" not in row_pref["detail"]
    assert row_pref["detail"].count("[redacted]") == 2
    assert "openai_api_key=[redacted]" in row_pref["detail"]
    # 好例子（不误伤）：含 key/token 子串的普通词与键名后非分隔符形态不脱敏
    row_good = await tm.append_activity(
        tid, rid, "tool", "调用",
        "monkey=banana tokenize=42 keys=3 donkey=5 secret_note=ok")
    assert row_good["detail"] == "monkey=banana tokenize=42 keys=3 donkey=5" \
        + " secret_note=ok"
    # Bearer+JWT 组合顺序陷阱（NOTES-9 钉住）：Bearer 规则必须先于 KV 规则，
    # 否则 KV 把 "Bearer" 当值吃掉、JWT 本体漏网——整体清洗后 JWT 各段必不漏
    auth_combo = ("Authorization: Bearer "
                  "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0"
                  ".dBjftJeZ4CVPmB92K27uhbUJU1p1r_wW1gFWFOEjXk")
    row_auth = await tm.append_activity(tid, rid, "tool", "调用", auth_combo)
    assert "eyJhbGciOiJIUzI1NiJ9" not in row_auth["detail"]
    assert "eyJzdWIiOiIxMjM0NTY3ODkwIn0" not in row_auth["detail"]
    assert "dBjftJeZ4CVPmB92K27uhbUJU1p1r_wW1gFWFOEjXk" not in row_auth["detail"]
    assert "[redacted]" in row_auth["detail"]
    await tm.close()


async def test_append_activity_redacts_bare_github_tokens():
    """裸 GitHub token 系（#174）：ghp_/gho_/ghu_/ghs_/ghr_/github_pat_/lsv2_
    无 key= 前缀的裸串不在原三形态覆盖内，脱敏为 [redacted]（占位与三形态
    一致）；key=value 形态仍由 KV 规则整体吃掉（不二次替换）；好例子不误伤。"""
    tm = await _tm("activity-gh-token")
    try:
        t = await tm.create_task(instruction="x")
        tid, rid = t["task_id"], t["runs"][0]["run_id"]
        tokens = [
            "ghp_ABCDEFGHIJ1234567890",
            "gho_ABCDEFGHIJ1234567890",
            "ghu_ABCDEFGHIJ1234567890",
            "ghs_ABCDEFGHIJ1234567890",
            "ghr_ABCDEFGHIJ1234567890",
            "github_pat_ABCDEFGHIJ1234567890",
            "lsv2_ABCDEFGHIJ1234567890",
        ]
        row = await tm.append_activity(tid, rid, "tool", "调用", " ".join(tokens))
        for tok in tokens:
            assert tok not in row["detail"]          # 裸串本体不落库
        assert row["detail"].count("[redacted]") == len(tokens)
        # key=value 形态：值被 KV 规则整体吃掉，GitHub 规则无剩余可匹配（不二次替换）
        row_kv = await tm.append_activity(
            tid, rid, "tool", "调用", "token=ghp_ABCDEFGHIJ1234567890")
        assert row_kv["detail"] == "token=[redacted]"
        # 好例子：本体 <8 位不命中；gh_proxy/tokenized 非敏感键名/令牌，不误伤
        row_good = await tm.append_activity(
            tid, rid, "tool", "调用", "ghp_short gh_proxy=1 tokenized=42")
        assert row_good["detail"] == "ghp_short gh_proxy=1 tokenized=42"
    finally:
        # 中途断言失败也必关闭：aiosqlite 非 daemon 工作线程会阻塞解释器退出
        # （agent-mistakes「测试伪挂起」同族），且泄漏句柄锁住 tmp_workspace
        # 毒化后续会话（conftest 清理 WinError 32）
        await tm.close()


async def test_append_activity_strips_invisible_chars():
    """不可见字符剔除（#169 验证修复 NOTES-6）：C0 控制符（NUL/ESC 等）、
    DEL、零宽与双向格式符（U+202E 双向覆盖欺骗）不落库；可见文本保留，
    省略号（U+2026，截断标记）不受影响。"""
    tm = await _tm("activity-invisible")
    t = await tm.create_task(instruction="x")
    tid, rid = t["task_id"], t["runs"][0]["run_id"]
    row = await tm.append_activity(
        tid, rid, "tool", "调用\x00", "abc\x00def\x1b[31mred\u202eend\u200b")
    assert "\x00" not in row["label"] and "\x00" not in row["detail"]
    assert "\x1b" not in row["detail"]
    assert "\u202e" not in row["detail"]   # 双向覆盖符（RLO）剔除
    assert "\u200b" not in row["detail"]   # 零宽空格剔除
    assert row["label"] == "调用"
    assert "abcdef" in row["detail"] and "redend" in row["detail"]
    # \t/\n 等空白保留折叠语义（不属剔除集）
    row2 = await tm.append_activity(tid, rid, "tool", "调用", "a\tb\nc")
    assert row2["detail"] == "a b c"
    await tm.close()


async def test_append_activity_heartbeat_rate_limit():
    """同一 run 心跳限频：最多每 5 秒一条（注入 clock 确定化窗口）。"""
    now = ["2026-12-31T00:00:00+00:00"]
    tm = TaskManager(os.path.join(_dir("activity-ratelimit"), "tm.db"),
                     clock=lambda: now[0])
    await tm.open()
    t = await tm.create_task(instruction="x")
    tid, rid = t["task_id"], t["runs"][0]["run_id"]

    assert await tm.append_activity(tid, rid, "heartbeat", "心跳") is not None
    now[0] = "2026-12-31T00:00:04+00:00"   # +4s < 5s → 跳过
    assert await tm.append_activity(tid, rid, "heartbeat", "心跳") is None
    now[0] = "2026-12-31T00:00:05+00:00"   # +5s → 放行（最多每 5 秒一条）
    assert await tm.append_activity(tid, rid, "heartbeat", "心跳") is not None
    # 不同 run 不受该 run 限频影响
    t2 = await tm.create_task(instruction="y")
    rid2 = t2["runs"][0]["run_id"]
    assert await tm.append_activity(t2["task_id"], rid2, "heartbeat", "心跳") \
        is not None
    # 非心跳 kind 不限频
    now[0] = "2026-12-31T00:00:05+00:00"
    assert await tm.append_activity(tid, rid, "tool", "a") is not None
    assert await tm.append_activity(tid, rid, "tool", "b") is not None
    # 新→旧；同一时刻按 rowid 倒序（b > a > 心跳@05s > 心跳@00s）。
    # 心跳共 2 条：首条 + 恰满 5s 窗口放行的第 3 次（被限频跳过的那次不落库）
    rows = await tm.list_activities(run_id=rid)
    assert [r["label"] for r in rows] == ["b", "a", "心跳", "心跳"]
    assert sum(1 for r in rows if r["label"] == "心跳") == 2
    await tm.close()


async def test_append_activity_retention_cap(monkeypatch):
    """活动保留上限（#169）：每任务超限删最旧（append 序），防无限增长。"""
    import app.task_manager as tm_mod
    monkeypatch.setattr(tm_mod, "_ACTIVITY_KEEP_PER_TASK", 5)
    tm = await _tm("activity-keep")
    t = await tm.create_task(instruction="x")
    tid, rid = t["task_id"], t["runs"][0]["run_id"]
    for i in range(8):
        await tm.append_activity(tid, rid, "tool", f"动作-{i}")
    rows = await tm.list_activities(task_id=tid, limit=100)
    assert len(rows) == 5                      # 上限 5，最旧 3 条已删
    assert {r["label"] for r in rows} == {"动作-3", "动作-4", "动作-5",
                                          "动作-6", "动作-7"}
    # 上限内不删除
    monkeypatch.setattr(tm_mod, "_ACTIVITY_KEEP_PER_TASK", 100)
    await tm.append_activity(tid, rid, "tool", "动作-8")
    assert len(await tm.list_activities(task_id=tid, limit=200)) == 6
    await tm.close()
