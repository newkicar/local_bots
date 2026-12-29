"""T13 合并后 CI 验证与熔断器——五个验收框测试。

对应 .scratch/software-factory/issues/13-post-merge-ci-verify-breaker.md：
1. 绿路径（CI 绿 → DONE + base_verified + 工厂继续派发）
2. 熔断路径（CI 红 → INTEGRATION_FAILED + 仓库级熔断阻断派发）
3. 熔断事件流水（触发 PR/commit 可查）
4. 人工恢复（记事件 + 工厂继续）
5. Web UI 工厂熔断状态（/api/factory/status + 面板接线）
"""
from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.factory.github import GhResult, GitHubGateway
from app.factory.integration_breaker import IntegrationBreaker
from app.factory.merge_controller import MergeController
from app.factory.scheduler import FactoryScheduler
from app.factory.store import FactoryStore
from app.factory.worktrees import WorktreeManager
from app.task_manager import TaskManager
from tests.factory_seam import make_submission
from tests.fakes import FakeEngine
from tests.test_factory_merge_controller import (
    CI_APP_ID,
    CLONE,
    GREEN,
    HEAD,
    OTHER_APP_ID,
    PR_NUM,
    REPO,
    REPO2,
    WTS,
    FakeMergeGh,
    _make_mergeable_issue,
    _register_project,
    _run,
)
from tests.test_factory_scheduler import FakeGit

ROOT = Path(__file__).resolve().parents[1]
MERGED_SHA = "merged-" + HEAD


class BreakerFakeGh(FakeMergeGh):
    """FakeMergeGh + check-runs 读失败模拟（熔断器 GhError 分支）。"""

    def __init__(self) -> None:
        super().__init__()
        self.check_fail_refs: set[str] = set()

    def _api_check_runs(self, a: tuple) -> GhResult:
        ref = ""
        for x in a:
            if "/commits/" in x:
                ref = x.split("/commits/", 1)[1].split("/", 1)[0]
        if ref in self.check_fail_refs:
            return GhResult(False, 1, "", "gh: API error (simulated)")
        return super()._api_check_runs(a)


@pytest.fixture
def tmp_dir():
    base = Path(__file__).resolve().parent / "tmp_workspace" / "factory_breaker"
    os.makedirs(base, exist_ok=True)
    d = base / uuid.uuid4().hex[:8]
    os.makedirs(d, exist_ok=True)
    return d


@pytest.fixture
async def store(tmp_dir):
    s = FactoryStore(tmp_dir / "factory.db")
    await s.init()
    yield s
    await s.close()


@pytest.fixture
async def tm(tmp_dir):
    t = TaskManager(tmp_dir / "tasks.db")
    await t.open()
    yield t
    await t.close()


async def _make_ready_issue(store, gh_no=202, auto_merge=False):
    await _register_project(store, REPO, CLONE, WTS, auto_merge=auto_merge)
    issue = await store.register_issue(REPO, None, gh_no)
    await store.transition_issue(issue["issue_id"], "READY")
    return issue["issue_id"]


def _scheduler(store, gh, tm):
    gw = GitHubGateway(runner=gh)
    git = FakeGit()
    wtm = WorktreeManager(store, git)
    return FactoryScheduler(store, gw, wtm, tm, git_runner=git, submission=make_submission(tm))


async def _merged_to_verifying(store, gh, gh_no, red=None, pr_number=PR_NUM):
    """造一个已自动合并、处于 VERIFYING_BASE 的 issue；返回 (issue_id, mc)。"""
    i1 = await _make_mergeable_issue(store, gh_no=gh_no, pr_number=pr_number)
    await _register_project(store, REPO, CLONE, WTS, auto_merge=True)
    gh.prs[pr_number] = {"head": {"sha": HEAD}}
    gh.check_runs = list(GREEN)
    if red is not None:
        gh.check_runs_by_ref[MERGED_SHA] = red
    mc = MergeController(store, GitHubGateway(runner=gh))
    out = await mc.attempt_merge(i1)
    assert out["merged"] is True and out["merge_commit_sha"] == MERGED_SHA
    return i1, mc


class TestGreenPath:
    """验收框 1：CI 绿 → DONE + base_verified；工厂对新 ready issue 继续放行。"""

    async def test_green_ci_done_and_dispatch_continues(self, store, tm, tmp_dir):
        i1, mc = await _merged_to_verifying(store, BreakerFakeGh(), gh_no=201)
        gh = BreakerFakeGh()
        gh.check_runs_by_ref[MERGED_SHA] = [_run(MERGED_SHA)]
        breaker = IntegrationBreaker(store, GitHubGateway(runner=gh))
        out = await breaker.verify_base_ci(i1)
        assert out["verified"] is True
        assert (await store.get_issue(i1))["state"] == "DONE"
        evs = await store.events("base_verified", i1)
        assert len(evs) == 1
        assert "pr=42" in evs[0]["result"] and f"sha={MERGED_SHA}" in evs[0]["result"]
        # 合并锁仍持有，验证后应可释放（T12 锁生命周期）
        assert await mc.release_after_verify(i1) is True

        # 工厂继续派发：新 READY issue 五项检查（含 breaker）全过
        i2 = await _make_ready_issue(store, gh_no=202)
        ev = await _scheduler(store, BreakerFakeGh(), tm).evaluate_readiness(i2)
        assert ev["ready"] is True
        assert ev["checks"]["breaker"]["pass"] is True


class TestBreakerPath:
    """验收框 2：CI 红 → INTEGRATION_FAILED + 仓库级熔断，新派发停止。"""

    async def test_red_ci_breaks_repo_and_stops_dispatch(self, store, tm, tmp_dir):
        red = [_run(MERGED_SHA, "failure")]
        i1, _ = await _merged_to_verifying(store, BreakerFakeGh(), gh_no=203,
                                           red=red)
        gh = BreakerFakeGh()
        gh.check_runs_by_ref[MERGED_SHA] = red
        out = await IntegrationBreaker(
            store, GitHubGateway(runner=gh)).verify_base_ci(i1)
        assert out["verified"] is False and out["reason"] == "integration-failed"
        assert (await store.get_issue(i1))["state"] == "INTEGRATION_FAILED"
        assert await store.is_integration_breaker_active(REPO) is True

        i2 = await _make_ready_issue(store, gh_no=204)
        d = await _scheduler(store, BreakerFakeGh(), tm).dispatch(i2)
        assert d["dispatched"] is False
        assert "breaker" in d["reason"].lower()
        assert (await store.get_issue(i2))["state"] == "READY"
        evs = await store.events("dispatch_refused", i2)
        assert any(e["idem_key"] == f"dispatch-refused:{i2}:breaker"
                   for e in evs)


class TestBreakerEvents:
    """验收框 3：熔断事件流水——触发 PR/commit 可查。"""

    async def test_breaker_event_history(self, store, tmp_dir):
        red = [_run(MERGED_SHA, "failure")]
        i1, _ = await _merged_to_verifying(store, BreakerFakeGh(), gh_no=205,
                                           red=red)
        gh = BreakerFakeGh()
        gh.check_runs_by_ref[MERGED_SHA] = red
        await IntegrationBreaker(store, GitHubGateway(runner=gh)).verify_base_ci(i1)

        evs = await store.events("integration_failed", i1)
        assert len(evs) == 1
        assert "pr=42" in evs[0]["result"]
        assert f"sha={MERGED_SHA}" in evs[0]["result"]
        assert "failure=1" in evs[0]["result"]
        # #75：producer 写类型化 Fact 列（prose 证据不变）
        assert evs[0]["pr_number"] == 42
        assert evs[0]["head_sha"] == MERGED_SHA
        assert len(await store.events("integration_breaker_set", REPO)) >= 1
        assert len(await store.events("integration_failed", i1)) == 1


class TestManualRecovery:
    """验收框 4：人工恢复——记事件，工厂继续。"""

    async def test_clear_breaker_resumes_factory(self, store, tm, tmp_dir):
        red = [_run(MERGED_SHA, "failure")]
        i1, _ = await _merged_to_verifying(store, BreakerFakeGh(), gh_no=206,
                                           red=red)
        gh = BreakerFakeGh()
        gh.check_runs_by_ref[MERGED_SHA] = red
        breaker = IntegrationBreaker(store, GitHubGateway(runner=gh))
        await breaker.verify_base_ci(i1)
        assert await store.is_integration_breaker_active(REPO) is True

        was = await breaker.clear_breaker(REPO, actor="manual")
        assert was is True
        assert await store.is_integration_breaker_active(REPO) is False
        evs = await store.events("integration_breaker_cleared", REPO)
        assert len(evs) == 1 and "actor=manual" in evs[0]["result"]

        # 恢复后工厂继续：新 READY issue 五项检查全过
        i2 = await _make_ready_issue(store, gh_no=208)
        ev = await _scheduler(store, BreakerFakeGh(), tm).evaluate_readiness(i2)
        assert ev["ready"] is True

    async def test_clear_unknown_repo_is_noop(self, store, tmp_dir):
        gh = BreakerFakeGh()
        was = await IntegrationBreaker(
            store, GitHubGateway(runner=gh)).clear_breaker(
            "unknown/repo", actor="manual")
        assert was is False


class TestBreakerP0:
    """#2 P0：post_merge 必需集合显式 + 精确 merge SHA 核验 + fail-closed。"""

    async def test_merge_sha_missing_refused(self, store, tmp_dir):
        i1 = await _make_mergeable_issue(store, gh_no=220, pr_number=PR_NUM)
        for st in ("MERGE_READY", "MERGING", "VERIFYING_BASE"):
            await store.transition_issue(i1, st)
        gh = BreakerFakeGh()
        gh.check_runs_by_ref[MERGED_SHA] = [_run(MERGED_SHA)]
        out = await IntegrationBreaker(
            store, GitHubGateway(runner=gh)).verify_base_ci(i1)
        assert out == {"verified": False, "reason": "merge-sha-missing"}
        assert (await store.get_issue(i1))["state"] == "VERIFYING_BASE"
        assert await store.is_integration_breaker_active(REPO) is False
        evs = await store.events("base_verify_failed", i1)
        assert len(evs) == 1 and evs[0]["result"] == "merge-sha-missing"

    async def test_post_merge_unconfigured_refused(self, store, tmp_dir):
        i1, _ = await _merged_to_verifying(store, BreakerFakeGh(), gh_no=221)
        await store.set_required_checks(REPO, pre_merge=["ci"], post_merge=[])
        gh = BreakerFakeGh()
        gh.check_runs_by_ref[MERGED_SHA] = [_run(MERGED_SHA)]
        out = await IntegrationBreaker(
            store, GitHubGateway(runner=gh)).verify_base_ci(i1)
        assert out == {"verified": False, "reason": "checks-unconfigured"}
        assert (await store.get_issue(i1))["state"] == "VERIFYING_BASE"
        evs = await store.events("base_verify_failed", i1)
        assert len(evs) == 1
        assert "required-checks-unconfigured" in evs[0]["result"]

    async def test_stale_success_keeps_pending(self, store, tmp_dir):
        i1, _ = await _merged_to_verifying(store, BreakerFakeGh(), gh_no=222)
        gh = BreakerFakeGh()
        # 旧 head（HEAD）的结论不产生于 post-merge SHA → sha-mismatch 不采信
        gh.check_runs_by_ref[MERGED_SHA] = [_run(HEAD)]
        out = await IntegrationBreaker(
            store, GitHubGateway(runner=gh)).verify_base_ci(i1)
        assert out == {"verified": False, "reason": "ci-pending"}
        assert (await store.get_issue(i1))["state"] == "VERIFYING_BASE"
        assert await store.is_integration_breaker_active(REPO) is False
        evs = await store.events("base_verify_pending", i1)
        assert len(evs) == 1 and "sha-mismatch=ci" in evs[0]["result"]


class TestBreakerGuardsMerge:
    """熔断期间 attempt_merge 拒绝新合并（与调度门一致的仓库级闸门）。"""

    async def test_attempt_merge_refused_while_breaker(self, store, tmp_dir):
        _, mc = await _merged_to_verifying(store, BreakerFakeGh(), gh_no=209)
        await store.set_integration_breaker(REPO, True, reason="simulated")
        i3 = await _make_mergeable_issue(store, gh_no=210, pr_number=PR_NUM)
        out = await mc.attempt_merge(i3)
        assert out == {"merged": False, "reason": "breaker-set"}
        refused = await store.events("merge_refused", i3)
        assert any((e["result"] or "").startswith("breaker-set")
                   for e in refused)


class TestPendingAndReadFailure:
    """非红非绿（pending/零 runs）与读失败：不改状态、不熔断，可再验证。"""

    async def test_pending_keeps_verifying_base(self, store, tmp_dir):
        i1, _ = await _merged_to_verifying(store, BreakerFakeGh(), gh_no=211)
        gh = BreakerFakeGh()
        gh.check_runs_by_ref[MERGED_SHA] = [
            _run(MERGED_SHA, conclusion=None, status="in_progress")]
        out = await IntegrationBreaker(
            store, GitHubGateway(runner=gh)).verify_base_ci(i1)
        assert out == {"verified": False, "reason": "ci-pending"}
        assert (await store.get_issue(i1))["state"] == "VERIFYING_BASE"
        assert await store.is_integration_breaker_active(REPO) is False
        assert len(await store.events("base_verify_pending", i1)) == 1

    async def test_read_failure_no_state_change(self, store, tmp_dir):
        i1, _ = await _merged_to_verifying(store, BreakerFakeGh(), gh_no=212)
        gh = BreakerFakeGh()
        gh.check_fail_refs.add(MERGED_SHA)
        out = await IntegrationBreaker(
            store, GitHubGateway(runner=gh)).verify_base_ci(i1)
        assert out == {"verified": False, "reason": "read-failed"}
        assert (await store.get_issue(i1))["state"] == "VERIFYING_BASE"
        assert await store.is_integration_breaker_active(REPO) is False
        evs = await store.events("base_verify_failed", i1)
        assert len(evs) == 1 and "GhError" not in evs[0]["result"]


class TestWebFactoryPanel:
    """验收框 5：Web UI 可见工厂熔断状态（API 契约 + 三端接线）。"""

    def test_factory_status_and_clear_api(self):
        from app.main import create_app
        from app.settings import Settings

        # 本机 tmp 目录偶发 WinError 5 残留锁：每次运行用唯一子目录，不做 rmtree
        base = ROOT / "tests" / "tmp_workspace" / "factory_breaker_api"
        d = base / uuid.uuid4().hex[:8]
        os.makedirs(d / "data")
        settings = Settings(
            ld_data_dir=str(d / "data"),
            ld_workspace_dir=str(d / "workspace"),
            ld_api_token="test-token",
            _env_file=None,
        )

        async def seed() -> None:
            s = FactoryStore(settings.factory_db_path)
            await s.init()
            await _register_project(s, REPO, CLONE, WTS, auto_merge=True)
            iss = await s.register_issue(REPO, None, 77)
            await s.transition_issue(iss["issue_id"], "READY")
            await s.set_integration_breaker(REPO, True, reason="ci-failure（预置）")
            await s.close()

        asyncio.run(seed())
        with TestClient(create_app(settings, {"fake": FakeEngine()})) as c:
            h = {"Authorization": "Bearer test-token"}
            st = c.get("/api/factory/status", headers=h).json()
            assert st["breaker_active"] is True
            row = next(p for p in st["projects"] if p["repo_id"] == REPO)
            assert row["integration_breaker"] is True
            assert row["issue_counts"].get("READY") == 1
            r = c.post("/api/factory/breaker/clear",
                       json={"repo_id": REPO}, headers=h)
            assert r.status_code == 200
            assert r.json()["integration_breaker"] is False
            st2 = c.get("/api/factory/status", headers=h).json()
            assert st2["breaker_active"] is False
            row2 = next(p for p in st2["projects"] if p["repo_id"] == REPO)
            assert row2["auto_clean"] is False

            async def open_clean() -> None:
                s = FactoryStore(settings.factory_db_path)
                await s.init()
                await s.set_feature_flags(REPO, auto_clean=True)
                await s.close()

            asyncio.run(open_clean())
            st3 = c.get("/api/factory/status", headers=h).json()
            row3 = next(p for p in st3["projects"] if p["repo_id"] == REPO)
            assert row3["auto_clean"] is True
            assert c.post("/api/factory/breaker/clear",
                          json={"repo_id": "unknown/repo"},
                          headers=h).status_code == 404

    def test_web_panel_wiring(self):
        web = ROOT / "web"
        html = (web / "index.html").read_text(encoding="utf-8")
        js = (web / "app.js").read_text(encoding="utf-8")
        css = (web / "style.css").read_text(encoding="utf-8")
        assert 'data-panel="factory"' in html
        assert 'id="factory-list"' in html
        assert "refreshFactory" in js
        assert "/api/factory/status" in js
        assert ".factory-row" in css

    def test_factory_status_conversation_filter(self):
        """factory-conv-filter：issue 统计随 conversation_id 圈定；发现类仅全量视图。"""
        from app.main import create_app
        from app.settings import Settings

        # 与 test_factory_status_and_clear_api 同纪律：唯一子目录，不做 rmtree
        base = ROOT / "tests" / "tmp_workspace" / "factory_conv_filter"
        d = base / uuid.uuid4().hex[:8]
        os.makedirs(d / "data")
        settings = Settings(
            ld_data_dir=str(d / "data"),
            ld_workspace_dir=str(d / "workspace"),
            ld_api_token="test-token",
            _env_file=None,
        )

        async def seed() -> None:
            s = FactoryStore(settings.factory_db_path)
            await s.init()
            await _register_project(s, REPO, CLONE, WTS, auto_merge=True)
            req = await s.create_request(REPO, "batch", conversation_id="c1")
            await s.register_issue(REPO, req["request_id"], 101)
            # 发现类 issue：request_id=None 直接登记，只属全量视图
            await s.register_issue(REPO, None, 202)
            await s.close()

        asyncio.run(seed())
        with TestClient(create_app(settings, {"fake": FakeEngine()})) as c:
            h = {"Authorization": "Bearer test-token"}
            full = c.get("/api/factory/status", headers=h).json()
            assert full["conversation"] is None
            row = next(p for p in full["projects"] if p["repo_id"] == REPO)
            assert sum(row["issue_counts"].values()) == 2

            scoped = c.get("/api/factory/status?conversation_id=c1",
                          headers=h).json()
            assert scoped["conversation"] == "c1"
            srow = next(p for p in scoped["projects"] if p["repo_id"] == REPO)
            assert sum(srow["issue_counts"].values()) == 1
            # 仓库行 / 开关字段保持全局：scoped 与 full 视图须完全一致（除 issue_counts）
            row_nocounts = {k: v for k, v in row.items() if k != "issue_counts"}
            srow_nocounts = {k: v for k, v in srow.items() if k != "issue_counts"}
            assert srow_nocounts == row_nocounts

            # #10：该对话名下无登记 issue -> 对话视图项目列表为空，
            #       不再为未被对话动过的仓库占行
            empty = c.get("/api/factory/status?conversation_id=nope",
                         headers=h).json()
            assert empty["projects"] == []


    def test_factory_status_conversation_hides_projects_without_issues(self):
        """#10：对话视图只返回该对话名下至少 1 个 issue 的项目。

        对话 c1 在项目 A（REPO）名下有 1 个 issue、项目 B（REPO2）
        名下 0 个 -> 带 c1 的响应 projects 仅含 A；不带参数的全量
        响应 projects 含 A、B 且统计为全量。
        """
        from app.main import create_app
        from app.settings import Settings

        # 同纪律：唯一子目录，不做 rmtree
        base = ROOT / "tests" / "tmp_workspace" / "factory_conv_hide"
        d = base / uuid.uuid4().hex[:8]
        os.makedirs(d / "data")
        settings = Settings(
            ld_data_dir=str(d / "data"),
            ld_workspace_dir=str(d / "workspace"),
            ld_api_token="test-token",
            _env_file=None,
        )

        async def seed() -> None:
            s = FactoryStore(settings.factory_db_path)
            await s.init()
            # 项目 A：对话 c1 名下 1 个 issue + 1 个发现类（只属全量视图）
            await _register_project(s, REPO, CLONE, WTS, auto_merge=True)
            req = await s.create_request(REPO, "batch", conversation_id="c1")
            await s.register_issue(REPO, req["request_id"], 301)
            await s.register_issue(REPO, None, 302)
            # 项目 B：0 个 issue
            await _register_project(s, REPO2, CLONE, WTS, auto_merge=False)
            await s.close()

        asyncio.run(seed())
        with TestClient(create_app(settings, {"fake": FakeEngine()})) as c:
            h = {"Authorization": "Bearer test-token"}
            scoped = c.get("/api/factory/status?conversation_id=c1",
                          headers=h).json()
            assert scoped["conversation"] == "c1"
            assert [p["repo_id"] for p in scoped["projects"]] == [REPO]
            assert sum(scoped["projects"][0]["issue_counts"].values()) == 1

            full = c.get("/api/factory/status", headers=h).json()
            assert full["conversation"] is None
            assert {p["repo_id"] for p in full["projects"]} == {REPO, REPO2}
            arow = next(p for p in full["projects"] if p["repo_id"] == REPO)
            assert sum(arow["issue_counts"].values()) == 2
            brow = next(p for p in full["projects"] if p["repo_id"] == REPO2)
            assert brow["issue_counts"] == {}

RED = [_run(MERGED_SHA, "failure")]


def _scheduler_mc(store, gh, tm, mc):
    gw = GitHubGateway(runner=gh)
    git = FakeGit()
    wtm = WorktreeManager(store, git)
    return FactoryScheduler(store, gw, wtm, tm, git_runner=git, submission=make_submission(tm), merge_controller=mc)


class TestSchedulerLiveTrigger:
    """poll live trigger：先复核在飞 VERIFYING_BASE，再派发。"""

    async def test_poll_green_dispatches_next(self, store, tm):
        gh = BreakerFakeGh()
        i1, mc = await _merged_to_verifying(store, gh, gh_no=213)
        gh.check_runs_by_ref[MERGED_SHA] = [_run(MERGED_SHA)]
        i2 = await _make_ready_issue(store, gh_no=214)
        results = await _scheduler_mc(store, gh, tm, mc).poll()
        assert [r["issue_id"] for r in results if r["dispatched"]] == [i2]
        assert (await store.get_issue(i1))["state"] == "DONE"
        assert await mc.release_after_verify(i1) is False

    async def test_poll_red_breaker_blocks(self, store, tm):
        gh = BreakerFakeGh()
        i1, _ = await _merged_to_verifying(store, gh, gh_no=215, red=RED)
        i2 = await _make_ready_issue(store, gh_no=216)
        results = await _scheduler_mc(store, gh, tm, None).poll()
        assert (await store.get_issue(i1))["state"] == "INTEGRATION_FAILED"
        assert await store.is_integration_breaker_active(REPO) is True
        r = next(x for x in results if x["issue_id"] == i2)
        assert r["dispatched"] is False
        assert "breaker" in r["reason"].lower()

    async def test_recovery_then_dispatch(self, store, tm):
        gh = BreakerFakeGh()
        i1, mc = await _merged_to_verifying(store, gh, gh_no=217, red=RED)
        i2 = await _make_ready_issue(store, gh_no=218)
        await _scheduler_mc(store, gh, tm, mc).poll()
        assert (await store.get_issue(i1))["state"] == "INTEGRATION_FAILED"
        ib = IntegrationBreaker(store, GitHubGateway(runner=gh), mc)
        assert await ib.clear_breaker(REPO, actor="web") is True
        results = await _scheduler_mc(store, gh, tm, mc).poll()
        assert [r["issue_id"] for r in results if r["dispatched"]] == [i2]
        evs = await store.events("integration_breaker_cleared", REPO)
        assert len(evs) == 1
        assert "actor=web" in evs[0]["result"]
        assert await ib.clear_breaker(REPO) is False
        assert len(await store.events("integration_breaker_cleared", REPO)) == 1


class TestBreakerAppGate:
    """#7 Part 2 合并后来源身份门禁：pending 桶（wrong-app/no-app/
    app-unconfigured）→ ci-pending + 租约保持；红/绿照常释放租约。"""

    async def test_wrong_app_pending_keeps_lease(self, store):
        gh = BreakerFakeGh()
        i1, mc = await _merged_to_verifying(store, gh, gh_no=311)
        gh.check_runs_by_ref[MERGED_SHA] = [_run(MERGED_SHA,
                                                 app=OTHER_APP_ID)]
        ib = IntegrationBreaker(store, GitHubGateway(runner=gh), mc)
        out = await ib.verify_base_ci(i1)
        assert out == {"verified": False, "reason": "ci-pending"}
        assert (await store.get_issue(i1))["state"] == "VERIFYING_BASE"
        assert await store.is_integration_breaker_active(REPO) is False
        evs = await store.events("base_verify_pending", i1)
        assert len(evs) == 1 and "wrong-app=ci" in evs[0]["result"]
        # 未判绿不释放租约：(repo, base) 串行约束保持
        assert await store.lease_holder(f"merge:{REPO}:main") == "factory"

    async def test_str_entry_unconfigured_pending_keeps_lease(self, store):
        gh = BreakerFakeGh()
        i1, mc = await _merged_to_verifying(store, gh, gh_no=312)
        await store.set_required_checks(
            REPO, pre_merge=[{"name": "ci", "app_id": CI_APP_ID}],
            post_merge=["ci"])
        gh.check_runs_by_ref[MERGED_SHA] = [_run(MERGED_SHA)]
        ib = IntegrationBreaker(store, GitHubGateway(runner=gh), mc)
        out = await ib.verify_base_ci(i1)
        assert out == {"verified": False, "reason": "ci-pending"}
        evs = await store.events("base_verify_pending", i1)
        assert len(evs) == 1 and "app-unconfigured=ci" in evs[0]["result"]
        assert await store.lease_holder(f"merge:{REPO}:main") == "factory"

    async def test_no_app_pending_keeps_lease(self, store):
        gh = BreakerFakeGh()
        i1, mc = await _merged_to_verifying(store, gh, gh_no=313)
        gh.check_runs_by_ref[MERGED_SHA] = [_run(MERGED_SHA, app=None)]
        ib = IntegrationBreaker(store, GitHubGateway(runner=gh), mc)
        out = await ib.verify_base_ci(i1)
        assert out["reason"] == "ci-pending"
        evs = await store.events("base_verify_pending", i1)
        assert len(evs) == 1 and "no-app=ci" in evs[0]["result"]
        assert await store.lease_holder(f"merge:{REPO}:main") == "factory"

    async def test_green_releases_lease(self, store):
        gh = BreakerFakeGh()
        i1, mc = await _merged_to_verifying(store, gh, gh_no=314)
        gh.check_runs_by_ref[MERGED_SHA] = [_run(MERGED_SHA)]
        ib = IntegrationBreaker(store, GitHubGateway(runner=gh), mc)
        out = await ib.verify_base_ci(i1)
        assert out == {"verified": True}
        assert (await store.get_issue(i1))["state"] == "DONE"
        assert await store.lease_holder(f"merge:{REPO}:main") is None

    async def test_red_breaker_releases_lease(self, store):
        gh = BreakerFakeGh()
        i1, mc = await _merged_to_verifying(store, gh, gh_no=315, red=RED)
        ib = IntegrationBreaker(store, GitHubGateway(runner=gh), mc)
        out = await ib.verify_base_ci(i1)
        assert out == {"verified": False, "reason": "integration-failed"}
        assert (await store.get_issue(i1))["state"] == "INTEGRATION_FAILED"
        assert await store.is_integration_breaker_active(REPO) is True
        assert await store.lease_holder(f"merge:{REPO}:main") is None
