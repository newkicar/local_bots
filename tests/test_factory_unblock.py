"""票 16 服务级测试：POST /api/factory/issues/{issue_id}/unblock。

验收：①BLOCKED 可经 API 恢复（human_transition 审计留痕）②reason 空 400
③非 BLOCKED 409 ④redispatch 走既有幂等键 task-retry:{issue}:{n} 不重复。
"""
import asyncio

from fastapi.testclient import TestClient

from app.factory.github import GitHubGateway
from app.factory.store import FactoryStore
from app.main import create_app
from tests.fakes import FakeEngine
from tests.test_factory_wiring import (
    _gh,
    _git,
    _open_issues,
    _seed,
    _settings,
    _wait_states,
)

H = {"Authorization": "Bearer test-token"}


def _make_blocked(settings, gh_no: int) -> str:
    """DEVELOPING 种子 + 机器迁 BLOCKED（模拟任务失败 fail-closed 停放）。"""
    iid = _seed(settings, "DEVELOPING", gh_no=gh_no)

    async def _run() -> None:
        store = FactoryStore(settings.factory_db_path)
        try:
            await store.init()
            await store.transition_issue(
                iid, "BLOCKED", idem_key=f"task-failed:{iid}")
        finally:
            await store.close()

    asyncio.run(_run())
    return iid


def _events(settings, kind: str, iid: str) -> list[dict]:
    async def _r() -> list[dict]:
        store = FactoryStore(settings.factory_db_path)
        try:
            await store.init()
            return await store.events(kind, iid)
        finally:
            await store.close()

    return asyncio.run(_r())


def _state(settings, iid: str) -> str:
    return next(r["state"] for r in _open_issues(settings)
                if r["issue_id"] == iid)


def test_unblock_success_returns_pre_blocked_state():
    settings = _settings(
        "t16_unblock_ok",
        ld_factory_scheduler_enabled=False,
        ld_factory_janitor_enabled=False)
    iid = _make_blocked(settings, gh_no=1)
    app = create_app(settings, engines={"codex": FakeEngine()})
    with TestClient(app) as c:
        out = c.post(f"/api/factory/issues/{iid}/unblock",
                     json={"reason": "基线 CI 已修复"}, headers=H)
        assert out.status_code == 200, out.text
        body = out.json()
        assert body["from_state"] == "BLOCKED"
        assert body["to_state"] == "DEVELOPING"
        assert body["actor"] == "web-ui"
        assert body["redispatch"] == {"requested": False}
        assert body["audit"]["ts"] and body["audit"]["event_id"]
    evs = _events(settings, "human_transition", iid)
    assert "actor=web-ui" in evs[-1]["result"]
    assert "reason=基线 CI 已修复" in evs[-1]["result"]
    assert _state(settings, iid) == "DEVELOPING"


def test_unblock_requires_reason():
    settings = _settings(
        "t16_unblock_reason",
        ld_factory_scheduler_enabled=False,
        ld_factory_janitor_enabled=False)
    iid = _seed(settings, "READY", gh_no=2)
    app = create_app(settings, engines={"codex": FakeEngine()})
    with TestClient(app) as c:
        assert c.post(f"/api/factory/issues/{iid}/unblock",
                      json={"reason": "   "}, headers=H).status_code == 400
        assert c.post(f"/api/factory/issues/{iid}/unblock",
                      json={}, headers=H).status_code == 400
    assert _state(settings, iid) == "READY"


def test_unblock_conflict_when_not_blocked():
    settings = _settings(
        "t16_unblock_409",
        ld_factory_scheduler_enabled=False,
        ld_factory_janitor_enabled=False)
    iid = _seed(settings, "READY", gh_no=3)
    app = create_app(settings, engines={"codex": FakeEngine()})
    with TestClient(app) as c:
        out = c.post(f"/api/factory/issues/{iid}/unblock",
                     json={"reason": "误操作"}, headers=H)
        assert out.status_code == 409
    assert _state(settings, iid) == "READY"


def test_unblock_redispatch_dev_retry_idempotent():
    settings = _settings(
        "t16_unblock_retry",
        ld_factory_janitor_enabled=False,
        ld_factory_scheduler_interval_s=1)
    iid = _seed(settings, "READY", gh_no=4)
    gh, git = _gh(), _git()
    app = create_app(
        settings, engines={"codex": FakeEngine(suspend=True)},
        factory_gateway=GitHubGateway(gh), factory_git_runner=git)
    with TestClient(app) as c:
        # 调度循环派发：READY → CLAIMED → task_created → DEVELOPING；
        # 挂起任务永不完成，issue 稳定停放 DEVELOPING
        _wait_states(settings, {"DEVELOPING"})

        async def _block() -> None:
            store = FactoryStore(settings.factory_db_path)
            try:
                await store.init()
                await store.transition_issue(
                    iid, "BLOCKED", idem_key=f"task-failed:{iid}")
            finally:
                await store.close()

        asyncio.run(_block())
        out = c.post(f"/api/factory/issues/{iid}/unblock",
                     json={"reason": "修复后重试", "redispatch": True},
                     headers=H)
        assert out.status_code == 200, out.text
        body = out.json()
        assert body["from_state"] == "BLOCKED"
        assert body["to_state"] == "DEVELOPING"
        assert body["redispatch"]["requested"] is True
        assert body["redispatch"]["chain"] == "dev-retry"
        assert body["redispatch"]["dispatched"] is True
        assert c.post(f"/api/factory/issues/{iid}/unblock",
                      json={"reason": "再次解除"},
                      headers=H).status_code == 409
    retry = _events(settings, "task_retry", iid)
    assert len(retry) == 1
    assert retry[0]["idem_key"] == f"task-retry:{iid}:1"
