"""Task 持久化与状态机（SQLite，aiosqlite）。

三层分离（CONTEXT.md 词表）：
- task_id：业务任务（tasks 表）
- engine_thread_id：引擎会话（引擎建 Thread 后立即写库，不等任务结束）
- run_id：Thread 内一次执行（runs 表）；重试/追问产生新 Run，不覆盖旧 Run

状态机（方案文档第五节 + ADR-0005）：
Task: queued -> running -> completed -> reported
分支: waiting-approval / failed / cancelled / rejected(reason=...) / interrupted
waiting-approval 进入来源：命中 Blacklist、重启核对无法确认副作用。

终态任务可经 followup（新 Run）重新进入 queued；旧 Run 行永久保留。

结果应用器（ResultApplier，#83）：「Run 到达终态/挂起」处置的单一 owner——
run 迁移 + task 迁移 + 带台账通知三件套收拢为一个类（原手搓在 dispatcher/
reconcile/approval 五处）；状态机守卫仍在 TaskManager，应用器只编排不绕守卫。
"""
from __future__ import annotations

import json
import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import aiosqlite

from app.security import GITHUB_TOKEN_RE
from app.timeutil import now_iso

TASK_TERMINAL_STATES = {"reported", "failed", "cancelled", "rejected"}
TASK_ACTIVE_STATES = {"queued", "running", "waiting-approval", "interrupted"}

# 票 08：任务/Run 的 Agent 身份 + 快照（add-only 列，旧行 NULL 按旧 engine 语义解读）
AGENT_TASK_COLUMNS = (
    "agent_id", "engine_profile_id", "engine_profile_version", "engine_profile_hash",
    "agent_snapshot_json", "project_id", "routing_decision_json",
)

# ---------- #169 活动上报（task_activity：append-only 可观测性，不参与状态机决策） ----------

#: 活动 kind 受控词表（Issue #169）：Dispatcher 生命周期事件与适配器动作事件
#: 共用一表，dashboard 按 kind 区分；词表外 ValueError（调用方缺陷）。
ACTIVITY_KINDS = frozenset({
    "started", "heartbeat", "tool", "file", "test", "waiting",
    "resumed", "finished", "failed", "cancelled", "interrupted",
})

#: 动作类活动（适配器只在有真实事件源时上报；dashboard current_action
#: 取最近一条动作类活动，生命周期事件不冒充当前动作）。
ACTIVITY_ACTION_KINDS = frozenset({"tool", "file", "test"})

_ACTIVITY_LABEL_MAX = 120      # label 给人看的短句，超限截断
_ACTIVITY_DETAIL_MAX = 500     # detail 上限（与 side_effects 台账 500 截断同量级）
_ACTIVITY_KEEP_PER_TASK = 500  # 每任务保留上限，超出删最旧（防无限增长）
_ACTIVITY_QUERY_MAX = 500      # list_activities 单次读取硬上限
_HEARTBEAT_MIN_INTERVAL_S = 5.0  # 同一 run 心跳限频：最多每 5 秒一条

# 敏感字段脱敏（#169 落库前最后防线；适配器侧应先做路径相对化/入参最小化，
# 本层只拦截最常见的泄漏形态——不是完整 DLP，不存完整 prompt/密钥/令牌）。
# 键名允许任意 word/连字符前缀（openai_api_key=、OPENAI_API_KEY= 等前缀键不漏，
# `_`/`-` 与键名首字母间无词边界，故 \b 只能放在整个键前）；分隔符接受键尾/
# 值头可选引号（JSON 形态 "token": "xxx" 不漏）；值捕获组恒被 [redacted] 替换。
# 好例子边界：monkey= / tokenize= / keys= / donkey= 等普通词不含完整敏感键名
# 或键名后非分隔符，均不误伤（测试钉住）。
# #174 编目（已接受边界，本次不覆盖）：AWS 访问键（AKIA...）、postgres://
# user:pass@host 连接串、裸 JWT（无 Bearer 前缀）、PEM 私钥块、中文键名
# （如 密码=xxx）；见 docs/DECISION_LOG.tsv privacy-169-activity-boundary。
_SECRET_KV_RE = re.compile(
    r"(?i)\b([\w-]*?(?:api[_-]?key|access[_-]?token|auth[_-]?token"
    r"|refresh[_-]?token|token|secret|password|passwd|authorization"
    r"|cookie|session[_-]?key))"
    r"([\"']?\s*[:=]\s*[\"']?)(\S+)")
_SK_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")
_BEARER_RE = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{8,}")
_WS_RUN_RE = re.compile(r"\s+")
# 不可见字符剔除（先于空白折叠）：C0 控制符（\t\n\v\f\r 除外——留待折叠为
# 空格）+ DEL + C1 + 零宽/双向格式符（防 NUL/ANSI 转义/双向文本欺骗入库；
# 省略号 U+2026 不在剔除集，截断标记安全）。
_INVISIBLE_RE = re.compile(
    r"[\x00-\x08\x0e-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e"
    r"\u2060-\u2064\u2066-\u2069\ufeff]")


def _sanitize_activity_text(text: str, limit: int) -> str:
    """活动文本清洗：剔除不可见字符 → 折叠空白 → 敏感字段脱敏 → 截断（#169）。

    - C0 控制符/零宽/双向格式符剔除（挡 NUL、ANSI 转义、双向欺骗）；
    - 换行/连续空白折叠为单空格（挡大段输出块）；
    - key=value 形态密钥（含前缀键名与 JSON 引号形态）、sk- 长密钥、
      Bearer 令牌、裸 GitHub token 系（#174：ghp_/github_pat_/lsv2_ 等，
      共享 app/security.py::GITHUB_TOKEN_RE）→ [redacted]；
    - 超上限截断（尾附省略号，截断可见）。
    """
    out = _INVISIBLE_RE.sub("", str(text))
    out = _WS_RUN_RE.sub(" ", out).strip()
    # Bearer 先于 key=value：否则 "Authorization: Bearer <jwt>" 的 KV 规则会
    # 把 "Bearer" 当值吃掉，JWT 本体漏网
    out = _BEARER_RE.sub(r"\1[redacted]", out)
    out = _SECRET_KV_RE.sub(r"\1\2[redacted]", out)
    out = _SK_KEY_RE.sub("[redacted]", out)
    # 裸 GitHub token 系（#174）：无 key= 前缀也拦；置于 KV 之后——key=value
    # 形态值已被 KV 吃掉时本规则无剩余可匹配，不会二次替换
    out = GITHUB_TOKEN_RE.sub("[redacted]", out)
    if len(out) > limit:
        out = out[: limit - 1] + "…"
    return out


def _activity_row(row: Any) -> dict[str, Any]:
    """task_activity 行 → dict（列序与 SELECT 列表一致，单点防漂移）。"""
    return {"activity_id": row[0], "task_id": row[1], "run_id": row[2],
            "kind": row[3], "label": row[4], "detail": row[5],
            "created_at": row[6]}

TASK_TRANSITIONS: dict[str, set[str]] = {
    "queued": {"running", "cancelled", "failed", "waiting-approval", "interrupted"},
    "running": {"completed", "failed", "cancelled", "rejected", "interrupted", "waiting-approval"},
    "waiting-approval": {"running", "rejected", "cancelled"},
    "completed": {"reported", "queued"},
    "reported": {"queued"},
    "failed": {"queued"},
    "cancelled": {"queued"},
    "rejected": {"queued"},
    "interrupted": {"running", "completed", "waiting-approval", "queued", "cancelled"},
}

RUN_TRANSITIONS: dict[str, set[str]] = {
    "queued": {"running", "cancelled", "waiting-approval", "failed", "interrupted"},
    "running": {"completed", "failed", "cancelled", "rejected", "interrupted", "waiting-approval"},
    "waiting-approval": {"running", "rejected", "cancelled", "interrupted"},
    "completed": set(),
    "failed": set(),
    "cancelled": set(),
    "rejected": set(),
    "interrupted": {"running", "completed", "waiting-approval"},
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(
    task_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL UNIQUE,
    engine TEXT NOT NULL DEFAULT 'jarvis',
    engine_thread_id TEXT,
    workspace TEXT,
    sandbox_root TEXT,
    writes_authorized INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'queued',
    parent_task_id TEXT,
    instruction TEXT,
    result TEXT,
    error TEXT,
    reject_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    agent_id TEXT,
    engine_profile_id TEXT,
    engine_profile_version TEXT,
    engine_profile_hash TEXT,
    agent_snapshot_json TEXT,
    project_id TEXT,
    routing_decision_json TEXT,
    cli_path TEXT,
    cli_version TEXT
);
CREATE TABLE IF NOT EXISTS runs(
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
    approved_paths TEXT,
    wait_reason TEXT,
    wait_requested_at TEXT,
    decision TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY(task_id) REFERENCES tasks(task_id)
);
CREATE INDEX IF NOT EXISTS idx_runs_task ON runs(task_id, attempt);
CREATE TABLE IF NOT EXISTS notifications(
    notification_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notifications_task ON notifications(task_id, created_at);
CREATE TABLE IF NOT EXISTS task_activity(
    activity_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    label TEXT NOT NULL,
    detail TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY(task_id) REFERENCES tasks(task_id)
);
CREATE INDEX IF NOT EXISTS idx_activity_task ON task_activity(task_id, created_at);
CREATE INDEX IF NOT EXISTS idx_activity_run ON task_activity(run_id, created_at);
"""

NotifyFn = Callable[[dict[str, Any]], Awaitable[None]]


class InvalidTransition(Exception):
    """非法状态迁移（调用方按业务语义决定 409 或忽略）。"""


class TaskManager:
    def __init__(self, db_path, notify: NotifyFn | None = None, *,
                 clock: Callable[[], str] | None = None) -> None:
        self._db_path = str(db_path)
        self._notify = notify
        self._clock = clock or now_iso
        self._db: aiosqlite.Connection | None = None

    # ---------- 生命周期 ----------
    async def open(self) -> None:
        self._db = await aiosqlite.connect(self._db_path)
        await self._db.executescript(_SCHEMA)
        await self._db.commit()
        # 幂等迁移（票 02）：旧库补齐 writes_authorized 列
        async with self.db.execute("PRAGMA table_info(tasks)") as cur:
            cols = {r[1] for r in await cur.fetchall()}
        if "writes_authorized" not in cols:
            await self.db.execute(
                "ALTER TABLE tasks ADD COLUMN writes_authorized INTEGER NOT NULL DEFAULT 0"
            )
            await self.db.commit()
        # 票 08：Agent 身份 + 快照列（add-only 幂等迁移）
        await self._migrate_agent_columns(cols)
        # T18：旧库补齐 sandbox_root 列（add-only 幂等迁移；新库建表已含）
        if "sandbox_root" not in cols:
            await self.db.execute("ALTER TABLE tasks ADD COLUMN sandbox_root TEXT")
            await self.db.commit()
        # #22: 旧库补齐 cli_path/cli_version 列（add-only 幂等迁移; 新库建表已含）
        if "cli_path" not in cols:
            await self.db.execute("ALTER TABLE tasks ADD COLUMN cli_path TEXT")
            await self.db.commit()
        if "cli_version" not in cols:
            await self.db.execute("ALTER TABLE tasks ADD COLUMN cli_version TEXT")
            await self.db.commit()
        # #84：旧库补齐 runs.approved_paths 列（add-only 幂等迁移；新库建表已含）
        async with self.db.execute("PRAGMA table_info(runs)") as cur:
            run_cols = {r[1] for r in await cur.fetchall()}
        if "approved_paths" not in run_cols:
            await self.db.execute("ALTER TABLE runs ADD COLUMN approved_paths TEXT")
            await self.db.commit()
        # #84：一次性回填——历史 pending_op 信封拆两扁平列（幂等）。
        # 时序纪律：回填必须先于读侧切换生效；open() 是唯一 init 入口
        #（main.py lifespan 最先调用），返回前完成，读侧拿到的必是扁平形态。
        await self._backfill_pending_op_columns()

    async def _migrate_agent_columns(self, cols: set[str]) -> None:
        """幂等补齐 6 个 agent 列（旧库升级安全；新库建表已含）。"""
        for col in AGENT_TASK_COLUMNS:
            if col not in cols:
                await self.db.execute(f"ALTER TABLE tasks ADD COLUMN {col} TEXT")
                await self.db.commit()

    async def _backfill_pending_op_columns(self) -> None:
        """#84 一次性回填：历史 pending_op 信封拆两扁平列（幂等；#75 shim 先例）。

        旧形态 pending_op 列存信封 {"pending_op": {...}, "approved_paths": [...]}；
        新形态 pending_op 存真实操作、approved_paths 独立存已批准路径列表。
        幂等守卫：只处理 approved_paths IS NULL 且 pending_op IS NOT NULL 的行，
        重复 open 零副作用；已扁平形态（无信封键）只补 approved_paths='[]'，
        pending_op 不动。坏 JSON / 信封内层形态异常 → fail-soft 跳过不报错
        （回填是迁移辅助，不是正确性来源）。
        """
        async with self.db.execute(
            "SELECT run_id, pending_op FROM runs "
            "WHERE approved_paths IS NULL AND pending_op IS NOT NULL"
        ) as cur:
            rows = await cur.fetchall()
        for run_id, raw in rows:
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue  # fail-soft：坏 JSON 原样保留
            if not isinstance(data, dict):
                continue
            if "pending_op" in data or "approved_paths" in data:
                inner = data.get("pending_op")
                paths = data.get("approved_paths")
                if inner is not None and not isinstance(inner, dict):
                    continue  # fail-soft：信封内层非操作 dict，不动
                if not isinstance(paths, list):
                    paths = []
                await self.db.execute(
                    "UPDATE runs SET pending_op=?, approved_paths=? "
                    "WHERE run_id=? AND approved_paths IS NULL",
                    (json.dumps(inner, ensure_ascii=False) if inner is not None else None,
                     json.dumps(paths, ensure_ascii=False), run_id),
                )
            else:
                # 已扁平：pending_op 即真实操作（无信封可拆），只补 approved_paths
                await self.db.execute(
                    "UPDATE runs SET approved_paths='[]' "
                    "WHERE run_id=? AND approved_paths IS NULL",
                    (run_id,),
                )
        await self.db.commit()

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("TaskManager 尚未 open()")
        return self._db

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    async def _notify_event(self, event: dict[str, Any]) -> None:
        if self._notify is not None:
            await self._notify(event)

    # ---------- Task ----------
    async def create_task(
        self,
        *,
        instruction: str,
        engine: str = "jarvis",
        workspace: str | None = None,
        sandbox_root: str | None = None,
        parent_task_id: str | None = None,
        writes_authorized: bool = False,
        agent_id: str | None = None,
        project_id: str | None = None,
        engine_profile_id: str | None = None,
        engine_profile_version: str | None = None,
        engine_profile_hash: str | None = None,
        agent_snapshot: dict[str, Any] | None = None,
        cli_path: str | None = None,
        cli_version: str | None = None,
    ) -> dict[str, Any]:
        task_id = "T" + uuid.uuid4().hex[:12]
        ts = now_iso()
        run_id = "R" + uuid.uuid4().hex[:12]
        snapshot_json = (
            json.dumps(agent_snapshot, ensure_ascii=False) if agent_snapshot is not None else None
        )
        async with self.db.execute(
            "INSERT INTO tasks(task_id, seq, engine, workspace, sandbox_root, writes_authorized, status, "
            "parent_task_id, instruction, created_at, updated_at, agent_id, project_id, "
            "engine_profile_id, engine_profile_version, engine_profile_hash, agent_snapshot_json, "
            "cli_path, cli_version) "
            "VALUES(?, (SELECT COALESCE(MAX(seq),0)+1 FROM tasks), ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, engine, workspace, sandbox_root, 1 if writes_authorized else 0,
             parent_task_id, instruction, ts, ts,
             agent_id, project_id, engine_profile_id, engine_profile_version,
             engine_profile_hash, snapshot_json, cli_path, cli_version),
        ):
            pass
        await self._insert_run(run_id, task_id, 1, "queued", origin="submitted")
        await self.db.commit()
        await self._notify_event({"type": "task_state", "task_id": task_id, "from": None, "to": "queued"})
        task = await self.get_task(task_id)
        assert task is not None
        return task

    async def get_task(self, task_id: str) -> dict[str, Any] | None:
        async with self.db.execute(
            "SELECT task_id, seq, engine, engine_thread_id, workspace, sandbox_root, writes_authorized, status, "
            "parent_task_id, instruction, result, error, reject_reason, created_at, updated_at, agent_id, engine_profile_id, engine_profile_version, engine_profile_hash, agent_snapshot_json, project_id, routing_decision_json, "
            "cli_path, cli_version "
            "FROM tasks WHERE task_id=?",
            (task_id,),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        task = self._task_row(row)
        task["runs"] = await self.get_runs(task_id)
        task["notifications"] = await self.get_notifications(task_id)
        return task

    async def list_tasks(self) -> list[dict[str, Any]]:
        async with self.db.execute(
            "SELECT task_id, seq, engine, engine_thread_id, workspace, sandbox_root, writes_authorized, status, "
            "parent_task_id, instruction, result, error, reject_reason, created_at, updated_at, agent_id, engine_profile_id, engine_profile_version, engine_profile_hash, agent_snapshot_json, project_id, routing_decision_json, "
            "cli_path, cli_version "
            "FROM tasks ORDER BY seq DESC"
        ) as cur:
            rows = await cur.fetchall()
        out = [self._task_row(r) for r in rows]
        for t in out:
            t["runs"] = await self.get_runs(t["task_id"])
        return out

    @staticmethod
    def _task_row(row: tuple) -> dict[str, Any]:
        cols = ("task_id", "seq", "engine", "engine_thread_id", "workspace", "sandbox_root", "writes_authorized",
                "status", "parent_task_id", "instruction", "result", "error", "reject_reason",
                "created_at", "updated_at", "agent_id", "engine_profile_id",
                "engine_profile_version", "engine_profile_hash", "agent_snapshot_json", "project_id",
                "routing_decision_json", "cli_path", "cli_version")
        d = dict(zip(cols, row))
        d["writes_authorized"] = bool(d["writes_authorized"])
        raw_snapshot = d.pop("agent_snapshot_json")
        d["agent_snapshot"] = json.loads(raw_snapshot) if raw_snapshot else None
        raw_routing = d.pop("routing_decision_json")
        d["routing_decision"] = json.loads(raw_routing) if raw_routing else None
        return d

    async def _insert_run(self, run_id: str, task_id: str, attempt: int, state: str, *,
                           origin: str = "submitted", queue_position: int | None = None) -> None:
        await self.db.execute(
            "INSERT INTO runs(run_id, task_id, attempt, state, origin, queue_position, created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (run_id, task_id, attempt, state, origin, queue_position, now_iso()),
        )

    async def get_run(self, run_id: str) -> dict[str, Any] | None:
        async with self.db.execute(
            "SELECT run_id, task_id, attempt, state, origin, queue_position, started_at, finished_at, "
            "result, error, side_effects, pending_op, approved_paths, wait_reason, wait_requested_at, decision, created_at "
            "FROM runs WHERE run_id=?",
            (run_id,),
        ) as cur:
            row = await cur.fetchone()
        return self._run_row(row) if row else None

    @staticmethod
    def _run_row(row: tuple) -> dict[str, Any]:
        cols = ("run_id", "task_id", "attempt", "state", "origin", "queue_position", "started_at", "finished_at",
                "result", "error", "side_effects", "pending_op", "approved_paths", "wait_reason", "wait_requested_at", "decision", "created_at")
        d = dict(zip(cols, row))
        d["side_effects"] = json.loads(d["side_effects"] or "[]")
        d["pending_op"] = json.loads(d["pending_op"]) if d["pending_op"] else None
        d["approved_paths"] = json.loads(d["approved_paths"] or "[]")
        return d

    async def get_runs(self, task_id: str) -> list[dict[str, Any]]:
        async with self.db.execute(
            "SELECT run_id, task_id, attempt, state, origin, queue_position, started_at, finished_at, "
            "result, error, side_effects, pending_op, approved_paths, wait_reason, wait_requested_at, decision, created_at "
            "FROM runs WHERE task_id=? ORDER BY attempt",
            (task_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [self._run_row(r) for r in rows]

    # ---------- 状态迁移（带状态守卫，原子） ----------
    async def transition_task(self, task_id: str, to_state: str, *,
                               from_states: set[str] | None = None, **fields: Any) -> bool:
        allowed = from_states if from_states is not None else (
            {s for s, targets in TASK_TRANSITIONS.items() if to_state in targets}
        )
        if not allowed:
            raise InvalidTransition(f"无合法来源状态可迁移到 {to_state}")
        placeholders = ",".join("?" for _ in allowed)
        sets = ", ".join(f"{k}=?" for k in fields)
        sql = f"UPDATE tasks SET status=?{', ' + sets if sets else ''}, updated_at=? WHERE task_id=? AND status IN ({placeholders})"
        params: list[Any] = [to_state, *(fields.values()), now_iso(), task_id, *allowed]
        async with self.db.execute(sql, params) as cur:
            changed = cur.rowcount > 0
        await self.db.commit()
        if not changed:
            return False
        await self._notify_event({"type": "task_state", "task_id": task_id, "to": to_state, **fields})
        return True

    async def transition_run(self, run_id: str, to_state: str, *,
                              from_states: set[str] | None = None, **fields: Any) -> bool:
        allowed = from_states if from_states is not None else (
            {s for s, targets in RUN_TRANSITIONS.items() if to_state in targets}
        )
        placeholders = ",".join("?" for _ in allowed)
        sets = ", ".join(f"{k}=?" for k in fields)
        sql = f"UPDATE runs SET state=?{', ' + sets if sets else ''} WHERE run_id=? AND state IN ({placeholders})"
        params: list[Any] = [to_state, *(fields.values()), run_id, *allowed]
        async with self.db.execute(sql, params) as cur:
            changed = cur.rowcount > 0
        await self.db.commit()
        if changed:
            await self._notify_event({"type": "run_state", "run_id": run_id, "to": to_state, **fields})
        return changed

    async def set_task_thread(self, task_id: str, engine_thread_id: str) -> None:
        """引擎建 Thread 后立即写库（票 01 验收项，不等任务结束）。"""
        await self.db.execute(
            "UPDATE tasks SET engine_thread_id=?, updated_at=? WHERE task_id=?",
            (engine_thread_id, now_iso(), task_id),
        )
        await self.db.commit()
        await self._notify_event({
            "type": "task_state", "task_id": task_id, "to": "thread-bound",
            "engine_thread_id": engine_thread_id,
        })

    async def set_task_workspace(self, task_id: str, workspace: str) -> None:
        """任务级 workspace 自动分配（票 02：未显式指定时落 ld_workspace_dir/<task_id>）。"""
        await self.db.execute(
            "UPDATE tasks SET workspace=?, updated_at=? WHERE task_id=?",
            (workspace, now_iso(), task_id),
        )
        await self.db.commit()

    # ---------- Side-Effect Ledger（追加式，从不回滚） ----------
    async def append_side_effect(self, run_id: str, effect: dict[str, Any]) -> list[dict[str, Any]]:
        run = await self.get_run(run_id)
        assert run is not None
        ledger = run["side_effects"]
        ledger.append(effect)
        await self.db.execute("UPDATE runs SET side_effects=? WHERE run_id=?",
                               (json.dumps(ledger, ensure_ascii=False), run_id))
        await self.db.commit()
        return ledger

    # ---------- Activity 上报（task_activity，#169：append-only 可观测性） ----------
    async def append_activity(self, task_id: str, run_id: str, kind: str,
                              label: str,
                              detail: str | None = None) -> dict[str, Any] | None:
        """追加一条活动（#169）。

        - kind 必须在 ACTIVITY_KINDS 受控词表内（词表外 ValueError——调用方
          缺陷；RunHooks.activity 有 fail-soft 层兜住，不外抛拖垮任务）；
        - label/detail 清洗 + 截断后落库（_sanitize_activity_text：不存完整
          prompt/密钥/令牌/完整工具参数/大段输出）；
        - 心跳限频：同一 run 最多每 5 秒一条，窗口内跳过返回 None（不报错、
          不重试——不许无限重试写库）；
        - 保留上限：写入后任务活动数超 _ACTIVITY_KEEP_PER_TASK 删最旧。

        返回落库行；被限频跳过的心跳返回 None。created_at 走注入 clock
        （测试可确定化限频窗口）。
        """
        if kind not in ACTIVITY_KINDS:
            raise ValueError(f"unknown activity kind: {kind!r}")
        clean_label = _sanitize_activity_text(label, _ACTIVITY_LABEL_MAX)
        if not clean_label:
            raise ValueError("activity label 不得为空")
        clean_detail = (_sanitize_activity_text(detail, _ACTIVITY_DETAIL_MAX)
                        if detail is not None else None)
        created = self._clock()
        if kind == "heartbeat" and await self._heartbeat_too_soon(run_id, created):
            return None
        row = {"activity_id": "A" + uuid.uuid4().hex[:12],
               "task_id": task_id, "run_id": run_id, "kind": kind,
               "label": clean_label, "detail": clean_detail,
               "created_at": created}
        await self.db.execute(
            "INSERT INTO task_activity(activity_id, task_id, run_id, kind,"
            " label, detail, created_at) VALUES(?,?,?,?,?,?,?)",
            (row["activity_id"], task_id, run_id, kind, row["label"],
             row["detail"], created),
        )
        await self.db.commit()
        await self._prune_activities(task_id)
        return row

    async def _heartbeat_too_soon(self, run_id: str, created: str) -> bool:
        """同一 run 心跳限频（#169）：距上一条心跳不足 5 秒 → True（跳过本条）。"""
        async with self.db.execute(
            "SELECT created_at FROM task_activity"
            " WHERE run_id=? AND kind='heartbeat' ORDER BY rowid DESC LIMIT 1",
            (run_id,),
        ) as cur:
            row = await cur.fetchone()
        if row is None or not row[0]:
            return False
        try:
            last = datetime.fromisoformat(row[0])
            now = datetime.fromisoformat(created)
        except (ValueError, TypeError):
            return False  # 历史时间戳不可解析 → 不拦（宁可多记，不误杀心跳）
        return (now - last).total_seconds() < _HEARTBEAT_MIN_INTERVAL_S

    async def _prune_activities(self, task_id: str) -> None:
        """每任务保留上限（#169）：超限删最旧（rowid = append 序）。"""
        async with self.db.execute(
            "SELECT COUNT(*) FROM task_activity WHERE task_id=?", (task_id,)
        ) as cur:
            row = await cur.fetchone()
        count = int(row[0]) if row else 0
        if count <= _ACTIVITY_KEEP_PER_TASK:
            return
        await self.db.execute(
            "DELETE FROM task_activity WHERE task_id=? AND activity_id NOT IN"
            " (SELECT activity_id FROM task_activity WHERE task_id=?"
            " ORDER BY rowid DESC LIMIT ?)",
            (task_id, task_id, _ACTIVITY_KEEP_PER_TASK),
        )
        await self.db.commit()

    async def activity_summary(self, task_id: str) -> dict[str, Any]:
        """单任务活动摘要（#169）：dashboard 快照只消费本摘要，不碰全量流水。

        返回 latest（任意 kind 最近一条）/ latest_action（最近一条
        tool/file/test）/ last_heartbeat_at / last_activity_at；无活动全 None。
        """
        latest = await self._latest_activity(task_id)
        action = await self._latest_activity(task_id, ACTIVITY_ACTION_KINDS)
        heartbeat = await self._latest_activity(task_id, {"heartbeat"})
        return {
            "latest": latest,
            "latest_action": action,
            "last_heartbeat_at": heartbeat["created_at"] if heartbeat else None,
            "last_activity_at": latest["created_at"] if latest else None,
        }

    async def _latest_activity(
            self, task_id: str, kinds: frozenset[str] | None = None,
    ) -> dict[str, Any] | None:
        sql = ("SELECT activity_id, task_id, run_id, kind, label, detail,"
               " created_at FROM task_activity WHERE task_id=?")
        params: list[Any] = [task_id]
        if kinds is not None:
            sql += " AND kind IN (" + ",".join("?" for _ in kinds) + ")"
            params.extend(sorted(kinds))
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT 1"
        async with self.db.execute(sql, tuple(params)) as cur:
            row = await cur.fetchone()
        return _activity_row(row) if row else None

    async def list_activities(self, *, task_id: str | None = None,
                              run_id: str | None = None,
                              limit: int = 100) -> list[dict[str, Any]]:
        """按需读取活动流水（#169：详情/时间线按需读取并设上限；新→旧）。"""
        limit = max(1, min(int(limit), _ACTIVITY_QUERY_MAX))
        sql = ("SELECT activity_id, task_id, run_id, kind, label, detail,"
               " created_at FROM task_activity")
        conds: list[str] = []
        params: list[Any] = []
        if task_id is not None:
            conds.append("task_id=?")
            params.append(task_id)
        if run_id is not None:
            conds.append("run_id=?")
            params.append(run_id)
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        params.append(limit)
        async with self.db.execute(sql, tuple(params)) as cur:
            rows = await cur.fetchall()
        return [_activity_row(r) for r in rows]

    # ---------- Followup（追问/重试：新 Run，不覆盖旧 Run） ----------
    async def followup_task(self, task_id: str, instruction: str) -> dict[str, Any]:
        task = await self.get_task(task_id)
        if task is None:
            raise KeyError(task_id)
        if task["status"] in TASK_ACTIVE_STATES:
            raise InvalidTransition(f"任务 {task_id} 当前处于 {task['status']}，不能追问")
        runs = await self.get_runs(task_id)
        attempt = len(runs) + 1
        run_id = "R" + uuid.uuid4().hex[:12]
        await self._insert_run(run_id, task_id, attempt, "queued",
                                origin="followup", queue_position=await self.queued_count())
        await self.transition_task(task_id, "queued", from_states={task["status"]}, instruction=instruction)
        await self._notify_event({"type": "task_state", "task_id": task_id, "to": "queued",
                                  "new_run_id": run_id, "attempt": attempt})
        t = await self.get_task(task_id)
        assert t is not None
        return t

    async def queued_count(self) -> int:
        async with self.db.execute("SELECT COUNT(*) FROM runs WHERE state='queued'") as cur:
            row = await cur.fetchone()
        return int(row[0]) if row else 0

    # ---------- 通知 ----------
    async def add_notification(self, task_id: str, kind: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        nid = "N" + uuid.uuid4().hex[:12]
        await self.db.execute(
            "INSERT INTO notifications(notification_id, task_id, kind, payload, created_at) VALUES(?,?,?,?,?)",
            (nid, task_id, kind, json.dumps(payload or {}, ensure_ascii=False), now_iso()),
        )
        await self.db.commit()
        await self._notify_event({"type": "notification", "notification_id": nid,
                                  "task_id": task_id, "kind": kind, "payload": payload or {}})
        return {"notification_id": nid, "task_id": task_id, "kind": kind, "payload": payload or {}}

    async def get_notifications(self, task_id: str) -> list[dict[str, Any]]:
        async with self.db.execute(
            "SELECT notification_id, task_id, kind, payload, created_at FROM notifications "
            "WHERE task_id=? ORDER BY created_at",
            (task_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [
            {"notification_id": r[0], "task_id": r[1], "kind": r[2],
             "payload": json.loads(r[3] or "{}"), "created_at": r[4]}
            for r in rows
        ]

    # ---------- 调度器取件 ----------
    async def next_queued_run(self, exclude_tasks: set[str]) -> dict[str, Any] | None:
        """FIFO：按任务创建序（seq）+ attempt 取最早的 queued Run；
        exclude_tasks 中的任务（同 Thread 正在跑/等待中）被跳过，实现同 Thread 串行化。"""
        if exclude_tasks:
            ph = ",".join("?" for _ in exclude_tasks)
            sql = (f"SELECT r.run_id FROM runs r JOIN tasks t ON t.task_id=r.task_id "
                   f"WHERE r.state='queued' AND r.task_id NOT IN ({ph}) ORDER BY t.seq, r.attempt LIMIT 1")
            params: list[Any] = list(exclude_tasks)
        else:
            sql = ("SELECT r.run_id FROM runs r JOIN tasks t ON t.task_id=r.task_id "
                   "WHERE r.state='queued' ORDER BY t.seq, r.attempt LIMIT 1")
            params = []
        async with self.db.execute(sql, params) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        run = await self.get_run(row[0])
        assert run is not None
        return run

    async def incomplete_tasks(self) -> list[dict[str, Any]]:
        """重启核对（票 04）输入：所有未进入终态的任务。"""
        states = sorted(TASK_ACTIVE_STATES)
        ph = ",".join("?" for _ in states)
        async with self.db.execute(
            f"SELECT task_id, seq, engine, engine_thread_id, workspace, sandbox_root, writes_authorized, status, parent_task_id, "
            f"instruction, result, error, reject_reason, created_at, updated_at, agent_id, engine_profile_id, engine_profile_version, engine_profile_hash, agent_snapshot_json, project_id, routing_decision_json FROM tasks "
            f"WHERE status IN ({ph}) ORDER BY seq",
            states,
        ) as cur:
            rows = await cur.fetchall()
        out = [self._task_row(r) for r in rows]
        for t in out:
            t["runs"] = await self.get_runs(t["task_id"])
        return out

    # ---------- 审批挂起/恢复 ----------
    async def suspend_run(self, run_id: str, *, wait_reason: str, pending_op: dict[str, Any] | None,
                           approved_paths: list[str]) -> None:
        # #84：扁平两列各写各的——pending_op 存真实操作（无操作落 NULL），
        # approved_paths 独立存 JSON 数组（信封结构已拆除，历史行由 open() 回填）
        ts = self._clock()
        await self.db.execute(
            "UPDATE runs SET state='waiting-approval', wait_reason=?, wait_requested_at=?, pending_op=?, "
            "approved_paths=?, decision='pending', origin=COALESCE(origin,'submitted') WHERE run_id=?",
            (wait_reason, ts,
             json.dumps(pending_op, ensure_ascii=False) if pending_op is not None else None,
             json.dumps(list(approved_paths or []), ensure_ascii=False), run_id),
        )
        await self.db.commit()
        await self._notify_event({"type": "run_state", "run_id": run_id, "to": "waiting-approval",
                                  "wait_reason": wait_reason})

    async def resume_wait_for_approved_path(self, run_id: str, paths: list[str]) -> None:
        run = await self.get_run(run_id)
        assert run is not None
        # #84：approved_paths 独立列（_run_row 已解为 list），合并去重排序写回
        merged = sorted(set(run["approved_paths"]) | set(paths))
        await self.db.execute("UPDATE runs SET approved_paths=? WHERE run_id=?",
                               (json.dumps(merged, ensure_ascii=False), run_id))
        await self.db.commit()

    # ---------- 票 03：审批查询与决策 ----------
    async def waiting_runs(self) -> list[dict[str, Any]]:
        """全部 waiting-approval Run（审批门禁清扫/待审列表）。"""
        async with self.db.execute(
            "SELECT run_id, task_id, attempt, state, origin, queue_position, started_at, finished_at, "
            "result, error, side_effects, pending_op, approved_paths, wait_reason, wait_requested_at, decision, created_at "
            "FROM runs WHERE state='waiting-approval' ORDER BY wait_requested_at, created_at"
        ) as cur:
            rows = await cur.fetchall()
        return [self._run_row(r) for r in rows]

    async def decide_run(self, run_id: str, decision: str) -> bool:
        """审批决策写入 run；仅 waiting-approval 可写，并发落空返回 False。"""
        async with self.db.execute(
            "UPDATE runs SET decision=? WHERE run_id=? AND state='waiting-approval'",
            (decision, run_id),
        ) as cur:
            changed = cur.rowcount > 0
        await self.db.commit()
        return changed

    # ---------- 活跃任务集（票 01：同 Thread 并发执行串行化） ----------
    async def active_task_ids(self) -> set[str]:
        """当前有 running/waiting-approval Run 的 task_id；调度跳过它们（同 Thread 串行）。"""
        async with self.db.execute(
            "SELECT DISTINCT task_id FROM runs WHERE state IN ('running', 'waiting-approval')"
        ) as cur:
            rows = await cur.fetchall()
        return {r[0] for r in rows}


class ResultApplier:
    """结果应用器（#83）：「Run 到达终态/挂起」处置的单一 owner。

    收拢原手搓在五处的 run 迁移 + task 迁移 + 带台账通知三件套
    （dispatcher `_finish`/`_fail`/`_suspend`/`_on_cancel`、reconcile 两分支、
    approval 拒绝路径）；状态机守卫仍在 TaskManager（本类只编排，不绕守卫）。

    统一语义（表驱动测试见 tests/test_result_applier.py）：
    - run 迁移先行；task 迁移与通知仅在 run 迁移落地时发生（防并发决策下
      run 未动而 task 被误迁/通知重发）；
    - `apply_rejected` 例外：run 迁移失败上抛 InvalidTransition（审批流映 409），
      返回值表示 task 迁移是否落地；
    - 挂起处置复用 `TaskManager.suspend_run`（无条件写；pending_op/approved_paths
      已是扁平两列，#84）。
    """

    def __init__(self, tm: TaskManager, *, clock: Callable[[], str] | None = None) -> None:
        self._tm = tm
        self._clock = clock or now_iso

    async def apply_completed(self, run_id: str, task_id: str, result: str) -> bool:
        """Run/Task → completed + task_completed 通知；返回 task 迁移是否落地。"""
        if not await self._tm.transition_run(
            run_id, "completed", result=result, finished_at=self._clock()
        ):
            return False
        if not await self._tm.transition_task(task_id, "completed", result=result):
            return False
        await self._tm.add_notification(
            task_id, "task_completed", {"run_id": run_id, "result": result}
        )
        return True

    async def apply_failed(self, run_id: str, task_id: str, error: str) -> bool:
        """Run/Task → failed + task_failed 通知；返回 task 迁移是否落地。"""
        if not await self._tm.transition_run(
            run_id, "failed", error=error, finished_at=self._clock()
        ):
            return False
        if not await self._tm.transition_task(task_id, "failed", error=error):
            return False
        await self._tm.add_notification(
            task_id, "task_failed", {"run_id": run_id, "error": error}
        )
        return True

    async def apply_rejected(self, run_id: str, task_id: str, *, reason: str,
                             wait_reason: str | None = None,
                             side_effects: list[dict[str, Any]] | None = None) -> bool:
        """Run/Task → rejected + task_rejected 通知（payload 带 Side-Effect Ledger）。

        run 迁移失败（并发批准/取消已胜出）上抛 InvalidTransition，由审批流
        映射 409 / 清扫循环跳过；返回 task 迁移是否落地（通知随之）。
        """
        if not await self._tm.transition_run(
            run_id, "rejected", error=f"已拒绝：{reason}", finished_at=self._clock()
        ):
            raise InvalidTransition(f"Run {run_id} 已不处于 waiting-approval（并发决策胜出）")
        if not await self._tm.transition_task(task_id, "rejected", reject_reason=reason):
            return False
        await self._tm.add_notification(task_id, "task_rejected", {
            "run_id": run_id,
            "reject_reason": reason,
            "wait_reason": wait_reason,
            "side_effects": side_effects or [],
        })
        return True

    async def apply_cancelled(self, run_id: str, task_id: str, *, error: str) -> bool:
        """Run/Task → cancelled（用户取消）；无通知（task_cancelled 台账通知
        属 Dispatcher.cancel_task 的用户 API 编排，不在本类）。"""
        return await self._apply_stop(run_id, task_id, "cancelled", error)

    async def apply_interrupted(self, run_id: str, task_id: str, *, error: str) -> bool:
        """Run/Task → interrupted（服务关停）；无通知。"""
        return await self._apply_stop(run_id, task_id, "interrupted", error)

    async def _apply_stop(self, run_id: str, task_id: str, target: str, error: str) -> bool:
        if not await self._tm.transition_run(
            run_id, target, error=error, finished_at=self._clock()
        ):
            return False
        return await self._tm.transition_task(task_id, target)

    async def apply_suspended(self, run_id: str, task_id: str, *, wait_reason: str,
                              pending_op: dict[str, Any] | None,
                              approved_paths: list[str]) -> bool:
        """Run 挂起（waiting-approval）+ task → waiting-approval + approval_requested 通知。

        suspend_run 无条件写（扁平两列，#84）；通知仅在 task 迁移落地时发出
        （reconcile 既有语义，防 task 已 waiting-approval 时通知重发）。
        """
        await self._tm.suspend_run(
            run_id, wait_reason=wait_reason,
            pending_op=pending_op, approved_paths=approved_paths,
        )
        if not await self._tm.transition_task(task_id, "waiting-approval"):
            return False
        await self._tm.add_notification(task_id, "approval_requested", {
            "run_id": run_id,
            "wait_reason": wait_reason,
            "pending_op": pending_op,
            "approved_paths": approved_paths,
        })
        return True

    async def fallback_report(self, task_id: str) -> bool:
        """显式兜底路径：completed → reported。

        主路径是 followup.handle_task_event 的确定性闭环（#83 不改）；本方法
        是 followup 推送失败（任务卡 completed）时的兜底，由 GET /api/tasks/{id}
        路由调用——写处置归本类，GET 路由不手搓状态迁移。
        """
        return await self._tm.transition_task(task_id, "reported")
