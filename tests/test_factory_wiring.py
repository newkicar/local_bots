"""T19 验收：工厂调度器服务接线——生命周期、事件闭环、重启核对与容错。

service-level：create_app + TestClient + FakeEngine（engines 键 "codex"，
服务 factory 派发的 captain/reviewer 任务），假 gh（FakeGh）/ 假 git（FakeGit）
经 factory_gateway / factory_git_runner 注入。不 import 任何真实引擎模块，
gh/git 子进程一律 fake。

覆盖（工单 19 验收框）：
1. READY issue 经周期 poll 派发 → dev 任务 completed 经 _notify 事件进
   on_task_state → push + PR + 独立评审（REVIEWING）；
2. 重启核对：孤儿 DEVELOPING（任务流水有、TaskManager 无）→ BLOCKED；
3. ld_factory_scheduler_enabled=False：READY 保持停放、不派发；
4. 启动期 gh 瞬断（ensure_ready 首轮失败）：lifespan 记 warning 不阻断，
   周期循环存活，后续 PR 创建成功；
5. app.state.factory_* 组件暴露（对象随服务生命周期构造）；
6. #82：janitor / breaker 单实例接线（路由消费 app.state 既有实例，
   spy 证明零按请求构造）。
"""
from __future__ import annotations

import asyncio
import os
import shutil
import time

from fastapi.testclient import TestClient

from app.factory.github import GhResult, GitHubGateway
from app.factory.integration_breaker import IntegrationBreaker
from app.factory.janitor import Janitor
from app.factory.merge_controller import MergeController
from app.factory.scheduler import FactoryScheduler
from app.factory.store import FactoryStore
from app.factory.worktrees import GitResult, WorktreeManager
from app.main import create_app
from app.settings import Settings
from tests.fakes import FakeEngine
from tests.test_factory_scheduler import FakeGh, FakeGit

REPO = "newkicar/local-dots-factory-test"
CLONE = r"C:\clones\test"
WTS = r"C:\clones\test\wts"
BASE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "tests", "tmp_workspace")
PR_STATES = ("PR_OPEN", "REVIEWING", "WAITING_CI", "MERGE_READY")


def _settings(name: str, **kw) -> Settings:
    d = os.path.join(BASE, name)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    return Settings(
        ld_data_dir=os.path.join(d, "data"),
        ld_workspace_dir=os.path.join(d, "workspace"),
        ld_api_token="test-token",
        _env_file=None,
        **kw,
    )


def _gh() -> FakeGh:
    gh = FakeGh()
    gh.pr_head_sha = "deadbeef"
    gh.pr_results = [{"url": "https://github.com/x/y/pull/1", "number": 1}]
    return gh


def _git() -> FakeGit:
    ok = lambda: [GitResult(True, 0, "", "")]
    return FakeGit({
        "worktree list": ok(),
        "worktree add": ok(),
        "push -u": ok(),
    })


def _seed(settings: Settings, state: str, *, gh_no: int = 1,
          orphan_task: bool = False) -> str:
    """独立工厂库预置项目/issue（句柄独立、随即关闭，避免锁竞争）。"""
    os.makedirs(os.path.dirname(str(settings.factory_db_path)), exist_ok=True)

    async def _run() -> str:
        store = FactoryStore(settings.factory_db_path)
        try:
            await store.init()
            await store.upsert_project(REPO, name="test-repo",
                                       default_branch="main",
                                       local_clone_path=CLONE,
                                       worktree_root=WTS, base_ref="main")
            await store.set_feature_flags(REPO, enabled=True, issue_discovery=False)
            issue = await store.register_issue(REPO, None, gh_no)
            iid = issue["issue_id"]
            # register_issue 落库即 PLANNING；入 DEVELOPING 须走
            # READY → CLAIMED → DEVELOPING 合法链（对齐 scheduler.dispatch 语义）
            if state not in ("PLANNING", "READY"):
                await store.transition_issue(iid, "READY")
                await store.transition_issue(iid, "CLAIMED")
            if state == "DEVELOPING":
                await store.transition_issue(iid, "DEVELOPING")
            elif state == "READY":
                await store.transition_issue(iid, "READY")
            if orphan_task:
                # 事件流水记了 task_created 但 TaskManager 无对应任务（模拟崩溃重启）
                await store.append_event(
                    "task_created", iid, "DEVELOPING", "DEVELOPING",
                    idem_key=f"task-created:{iid}",
                    result=(f"task_id=T000000000001;run_id=R000000000001;"
                            f"branch=factory/issue-{gh_no};"
                            f"worktree={WTS}/issue-{gh_no}"))
            return iid
        finally:
            await store.close()

    return asyncio.run(_run())


def _open_issues(settings: Settings) -> list[dict]:
    async def _r() -> list[dict]:
        store = FactoryStore(settings.factory_db_path)
        try:
            await store.init()
            return await store.list_issues()
        finally:
            await store.close()

    return asyncio.run(_r())


def _wait_states(settings: Settings, states: set[str],
                 timeout: float = 15.0) -> list[dict]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        rows = _open_issues(settings)
        hits = [r for r in rows if r["state"] in states]
        if hits:
            return hits
        time.sleep(0.1)
    got = [(r["issue_id"], r["state"]) for r in _open_issues(settings)]
    raise AssertionError(f"未在 {timeout}s 内命中 {states}：{got}")


def _pr_creates(gh: FakeGh) -> int:
    return sum(1 for c in gh.calls if c[:2] == ("pr", "create"))


class OutageGh(FakeGh):
    """前两次 gh 调用（ensure_ready 的 --version / auth status）失败——
    模拟服务启动瞬间 gh CLI 不可用；之后恢复。"""

    def __init__(self) -> None:
        super().__init__()
        self.pr_head_sha = "deadbeef"
        self.pr_results = [{"url": "https://github.com/x/y/pull/1", "number": 1}]
        self._outage = 2

    async def run(self, args: list[str], *, timeout: float = 60.0) -> GhResult:
        a = tuple(args)
        if self._outage > 0 and a[0] in ("--version", "auth"):
            self._outage -= 1
            return GhResult(False, 1, "", "gh: transient outage (simulated)")
        return await super().run(args, timeout=timeout)


# ============================================================
# 用例
# ============================================================

def test_ready_issue_full_loop_to_review():
    """验收框 1/2：READY → 派发 → dev 完成（事件）→ PR_OPEN/REVIEWING。"""
    settings = _settings("t19_loop", ld_factory_janitor_enabled=False,
                         ld_factory_scheduler_interval_s=1)
    iid = _seed(settings, "READY")
    gh, git = _gh(), _git()
    app = create_app(
        settings,
        engines={"codex": FakeEngine(delay=0.05)},
        factory_gateway=GitHubGateway(gh),
        factory_git_runner=git,
    )
    with TestClient(app):
        rows = _wait_states(settings, set(PR_STATES))
        row = next(r for r in rows if r["issue_id"] == iid)
        assert row["state"] in PR_STATES
        # 事件闭环证据：dev 任务 completed 经 _notify → on_task_state 收尾
        assert app.state.factory_scheduler._task_issue, "task→issue 映射未写入"
        assert _pr_creates(gh) == 1, "PR 只允许创建一次（终态事件去重）"
        git_keys = [FakeGit._key(list(c)) for c in git.calls]
        assert "push -u" in git_keys
    # 验收框 5：组件随服务生命周期构造并暴露
    assert isinstance(app.state.factory_scheduler, FactoryScheduler)
    assert isinstance(app.state.factory_gateway, GitHubGateway)
    assert isinstance(app.state.factory_worktrees, WorktreeManager)
    assert isinstance(app.state.factory_merge_controller, MergeController)
    assert isinstance(app.state.factory_stop, asyncio.Event)


def test_restart_orphan_developing_blocks():
    """验收框 3：重启核对——任务缺失的在途 DEVELOPING → BLOCKED。"""
    settings = _settings("t19_orphan", ld_factory_janitor_enabled=False,
                         ld_factory_scheduler_interval_s=1)
    iid = _seed(settings, "DEVELOPING", orphan_task=True)
    gh, git = _gh(), _git()
    app = create_app(
        settings,
        engines={"codex": FakeEngine(delay=0.05)},
        factory_gateway=GitHubGateway(gh),
        factory_git_runner=git,
    )
    with TestClient(app):
        rows = _wait_states(settings, {"BLOCKED"})
        row = next(r for r in rows if r["issue_id"] == iid)
        assert row["state"] == "BLOCKED"
    # 核对留痕：restart_reconciled 事件 + 未被周期循环二次派发
    async def _events():
        store = FactoryStore(settings.factory_db_path)
        try:
            await store.init()
            evs = await store.events("restart_reconciled", iid)
        finally:
            await store.close()
        return evs

    evs = asyncio.run(_events())
    assert evs and "action=blocked" in (evs[0].get("result") or "")
    assert _pr_creates(gh) == 0


def test_scheduler_disabled_parks_ready():
    """验收框 4：调度器关闭时 READY 停放（不派发、不建任务）。"""
    settings = _settings(
        "t19_off",
        ld_factory_janitor_enabled=False,
        ld_factory_scheduler_enabled=False,
    )
    iid = _seed(settings, "READY")
    gh, git = _gh(), _git()
    app = create_app(
        settings,
        engines={"codex": FakeEngine(delay=0.05)},
        factory_gateway=GitHubGateway(gh),
        factory_git_runner=git,
    )
    with TestClient(app):
        time.sleep(1.5)  # 若循环误跑，1s 间隔内早已派发
    rows = _open_issues(settings)
    row = next(r for r in rows if r["issue_id"] == iid)
    assert row["state"] == "READY"
    assert _pr_creates(gh) == 0
    assert not [k for k in (FakeGit._key(list(c)) for c in git.calls)
                if k == "worktree add"]


def test_gh_outage_at_startup_does_not_kill_service():
    """验收框 4（容错）：启动期 gh 瞬断 → lifespan 记 warning，
    周期循环存活；dev 完成后 PR 创建成功。"""
    settings = _settings("t19_outage", ld_factory_janitor_enabled=False,
                         ld_factory_scheduler_interval_s=1)
    iid = _seed(settings, "READY")
    gh, git = OutageGh(), _git()
    app = create_app(
        settings,
        engines={"codex": FakeEngine(delay=0.05)},
        factory_gateway=GitHubGateway(gh),
        factory_git_runner=git,
    )
    with TestClient(app):
        rows = _wait_states(settings, set(PR_STATES))
        row = next(r for r in rows if r["issue_id"] == iid)
        assert row["state"] in PR_STATES
        assert _pr_creates(gh) == 1


def test_factory_components_constructed_before_app():
    """验收框 5：五件套组件在 app.state 暴露（默认真实 runner 亦不崩溃）。"""
    settings = _settings("t19_components")
    app = create_app(settings, engines={"codex": FakeEngine()})
    assert isinstance(app.state.factory_scheduler, FactoryScheduler)
    assert isinstance(app.state.factory_gateway, GitHubGateway)
    assert isinstance(app.state.factory_worktrees, WorktreeManager)
    assert isinstance(app.state.factory_merge_controller, MergeController)
    assert isinstance(app.state.factory_stop, asyncio.Event)


def test_janitor_and_breaker_single_instance_wiring():
    """#82：janitor / breaker 单实例接线——路由消费既有实例，不按请求重建。

    经 app.state 取出唯一实例并打 spy：若路由仍自行构造（旧 janitor-web /
    breaker-clear 行为），spy 不会命中 → 用例红。janitor 路由与 breaker-clear
    路由必须落在同一对实例上（lifespan 周期循环共用同一 janitor）。
    """
    settings = _settings("t82_single_instance",
                         ld_factory_scheduler_enabled=False,
                         ld_factory_janitor_enabled=False)
    _seed(settings, "READY")
    app = create_app(settings, engines={"codex": FakeEngine()})
    janitor = app.state.factory_janitor
    breaker = app.state.factory_breaker
    assert isinstance(janitor, Janitor)
    assert isinstance(breaker, IntegrationBreaker)

    jan_calls: list[dict] = []
    breaker_calls: list[dict] = []
    real_clean, real_clear = janitor.clean, breaker.clear_breaker

    async def spy_clean(repo_id, *, confirm=False, delete_branches=False):
        jan_calls.append({"repo_id": repo_id, "confirm": confirm,
                          "delete_branches": delete_branches})
        return await real_clean(repo_id, confirm=confirm,
                                delete_branches=delete_branches)

    async def spy_clear(repo_id, *, actor="manual"):
        breaker_calls.append({"repo_id": repo_id, "actor": actor})
        return await real_clear(repo_id, actor=actor)

    janitor.clean = spy_clean
    breaker.clear_breaker = spy_clear

    h = {"Authorization": "Bearer test-token"}
    with TestClient(app) as c:
        r = c.post("/api/factory/janitor", json={"repo_id": REPO}, headers=h)
        assert r.status_code == 200
        assert jan_calls == [{"repo_id": REPO, "confirm": False,
                              "delete_branches": False}]
        r2 = c.post("/api/factory/breaker/clear",
                    json={"repo_id": REPO}, headers=h)
        assert r2.status_code == 200
        assert breaker_calls == [{"repo_id": REPO, "actor": "web-ui"}]


def test_required_checks_api_endpoints():
    """#7 Part 2：required-checks 端点 404/422/200 + status 暴露配置。"""
    settings = _settings("t19_required_checks",
                         ld_factory_scheduler_enabled=False,
                         ld_factory_janitor_enabled=False)
    _seed(settings, "PLANNING")
    app = create_app(settings, engines={"codex": FakeEngine()})
    h = {"Authorization": "Bearer test-token"}
    with TestClient(app) as c:
        r = c.post("/api/factory/required-checks",
                   json={"repo_id": "other/repo",
                         "pre_merge": ["ci"]},
                   headers=h)
        assert r.status_code == 404
        r = c.post("/api/factory/required-checks",
                   json={"repo_id": REPO,
                         "pre_merge": [{"name": "ci",
                                        "app_id": True}]},
                   headers=h)
        assert r.status_code == 422
        assert "app_id" in r.json()["detail"]
        r = c.post("/api/factory/required-checks",
                   json={"repo_id": REPO,
                         "pre_merge": [{"name": "ci", "app_id": 43}],
                         "post_merge": ["ci"]},
                   headers=h)
        assert r.status_code == 200
        body = r.json()
        assert body["repo_id"] == REPO
        assert body["required_checks"]["pre_merge"] == \
            [{"name": "ci", "app_id": 43}]
        assert body["required_checks"]["post_merge"] == ["ci"]
        s = c.get("/api/factory/status", headers=h).json()
        row = next(p for p in s["projects"] if p["repo_id"] == REPO)
        assert row["required_checks"] == {
            "pre_merge": [{"name": "ci", "app_id": 43}],
            "post_merge": ["ci"]}


def test_factory_status_rolling_limit_default_and_override():
    """票 21：status API 返回当前 rolling_limit；默认 2，env 覆写重启生效。"""
    settings = _settings("t21_rolling_default",
                         ld_factory_scheduler_enabled=False,
                         ld_factory_janitor_enabled=False)
    _seed(settings, "PLANNING")
    app = create_app(settings, engines={"codex": FakeEngine()})
    h = {"Authorization": "Bearer test-token"}
    with TestClient(app) as c:
        assert app.state.factory_scheduler.rolling_limit == 2
        s = c.get("/api/factory/status", headers=h).json()
        assert s["rolling_limit"] == 2

    settings5 = _settings("t21_rolling_override",
                          ld_factory_scheduler_enabled=False,
                          ld_factory_janitor_enabled=False,
                          ld_factory_rolling_limit=5)
    _seed(settings5, "PLANNING")
    app5 = create_app(settings5, engines={"codex": FakeEngine()})
    with TestClient(app5) as c:
        assert app5.state.factory_scheduler.rolling_limit == 5
        s = c.get("/api/factory/status", headers=h).json()
        assert s["rolling_limit"] == 5
