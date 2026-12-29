"""#82 验收：/api/factory/status 响应形状契约锁（聚合归 dashboard 前后不变）。

本文件锁定端点 JSON 的键集合与确定性值（全量 / 对话圈定 / 空圈定三视图），
不绑定实现位置——#82 把聚合从 main.py 路由移入 FactoryDashboard.status
前后，本文件必须同样全绿（issue 验收「响应不变，测试锁定前后 JSON」）。

seed 纪律同 TestWebFactoryPanel（tests/tmp_workspace 自建目录，禁 tmp_path；
唯一子目录 + rmtree，避免 WinError 5/183 残留）。
"""
from __future__ import annotations

import asyncio
import os
import shutil
import uuid
from pathlib import Path

from fastapi.testclient import TestClient

from app.factory.store import FactoryStore
from app.main import create_app
from app.settings import Settings
from tests.fakes import FakeEngine

ROOT = Path(__file__).resolve().parent.parent
REPO_A = "newkicar/fact-a"
REPO_B = "newkicar/fact-b"

# 响应形状（#82 前后逐键锁定）
_TOP_KEYS = {"conversation", "breaker_active", "rolling_limit", "projects"}
_ROW_KEYS = {"repo_id", "base_ref", "enabled", "auto_merge", "auto_clean",
             "integration_breaker", "required_checks", "issue_counts",
             "blocked_issues"}
_BLOCKED_KEYS = {"issue_id", "gh_issue_number", "recovery_state", "recovery"}
_RECOVERY_KEYS = {"state", "budget", "episode", "attempts", "suggested_action"}
_BUDGET_KEYS = {"attempts_used", "attempts_total", "last_attempt_ts",
                "last_root_cause"}
_ATTEMPT_KEYS = {"n", "cause", "ts", "verify_started", "verify", "outcome",
                 "escalation_rule", "to_state"}


def _settings(name: str) -> Settings:
    base = ROOT / "tests" / "tmp_workspace" / name
    shutil.rmtree(base, ignore_errors=True)
    d = base / uuid.uuid4().hex[:8]
    os.makedirs(d / "data")
    return Settings(
        ld_data_dir=str(d / "data"),
        ld_workspace_dir=str(d / "workspace"),
        ld_api_token="test-token",
        ld_factory_scheduler_enabled=False,
        ld_factory_janitor_enabled=False,
        ld_agent_sync_on_startup=False,
        _env_file=None,
    )


async def _seed(settings: Settings) -> None:
    """项目 A：breaker 开 + BLOCKED（恢复台账）+ 对话 issue + 发现类 issue；
    项目 B：关、零 issue。"""
    s = FactoryStore(settings.factory_db_path)
    await s.init()
    await s.upsert_project(
        REPO_A, name="fact-a", default_branch="main",
        local_clone_path=r"C:\clone\a", worktree_root=r"C:\wt\a",
        base_ref="origin/main")
    await s.set_feature_flags(REPO_A, enabled=True, auto_merge=True)
    await s.set_integration_breaker(REPO_A, True, reason="ci-failure(seed)")
    req = await s.create_request(REPO_A, "batch", conversation_id="c1")
    i101 = await s.register_issue(REPO_A, req["request_id"], 101)
    await s.transition_issue(i101["issue_id"], "READY")
    await s.transition_issue(i101["issue_id"], "BLOCKED")
    await s.machine_transition(
        i101["issue_id"], recovery_state="RECOVERING",
        recovery_fields={"attempts_used": 1, "attempts_total": 3,
                         "last_attempt_ts": "2026-12-28T00:00:00+00:00",
                         "last_root_cause": "transient-network"},
        reason_rule="enter-recovering", idem_key="contract:mt:ev1",
        episode_id=1)
    await s.append_event(
        "recovery_attempt", i101["issue_id"], "BLOCKED", "BLOCKED",
        idem_key="contract:attempt:ev1:n1",
        result="cause=transient-network;n=1",
        episode_id=1, attempt_no=1)
    i102 = await s.register_issue(REPO_A, req["request_id"], 102)
    await s.transition_issue(i102["issue_id"], "READY")
    i103 = await s.register_issue(REPO_A, None, 103)  # 发现类：仅全量视图
    await s.transition_issue(i103["issue_id"], "READY")
    await s.upsert_project(
        REPO_B, name="fact-b", default_branch="main",
        local_clone_path=r"C:\clone\b", worktree_root=r"C:\wt\b",
        base_ref="origin/main")
    await s.close()


def _row(payload: dict, repo_id: str) -> dict:
    return next(p for p in payload["projects"] if p["repo_id"] == repo_id)


def test_factory_status_full_view_shape_and_values():
    settings = _settings("factory_status_contract_full")
    asyncio.run(_seed(settings))
    with TestClient(create_app(settings, engines={"fake": FakeEngine()})) as c:
        h = {"Authorization": "Bearer test-token"}
        st = c.get("/api/factory/status", headers=h).json()

    assert set(st) == _TOP_KEYS
    assert st["conversation"] is None
    assert st["breaker_active"] is True
    assert st["rolling_limit"] == 2
    assert {p["repo_id"] for p in st["projects"]} == {REPO_A, REPO_B}

    row_a = _row(st, REPO_A)
    assert set(row_a) == _ROW_KEYS
    assert row_a["base_ref"] == "origin/main"
    assert row_a["enabled"] is True and row_a["auto_merge"] is True
    assert row_a["auto_clean"] is False
    assert row_a["integration_breaker"] is True
    assert row_a["required_checks"] == {"pre_merge": [], "post_merge": []}
    # 全量视图：对话 issue + 发现类 issue 都计入（BLOCKED 1 + READY 2）
    assert row_a["issue_counts"] == {"BLOCKED": 1, "READY": 2}
    assert len(row_a["blocked_issues"]) == 1
    blocked = row_a["blocked_issues"][0]
    assert set(blocked) == _BLOCKED_KEYS
    assert blocked["gh_issue_number"] == 101
    assert blocked["recovery_state"] == "RECOVERING"
    rec = blocked["recovery"]
    assert set(rec) == _RECOVERY_KEYS
    assert rec["state"] == "RECOVERING"
    assert rec["episode"] == 1
    assert rec["suggested_action"] == "machine-working"
    assert set(rec["budget"]) == _BUDGET_KEYS
    assert rec["budget"] == {
        "attempts_used": 1, "attempts_total": 3,
        "last_attempt_ts": "2026-12-28T00:00:00+00:00",
        "last_root_cause": "transient-network"}
    assert len(rec["attempts"]) == 1
    assert set(rec["attempts"][0]) == _ATTEMPT_KEYS
    assert rec["attempts"][0]["n"] == 1
    assert rec["attempts"][0]["cause"] == "transient-network"
    assert rec["attempts"][0]["outcome"] == "in-flight"

    row_b = _row(st, REPO_B)
    assert row_b["enabled"] is False
    assert row_b["issue_counts"] == {}
    assert row_b["blocked_issues"] == []


def test_factory_status_conversation_and_empty_views():
    settings = _settings("factory_status_contract_scoped")
    asyncio.run(_seed(settings))
    with TestClient(create_app(settings, engines={"fake": FakeEngine()})) as c:
        h = {"Authorization": "Bearer test-token"}
        scoped = c.get("/api/factory/status?conversation_id=c1",
                       headers=h).json()
        empty = c.get("/api/factory/status?conversation_id=nope",
                      headers=h).json()

    # 对话圈定：发现类 issue（request_id=None）不计入；0 issue 项目不占行
    assert set(scoped) == _TOP_KEYS
    assert scoped["conversation"] == "c1"
    assert [p["repo_id"] for p in scoped["projects"]] == [REPO_A]
    assert _row(scoped, REPO_A)["issue_counts"] == {"BLOCKED": 1, "READY": 1}
    # breaker_active 随可见行聚合（A 可见且熔断开）
    assert scoped["breaker_active"] is True

    # 空圈定：无可见行 → projects 空、breaker_active False
    assert set(empty) == _TOP_KEYS
    assert empty["conversation"] == "nope"
    assert empty["projects"] == []
    assert empty["breaker_active"] is False
    assert empty["rolling_limit"] == 2
