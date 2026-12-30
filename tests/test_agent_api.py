"""票 02 验收：Agent 管理 API（HTTP 外部行为，假引擎驱动；不 import 任何真实引擎模块）。

锚点模式复用 tests/test_api_skeleton.py（_settings/_headers 自建 tmp_workspace，禁 tmp_path）。
"""
from __future__ import annotations

import os
import shutil

from fastapi.testclient import TestClient

from app.main import create_app
from app.settings import Settings
from tests.fakes import FakeEngine

BASE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests", "tmp_workspace")


def _settings(name: str, **kw) -> Settings:
    d = os.path.join(BASE, name)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    return Settings(
        ld_data_dir=os.path.join(d, "data"),
        ld_workspace_dir=os.path.join(d, "workspace"),
        ld_api_token="test-token",
        ld_agent_sync_on_startup=False,  # 票 07：这些测试不跑启动 sync（**kw 可覆盖）
        _env_file=None,
        **kw,
    )


def _headers() -> dict[str, str]:
    return {"Authorization": "Bearer test-token"}


def _user_desc(agent_id: str = "codex:newone") -> dict:
    return {"agent_id": agent_id, "engine": "codex", "engine_profile_id": "newone",
            "name": "New One", "description": "user profile", "source_scope": "user",
            "source_id": "newone", "source_path": None, "capabilities": {},
            "invocation_mode": "delegated_only", "profile_version": "v1",
            "profile_hash": "h1", "metadata": {}}


def test_agent_api_auth_and_builtins():
    settings = _settings("agent_api")
    with TestClient(create_app(settings, {"fake": FakeEngine()})) as c:
        assert c.get("/api/agents").status_code == 401
        r = c.get("/api/agents", headers=_headers())
        assert r.status_code == 200, r.text
        agents = {a["agent_id"]: a for a in r.json()["agents"]}
        # 票 19/20：服务 lifespan 幂等登记工厂内建身份（codex:captain / codex:reviewer / codex:planner），
        # 票 70：+coordinator / 7 维度 tester；#87：+triage（分诊身份播种）；
        # API 级可见 6 个目录内建（#51：+opencode/cline）+ 4 个工厂内建
        # + 8 个测试战役内建 = 18
        assert set(agents) == {"jarvis:default", "codex:default", "codex:worker",
                               "codex:explorer", "opencode:default", "cline:default",
                               "codex:captain", "codex:reviewer", "codex:planner",
                               "codex:triage", "codex:coordinator",
                               "codex:tester:functional", "codex:tester:boundary",
                               "codex:tester:exception", "codex:tester:regression",
                               "codex:tester:concurrency", "codex:tester:integration",
                               "codex:tester:performance"}
        assert agents["codex:worker"]["invocation_mode"] == "delegated_only"
        assert agents["jarvis:default"]["discovery_status"] == "available"
        # #51：opencode / cline 内建种子 API 级可见（available + direct）
        for aid in ("opencode:default", "cline:default"):
            assert agents[aid]["discovery_status"] == "available", aid
            assert agents[aid]["invocation_mode"] == "direct", aid
            assert agents[aid]["source_scope"] == "builtin", aid
        got = c.get("/api/agents/codex:default", headers=_headers())
        assert got.status_code == 200 and got.json()["agent_id"] == "codex:default"
        assert c.get("/api/agents/ghost", headers=_headers()).status_code == 404
        assert c.get("/api/agents/ghost").status_code == 401


def test_agent_approve_reject_flow():
    settings = _settings("agent_flow")
    with TestClient(create_app(settings, {"fake": FakeEngine()})) as c:
        cat = c.app.state.catalog
        c.portal.call(cat.upsert_agent, _user_desc())  # 模拟 discovery 落库 → pending_review
        a = c.get("/api/agents/codex:newone", headers=_headers()).json()
        assert a["discovery_status"] == "pending_review" and a["trust_state"] == "pending"

        r = c.post("/api/agents/codex:newone/approve", headers=_headers())
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["discovery_status"] == "available" and body["trust_state"] == "trusted"
        # available 再 approve → 非法迁移 409
        assert c.post("/api/agents/codex:newone/approve", headers=_headers()).status_code == 409

        r = c.post("/api/agents/codex:newone/reject", headers=_headers())
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["discovery_status"] == "rejected" and body["trust_state"] == "rejected"
        # rejected 再 reject → 409；未知 agent 一律 404
        assert c.post("/api/agents/codex:newone/reject", headers=_headers()).status_code == 409
        assert c.post("/api/agents/ghost/approve", headers=_headers()).status_code == 404
        assert c.post("/api/agents/ghost/reject", headers=_headers()).status_code == 404


def test_agent_enable_disable_override_flow():
    settings = _settings("agent_override")
    with TestClient(create_app(settings, {"fake": FakeEngine()})) as c:
        r = c.post("/api/agents/codex:worker/disable", headers=_headers())
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["effective_status"] == "disabled"
        assert body["discovery_status"] == "available"  # 快照不变
        assert body["override"]["enabled"] is False

        r = c.post("/api/agents/codex:worker/enable", headers=_headers())
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["effective_status"] == "available" and body["override"]["enabled"] is True

        assert c.post("/api/agents/ghost/enable", headers=_headers()).status_code == 404
        assert c.post("/api/agents/ghost/disable", headers=_headers()).status_code == 404


def _actions_desc(agent_id: str) -> dict:
    """#127 actions 测试用描述符：engine_profile_id/source_id 跟随 agent_id
    （UNIQUE(engine, engine_profile_id, source_scope, source_id) 要求每行唯一）。"""
    d = _user_desc(agent_id)
    d["engine_profile_id"] = agent_id
    d["source_id"] = agent_id
    return d


def test_agent_api_publishes_actions():
    """#127：GET /api/agents 与 GET /api/agents/{id} 每个 Agent 带 actions 清单，
    且与状态机守卫同源（AGENT_STATUS_TRANSITIONS 派生）——available 不含 approve、
    rejected/discovered/stale/unavailable 不含 reject（消灭必然 409 的入口）；
    启停随 override 位发布 enable/disable 之一（走 set_override、恒合法）。
    409 守卫不动，双保险由既有锁定测试（test_agent_approve_reject_flow）原样覆盖。"""
    settings = _settings("agent_actions")
    with TestClient(create_app(settings, {"fake": FakeEngine()})) as c:
        cat = c.app.state.catalog
        listed = {a["agent_id"]: a
                  for a in c.get("/api/agents", headers=_headers()).json()["agents"]}
        assert listed, "目录为空"
        for a in listed.values():  # 每个 Agent 都带 actions 字段（非空清单）
            assert isinstance(a.get("actions"), list) and a["actions"], a["agent_id"]
        # 内建 available（含 jarvis:default）：不再发布 approve（再批必 409），
        # reject 照发；启停恒发布其一（缺省 enabled → disable）
        for aid in ("jarvis:default", "codex:default", "codex:worker"):
            acts = listed[aid]["actions"]
            assert "approve" not in acts, aid
            assert "reject" in acts, aid
            assert ("enable" in acts) != ("disable" in acts), aid

        # 造一个 user Agent（初始 pending_review），沿合法迁移路径走遍各状态
        async def _mk(agent_id: str, path: tuple[str, ...]) -> None:
            await cat.upsert_agent(_actions_desc(agent_id))
            for to in path:
                await cat.transition_agent(agent_id, to)

        c.portal.call(_mk, "codex:act-pending", ())
        c.portal.call(_mk, "codex:act-available", ("available",))
        c.portal.call(_mk, "codex:act-rejected", ("rejected",))
        c.portal.call(_mk, "codex:act-disabled", ("disabled",))
        c.portal.call(_mk, "codex:act-stale", ("stale",))
        c.portal.call(_mk, "codex:act-unavailable", ("unavailable",))
        c.portal.call(_mk, "codex:act-discovered", ("unavailable", "discovered"))

        # 期望清单 = 状态机目标集直译（approve ⇔ available ∈ 目标集；
        # reject ⇔ rejected ∈ 目标集；缺省 enabled → disable）
        expect = {
            "codex:act-pending": {"approve", "reject", "disable"},
            "codex:act-available": {"reject", "disable"},       # available 再批必 409 → 不发
            "codex:act-rejected": {"approve", "disable"},       # rejected 再拒必 409 → 不发
            "codex:act-disabled": {"approve", "reject", "disable"},
            "codex:act-stale": {"approve", "disable"},          # stale 拒必 409 → 不发
            "codex:act-unavailable": {"approve", "disable"},    # unavailable 拒必 409 → 不发
            "codex:act-discovered": {"approve", "disable"},     # discovered 拒必 409 → 不发
        }
        listed2 = {a["agent_id"]: a
                   for a in c.get("/api/agents", headers=_headers()).json()["agents"]}
        for aid, want in expect.items():
            row = c.get("/api/agents/" + aid, headers=_headers()).json()  # 单查端点同样带
            assert set(row["actions"]) == want, (aid, row["actions"])
            assert set(listed2[aid]["actions"]) == want, aid

        # 启停随 override 位：停用后改发 enable（再 enable 回去 → 复原 disable）
        assert c.post("/api/agents/codex:act-pending/disable", headers=_headers()).status_code == 200
        row = c.get("/api/agents/codex:act-pending", headers=_headers()).json()
        assert "disable" not in row["actions"] and "enable" in row["actions"]
        assert c.post("/api/agents/codex:act-pending/enable", headers=_headers()).status_code == 200
        row = c.get("/api/agents/codex:act-pending", headers=_headers()).json()
        assert set(row["actions"]) == {"approve", "reject", "disable"}
