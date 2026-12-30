"""Agent Catalog：持久化 + 状态机（复用既有 tasks.db，aiosqlite）。

#86：工厂角色内建身份（captain/reviewer/planner）的播种路径归一到本模块——
静态 _BUILTIN_AGENTS 与动态工厂角色描述符/ensure_* 同属 builtin 单一来源
（见文件末尾「工厂角色内建身份」节）；原 app/factory/scheduler.py 的身份层
已移入本模块，调用方（main/intake/triage/testing 与测试）改从本模块直接 import。

设计基线：docs/agent-organization/02-agent-catalog-design.md（方案 §4/§5）。
纪律：
- 幂等 add-only 迁移（先例 TaskManager.open()），旧库/重复 open 安全；
- Provider Snapshot（agent_catalog 行）与 Local Override（agent_overrides）分离，
  同步永不覆盖 override；缺失源只降状态（stale/unavailable），永不删行；
- 状态机守卫：仅 available 可进入路由候选（路由器在 app/agents/router.py，票 11）。
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import aiosqlite

from app.settings import get_settings
from app.timeutil import now_iso

AGENT_STATUSES = (
    "discovered",
    "pending_review",
    "available",
    "disabled",
    "stale",
    "unavailable",
    "rejected",
)

AGENT_STATUS_TRANSITIONS: dict[str, set[str]] = {
    "discovered": {"pending_review", "available", "unavailable"},
    "pending_review": {"available", "rejected", "disabled", "stale", "unavailable"},
    "available": {"disabled", "pending_review", "stale", "unavailable", "rejected"},
    "disabled": {"available", "pending_review", "stale", "unavailable", "rejected"},
    "stale": {"available", "pending_review", "unavailable", "disabled"},
    "unavailable": {"discovered", "pending_review", "available"},
    "rejected": {"pending_review", "available"},
}

INVOCATION_MODES = ("direct", "delegated_only", "default", "metadata_only")
PROJECT_TRUST_STATES = ("pending", "trusted", "revoked")


def _agent_actions(agent: dict[str, Any]) -> list[str]:
    """#127：按 Agent 当前状态发布可行动作清单（前端只渲染清单内按钮）。

    派生与 transition_agent 守卫同源（AGENT_STATUS_TRANSITIONS），消灭必然
    409 的入口：approve ⇔ "available" 在当前状态的目标集，reject ⇔ "rejected"
    在目标集。启停走 set_override 不经状态机、恒合法——随当前 override.enabled
    位发布 enable/disable 之一（无 override 行 = 缺省启用），保持现语义。
    """
    allowed = AGENT_STATUS_TRANSITIONS.get(agent["discovery_status"], set())
    actions: list[str] = []
    if "available" in allowed:
        actions.append("approve")
    if "rejected" in allowed:
        actions.append("reject")
    override = agent.get("override") or {}
    actions.append("disable" if override.get("enabled", True) else "enable")
    return actions


# 内建种子（能力矩阵审计结论，docs/agent-organization/01）：
# Jarvis 无 profile API → 只有 default；Codex 0.170.0 无 --agent，内建 default=direct。
# #51：opencode / cline 接入目录（沿用既有种子形态，幂等 upsert）；两者的 discovery
# provider 如实上报 discovery_unsupported（无 profile 清单 API，不发明），
# 内建种子即其唯一内建来源（旧库升级安全：新增行 insert 为 available/trusted）。
_BUILTIN_AGENTS: list[dict[str, Any]] = [
    {"agent_id": "jarvis:default", "engine": "jarvis", "engine_profile_id": "default",
     "name": "Jarvis 默认", "description": "create_jarvis(workspace, checkpointer) 直连",
     "source_scope": "builtin", "source_id": "default", "invocation_mode": "direct"},
    {"agent_id": "codex:default", "engine": "codex", "engine_profile_id": "default",
     "name": "Codex 默认", "description": "codex exec 顶层执行（read-only / workspace-write）",
     "source_scope": "builtin", "source_id": "default", "invocation_mode": "direct"},
    {"agent_id": "codex:worker", "engine": "codex", "engine_profile_id": "worker",
     "name": "Codex Worker", "description": "Codex 内建 worker（仅可被上层委派）",
     "source_scope": "builtin", "source_id": "worker", "invocation_mode": "delegated_only"},
    {"agent_id": "codex:explorer", "engine": "codex", "engine_profile_id": "explorer",
     "name": "Codex Explorer", "description": "Codex 内建 explorer（仅可被上层委派）",
     "source_scope": "builtin", "source_id": "explorer", "invocation_mode": "delegated_only"},
    {"agent_id": "opencode:default", "engine": "opencode", "engine_profile_id": "default",
     "name": "OpenCode 默认", "description": "opencode run headless 直连（只读基线；写操作需显式授权）",
     "source_scope": "builtin", "source_id": "default", "invocation_mode": "direct"},
    {"agent_id": "cline:default", "engine": "cline", "engine_profile_id": "default",
     "name": "Cline 默认", "description": "cline CLI 直连",
     "source_scope": "builtin", "source_id": "default", "invocation_mode": "direct"},
]

_CATALOG_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_catalog(
    agent_id TEXT PRIMARY KEY,
    engine TEXT NOT NULL,
    engine_profile_id TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT,
    source_scope TEXT NOT NULL,
    source_id TEXT NOT NULL,
    project_id TEXT,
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
CREATE TABLE IF NOT EXISTS agent_overrides(
    agent_id TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 1,
    alias TEXT,
    extra_capabilities TEXT NOT NULL DEFAULT '[]',
    routing_priority INTEGER NOT NULL DEFAULT 0,
    auto_route_allowed INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_sync_runs(
    sync_id TEXT PRIMARY KEY,
    scope TEXT,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    discovered INTEGER NOT NULL DEFAULT 0,
    changed INTEGER NOT NULL DEFAULT 0,
    missing INTEGER NOT NULL DEFAULT 0,
    pending_review INTEGER NOT NULL DEFAULT 0,
    errors TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS projects(
    project_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    root_path TEXT NOT NULL,
    canonical_root TEXT NOT NULL,
    trust_state TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

_ROW_COLS = (
    "agent_id, engine, engine_profile_id, name, description, source_scope, source_id,"
    " source_path, capabilities, invocation_mode, profile_version, profile_hash,"
    " discovery_status, trust_state, metadata, created_at, updated_at"
)


class InvalidAgentTransition(Exception):
    """非法 Agent 状态迁移（调用方按业务语义决定 409 或忽略）。"""


def _row_to_dict(row) -> dict[str, Any]:
    d = dict(row)
    for k in ("capabilities", "metadata"):
        if isinstance(d.get(k), str):
            try:
                d[k] = json.loads(d[k])
            except (ValueError, TypeError):
                d[k] = {}
    return d


def _descriptor_project_id(desc: dict[str, Any]) -> str | None:
    """#96：project-scope agent 的 project_id——descriptor.metadata 为唯一来源。

    与 _migrate_project_id 回填语义一致（metadata.project_id 是权威）；
    非 project scope 或缺 project_id → None（列留空，demote 匹配不到，
    与旧 LIKE 语义一致）。
    """
    if desc.get("source_scope") != "project":
        return None
    meta = desc.get("metadata") or {}
    pid = meta.get("project_id") if isinstance(meta, dict) else None
    return str(pid) if pid else None


class AgentCatalog:
    """Agent Catalog 存储（挂既有 tasks.db，与 TaskManager 共享文件、各持连接）。"""

    def __init__(self, db_path, *, clock=None,
                 auto_enable_user_profiles: bool = False,
                 auto_enable_project_profiles: bool = False) -> None:
        self._db_path = str(db_path)
        self._clock = clock or now_iso
        self._auto_user = bool(auto_enable_user_profiles)
        self._auto_project = bool(auto_enable_project_profiles)
        self._db: aiosqlite.Connection | None = None

    # ---------- 生命周期 ----------
    async def open(self) -> None:
        """幂等：建表 + 内建种子；旧 tasks.db 升级安全（add-only）。"""
        self._db = await aiosqlite.connect(self._db_path)
        self._db.row_factory = aiosqlite.Row
        await self._db.executescript(_CATALOG_SCHEMA)
        await self._db.commit()
        # #96：旧库补齐 agent_catalog.project_id 列 + 索引 + 一次性回填（add-only 幂等迁移）
        await self._migrate_project_id()
        await self.seed_builtins()

    async def _migrate_project_id(self) -> None:
        """#96：project_id 列 + 索引幂等迁移（先例 TaskManager T18：新库建表已含列，旧库 ALTER）。

        索引不放进 _CATALOG_SCHEMA：executescript 阶段旧库还没有该列，
        CREATE INDEX 会失败——列/索引/回填统一在本迁移内按序完成。
        回填只填 NULL（天然幂等，重复 open 安全）：project-scope 行从 metadata JSON
        解出 project_id；metadata 坏 JSON 或缺 project_id → 保持 NULL（与旧 LIKE
        语义一致：匹配不到）。
        """
        async with self.db.execute("PRAGMA table_info(agent_catalog)") as cur:
            cols = {r[1] for r in await cur.fetchall()}
        if "project_id" not in cols:
            await self.db.execute("ALTER TABLE agent_catalog ADD COLUMN project_id TEXT")
            await self.db.commit()
        await self.db.execute(
            "CREATE INDEX IF NOT EXISTS idx_agent_catalog_project"
            " ON agent_catalog(source_scope, project_id)"
        )
        await self.db.commit()
        async with self.db.execute(
            "SELECT agent_id, metadata FROM agent_catalog"
            " WHERE source_scope='project' AND project_id IS NULL"
        ) as cur:
            rows = await cur.fetchall()
        for r in rows:
            try:
                meta = json.loads(r["metadata"]) if isinstance(r["metadata"], str) else r["metadata"]
            except (ValueError, TypeError):
                continue
            pid = meta.get("project_id") if isinstance(meta, dict) else None
            if pid:
                await self.db.execute(
                    "UPDATE agent_catalog SET project_id=? WHERE agent_id=?",
                    (str(pid), r["agent_id"]),
                )
        if rows:
            await self.db.commit()

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("AgentCatalog 尚未 open()")
        return self._db

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    # ---------- 内建种子 ----------
    async def seed_builtins(self) -> None:
        """幂等 upsert 6 个内建；rejected 的内建不强行拉回 available。"""
        for b in _BUILTIN_AGENTS:
            desc = {**b, "capabilities": {}, "metadata": {}, "profile_hash": "builtin",
                    "profile_version": "builtin", "source_path": None}
            await self._upsert_row(desc, change_kind="metadata", fresh_status="available")

    # ---------- 快照 upsert（Provider Snapshot） ----------
    async def _upsert_row(self, desc: dict[str, Any], *, change_kind: str,
                          fresh_status: str | None = None) -> dict[str, Any]:
        """upsert 一行快照。change_kind: metadata | behavior。

        行为性变更（profile_hash 变化 + behavior）把已路由过的 agent 拉回
        pending_review 重新审批；metadata-only 不改变状态。
        """
        now = self._clock()
        agent_id = desc["agent_id"]
        capabilities = json.dumps(desc.get("capabilities") or {}, ensure_ascii=False)
        metadata = json.dumps(desc.get("metadata") or {}, ensure_ascii=False)
        project_id = _descriptor_project_id(desc)  # #96：project scope 直接落列
        async with self.db.execute(
            "SELECT discovery_status FROM agent_catalog WHERE agent_id=?", (agent_id,)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            status = fresh_status or self._initial_status(desc.get("source_scope", "user"))
            trust = "trusted" if desc.get("source_scope") == "builtin" else "pending"
            await self.db.execute(
                """INSERT INTO agent_catalog(agent_id, engine, engine_profile_id, name,
                   description, source_scope, source_id, project_id, source_path, capabilities,
                   invocation_mode, profile_version, profile_hash, discovery_status,
                   trust_state, metadata, created_at, updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (agent_id, desc["engine"], desc["engine_profile_id"], desc["name"],
                 desc.get("description"), desc.get("source_scope", "user"),
                 desc.get("source_id", ""), project_id, desc.get("source_path"), capabilities,
                 desc.get("invocation_mode", "direct"), desc.get("profile_version"),
                 desc.get("profile_hash"), status, trust, metadata, now, now),
            )
        else:
            prev = row["discovery_status"]
            status = prev
            async with self.db.execute(
                "SELECT profile_hash FROM agent_catalog WHERE agent_id=?", (agent_id,)
            ) as cur:
                r2 = await cur.fetchone()
                stored_hash = r2["profile_hash"] if r2 else None
            behavior = (
                change_kind == "behavior"
                and stored_hash != desc.get("profile_hash")
                and prev in ("available", "disabled", "stale")
            )
            if behavior:
                status = "pending_review"
            await self.db.execute(
                """UPDATE agent_catalog SET engine=?, engine_profile_id=?, name=?,
                   description=?, source_path=?, capabilities=?, invocation_mode=?,
                   profile_version=?, profile_hash=?, discovery_status=?, metadata=?,
                   project_id=?, updated_at=? WHERE agent_id=?""",
                (desc["engine"], desc["engine_profile_id"], desc["name"],
                 desc.get("description"), desc.get("source_path"), capabilities,
                 desc.get("invocation_mode", "direct"), desc.get("profile_version"),
                 desc.get("profile_hash"), status, metadata, project_id, now, agent_id),
            )
        await self.db.commit()
        return await self.get_agent(agent_id)

    def _initial_status(self, source_scope: str) -> str:
        if source_scope == "builtin":
            return "available"
        if source_scope == "user" and self._auto_user:
            return "available"
        if source_scope == "project" and self._auto_project:
            return "available"
        return "pending_review"

    async def upsert_agent(self, descriptor: dict[str, Any], *, change_kind: str = "metadata") -> dict[str, Any]:
        """对外入口：discovery/sync 提供快照 upsert（descriptor 字段见设计文档 §4.3）。"""
        return await self._upsert_row(descriptor, change_kind=change_kind)

    # ---------- 缺失处理（永不删行） ----------
    async def mark_missing(self, agent_ids: list[str]) -> list[dict[str, Any]]:
        """同步源缺失：曾可路由 → stale；否则 → unavailable。已 unavailable 保持。"""
        out = []
        for aid in agent_ids:
            got = await self.get_agent(aid)
            if got is None:
                continue
            prev = got["discovery_status"]
            if prev == "unavailable":
                out.append(got)
                continue
            to = "stale" if prev in ("available", "pending_review", "disabled") else "unavailable"
            row = await self.transition_agent(aid, to)
            out.append(row)
        return out

    # ---------- 查询（快照 + override 合并） ----------
    async def _merged(self, agent_id: str) -> dict[str, Any] | None:
        async with self.db.execute(
            f"SELECT {_ROW_COLS} FROM agent_catalog WHERE agent_id=?", (agent_id,)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        d = _row_to_dict(row)
        async with self.db.execute(
            "SELECT enabled, alias, extra_capabilities, routing_priority, auto_route_allowed"
            " FROM agent_overrides WHERE agent_id=?", (agent_id,)
        ) as cur:
            ov = await cur.fetchone()
        if ov:
            d["override"] = {
                "enabled": bool(ov["enabled"]),
                "alias": ov["alias"],
                "extra_capabilities": json.loads(ov["extra_capabilities"] or "[]"),
                "routing_priority": ov["routing_priority"],
                "auto_route_allowed": bool(ov["auto_route_allowed"]),
            }
            d["effective_status"] = "disabled" if not ov["enabled"] else d["discovery_status"]
        else:
            d["override"] = {}
            d["effective_status"] = d["discovery_status"]
        # #127：可行动作清单（get_agent/list_agents 共用 → 两个 GET 端点都带；
        # 与 transition_agent 守卫同源，前端按清单渲染按钮，不再恒显必败入口）
        d["actions"] = _agent_actions(d)
        return d

    async def get_agent(self, agent_id: str) -> dict[str, Any] | None:
        return await self._merged(agent_id)

    async def list_agents(self, status: str | None = None) -> list[dict[str, Any]]:
        sql = f"SELECT {_ROW_COLS} FROM agent_catalog"
        if status:
            rows = await (await self.db.execute(
                sql + " WHERE discovery_status=?", (status,))).fetchall()
        else:
            rows = await (await self.db.execute(sql)).fetchall()
        out = []
        for r in rows:
            d = await self._merged(r["agent_id"])
            out.append(d)
        return out

    # ---------- 状态机守卫 ----------
    async def transition_agent(self, agent_id: str, to_status: str) -> dict[str, Any]:
        if to_status not in AGENT_STATUSES:
            raise InvalidAgentTransition(f"未知状态 {to_status!r}")
        got = await self.get_agent(agent_id)
        if got is None:
            raise KeyError(agent_id)
        cur = got["discovery_status"]
        if to_status not in AGENT_STATUS_TRANSITIONS.get(cur, set()):
            raise InvalidAgentTransition(f"{agent_id}: {cur} → {to_status} 非法迁移")
        now = self._clock()
        await self.db.execute(
            "UPDATE agent_catalog SET discovery_status=?, updated_at=? WHERE agent_id=?",
            (to_status, now, agent_id),
        )
        if to_status == "available":  # 审批通过即建立信任（§4.6：仅 available 可路由）
            await self.db.execute(
                "UPDATE agent_catalog SET trust_state='trusted' WHERE agent_id=?", (agent_id,)
            )
        await self.db.commit()
        return await self.get_agent(agent_id)

    async def reject_agent(self, agent_id: str, *, trust_reject: bool = False) -> dict[str, Any]:
        got = await self.get_agent(agent_id)
        if got is None:
            raise KeyError(agent_id)
        if trust_reject:
            await self.db.execute(
                "UPDATE agent_catalog SET trust_state='rejected', updated_at=? WHERE agent_id=?",
                (self._clock(), agent_id),
            )
        return await self.transition_agent(agent_id, "rejected")

    # ---------- Local Override（快照隔离） ----------
    async def set_override(self, agent_id: str, **fields: Any) -> dict[str, Any]:
        allowed = {"enabled", "alias", "extra_capabilities", "routing_priority",
                   "auto_route_allowed"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"override 字段不合法: {sorted(bad)}")
        if await self.get_agent(agent_id) is None:
            raise KeyError(agent_id)
        now = self._clock()
        cur = await (await self.db.execute(
            "SELECT enabled, alias, extra_capabilities, routing_priority, auto_route_allowed"
            " FROM agent_overrides WHERE agent_id=?", (agent_id,))).fetchone()
        base = {
            "enabled": 1 if cur is None else cur["enabled"],
            "alias": cur["alias"] if cur else None,
            "extra_capabilities": json.loads(cur["extra_capabilities"]) if cur else [],
            "routing_priority": cur["routing_priority"] if cur else 0,
            "auto_route_allowed": 1 if cur and cur["auto_route_allowed"] else 0,
        }
        for k, v in fields.items():
            base[k] = (1 if v else 0) if k in ("enabled", "auto_route_allowed") else v
        if "extra_capabilities" in fields:
            base["extra_capabilities"] = json.dumps(fields["extra_capabilities"], ensure_ascii=False)
        elif "extra_capabilities" in base:
            base["extra_capabilities"] = json.dumps(base["extra_capabilities"], ensure_ascii=False)
        await self.db.execute(
            """INSERT INTO agent_overrides(agent_id, enabled, alias, extra_capabilities,
               routing_priority, auto_route_allowed, updated_at)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(agent_id) DO UPDATE SET
                 enabled=excluded.enabled, alias=excluded.alias,
                 extra_capabilities=excluded.extra_capabilities,
                 routing_priority=excluded.routing_priority,
                 auto_route_allowed=excluded.auto_route_allowed,
                 updated_at=excluded.updated_at""",
            (agent_id, base["enabled"], base["alias"], base["extra_capabilities"],
             base["routing_priority"], base["auto_route_allowed"], now),
        )
        await self.db.commit()
        return await self.get_agent(agent_id)

    # ---------- 同步历史 ----------
    async def record_sync_run(self, *, scope: str, status: str,
                              discovered: int = 0, changed: int = 0, missing: int = 0,
                              pending_review: int = 0, errors: list[str] | None = None,
                              started_at: str | None = None,
                              finished_at: str | None = None,
                              sync_id: str | None = None) -> dict[str, Any]:
        sid = sync_id or f"S{uuid.uuid4().hex[:12]}"
        now = self._clock()
        await self.db.execute(
            """INSERT INTO agent_sync_runs(sync_id, scope, status, started_at, finished_at,
               discovered, changed, missing, pending_review, errors)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (sid, scope, status, started_at or now, finished_at or now,
             discovered, changed, missing, pending_review,
             json.dumps(errors or [], ensure_ascii=False)),
        )
        await self.db.commit()
        return {"sync_id": sid, "scope": scope, "status": status}

    async def sync_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = await (await self.db.execute(
            "SELECT * FROM agent_sync_runs ORDER BY started_at DESC LIMIT ?", (limit,))).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["errors"] = json.loads(d["errors"] or "[]")
            out.append(d)
        return out

    # ---------- 项目信任撤销 → agent 降级（票 06；永不删行） ----------
    async def demote_project_agents(self, project_id: str) -> list[dict[str, Any]]:
        """项目信任被撤销：该项目 project-scope agent 降状态，历史行保留（§4）。

        available/pending_review/disabled → stale；discovered → unavailable；
        unavailable/rejected 原样保留。按 project_id 列索引等值匹配（#96：
        取代对序列化 metadata JSON 的 LIKE 字符串匹配——脆弱且不可索引）。
        """
        rows = await (await self.db.execute(
            "SELECT agent_id FROM agent_catalog WHERE source_scope=? AND project_id=?",
            ("project", project_id),
        )).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            aid = r["agent_id"]
            got = await self.get_agent(aid)
            prev = got["discovery_status"]
            if prev in ("available", "pending_review", "disabled"):
                out.append(await self.transition_agent(aid, "stale"))
            elif prev == "discovered":
                out.append(await self.transition_agent(aid, "unavailable"))
        return out

    # ---------- 项目登记（信任状态机见 app/agents/project_trust.py，票 05） ----------
    async def register_project(self, name: str, root_path: str) -> dict[str, Any]:
        pid = f"P{uuid.uuid4().hex[:12]}"
        now = self._clock()
        await self.db.execute(
            """INSERT INTO projects(project_id, name, root_path, canonical_root,
               trust_state, created_at, updated_at) VALUES(?,?,?,?,?,?,?)""",
            (pid, name, root_path, str(Path(root_path)), "pending", now, now),
        )
        await self.db.commit()
        return await self.get_project(pid)

    async def set_project_canonical_root(self, project_id: str, canonical_root: str) -> None:
        await self.db.execute(
            "UPDATE projects SET canonical_root=?, updated_at=? WHERE project_id=?",
            (canonical_root, self._clock(), project_id),
        )
        await self.db.commit()

    async def set_project_trust(self, project_id: str, state: str) -> dict[str, Any]:
        if state not in PROJECT_TRUST_STATES:
            raise ValueError(f"未知信任状态 {state!r}")
        if await self.get_project(project_id) is None:
            raise KeyError(project_id)
        await self.db.execute(
            "UPDATE projects SET trust_state=?, updated_at=? WHERE project_id=?",
            (state, self._clock(), project_id),
        )
        await self.db.commit()
        return await self.get_project(project_id)

    async def get_project(self, project_id: str) -> dict[str, Any] | None:
        row = await (await self.db.execute(
            "SELECT * FROM projects WHERE project_id=?", (project_id,))).fetchone()
        return dict(row) if row else None

    async def list_projects(self, trust_state: str | None = None) -> list[dict[str, Any]]:
        if trust_state:
            rows = await (await self.db.execute(
                "SELECT * FROM projects WHERE trust_state=? ORDER BY created_at",
                (trust_state,))).fetchall()
        else:
            rows = await (await self.db.execute(
                "SELECT * FROM projects ORDER BY created_at")).fetchall()
        return [dict(r) for r in rows]


# ---------- 工厂角色内建身份（#86：播种路径归一——builtin 单一来源） ----------
# captain/reviewer/planner 是工厂开发侧的机器角色（#50 身份泛化：engine 跟随
# 工厂引擎，身份按引擎动态生成，故不进静态 _BUILTIN_AGENTS，但同属
# source_scope=builtin 单一播种路径：描述符构造与幂等 upsert 都在本模块）。
# 引擎解析（resolve_factory_engine）与角色 agent_id 构造一并归本模块——
# 播种（main.py lifespan）与提交接缝（app/submission.py 工厂入口
# submit_for_issue）共用同一身份来源；app/factory/scheduler.py 只 import
# 自用名字（_norm_engine/captain_agent_id/reviewer_agent_id/
# resolve_factory_engine），身份定义单一来源即本模块。
# project_id 语义（#96）：工厂角色均 builtin（非 project scope），
# _descriptor_project_id 恒返回 None，与 agent_catalog.project_id 列无交集。


def _norm_engine(value: str | None) -> str:
    """引擎名规范化：strip + lower；None/空 → ""。"""
    return (value or "").strip().lower()


_ENGINE_DISPLAY: dict[str, str] = {
    "codex": "Codex",
    "jarvis": "Jarvis",
    "opencode": "OpenCode",
    "cline": "Cline",
}


def _engine_display(engine: str) -> str:
    """身份显示名前缀（未登记引擎按 capitalize 兜底）。"""
    return _ENGINE_DISPLAY.get(engine, engine.capitalize())


def resolve_factory_engine(configured: str | None = None) -> str:
    """#50 工厂引擎解析：显式入参 > LD_FACTORY_ENGINE 配置 > "codex"。

    缺省 codex（验收①：缺省行为与现状一致）；配置不可读同样回落 codex
    （fail-safe，绝不因配置读取失败抛错）。#86 归一：自 scheduler 移入，
    播种与提交接缝共用（身份定义单一来源即本模块）。
    """
    explicit = _norm_engine(configured)
    if explicit:
        return explicit
    try:
        configured = get_settings().ld_factory_engine
    except Exception:  # noqa: BLE001 — 配置不可读回落缺省（fail-safe）
        configured = ""
    return _norm_engine(configured) or "codex"


def _identity_descriptor(engine: str, *, role: str, name: str,
                         description: str) -> dict[str, Any]:
    """#50 内建身份描述符（engine 字段跟随工厂引擎；agent_id = <engine>:<role>）。

    除 engine / agent_id / name 外与 #50 前 codex 内建描述符逐字段一致
    （builtin → trusted+available 语义不变）。
    """
    return {
        "agent_id": f"{engine}:{role}",
        "engine": engine,
        "engine_profile_id": "default",
        "name": name,
        "description": description,
        "source_scope": "builtin",
        "source_id": role,
        "invocation_mode": "direct",
        "profile_version": "builtin",
        "profile_hash": "builtin",
        "capabilities": {},
        "metadata": {"role": role},
        "source_path": None,
    }


CAPTAIN_DESCRIPTION = ("软件工厂 Captain：在 issue worktree 内实现并本地 commit"
                       "（不 push、不开 PR）")

#: T11 内置 Reviewer 描述（与开发者/Captain 不同身份，合并不信任作者自评）
REVIEWER_DESCRIPTION = ("软件工厂独立评审：只读评审 PR 分支 diff，"
                        "不 push / 不合并 / 不修改；产出结构化 verdict"
                        "（pass/fail + 理由 + head SHA）")

#: T20 内置 Planner 描述（只读规划任务；规划侧永不写文件）
PLANNER_DESCRIPTION = ("软件工厂 Planner：只读分析 intake 请求，按任务复杂度选用 "
                       "Matt Pocock skills（to-spec/to-tickets/ask-matt/prototype），"
                       "产出结构化 issue 规划 JSON；不写文件、不 push、不建 issue")

#: #87 内置 Triage 描述（只读故障分诊；与 captain/reviewer/planner 不同身份，
#: 分诊是恢复决策点的一次性只读分析，永不写文件）
TRIAGE_DESCRIPTION = ("软件工厂故障分诊：只读分析恢复决策点失败现场，产出结构化"
                      "分诊结论（根因类别/置信度/建议处置）；不修改任何文件、"
                      "不执行有副作用的命令")


def captain_agent_id(engine: str) -> str:
    """Captain 身份 ID（#50：<engine>:captain；空值回落 codex）。"""
    return f"{_norm_engine(engine) or 'codex'}:captain"


def reviewer_agent_id(engine: str) -> str:
    """Reviewer 身份 ID（#50：<engine>:reviewer；空值回落 codex）。"""
    return f"{_norm_engine(engine) or 'codex'}:reviewer"


def planner_agent_id(engine: str) -> str:
    """Planner 身份 ID（#50：<engine>:planner；空值回落 codex）。"""
    return f"{_norm_engine(engine) or 'codex'}:planner"


def triage_agent_id(engine: str) -> str:
    """Triage 身份 ID（#87：<engine>:triage；空值回落 codex）。"""
    return f"{_norm_engine(engine) or 'codex'}:triage"


def build_captain_descriptor(engine: str) -> dict[str, Any]:
    """构造 Captain 身份描述符（engine 跟随入参；#50 身份泛化）。"""
    eng = _norm_engine(engine) or "codex"
    return _identity_descriptor(eng, role="captain",
                                name=f"{_engine_display(eng)} Captain",
                                description=CAPTAIN_DESCRIPTION)


def build_reviewer_descriptor(engine: str) -> dict[str, Any]:
    """构造 Reviewer 身份描述符（engine 跟随入参；#50 身份泛化）。"""
    eng = _norm_engine(engine) or "codex"
    return _identity_descriptor(eng, role="reviewer",
                                name=f"{_engine_display(eng)} Reviewer",
                                description=REVIEWER_DESCRIPTION)


def build_planner_descriptor(engine: str) -> dict[str, Any]:
    """构造 Planner 身份描述符（engine 跟随入参；#50 身份泛化）。"""
    eng = _norm_engine(engine) or "codex"
    return _identity_descriptor(eng, role="planner",
                                name=f"{_engine_display(eng)} Planner",
                                description=PLANNER_DESCRIPTION)


def build_triage_descriptor(engine: str) -> dict[str, Any]:
    """构造 Triage 身份描述符（engine 跟随入参；#87 只读分诊角色）。"""
    eng = _norm_engine(engine) or "codex"
    return _identity_descriptor(eng, role="triage",
                                name=f"{_engine_display(eng)} Triage",
                                description=TRIAGE_DESCRIPTION)


#: 内置 Captain 身份（source_scope=builtin → 初始 trusted+available，幂等登记；
#: #50 前缺省 codex:*，保留向后兼容；动态引擎见 captain_agent_id() /
#: build_captain_descriptor()）
CAPTAIN_AGENT_ID = "codex:captain"
CAPTAIN_DESCRIPTOR: dict[str, Any] = build_captain_descriptor("codex")

#: T11 内置 Reviewer 身份（与开发者/ Captain 不同身份，合并不信任作者自评）
REVIEWER_AGENT_ID = "codex:reviewer"
REVIEWER_DESCRIPTOR: dict[str, Any] = build_reviewer_descriptor("codex")

#: T20 内置 Planner 身份（只读规划任务；与 captain/reviewer 不同身份，
#: 规划侧永不写文件——引擎沙箱 read-only）
PLANNER_AGENT_ID = "codex:planner"
PLANNER_DESCRIPTOR: dict[str, Any] = build_planner_descriptor("codex")

#: #87 内置 Triage 身份（恢复决策点只读分诊；与 captain/reviewer/planner
#: 不同身份——审计与快照必须能区分分诊结论来自哪个角色）
TRIAGE_AGENT_ID = "codex:triage"
TRIAGE_DESCRIPTOR: dict[str, Any] = build_triage_descriptor("codex")


async def ensure_captain_identity(catalog: Any,
                                  engine: str | None = None) -> dict[str, Any]:
    """幂等把内置 Captain 登记进 AgentCatalog（builtin → trusted+available）。

    #50：engine 跟随工厂引擎（显式入参 > LD_FACTORY_ENGINE > codex）；
    main.py 既有调用不传参 → 行为不变（缺省 codex:captain）。
    #86 播种归一：实现自 scheduler 移入（builtin 单一来源）。
    """
    return await catalog.upsert_agent(
        build_captain_descriptor(resolve_factory_engine(engine)),
        change_kind="metadata")


async def ensure_reviewer_identity(catalog: Any,
                                   engine: str | None = None) -> dict[str, Any]:
    """T11 幂等把内置 Reviewer 登记进 AgentCatalog（builtin → trusted+available）。

    #50：engine 跟随工厂引擎（显式入参 > LD_FACTORY_ENGINE > codex）。
    """
    return await catalog.upsert_agent(
        build_reviewer_descriptor(resolve_factory_engine(engine)),
        change_kind="metadata")


async def ensure_planner_identity(catalog: Any,
                                  engine: str | None = None) -> dict[str, Any]:
    """T20 幂等把内置 Planner 登记进 AgentCatalog（builtin → trusted+available）。

    #50：engine 跟随工厂引擎（显式入参 > LD_FACTORY_ENGINE > codex）。
    """
    return await catalog.upsert_agent(
        build_planner_descriptor(resolve_factory_engine(engine)),
        change_kind="metadata")


async def ensure_triage_identity(catalog: Any,
                                 engine: str | None = None) -> dict[str, Any]:
    """#87 幂等把内置 Triage 登记进 AgentCatalog（builtin → trusted+available）。

    engine 跟随工厂引擎（显式入参 > LD_FACTORY_ENGINE > codex）。分诊任务
    经提交接缝路由，router 要求 agent 已登记且 available——因此 main.py
    启动播种与测试都必须调用本函数。
    """
    return await catalog.upsert_agent(
        build_triage_descriptor(resolve_factory_engine(engine)),
        change_kind="metadata")
