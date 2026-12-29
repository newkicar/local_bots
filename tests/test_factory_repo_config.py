"""#68 验收：网页端仓库接入与工厂跟进开关（服务层 + HTTP 外部行为）。

验收对照（issue #68）：
- 注册：表单校验（owner/repo）、自动克隆、缺省关闭（enabled=false）、
  克隆失败/探测失败不写台账、同名目录复用；
- 关闭：三种停止处置（A 只停新 / B 默认暂停在飞 issue 保留 prior_state /
  C 追加取消在飞任务）；repo_paused 内部标志绝不动（共识 4）；
- 开启：PAUSED issue 按 prior_state 批量恢复现场态；
- 关闭期间发现、派发、auto_merge 全部跳过该仓库（调度器闸门验收）；
  PAUSED issue 收尾链 no-op（不 push/PR）；
- 审计事件落库（repo_registered / repo_enabled / repo_disabled）；
- HTTP 面：401 鉴权、422 校验、409 冲突、404 未登记、502 克隆失败。

纪律：不碰真实 github.com——网关经 FakeGateway / GitHubGateway(runner=fake)
注入缝；自建 tests/tmp_workspace 目录（禁 tmp_path / tempfile.mkdtemp）。
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.factory.github import GhError, GhResult, GitHubGateway
from app.factory.repo_config import (
    RepoConfigService,
    RepoConflictError,
    RepoValidationError,
)
from app.factory.scheduler import FactoryScheduler
from app.factory.store import FactoryStore
from app.factory.worktrees import WorktreeManager
from app.main import create_app
from app.settings import Settings
from tests.factory_seam import make_submission
from tests.fakes import FakeEngine

BASE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "tests", "tmp_workspace")
REPO = "newkicar/factory-config-test"
TASK_ID = "Tabcdef012345"  # T + 12 位小写 hex（与 TaskManager 生成格式一致）


# ============================================================
# 注入缝：假网关 / 假任务管理器 / 假派发器 / 记录型 runner
# ============================================================

class FakeGateway:
    """RepoConfigService 视角的网关替身：记录调用，按需失败。"""

    def __init__(self, settings_map: dict | None = None, *,
                 clone_fail: bool = False) -> None:
        self.calls: list[tuple] = []
        self.settings_map = settings_map or {}
        self.clone_fail = clone_fail

    async def ensure_ready(self) -> None:
        return None

    async def read_repo_settings(self, repo: str) -> dict:
        self.calls.append(("settings", repo))
        cfg = self.settings_map.get(repo)
        if cfg is None:
            raise GhError(f"gh api 失败（exit 1）：{repo} Not Found")
        return cfg

    async def clone_repo(self, repo: str, dest: str) -> None:
        self.calls.append(("clone", repo, dest))
        if self.clone_fail:
            raise GhError(f"gh repo clone 失败（exit 128）：{repo}")


class FakeTM:
    def __init__(self, statuses: dict[str, str]) -> None:
        self._statuses = statuses

    async def get_task(self, task_id: str) -> dict | None:
        st = self._statuses.get(task_id)
        return None if st is None else {"task_id": task_id, "status": st}


class FakeDispatcher:
    def __init__(self) -> None:
        self.cancelled: list[str] = []

    async def cancel_task(self, task_id: str) -> list[dict]:
        self.cancelled.append(task_id)
        return []


class RecordingGhRunner:
    """记录全部 argv；恒成功返回空 JSON（守卫命中时零调用即验收点）。"""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def run(self, args: list[str], *, timeout: float = 60.0) -> GhResult:
        self.calls.append(tuple(args))
        return GhResult(True, 0, "{}", "")


class RecordingGitRunner:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def run(self, args: list[str], *, timeout: float = 120.0):
        from app.factory.worktrees import GitResult
        self.calls.append(tuple(args))
        return GitResult(True, 0, "", "")


# ============================================================
# fixtures 与 helpers
# ============================================================

@pytest.fixture
async def env():
    """(store, repos_root, service)：独立目录 + 缺省假网关。"""
    d = Path(BASE) / "repo_config" / os.urandom(4).hex()
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    root = d / "repos"
    store = FactoryStore(d / "factory.db")
    await store.init()
    gw = FakeGateway({REPO: {"default_branch": "trunk"}})
    svc = RepoConfigService(store, gateway=gw, repos_root=root)
    yield store, root, svc, gw
    await store.close()
    shutil.rmtree(d, ignore_errors=True)


async def _register_project(store: FactoryStore, repo: str = REPO, *,
                            enabled: bool = True) -> None:
    await store.upsert_project(
        repo, name=repo, default_branch="main",
        local_clone_path=str(Path("C:/clones") / repo.replace("/", "__")),
        worktree_root="C:/clones/wt", base_ref="main")
    await store.set_feature_flags(repo, enabled=enabled)


async def _mk_issue(store: FactoryStore, gh_no: int, *chain: str) -> str:
    issue = await store.register_issue(REPO, None, gh_no)
    for state in chain:
        await store.transition_issue(issue["issue_id"], state)
    return issue["issue_id"]


DEV_CHAIN = ("READY", "CLAIMED", "DEVELOPING")


# ============================================================
# 注册（服务层）
# ============================================================

class TestRegister:

    async def test_probes_default_branch_when_omitted(self, env):
        store, _root, svc, gw = env
        res = await svc.register(REPO)
        assert res["base_ref"] == "trunk"
        assert res["enabled"] is False  # 共识 3：新仓库默认关闭
        assert res["cloned"] is True
        assert ("settings", REPO) in gw.calls
        assert ("clone", REPO, str(_root / "newkicar__factory-config-test")) \
            in gw.calls
        proj = await store.get_project(REPO)
        assert proj is not None
        assert proj["base_ref"] == "trunk"
        assert proj["feature_flags"]["enabled"] is False

    async def test_explicit_branch_skips_probe(self, env):
        _store, _root, svc, gw = env
        res = await svc.register(REPO, base_branch="main")
        assert res["base_ref"] == "main"
        assert not any(c[0] == "settings" for c in gw.calls)

    async def test_invalid_repo_name_rejected(self, env):
        store, _root, svc, gw = env
        for bad in ("", "no-slash", "a/b/c", "o/", "/r", "a b/c"):
            with pytest.raises(RepoValidationError):
                await svc.register(bad)
        assert await store.get_project(REPO) is None
        assert gw.calls == []

    async def test_probe_failure_no_ledger(self, env):
        store, root, _svc, _gw = env
        svc = RepoConfigService(store, gateway=FakeGateway(), repos_root=root)
        with pytest.raises(GhError):
            await svc.register(REPO)
        assert await store.get_project(REPO) is None
        assert await store.events("repo_registered", REPO) == []

    async def test_clone_failure_no_ledger(self, env):
        store, root, _svc, _gw = env
        gw = FakeGateway({REPO: {"default_branch": "trunk"}}, clone_fail=True)
        svc = RepoConfigService(store, gateway=gw, repos_root=root)
        with pytest.raises(GhError):
            await svc.register(REPO)
        assert await store.get_project(REPO) is None  # 共识 2：不写台账
        assert await store.events("repo_registered", REPO) == []

    async def test_reuses_existing_clone_dir(self, env):
        store, root, svc, gw = env
        clone = root / "newkicar__factory-config-test"
        (clone / ".git").mkdir(parents=True)  # 同名目录已是 git 克隆
        res = await svc.register(REPO)
        assert res["cloned"] is False
        assert not any(c[0] == "clone" for c in gw.calls)
        assert await store.get_project(REPO) is not None

    async def test_existing_non_git_dir_conflict(self, env):
        store, root, svc, _gw = env
        (root / "newkicar__factory-config-test").mkdir(parents=True)
        with pytest.raises(RepoConflictError):
            await svc.register(REPO)
        assert await store.get_project(REPO) is None

    async def test_duplicate_registration_conflict(self, env):
        _store, _root, svc, _gw = env
        await svc.register(REPO)
        with pytest.raises(RepoConflictError):
            await svc.register(REPO)

    async def test_audit_event_written(self, env):
        store, _root, svc, _gw = env
        await svc.register(REPO)
        evs = await store.events("repo_registered", REPO)
        assert len(evs) == 1
        assert "base=trunk" in evs[0]["result"]


# ============================================================
# 开关（服务层）：停止处置 A/B/C 与恢复
# ============================================================

class TestToggle:

    async def test_disable_default_B_pauses_open_issues(self, env):
        store, _root, svc, _gw = env
        await _register_project(store)
        dev = await _mk_issue(store, 1, *DEV_CHAIN)
        waiting = await _mk_issue(store, 2, *DEV_CHAIN, "PR_OPEN", "WAITING_CI")
        cancelled = await _mk_issue(store, 3, *DEV_CHAIN, "CANCELLED")
        res = await svc.set_enabled(REPO, False)  # 缺省 disposition=B
        assert res["enabled"] is False
        assert res["disposition"] == "B"
        assert sorted(res["paused"]) == sorted([dev, waiting])
        for iid, prior in ((dev, "DEVELOPING"), (waiting, "WAITING_CI")):
            row = await store.get_issue(iid)
            assert row["state"] == "PAUSED"
            assert row["prior_state"] == prior  # 共识 7：保留现场
        assert (await store.get_issue(cancelled))["state"] == "CANCELLED"
        # 共识 4：repo_paused 内部标志绝不动（熔断自动恢复会误清人工暂停）
        assert await store.is_repo_paused(REPO) is False
        evs = await store.events("repo_disabled", REPO)
        assert "disposition=B" in evs[0]["result"]
        assert "paused=2" in evs[0]["result"]

    async def test_disable_A_leaves_issues_running(self, env):
        store, _root, svc, _gw = env
        await _register_project(store)
        dev = await _mk_issue(store, 1, *DEV_CHAIN)
        res = await svc.set_enabled(REPO, False, disposition="A")
        assert res["paused"] == []
        assert (await store.get_issue(dev))["state"] == "DEVELOPING"
        assert await store.is_factory_enabled(REPO) is False  # 停新已生效

    async def test_disable_C_cancels_inflight_tasks(self, env):
        store, root, _svc, _gw = env
        await _register_project(store)
        dev = await _mk_issue(store, 1, *DEV_CHAIN)
        done = await _mk_issue(store, 2, *DEV_CHAIN)
        # #76：类型化 task_id 列（_last_task_id 已切 facts_for 读取）
        await store.append_event(
            "task_created", dev, None, "created", result=f"task_id={TASK_ID}",
            task_id=TASK_ID)
        await store.append_event(
            "task_created", done, None, "created",
            result="task_id=Tfedcba987654", task_id="Tfedcba987654")
        tm = FakeTM({TASK_ID: "running", "Tfedcba987654": "failed"})
        dsp = FakeDispatcher()
        svc = RepoConfigService(store, gateway=FakeGateway(), repos_root=root,
                                task_manager=tm, dispatcher=dsp)
        res = await svc.set_enabled(REPO, False, disposition="C")
        assert res["cancelled_tasks"] == [TASK_ID]  # 终态任务不取消
        assert dsp.cancelled == [TASK_ID]
        assert (await store.get_issue(dev))["state"] == "PAUSED"
        evs = await store.events("repo_disabled", REPO)
        assert "cancelled=1" in evs[0]["result"]

    async def test_cancel_tasks_checkbox_without_C(self, env):
        store, root, _svc, _gw = env
        await _register_project(store)
        dev = await _mk_issue(store, 1, *DEV_CHAIN)
        # #76：类型化 task_id 列（_last_task_id 已切 facts_for 读取）
        await store.append_event(
            "task_created", dev, None, "created", result=f"task_id={TASK_ID}",
            task_id=TASK_ID)
        dsp = FakeDispatcher()
        svc = RepoConfigService(
            store, gateway=FakeGateway(), repos_root=root,
            task_manager=FakeTM({TASK_ID: "running"}), dispatcher=dsp)
        res = await svc.set_enabled(
            REPO, False, disposition="A", cancel_tasks=True)
        assert res["paused"] == []  # A：issue 不动
        assert dsp.cancelled == [TASK_ID]  # 勾选框：只取消任务

    async def test_enable_restores_paused_issues(self, env):
        store, _root, svc, _gw = env
        await _register_project(store, enabled=False)
        dev = await _mk_issue(store, 1, *DEV_CHAIN)
        await store.transition_issue(dev, "PAUSED")
        res = await svc.set_enabled(REPO, True)
        assert res["enabled"] is True
        assert res["restored"] == [{"issue_id": dev, "to": "DEVELOPING"}]
        row = await store.get_issue(dev)
        assert row["state"] == "DEVELOPING"
        assert row["prior_state"] is None
        evs = await store.events("repo_enabled", REPO)
        assert "restored=1" in evs[0]["result"]

    async def test_unknown_repo_raises_keyerror(self, env):
        _store, _root, svc, _gw = env
        with pytest.raises(KeyError):
            await svc.set_enabled("no/such", False)
        with pytest.raises(KeyError):
            await svc.list_repo_issues("no/such")

    async def test_invalid_disposition_rejected(self, env):
        store, _root, svc, _gw = env
        await _register_project(store)
        with pytest.raises(RepoValidationError):
            await svc.set_enabled(REPO, False, disposition="D")

    async def test_list_repo_issues_shape(self, env):
        store, _root, svc, _gw = env
        await _register_project(store)
        await _mk_issue(store, 1, *DEV_CHAIN)
        issues = await svc.list_repo_issues(REPO)
        assert len(issues) == 1
        assert issues[0]["gh_issue_number"] == 1
        assert issues[0]["state"] == "DEVELOPING"


# ============================================================
# 调度器闸门验收：关闭期间发现/派发跳过；PAUSED 收尾链 no-op
# ============================================================

class TestSchedulerGates:

    async def test_poll_skips_disabled_repo(self, env):
        """enabled=false：发现（gh issues 查询）与派发全部跳过（共识：即时生效）。"""
        store, _root, _svc, _gw = env
        await _register_project(store, enabled=False)
        await _mk_issue(store, 1, "READY")
        gh = RecordingGhRunner()
        git = RecordingGitRunner()
        sched = FactoryScheduler(
            store, GitHubGateway(runner=gh), WorktreeManager(store, git),
            FakeTM({}), git_runner=git,
            submission=make_submission(FakeTM({})))
        results = await sched.poll()
        assert results == []
        assert gh.calls == []  # 发现跳过：零 gh 调用
        assert git.calls == []  # 派发跳过：零 git 调用

    async def test_paused_issue_finish_chain_noop(self, env):
        """处置 B 暂停后的 issue：收尾链 no-op，不 push/PR（验收硬条件）。"""
        store, _root, _svc, _gw = env
        await _register_project(store)
        dev = await _mk_issue(store, 1, *DEV_CHAIN)
        await store.transition_issue(dev, "PAUSED")
        gh = RecordingGhRunner()
        git = RecordingGitRunner()
        sched = FactoryScheduler(
            store, GitHubGateway(runner=gh), WorktreeManager(store, git),
            FakeTM({}), git_runner=git,
            submission=make_submission(FakeTM({})))
        res = await sched.finish_dev_task(dev, TASK_ID)
        assert res["finished"] is False
        assert "跳过" in res["reason"]
        assert git.calls == []  # 不 push
        assert gh.calls == []   # 不 PR


# ============================================================
# HTTP 面（TestClient + 注入缝；不碰真实 github.com）
# ============================================================

def _settings(name: str, **kw) -> Settings:
    d = os.path.join(BASE, name)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    return Settings(
        ld_data_dir=os.path.join(d, "data"),
        ld_workspace_dir=os.path.join(d, "workspace"),
        ld_api_token="test-token",
        ld_agent_sync_on_startup=False,
        ld_factory_scheduler_enabled=False,  # 本文件不起调度循环
        _env_file=None,
        **kw,
    )


def _headers() -> dict[str, str]:
    return {"Authorization": "Bearer test-token"}


@pytest.fixture
def client():
    settings = _settings("repo_config_http")
    gw = FakeGateway({REPO: {"default_branch": "trunk"}})
    with TestClient(create_app(settings, {"fake": FakeEngine()},
                               factory_gateway=gw)) as c:
        yield c, settings, gw


class TestHTTP:

    def test_register_requires_auth(self, client):
        c, _s, _gw = client
        r = c.post("/api/factory/repos", json={"repo": REPO})
        assert r.status_code == 401

    def test_register_success_default_off(self, client):
        c, _s, gw = client
        r = c.post("/api/factory/repos", json={"repo": REPO},
                   headers=_headers())
        assert r.status_code == 200
        body = r.json()
        assert body["enabled"] is False
        assert body["base_ref"] == "trunk"
        assert ("clone", REPO, body["local_clone_path"]) in gw.calls
        # 台账落库且默认关闭；status 行可见
        st = c.get("/api/factory/status", headers=_headers()).json()
        row = next(p for p in st["projects"] if p["repo_id"] == REPO)
        assert row["enabled"] is False

    def test_register_invalid_name_422(self, client):
        c, _s, gw = client
        r = c.post("/api/factory/repos", json={"repo": "bad-name"},
                   headers=_headers())
        assert r.status_code == 422
        assert gw.calls == []

    def test_register_clone_failure_502_no_ledger(self):
        settings = _settings("repo_config_clone_fail")
        gw = FakeGateway({REPO: {"default_branch": "trunk"}}, clone_fail=True)
        with TestClient(create_app(settings, {"fake": FakeEngine()},
                                   factory_gateway=gw)) as c:
            r = c.post("/api/factory/repos", json={"repo": REPO},
                       headers=_headers())
            assert r.status_code == 502
            st = c.get("/api/factory/status", headers=_headers()).json()
            assert all(p["repo_id"] != REPO for p in st["projects"])

    def test_register_duplicate_409(self, client):
        c, _s, _gw = client
        h = _headers()
        assert c.post("/api/factory/repos", json={"repo": REPO},
                      headers=h).status_code == 200
        assert c.post("/api/factory/repos", json={"repo": REPO},
                      headers=h).status_code == 409

    def test_toggle_roundtrip_via_http(self, client):
        c, _s, _gw = client
        h = _headers()
        c.post("/api/factory/repos", json={"repo": REPO, "base_branch": "main"},
               headers=h)
        store = c.app.state.factory_store

        async def seed():
            await store.set_feature_flags(REPO, enabled=True)
            issue = await store.register_issue(REPO, None, 7)
            for state in DEV_CHAIN:
                await store.transition_issue(issue["issue_id"], state)
            return issue["issue_id"]

        issue_id = c.portal.call(seed)
        # 关闭（默认 B）：在飞 issue → PAUSED
        r = c.post("/api/factory/repo/toggle",
                   json={"repo_id": REPO, "enabled": False}, headers=h)
        assert r.status_code == 200
        body = r.json()
        assert body["enabled"] is False
        assert body["paused"] == [issue_id]
        row = c.portal.call(store.get_issue, issue_id)
        assert row["state"] == "PAUSED"
        assert row["prior_state"] == "DEVELOPING"
        # issues 清单端点：确认框数据源（state 过滤供开启确认框取 PAUSED）
        r = c.get("/api/factory/repo/issues",
                  params={"repo_id": REPO}, headers=h)
        assert r.status_code == 200
        assert r.json()["issues"][0]["state"] == "PAUSED"
        r = c.get("/api/factory/repo/issues",
                  params={"repo_id": REPO, "state": "PAUSED"}, headers=h)
        assert r.status_code == 200
        assert len(r.json()["issues"]) == 1
        # 开启：恢复现场态
        r = c.post("/api/factory/repo/toggle",
                   json={"repo_id": REPO, "enabled": True}, headers=h)
        assert r.status_code == 200
        assert r.json()["restored"] == [
            {"issue_id": issue_id, "to": "DEVELOPING"}]
        assert c.portal.call(store.get_issue, issue_id)["state"] == "DEVELOPING"
        # 审计事件落库
        kinds = {ev["kind"] for ev in c.portal.call(
            lambda: store.list_events(object_ids=[REPO], limit=50))}
        assert {"repo_registered", "repo_disabled", "repo_enabled"} <= kinds

    def test_toggle_unknown_repo_404(self, client):
        c, _s, _gw = client
        r = c.post("/api/factory/repo/toggle",
                   json={"repo_id": "no/such", "enabled": False},
                   headers=_headers())
        assert r.status_code == 404
        r = c.get("/api/factory/repo/issues",
                  params={"repo_id": "no/such"}, headers=_headers())
        assert r.status_code == 404

    def test_toggle_invalid_disposition_422(self, client):
        c, _s, _gw = client
        h = _headers()
        c.post("/api/factory/repos", json={"repo": REPO, "base_branch": "main"},
               headers=h)
        r = c.post("/api/factory/repo/toggle",
                   json={"repo_id": REPO, "enabled": False,
                         "disposition": "Z"}, headers=h)
        assert r.status_code == 422
