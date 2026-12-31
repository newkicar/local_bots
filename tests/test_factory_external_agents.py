"""#170 集成验收：外部代理受鉴权上报接口 + 监控台同屏合并。

覆盖 Issue #170 验收标准（逐条对照）：
1. 未鉴权/错误 token/非法 status/source/超长字段/缺 session_id 均被拒绝
   且不落库（API 层 TestClient 真 HTTP + 服务层纵深防御双通道；
   「不落库」以 SQLite 文件直读 + dashboard 外部观测双证）；
2. 同一 session_id 连续上报只保留一行且动作/心跳更新（幂等 UPSERT +
   COALESCE 身份字段保留）；终态进入已完成筛选（词表覆盖测试）；过期后
   不再出现在全量视图（读时惰性清理，物理删除）；
3. running 会话停跳超阈值 → 需要关注（stalled）；恢复上报后自动解除
   （复用 #169 词表，不新增词；纯函数判定自台账当前值，无残留状态）；
4. 外部与内部代理同屏显示、来源可区分（source ≠ factory → fdash-src
   徽章）、summary 计数正确（外部运行中/需关注计入）；conversation
   圈定视图不混入无归属外部会话；红线回归：外部上报后工厂
   issue/事件/项目台账零变化；
5. 文档示例经实际本地请求验证（PowerShell/curl 实录见本票交付报告；
   本文件钉住示例所依赖的契约行为）。

纪律：临时目录 os.makedirs 自建（tests/tmp_workspace/，WinError 5 中毒
禁用 tmp_path/tempfile.mkdtemp）；每测试独立库文件互不串扰；token 一律
测试占位值，不进文档/证据。
"""
from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.factory.dashboard import FactoryDashboard
from app.factory.external_agents import (
    EXTERNAL_AGENT_ACTIVE_STATES,
    EXTERNAL_AGENT_REPO_ID_MAX,
    EXTERNAL_AGENT_SESSION_ID_MAX,
    EXTERNAL_AGENT_SOURCES,
    EXTERNAL_AGENT_STATUSES,
    EXTERNAL_AGENT_TERMINAL_STATES,
    EXTERNAL_AGENT_TEXT_MAX,
    ExternalAgentReportError,
    ExternalAgentService,
    external_status_label,
)
from app.factory.store import FactoryStore
from app.main import FactoryExternalAgentReport, create_app
from app.vocabulary import vocabulary_manifest
from tests.fakes import FakeEngine
from tests.test_api_skeleton import _headers, _settings
from tests.test_factory_dashboard import (
    NOW,
    FakeGate,
    FakeTaskManager,
    build,
    make_three_role_world,
)

BASE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "tests", "tmp_workspace")
REPORT_URL = "/api/factory/external-agents/report"


def _dir(name: str) -> str:
    d = os.path.join(BASE, name)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    return d


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


#: 经 _store 创建的台账实例登记处——autouse fixture 测试后统一 close
#: （aiosqlite 工作线程绑定事件循环，不关会在后续测试报
#: Event loop is closed 线程异常污染输出）。
_OPEN_STORES: list[FactoryStore] = []


@pytest.fixture(autouse=True)
async def _close_open_stores():
    yield
    while _OPEN_STORES:
        await _OPEN_STORES.pop().close()


async def _store(name: str) -> FactoryStore:
    s = FactoryStore(os.path.join(_dir(name), "factory.db"))
    await s.init()
    _OPEN_STORES.append(s)
    return s


def _ext_rows(db_path: Any) -> list[dict]:
    """SQLite 文件直读外部会话台账（「不落库」的独立外部观测，
    不经过被测写路径）。"""
    con = sqlite3.connect(str(db_path))
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(
            "SELECT * FROM external_agent_sessions ORDER BY session_id")]
    finally:
        con.close()


def _dashboard(store: FactoryStore) -> FactoryDashboard:
    """真实 FactoryStore + 空任务/审批替身（#170 只关心外部行合并）。"""
    world: dict[str, Any] = {"tasks": {}, "active": set(), "queued": 0,
                             "pending": []}
    return FactoryDashboard(store, FakeTaskManager(world), FakeGate(world))


def _ext_world_session(sid: str, status: str, *, hb: str, **kw: Any) -> dict:
    """世界字典形态的外部会话行（与 store 台账列同名；FakeStore 直读）。"""
    row: dict[str, Any] = {
        "session_id": sid,
        "source": kw.get("source", "opencode"),
        "name": kw.get("name"),
        "role": kw.get("role"),
        "repo_id": kw.get("repo_id"),
        "issue_number": kw.get("issue_number"),
        "pr_number": kw.get("pr_number"),
        "status": status,
        "current_action": kw.get("current_action"),
        "started_at": kw.get("started_at"),
        "last_heartbeat_at": hb,
        "finished_at": kw.get("finished_at"),
        "expires_at": kw.get("expires_at"),
        "created_at": kw.get("created_at", "2026-12-19T00:00:00+00:00"),
        "updated_at": hb,
    }
    return row


def _external_rows(snap: dict) -> list[dict]:
    return [a for a in snap["agents"] if a["issue_id"] is None]


# ---------- 1. 鉴权与字段校验矩阵（拒绝且不落库） ----------

def test_report_unauthenticated_and_wrong_token_rejected() -> None:
    """验收 1：未鉴权 / 错误 token → 401，台账零写入，监控台无外部行。"""
    settings = _settings("ext170_auth")
    body = {"session_id": "s1", "source": "opencode", "status": "running"}
    with TestClient(create_app(settings, {"fake": FakeEngine()})) as c:
        r = c.post(REPORT_URL, json=body)
        assert r.status_code == 401
        r = c.post(REPORT_URL, json=body,
                   headers={"Authorization": "Bearer wrong-token"})
        assert r.status_code == 401
        # 不落库双证：SQLite 直读空 + dashboard 外部观测空
        assert _ext_rows(settings.factory_db_path) == []
        snap = c.get("/api/factory/dashboard", headers=_headers()).json()
        assert _external_rows(snap) == []


def test_report_missing_or_blank_session_id_rejected() -> None:
    """验收 1：缺 session_id / 空串 / 纯空白 → 422，不落库。"""
    settings = _settings("ext170_sid")
    with TestClient(create_app(settings, {"fake": FakeEngine()})) as c:
        for body in (
                {"source": "opencode", "status": "running"},          # 缺失
                {"session_id": "", "source": "opencode",
                 "status": "running"},                                 # 空串
                {"session_id": "   ", "source": "opencode",
                 "status": "running"},                                 # 纯空白
        ):
            r = c.post(REPORT_URL, json=body, headers=_headers())
            assert r.status_code == 422, body
        assert _ext_rows(settings.factory_db_path) == []


def test_report_invalid_status_or_source_rejected() -> None:
    """验收 1：非法 status/source（含大小写漂移）→ 422，不落库。"""
    settings = _settings("ext170_enum")
    with TestClient(create_app(settings, {"fake": FakeEngine()})) as c:
        for body in (
                {"session_id": "s1", "source": "opencode",
                 "status": "flying"},                                   # 非法 status
                {"session_id": "s1", "source": "claude",
                 "status": "running"},                                  # 非法 source
                {"session_id": "s1", "source": "opencode",
                 "status": "Running"},                                  # 大小写漂移
                {"session_id": "s1", "source": "", "status": "running"},
        ):
            r = c.post(REPORT_URL, json=body, headers=_headers())
            assert r.status_code == 422, body
        assert _ext_rows(settings.factory_db_path) == []


def test_report_overlength_fields_rejected() -> None:
    """验收 1：超长字段（session_id/name/role/current_action/repo_id）→ 422。"""
    settings = _settings("ext170_len")
    base = {"session_id": "s1", "source": "opencode", "status": "running"}
    overlong = {
        "session_id": "x" * (EXTERNAL_AGENT_SESSION_ID_MAX + 1),
        "name": "n" * (EXTERNAL_AGENT_TEXT_MAX + 1),
        "role": "r" * (EXTERNAL_AGENT_TEXT_MAX + 1),
        "current_action": "a" * (EXTERNAL_AGENT_TEXT_MAX + 1),
        "repo_id": "p" * (EXTERNAL_AGENT_REPO_ID_MAX + 1),
    }
    with TestClient(create_app(settings, {"fake": FakeEngine()})) as c:
        for field, value in overlong.items():
            r = c.post(REPORT_URL, json={**base, field: value},
                       headers=_headers())
            assert r.status_code == 422, field
        # 边界值本身合法（上限含）——证明拒绝是「超长」而非字段本身
        r = c.post(REPORT_URL, json={
            **base, "session_id": "x" * EXTERNAL_AGENT_SESSION_ID_MAX,
            "name": "n" * EXTERNAL_AGENT_TEXT_MAX,
            "current_action": "a" * EXTERNAL_AGENT_TEXT_MAX,
            "repo_id": "p" * EXTERNAL_AGENT_REPO_ID_MAX,
        }, headers=_headers())
        assert r.status_code == 200, r.text
    assert len(_ext_rows(settings.factory_db_path)) == 1


def test_report_unknown_fields_rejected() -> None:
    """验收 1 + 红线：未知字段一律拒绝（422）——token 塞 body 等形态同拒，
    token 只经 Authorization 头。"""
    settings = _settings("ext170_extra")
    base = {"session_id": "s1", "source": "opencode", "status": "running"}
    with TestClient(create_app(settings, {"fake": FakeEngine()})) as c:
        for extra in ({"token": "sneaky"}, {"session_id2": "x"},
                      {"expires_at": "2030-01-01T00:00:00Z"}):
            r = c.post(REPORT_URL, json={**base, **extra}, headers=_headers())
            assert r.status_code == 422, extra
        assert _ext_rows(settings.factory_db_path) == []


def test_report_type_confusion_rejected() -> None:
    """验收 1：类型严格——bool 冒充 int、数字冒充 str、str 数字一律拒绝。"""
    settings = _settings("ext170_types")
    base = {"session_id": "s1", "source": "opencode", "status": "running"}
    with TestClient(create_app(settings, {"fake": FakeEngine()})) as c:
        for bad in (
                {**base, "session_id": 123},                            # int 冒充
                {**base, "issue_number": True},                         # bool 冒充
                {**base, "issue_number": "5"},                          # str 数字
                {**base, "pr_number": 0},                               # 非正
                {**base, "pr_number": -1},
                {**base, "started_at": 123},                            # 非字符串
                {**base, "name": 1.5},
        ):
            r = c.post(REPORT_URL, json=bad, headers=_headers())
            assert r.status_code == 422, bad
        assert _ext_rows(settings.factory_db_path) == []


def test_report_started_at_validated_as_iso() -> None:
    """started_at 可选：不可解析 ISO → 422 不落库；合法值原样留存。"""
    settings = _settings("ext170_started")
    with TestClient(create_app(settings, {"fake": FakeEngine()})) as c:
        r = c.post(REPORT_URL, json={
            "session_id": "s1", "source": "opencode", "status": "running",
            "started_at": "not-a-date"}, headers=_headers())
        assert r.status_code == 422
        assert _ext_rows(settings.factory_db_path) == []
        r = c.post(REPORT_URL, json={
            "session_id": "s2", "source": "opencode", "status": "running",
            "started_at": "2026-12-31T00:00:00Z"}, headers=_headers())
        assert r.status_code == 200, r.text
    rows = _ext_rows(settings.factory_db_path)
    assert len(rows) == 1
    # 客户端自报值原样留存（服务端不以客户端时钟改判心跳）
    assert rows[0]["started_at"] == "2026-12-31T00:00:00Z"


# ---------- 响应契约与幂等 ----------

def test_report_response_minimal_shape() -> None:
    """响应只回 session_id/status/last_heartbeat_at/expires_at（不回显敏感输入）。"""
    settings = _settings("ext170_shape")
    with TestClient(create_app(settings, {"fake": FakeEngine()})) as c:
        r = c.post(REPORT_URL, json={
            "session_id": "s1", "source": "opencode", "status": "running",
            "name": "worker", "current_action": "写测试"}, headers=_headers())
        assert r.status_code == 200, r.text
        body = r.json()
        assert set(body) == {"session_id", "status",
                             "last_heartbeat_at", "expires_at"}
        assert body["session_id"] == "s1"
        assert body["status"] == "running"
        assert body["expires_at"] is None  # 非终态不过期
        # 心跳为服务端时间权威值（可解析 ISO，落在当下附近）
        hb = datetime.fromisoformat(body["last_heartbeat_at"])
        assert hb.tzinfo is not None
        assert abs((datetime.now(UTC) - hb).total_seconds()) < 60
        # 不回显敏感输入（name/current_action 不出现在响应）
        assert "worker" not in str(body) and "写测试" not in str(body)


def test_report_idempotent_single_row_with_updates() -> None:
    """验收 2：同一 session_id 连续上报只保留一行；状态/动作/心跳更新，
    身份字段（COALESCE）与首报 created_at 保留。"""
    settings = _settings("ext170_idem")
    with TestClient(create_app(settings, {"fake": FakeEngine()})) as c:
        r1 = c.post(REPORT_URL, json={
            "session_id": "s1", "source": "opencode", "status": "running",
            "name": "worker", "role": "dev", "repo_id": "a/r",
            "issue_number": 7, "pr_number": 3,
            "current_action": "写测试",
            "started_at": "2026-12-31T00:00:00Z"}, headers=_headers())
        assert r1.status_code == 200, r1.text
        r2 = c.post(REPORT_URL, json={
            "session_id": "s1", "source": "opencode", "status": "running",
            "current_action": "跑全量测试"}, headers=_headers())
        assert r2.status_code == 200, r2.text
        rows = _ext_rows(settings.factory_db_path)
        assert len(rows) == 1  # 幂等：只保留一行
        row = rows[0]
        # 动作/心跳更新
        assert row["current_action"] == "跑全量测试"
        assert r2.json()["last_heartbeat_at"] >= r1.json()["last_heartbeat_at"]
        # 身份字段省略（None）时保留旧值（裸心跳不必重发全量字段）
        assert row["name"] == "worker"
        assert row["role"] == "dev"
        assert row["repo_id"] == "a/r"
        assert row["issue_number"] == 7
        assert row["pr_number"] == 3
        assert row["started_at"] == "2026-12-31T00:00:00Z"
        # created_at 与首次上报时间精确相等（首报 INSERT 路径 created_at 与
        # last_heartbeat_at 为同一服务端时间戳；upsert 误重置即偏离转红——
        # 宽松 or 回退 created_at<=updated_at 在重置后恒真，防不住回归）
        assert row["created_at"] == r1.json()["last_heartbeat_at"]


def test_report_bare_heartbeat_keeps_last_action() -> None:
    """裸心跳（无 current_action）不清除上次自报动作——阶段动作由阶段
    变化上报覆盖（COALESCE 语义，测试钉住）。"""
    settings = _settings("ext170_bare")
    with TestClient(create_app(settings, {"fake": FakeEngine()})) as c:
        c.post(REPORT_URL, json={
            "session_id": "s1", "source": "opencode", "status": "running",
            "current_action": "写测试"}, headers=_headers())
        c.post(REPORT_URL, json={
            "session_id": "s1", "source": "opencode",
            "status": "running"}, headers=_headers())
        rows = _ext_rows(settings.factory_db_path)
        assert len(rows) == 1
        assert rows[0]["current_action"] == "写测试"


def test_report_terminal_then_revival_clears_finished_expires() -> None:
    """终态写 finished_at/expires_at（保留期满清理）；终态后再报 running
    允许复活（两列清空）。"""
    settings = _settings("ext170_term",
                         ld_factory_external_agent_retention_min=60.0)
    with TestClient(create_app(settings, {"fake": FakeEngine()})) as c:
        r = c.post(REPORT_URL, json={
            "session_id": "s1", "source": "opencode",
            "status": "completed"}, headers=_headers())
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["expires_at"] is not None
        row = _ext_rows(settings.factory_db_path)[0]
        assert row["finished_at"] is not None
        assert row["expires_at"] is not None
        # expires_at ≈ now + 60min（保留时长可配置）
        exp = datetime.fromisoformat(row["expires_at"])
        delta_min = (exp - datetime.now(UTC)).total_seconds() / 60.0
        assert 55.0 < delta_min < 61.0
        # 复活：终态后再报 running → finished/expires 清空
        r = c.post(REPORT_URL, json={
            "session_id": "s1", "source": "opencode",
            "status": "running"}, headers=_headers())
        assert r.status_code == 200, r.text
        assert r.json()["expires_at"] is None
        row = _ext_rows(settings.factory_db_path)[0]
        assert row["finished_at"] is None
        assert row["expires_at"] is None
        assert row["status"] == "running"


def test_report_expired_terminal_gone_from_view() -> None:
    """验收 2：过期终态行不再出现在全量视图（读时惰性清理 = 物理删除）。"""
    settings = _settings("ext170_expiry",
                         ld_factory_external_agent_retention_min=0.0)
    with TestClient(create_app(settings, {"fake": FakeEngine()})) as c:
        r = c.post(REPORT_URL, json={
            "session_id": "done", "source": "opencode",
            "status": "completed"}, headers=_headers())
        assert r.status_code == 200, r.text
        # retention=0 → expires_at=上报时刻；稍后（HTTP 往返必晚于它）即过期
        snap = c.get("/api/factory/dashboard", headers=_headers()).json()
        assert _external_rows(snap) == []
        # 物理删除（不是仅过滤）
        assert _ext_rows(settings.factory_db_path) == []


# ---------- 服务层纵深防御（不经 HTTP 的任何调用方都不得绕过校验） ----------

class _RecordingStore:
    """记录 upsert 调用的替身 store（验证「校验失败零写入」）。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def upsert_external_agent_session(self, **kw: Any) -> dict:
        self.calls.append(kw)
        return {"session_id": kw["session_id"], "status": kw["status"],
                "last_heartbeat_at": kw["now"].isoformat(),
                "expires_at": None}


@pytest.mark.parametrize("payload", [
    pytest.param({}, id="empty"),
    pytest.param({"source": "opencode", "status": "running"},
                 id="missing-session-id"),
    pytest.param({"session_id": "  ", "source": "opencode",
                  "status": "running"}, id="blank-session-id"),
    pytest.param({"session_id": "s", "source": "claude",
                  "status": "running"}, id="bad-source"),
    pytest.param({"session_id": "s", "source": "opencode",
                  "status": "flying"}, id="bad-status"),
    pytest.param({"session_id": "s" * (EXTERNAL_AGENT_SESSION_ID_MAX + 1),
                  "source": "opencode", "status": "running"},
                 id="overlong-session-id"),
    pytest.param({"session_id": "s", "source": "opencode",
                  "status": "running", "token": "x"}, id="token-in-body"),
    pytest.param({"session_id": "s", "source": "opencode",
                  "status": "running", "issue_number": True},
                 id="bool-issue-number"),
    pytest.param({"session_id": "s", "source": "opencode",
                  "status": "running", "issue_number": "5"},
                 id="str-issue-number"),
    pytest.param({"session_id": "s", "source": "opencode",
                  "status": "running", "started_at": "nope"},
                 id="bad-started-at"),
    pytest.param({"session_id": "s", "source": "opencode",
                  "status": "running",
                  "name": "n" * (EXTERNAL_AGENT_TEXT_MAX + 1)},
                 id="overlong-name"),
])
async def test_service_rejects_invalid_without_writing(payload: dict) -> None:
    """服务层校验失败抛 ExternalAgentReportError，且 store 零调用
    （纵深防御：HTTP 层之外的调用方同样不得绕过校验落库）。"""
    store = _RecordingStore()
    svc = ExternalAgentService(store)
    with pytest.raises(ExternalAgentReportError):
        await svc.report(payload)
    assert store.calls == []


async def test_service_heartbeat_uses_server_clock() -> None:
    """last_heartbeat_at 恒服务端时间（clock 注入确定化）；客户端
    started_at 原样留存、不改判心跳。"""
    fixed = datetime(2026, 12, 31, 8, 0, 0, tzinfo=UTC)
    store = _RecordingStore()
    svc = ExternalAgentService(store, clock=lambda: fixed)
    out = await svc.report({
        "session_id": "s1", "source": "manual", "status": "running",
        "started_at": "2020-01-01T00:00:00Z"})
    assert out["last_heartbeat_at"] == fixed.isoformat()
    assert store.calls[0]["now"] == fixed
    assert store.calls[0]["started_at"] == "2020-01-01T00:00:00Z"


async def test_store_rejects_unknown_source_or_status() -> None:
    """台账层词表守卫（第三层纵深）：词表外 source/status → ValueError。"""
    store = await _store("ext170_vocab")
    with pytest.raises(ValueError):
        await store.upsert_external_agent_session(
            session_id="s", source="claude", status="running")
    with pytest.raises(ValueError):
        await store.upsert_external_agent_session(
            session_id="s", source="opencode", status="flying")


# ---------- 表结构/迁移幂等 + 过期清理 ----------

async def test_schema_init_idempotent_rows_survive() -> None:
    """迁移幂等：CREATE TABLE IF NOT EXISTS 进 _SCHEMA——第二个实例对
    同库重复 init 无副作用，数据保留；同实例 init 可重入。"""
    path = os.path.join(_dir("ext170_schema"), "factory.db")
    s1 = FactoryStore(path)
    await s1.init()
    await s1.upsert_external_agent_session(
        session_id="s1", source="opencode", status="running")
    await s1.close()
    # 新实例对同库再 init（executescript 全量 IF NOT EXISTS 重放）
    s2 = FactoryStore(path)
    await s2.init()
    row = await s2.get_external_agent_session("s1")
    assert row is not None and row["status"] == "running"
    # 同实例重入（守卫直接返回，不重复建表）
    await s2.init()
    await s2.close()


async def test_list_purges_only_expired_terminal_rows() -> None:
    """list 读时惰性清理：仅过期终态行被物理删除；未过期终态与非终态
    保留；排序最近心跳在前。"""
    store = await _store("ext170_purge")
    now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)
    await store.upsert_external_agent_session(
        session_id="old", source="opencode", status="completed",
        now=now - timedelta(hours=3), retention_min=60)     # 过期
    await store.upsert_external_agent_session(
        session_id="fresh", source="opencode", status="failed",
        now=now - timedelta(minutes=30), retention_min=60)  # 未过期
    await store.upsert_external_agent_session(
        session_id="live", source="codex", status="running", now=now)
    rows = await store.list_external_agent_sessions(now=now)
    ids = [r["session_id"] for r in rows]
    assert "old" not in ids
    assert set(ids) == {"fresh", "live"}
    # 过期行被物理删除（非仅过滤）
    assert await store.get_external_agent_session("old") is None
    # 最近心跳在前（live=now > fresh=now-30min）
    assert ids[0] == "live"


# ---------- 4. dashboard 同屏合并 / summary / conversation 圈定 ----------

def test_dashboard_merges_external_rows_with_internal() -> None:
    """验收 4：外部与内部代理同屏；外部行 source=上报来源（≠factory →
    fdash-src 徽章）；行形态对齐工厂 agent 行（前端零改动消费）。"""
    world = make_three_role_world()
    world["external_agents"] = [
        _ext_world_session("ext-run", "running",
                           hb="2026-12-21T01:58:00+00:00",
                           name="worker-9", source="opencode",
                           current_action="写测试",
                           started_at="2026-12-21T01:00:00+00:00"),
        _ext_world_session("ext-stall", "running",
                           hb="2026-12-20T00:00:00+00:00",
                           name="stalled-agent", source="codex"),
        _ext_world_session("ext-fail", "failed",
                           hb="2026-12-20T01:00:00+00:00",
                           name="failed-agent", source="manual",
                           finished_at="2026-12-20T01:00:00+00:00",
                           expires_at="2027-01-20T01:00:00+00:00"),
    ]
    dash, _store_fake, _gw = build(world)
    snap = _run(dash.snapshot(now=NOW))
    ext = _external_rows(snap)
    assert len(ext) == 3
    by_sid = {a["roles"][0]["session_id"]: a["roles"][0] for a in ext}
    run = by_sid["ext-run"]
    assert run["role"] == "external"
    assert run["source"] == "opencode"          # ≠ factory → 徽章
    assert run["source"] != "factory"
    assert run["status_label"] == "运行中"
    assert run["agent_id"] == "worker-9"        # name 优先
    assert run["attention"] is False            # 心跳新鲜（NOW 前 2 分钟）
    assert run["current_action"] == "写测试"
    assert run["task_id"] is None               # 无工厂任务归属（不猜）
    assert run["issue_title"] is None
    stall = by_sid["ext-stall"]
    assert stall["attention"] is True
    assert stall["attention_reason"] == "stalled"   # 复用 #169 词表
    assert stall["agent_id"] == "stalled-agent"
    fail = by_sid["ext-fail"]
    assert fail["attention"] is True
    assert fail["attention_reason"] == "failed"
    # 内部行仍在同屏且 source=factory（来源可区分）
    internal = [a for a in snap["agents"] if a["issue_id"] is not None]
    assert internal, "三角色世界应有内部 agent 行"
    assert all(r["source"] == "factory"
               for row in internal for r in row["roles"])


def test_summary_counts_include_external_agents() -> None:
    """验收 4：summary 计数含外部运行中/需关注（与内部同一聚合口径）。"""
    base_dash, _s1, _g1 = build(make_three_role_world())
    base = _run(base_dash.snapshot(now=NOW))["summary"]
    world = make_three_role_world()
    world["external_agents"] = [
        _ext_world_session("e1", "running",
                           hb="2026-12-21T01:58:00+00:00"),   # 运行中
        _ext_world_session("e2", "running",
                           hb="2026-12-20T00:00:00+00:00"),   # 运行中+卡滞
        _ext_world_session("e3", "completed",
                           hb="2026-12-20T00:00:00+00:00",
                           finished_at="2026-12-20T00:00:00+00:00",
                           expires_at="2027-01-20T00:00:00+00:00"),
    ]
    dash, _s2, _g2 = build(world)
    snap = _run(dash.snapshot(now=NOW))
    # 外部 running ×2（e1/e2，卡滞不改变 status）计入 running_agents
    assert snap["summary"]["running_agents"] == base["running_agents"] + 2
    # 仅 e2 需关注（e1 心跳新鲜；e3 终态 completed 无需关注）
    assert snap["summary"]["attention_count"] == base["attention_count"] + 1


def test_conversation_view_excludes_external_sessions() -> None:
    """验收 4：conversation 圈定视图不混入无归属外部会话（只在全量视图）。"""
    world = make_three_role_world()
    world["external_agents"] = [
        _ext_world_session("e1", "running",
                           hb="2026-12-21T01:58:00+00:00"),
    ]
    dash, _s, _g = build(world)
    full = _run(dash.snapshot(now=NOW))
    conv = _run(dash.snapshot(conversation_id="conv-9", now=NOW))
    assert _external_rows(full), "全量视图应含外部行"
    assert _external_rows(conv) == [], "conversation 视图不得混入外部行"
    # 圈定视图内部行不受影响（i9 属 conv-9）
    assert any(a["issue_id"] is not None for a in conv["agents"])


def test_external_current_action_rules() -> None:
    """current_action 三态：终态恒 None；非终态有自报 → 原值；running
    无自报 → 「运行中（无动作细节）」；waiting/blocked 无自报 → None。"""
    world = make_three_role_world()
    world["external_agents"] = [
        _ext_world_session("r-noact", "running",
                           hb="2026-12-21T01:58:00+00:00"),
        _ext_world_session("w-act", "waiting",
                           hb="2026-12-21T01:58:00+00:00",
                           current_action="等 CI 结果"),
        _ext_world_session("b-noact", "blocked",
                           hb="2026-12-21T01:58:00+00:00"),
        _ext_world_session("c-act", "completed",
                           hb="2026-12-21T01:58:00+00:00",
                           current_action="写完了",
                           finished_at="2026-12-21T01:58:00+00:00",
                           expires_at="2027-01-20T01:58:00+00:00"),
    ]
    dash, _s, _g = build(world)
    snap = _run(dash.snapshot(now=NOW))
    by_sid = {a["roles"][0]["session_id"]: a["roles"][0]
              for a in _external_rows(snap)}
    assert by_sid["r-noact"]["current_action"] == "运行中（无动作细节）"
    assert by_sid["w-act"]["current_action"] == "等 CI 结果"
    assert by_sid["b-noact"]["current_action"] is None
    assert by_sid["c-act"]["current_action"] is None  # 终态不显示动作


def test_external_done_filter_vocabulary_coverage() -> None:
    """验收 2：外部终态（completed/failed/cancelled）全部落入前端
    「已完成」筛选词表（settled）；非终态不泄漏进 settled。"""
    manifest = vocabulary_manifest()
    settled = set(manifest["task_display"]["settled"])
    assert EXTERNAL_AGENT_TERMINAL_STATES <= settled
    assert not (EXTERNAL_AGENT_ACTIVE_STATES & settled)


def test_external_status_label_mapping() -> None:
    """状态标签中文映射；未知态回退原值、缺失回退「未知」（#92 纪律）。"""
    assert external_status_label("running") == "运行中"
    assert external_status_label("waiting") == "等待中"
    assert external_status_label("blocked") == "已阻塞"
    assert external_status_label("completed") == "已完成"
    assert external_status_label("failed") == "失败"
    assert external_status_label("cancelled") == "已取消"
    assert external_status_label("weird") == "weird"
    assert external_status_label(None) == "未知"


def test_pydantic_model_shares_service_constants() -> None:
    """漂移守卫：HTTP 层请求模型与服务层常量同源（枚举/长度/未知字段
    拒绝策略），手抄漂移在此红。"""
    schema = FactoryExternalAgentReport.model_json_schema()
    props = schema["properties"]

    def max_len(prop: dict) -> int:
        # pydantic 2.x 可选字段 schema 形态：anyOf[{约束分支}, {type:null}]
        if "maxLength" in prop:
            return prop["maxLength"]
        return next(b["maxLength"] for b in prop["anyOf"]
                    if "maxLength" in b)

    assert set(props["source"]["enum"]) == set(EXTERNAL_AGENT_SOURCES)
    assert set(props["status"]["enum"]) == set(EXTERNAL_AGENT_STATUSES)
    assert props["session_id"]["maxLength"] == EXTERNAL_AGENT_SESSION_ID_MAX
    assert props["session_id"]["minLength"] == 1
    assert max_len(props["name"]) == EXTERNAL_AGENT_TEXT_MAX
    assert max_len(props["role"]) == EXTERNAL_AGENT_TEXT_MAX
    assert max_len(props["current_action"]) == EXTERNAL_AGENT_TEXT_MAX
    assert max_len(props["repo_id"]) == EXTERNAL_AGENT_REPO_ID_MAX
    # 未知字段拒绝策略（extra="forbid"）进 JSON schema 契约
    assert schema.get("additionalProperties") is False


# ---------- 3. 停跳关注 / 自动解除（真实 store + 真实时间） ----------

async def test_running_stall_attention_and_auto_clear() -> None:
    """验收 3：running 会话停跳超阈值 → 需要关注（stalled）；恢复上报
    （心跳更新）后自动解除。"""
    store = await _store("ext170_stall")
    svc = ExternalAgentService(store)
    await svc.report({"session_id": "s1", "source": "opencode",
                      "status": "running"})
    dash = _dashboard(store)

    def row(snap: dict) -> dict:
        ext = _external_rows(snap)
        assert len(ext) == 1
        return ext[0]["roles"][0]

    # 心跳新鲜 → 无需关注
    snap = await dash.snapshot(now=datetime.now(UTC))
    assert row(snap)["attention"] is False
    assert row(snap)["attention_reason"] is None
    # 心跳老化超阈值（默认 30 分钟）→ stalled 关注
    old = (datetime.now(UTC) - timedelta(minutes=31)).isoformat()
    await store.db.execute(
        "UPDATE external_agent_sessions SET last_heartbeat_at=?"
        " WHERE session_id=?", (old, "s1"))
    await store.db.commit()
    snap = await dash.snapshot(now=datetime.now(UTC))
    assert row(snap)["attention"] is True
    assert row(snap)["attention_reason"] == "stalled"
    assert row(snap)["stalled"] is True
    # 恢复心跳（再次上报）→ 自动解除（判定纯函数化，无残留状态）
    await svc.report({"session_id": "s1", "source": "opencode",
                      "status": "running"})
    snap = await dash.snapshot(now=datetime.now(UTC))
    assert row(snap)["attention"] is False
    assert row(snap)["attention_reason"] is None


async def test_quiescent_and_terminal_statuses_not_attention() -> None:
    """waiting/blocked 是代理自报的安静状态（心跳老化也不算需关注）；
    completed/cancelled 终态无需关注；failed 终态 → failed 关注。"""
    store = await _store("ext170_quiet")
    svc = ExternalAgentService(store)
    for sid, status in (("w", "waiting"), ("b", "blocked"),
                        ("c", "completed"), ("x", "cancelled")):
        await svc.report({"session_id": sid, "source": "manual",
                          "status": status})
    # 全部心跳老化 5 小时（远超阈值）
    old = (datetime.now(UTC) - timedelta(hours=5)).isoformat()
    await store.db.execute(
        "UPDATE external_agent_sessions SET last_heartbeat_at=?", (old,))
    await store.db.commit()
    dash = _dashboard(store)
    snap = await dash.snapshot(now=datetime.now(UTC))
    rows = {a["roles"][0]["session_id"]: a["roles"][0]
            for a in _external_rows(snap)}
    assert set(rows) == {"w", "b", "c", "x"}
    assert all(not r["attention"] for r in rows.values()), \
        "安静/终态（非 failed）不应触发关注"
    # failed 终态例外：仍需关注（reason=failed，复用词表）
    await svc.report({"session_id": "f", "source": "manual",
                      "status": "failed"})
    snap = await dash.snapshot(now=datetime.now(UTC))
    f_row = {a["roles"][0]["session_id"]: a["roles"][0]
             for a in _external_rows(snap)}["f"]
    assert f_row["attention"] is True
    assert f_row["attention_reason"] == "failed"


# ---------- 红线回归：外部上报对工厂执行面零影响 ----------

async def test_external_report_leaves_factory_state_unchanged() -> None:
    """验收 4 红线：外部上报只写 external_agent_sessions——工厂
    项目/issue/事件台账零变化（不推进状态机、不触发合并/审批/命令）。"""
    store = await _store("ext170_regression")
    await store.upsert_project(
        "a/r", name="a/r", default_branch="main",
        local_clone_path=r"C:\clones\r", worktree_root=r"C:\wts\r",
        base_ref="main")
    issue = await store.register_issue("a/r", None, 101)
    iid = issue["issue_id"]
    # 先推进一次状态机（PLANNING → READY 合法迁移），让「上报改状态」无所遁形
    await store.transition_issue(iid, "READY", idem_key="idem-seed")
    before_issues = await store.list_issues()
    before_events = await store.list_events(limit=500)
    before_projects = await store.list_projects()
    assert before_issues and before_events, "回归测试前置：台账应有数据"
    # 外部上报（含完整字段形态）
    svc = ExternalAgentService(store)
    await svc.report({
        "session_id": "ext-1", "source": "opencode", "status": "running",
        "repo_id": "a/r", "issue_number": 101, "pr_number": 9,
        "current_action": "外部代理在改同一个仓库"})
    after_issues = await store.list_issues()
    after_events = await store.list_events(limit=500)
    after_projects = await store.list_projects()
    assert after_issues == before_issues, "外部上报不得改动工厂 issue 台账"
    assert after_events == before_events, "外部上报不得写工厂事件流水"
    assert after_projects == before_projects, "外部上报不得改动工厂项目台账"
    # 写路径确实生效（外部台账有行）——零影响 ≠ 零写入
    row = await store.get_external_agent_session("ext-1")
    assert row is not None and row["status"] == "running"
    assert row["issue_number"] == 101


async def test_dashboard_factory_sections_unchanged_by_external_report() -> None:
    """dashboard 观测面回归：有外部会话时，工厂 issues/prs/worktrees/
    approvals 各节与无外部会话时逐字节一致（外部行只进 agents/summary）。"""
    store = await _store("ext170_dash_regression")
    await store.upsert_project(
        "a/r", name="a/r", default_branch="main",
        local_clone_path=r"C:\clones\r", worktree_root=r"C:\wts\r",
        base_ref="main")
    issue = await store.register_issue("a/r", None, 101)
    await store.transition_issue(issue["issue_id"], "READY",
                                 idem_key="idem-seed")
    dash = _dashboard(store)
    now = datetime.now(UTC)
    without = await dash.snapshot(now=now)
    svc = ExternalAgentService(store)
    await svc.report({"session_id": "e1", "source": "codex",
                      "status": "running"})
    with_ext = await dash.snapshot(now=now)
    for section in ("issues", "prs", "worktrees", "approvals", "repos",
                    "task_status"):
        assert with_ext[section] == without[section], section
    # 差异只在 agents（外部行追加）与 summary（计数含外部）
    assert len(_external_rows(with_ext)) == 1