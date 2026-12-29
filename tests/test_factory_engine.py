"""#50 工厂多引擎验收测试（LD_FACTORY_ENGINE 可配置 + 身份泛化 + 前置检查 + resume 能力化）。

覆盖（工单 #50 验收框）：
① 缺省 LD_FACTORY_ENGINE=codex：captain/reviewer/planner 任务引擎与身份
   与 #50 前一致（codex:captain / codex:reviewer / codex:planner），
   codex 内建描述符逐字段不变；
② 引擎配置指向 opencode：三类工厂任务全部以 opencode 引擎 +
   <engine>:<role> 身份创建（含 IntakeService planner）；
③ 引擎未挂载：派发 fail-closed——issue 滞留原状态、dispatch_refused
   记原因、不创建任务、不抛错、重复派发按幂等键去重；探测抛错同拒；
④ resume 判定不硬编码引擎名：读 capabilities()["thread_resume"]
   （base 抽象，保守缺省 False）；codex 缺省路径 resume 行为回归锁死；
   能力缺席/为假 → 回退新建任务（新任务引擎仍跟随工厂引擎）。

另：resolve_factory_engine 解析矩阵（显式 > 配置 > codex，规范化 +
fail-safe）、身份描述符构造器、缺省探针 = registry 安装探测（CLI 缺席
→ 未挂载，未登记引擎 → 未挂载不抛错）。
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents.catalog import (
    CAPTAIN_AGENT_ID,
    CAPTAIN_DESCRIPTOR,
    PLANNER_AGENT_ID,
    PLANNER_DESCRIPTOR,
    REVIEWER_AGENT_ID,
    REVIEWER_DESCRIPTOR,
    TRIAGE_AGENT_ID,
    TRIAGE_DESCRIPTOR,
    AgentCatalog,
    build_captain_descriptor,
    build_planner_descriptor,
    build_reviewer_descriptor,
    build_triage_descriptor,
    captain_agent_id,
    ensure_captain_identity,
    ensure_planner_identity,
    ensure_reviewer_identity,
    ensure_triage_identity,
    planner_agent_id,
    resolve_factory_engine,
    reviewer_agent_id,
    triage_agent_id,
)
from app.factory.github import GitHubGateway
from app.factory.intake import IntakeService
from app.factory.scheduler import FactoryScheduler
from app.factory.store import FactoryStore
from app.factory.worktrees import WorktreeManager
from app.task_manager import TaskManager
from tests.factory_seam import make_submission
from tests.test_factory_scheduler import (
    CLONE,
    REPO,
    REVIEWER_SHA,
    WTS,
    FakeGh,
    FakeGit,
    _make_ready_issue,
)


@pytest.fixture
def tmp_dir():
    base = Path(__file__).resolve().parent / "tmp_workspace" / "factory_engine"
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


@pytest.fixture
async def catalog(tmp_dir):
    c = AgentCatalog(tmp_dir / "tasks.db")
    await c.open()
    yield c
    await c.close()


def _sched(store, tm, *, gh=None, git=None, engine_probe=None, **kw) -> FactoryScheduler:
    gh = gh or FakeGh()
    gh.pr_head_sha = REVIEWER_SHA
    git = git or FakeGit()
    gw = GitHubGateway(runner=gh)
    wtm = WorktreeManager(store, git)
    # #87：探针经提交接缝注入（scheduler 不再持有探测缝）；缺省恒挂载
    submission = make_submission(tm, engine_probe=engine_probe)
    return FactoryScheduler(store, gw, wtm, tm, git_runner=git,
                            submission=submission, **kw)


def _settings(engine: str) -> SimpleNamespace:
    return SimpleNamespace(ld_factory_engine=engine)


# ============================================================
# resolve_factory_engine 解析矩阵
# ============================================================

class TestResolveFactoryEngine:
    def test_explicit_wins_and_normalizes(self):
        # 显式入参优先于配置；strip + lower 规范化
        assert resolve_factory_engine("  OpenCode ") == "opencode"
        assert resolve_factory_engine("codex") == "codex"

    def test_follows_settings(self, monkeypatch):
        monkeypatch.setattr("app.agents.catalog.get_settings",
                            lambda: _settings("jarvis"))
        assert resolve_factory_engine() == "jarvis"

    def test_default_codex(self, monkeypatch):
        monkeypatch.setattr("app.agents.catalog.get_settings",
                            lambda: _settings("codex"))
        assert resolve_factory_engine() == "codex"

    def test_empty_settings_falls_back_codex(self, monkeypatch):
        monkeypatch.setattr("app.agents.catalog.get_settings",
                            lambda: _settings("   "))
        assert resolve_factory_engine() == "codex"

    def test_settings_unreadable_falls_back_codex(self, monkeypatch):
        # 配置不可读 → 回落 codex（fail-safe，绝不因配置读取失败抛错）
        def _boom():
            raise RuntimeError("settings unavailable")

        monkeypatch.setattr("app.agents.catalog.get_settings", _boom)
        assert resolve_factory_engine() == "codex"


# ============================================================
# 身份泛化：<engine>:<role> 描述符构造 + ensure_* 登记
# ============================================================

class TestIdentityGeneralization:
    def test_agent_id_builders(self):
        assert captain_agent_id("opencode") == "opencode:captain"
        assert reviewer_agent_id("OpenCode") == "opencode:reviewer"  # 规范化
        assert planner_agent_id("") == "codex:planner"               # 空值回落
        assert captain_agent_id(None) == "codex:captain"             # None 回落
        assert triage_agent_id("opencode") == "opencode:triage"      # #87
        assert triage_agent_id(None) == "codex:triage"               # None 回落

    def test_codex_descriptors_unchanged(self):
        # 验收①：codex 描述符与 #50 前常量逐字段一致（行为不变）
        assert build_captain_descriptor("codex") == CAPTAIN_DESCRIPTOR
        assert build_reviewer_descriptor("codex") == REVIEWER_DESCRIPTOR
        assert build_planner_descriptor("codex") == PLANNER_DESCRIPTOR
        assert CAPTAIN_AGENT_ID == "codex:captain"
        assert REVIEWER_AGENT_ID == "codex:reviewer"
        assert PLANNER_AGENT_ID == "codex:planner"
        # #87：triage 描述符同构造契约（builtin → trusted+available）
        assert build_triage_descriptor("codex") == TRIAGE_DESCRIPTOR
        assert TRIAGE_AGENT_ID == "codex:triage"

    def test_engine_parameterized_descriptors(self):
        # 验收②：非 codex 引擎描述符——engine/agent_id/name 跟随，其余语义不变
        d = build_captain_descriptor("opencode")
        assert d["agent_id"] == "opencode:captain"
        assert d["engine"] == "opencode"
        assert d["name"] == "OpenCode Captain"
        assert d["source_scope"] == "builtin"
        assert d["invocation_mode"] == "direct"
        assert d["metadata"] == {"role": "captain"}
        assert build_reviewer_descriptor("opencode")["name"] == "OpenCode Reviewer"
        assert build_planner_descriptor("opencode")["name"] == "OpenCode Planner"
        assert build_reviewer_descriptor("jarvis")["name"] == "Jarvis Reviewer"
        # 未登记引擎按 capitalize 兜底，不抛错
        assert build_captain_descriptor("weird-engine")["name"] == "Weird-engine Captain"
        # #87：triage 描述符引擎跟随
        t = build_triage_descriptor("opencode")
        assert t["agent_id"] == "opencode:triage"
        assert t["name"] == "OpenCode Triage"
        assert t["metadata"] == {"role": "triage"}

    async def test_ensure_identities_follow_engine_arg(self, catalog):
        # 验收②：显式 engine → <engine>:<role> 四身份登记（builtin → trusted+available）
        await ensure_captain_identity(catalog, "opencode")
        await ensure_reviewer_identity(catalog, "opencode")
        await ensure_planner_identity(catalog, "opencode")
        await ensure_triage_identity(catalog, "opencode")
        cap = await catalog.get_agent("opencode:captain")
        rev = await catalog.get_agent("opencode:reviewer")
        pla = await catalog.get_agent("opencode:planner")
        tri = await catalog.get_agent("opencode:triage")
        for a in (cap, rev, pla, tri):
            assert a is not None
            assert a["discovery_status"] == "available"
            assert a["trust_state"] == "trusted"
        assert cap["metadata"]["role"] == "captain"
        assert rev["metadata"]["role"] == "reviewer"
        assert pla["metadata"]["role"] == "planner"
        assert tri["metadata"]["role"] == "triage"

    async def test_ensure_identities_default_unchanged(self, catalog):
        # 验收①：无参调用（main.py 现状）→ codex 身份，行为不变
        await ensure_captain_identity(catalog)
        await ensure_reviewer_identity(catalog)
        await ensure_planner_identity(catalog)
        await ensure_triage_identity(catalog)
        for agent_id in (CAPTAIN_AGENT_ID, REVIEWER_AGENT_ID, PLANNER_AGENT_ID,
                         TRIAGE_AGENT_ID):
            a = await catalog.get_agent(agent_id)
            assert a is not None, agent_id
            assert a["trust_state"] == "trusted"

    async def test_ensure_identity_follows_settings(self, catalog, monkeypatch):
        # 验收②：无显式入参 → 跟随 LD_FACTORY_ENGINE 配置
        monkeypatch.setattr("app.agents.catalog.get_settings",
                            lambda: _settings("opencode"))
        await ensure_planner_identity(catalog)
        pla = await catalog.get_agent("opencode:planner")
        assert pla is not None
        assert pla["metadata"]["role"] == "planner"
        # codex:planner 未被误登记
        assert await catalog.get_agent("codex:planner") is None


# ============================================================
# 派发引擎跟随配置（验收①②）
# ============================================================

class TestDispatchEngineFollowsConfig:
    async def test_default_codex_unchanged(self, store, tm):
        # 验收①：缺省派发 → engine=codex、agent=codex:captain、写任务显式授权
        issue_id = await _make_ready_issue(store, gh_no=1001)
        sched = _sched(store, tm)
        assert sched._engine == "codex"
        assert sched._agent_id == CAPTAIN_AGENT_ID
        r = await sched.dispatch(issue_id)
        assert r["dispatched"] is True
        task = await tm.get_task(r["task_id"])
        assert task["engine"] == "codex"
        assert task["agent_id"] == "codex:captain"
        assert task["writes_authorized"] is True

    async def test_opencode_captain_task(self, store, tm):
        # 验收②：engine=opencode → captain 任务引擎/身份跟随
        issue_id = await _make_ready_issue(store, gh_no=1002)
        sched = _sched(store, tm, engine="opencode",
                       engine_probe=lambda n: n == "opencode")
        assert sched._engine == "opencode"
        assert sched._agent_id == "opencode:captain"
        r = await sched.dispatch(issue_id)
        assert r["dispatched"] is True
        task = await tm.get_task(r["task_id"])
        assert task["engine"] == "opencode"
        assert task["agent_id"] == "opencode:captain"
        assert task["writes_authorized"] is True

    async def test_opencode_reviewer_task(self, store, tm):
        # 验收②：reviewer 任务引擎/身份跟随工厂引擎（只读不授权写）
        gh = FakeGh()
        gh.pr_results.append(
            {"url": f"https://github.com/{REPO}/pull/1003", "number": 1003})
        gh.pr_head_sha = REVIEWER_SHA
        issue_id = await _make_ready_issue(store, gh_no=1003)
        sched = _sched(store, tm, gh=gh, engine="opencode",
                       engine_probe=lambda n: n == "opencode")
        r = await sched.dispatch(issue_id)
        assert r["dispatched"] is True
        dev = r["task_id"]
        await store.transition_issue(issue_id, "PR_OPEN",
                                     idem_key=f"test-pr-open:{issue_id}")
        out = await sched._dispatch_review(issue_id, dev, 1003)
        assert out.get("review_task_id"), out
        review = await tm.get_task(out["review_task_id"])
        assert review["engine"] == "opencode"
        assert review["agent_id"] == "opencode:reviewer"
        assert review["writes_authorized"] is False

    async def test_codex_reviewer_identity_unchanged(self, store, tm):
        # 验收①：缺省 reviewer 任务仍为 codex:reviewer
        gh = FakeGh()
        gh.pr_results.append(
            {"url": f"https://github.com/{REPO}/pull/1004", "number": 1004})
        gh.pr_head_sha = REVIEWER_SHA
        issue_id = await _make_ready_issue(store, gh_no=1004)
        sched = _sched(store, tm, gh=gh)
        r = await sched.dispatch(issue_id)
        assert r["dispatched"] is True
        await store.transition_issue(issue_id, "PR_OPEN",
                                     idem_key=f"test-pr-open:{issue_id}")
        out = await sched._dispatch_review(issue_id, r["task_id"], 1004)
        review = await tm.get_task(out["review_task_id"])
        assert review["engine"] == "codex"
        assert review["agent_id"] == REVIEWER_AGENT_ID


# ============================================================
# 引擎未挂载 → 派发 fail-closed（验收③）
# ============================================================

class TestEngineUnavailableFailClosed:
    async def test_refuses_when_engine_unmounted(self, store, tm):
        # 验收③：issue 滞留原状态、原因记账、不建任务、不抛错
        issue_id = await _make_ready_issue(store, gh_no=1010)
        sched = _sched(store, tm, engine="opencode",
                       engine_probe=lambda n: False)
        r = await sched.dispatch(issue_id)
        assert r["dispatched"] is False
        assert "engine unavailable" in r["reason"]
        assert "opencode" in r["reason"]
        issue = await store.get_issue(issue_id)
        assert issue["state"] == "READY", "issue 必须滞留原状态"
        assert await tm.queued_count() == 0, "不得创建任何任务"
        evs = await store.events("dispatch_refused", issue_id)
        assert len(evs) == 1
        assert "opencode" in (evs[0]["result"] or "")

    async def test_refusal_event_idempotent(self, store, tm):
        # 重复派发：拒绝事件按幂等键去重，仍不建任务、不迁移
        issue_id = await _make_ready_issue(store, gh_no=1011)
        sched = _sched(store, tm, engine="opencode",
                       engine_probe=lambda n: False)
        for _ in range(3):
            r = await sched.dispatch(issue_id)
            assert r["dispatched"] is False
        evs = await store.events("dispatch_refused", issue_id)
        assert len(evs) == 1, "同幂等键拒绝事件只记一次"
        assert await tm.queued_count() == 0
        issue = await store.get_issue(issue_id)
        assert issue["state"] == "READY"

    async def test_probe_exception_fail_closed(self, store, tm):
        # 探测抛错 → 视同未挂载（fail-closed），异常不向上传播
        issue_id = await _make_ready_issue(store, gh_no=1012)

        def _boom(name: str) -> bool:
            raise RuntimeError("probe boom")

        sched = _sched(store, tm, engine="opencode", engine_probe=_boom)
        r = await sched.dispatch(issue_id)
        assert r["dispatched"] is False
        assert await tm.queued_count() == 0
        issue = await store.get_issue(issue_id)
        assert issue["state"] == "READY"

    async def test_engine_reappears_dispatch_recovers(self, store, tm):
        # 引擎恢复挂载后同一 issue 可正常派发（拒绝不是永久态）
        issue_id = await _make_ready_issue(store, gh_no=1013)
        mounted = {"v": False}
        sched = _sched(store, tm, engine="opencode",
                       engine_probe=lambda n: mounted["v"])
        r1 = await sched.dispatch(issue_id)
        assert r1["dispatched"] is False
        mounted["v"] = True
        r2 = await sched.dispatch(issue_id)
        assert r2["dispatched"] is True
        task = await tm.get_task(r2["task_id"])
        assert task["engine"] == "opencode"


# ============================================================
# resume 判定能力化（验收④）
# ============================================================

class TestResumeCapability:
    async def test_default_caps_codex_resume_true(self, store, tm):
        # 验收④：缺省能力读取——codex 适配器声明 thread_resume=True（回归锁死）
        sched = _sched(store, tm)
        assert sched._thread_resume("codex") is True

    async def test_default_caps_opencode_resume_true(self, store, tm):
        # opencode --session 续会话 → 能力面声明 True（缺省构造路径）
        sched = _sched(store, tm)
        assert sched._thread_resume("opencode") is True

    async def test_caps_unregistered_engine_conservative(self, store, tm):
        # 未登记引擎（无适配器构造器）→ 保守 False，不抛错
        sched = _sched(store, tm)
        assert sched._thread_resume("no-such-engine") is False
        assert sched._thread_resume(None) is False
        assert sched._thread_resume("") is False

    async def test_injected_caps_matrix(self, store, tm):
        # 验收④：resume 判定读能力面而非引擎名；未声明键 → 保守 False
        caps = {
            "resumer": {"thread_resume": True},
            "silent": {},
            "denier": {"thread_resume": False},
        }
        sched = _sched(store, tm, engine_capabilities=lambda e: caps.get(e, {}))
        assert sched._thread_resume("resumer") is True
        assert sched._thread_resume("silent") is False
        assert sched._thread_resume("denier") is False
        assert sched._thread_resume("unknown") is False

    async def test_caps_exception_conservative(self, store, tm):
        # 能力读取抛错 → 不 resume（回退新建任务），异常不向上传播
        def _boom(e: str) -> dict[str, Any]:
            raise RuntimeError("caps boom")

        sched = _sched(store, tm, engine_capabilities=_boom)
        assert sched._thread_resume("codex") is False

    async def test_opencode_resume_flow(self, store, tm):
        # 验收④：opencode 引擎（能力面声明 resume）→ 重试走 followup 复用同任务
        issue_id = await _make_ready_issue(store, gh_no=1020)
        sched = _sched(store, tm, engine="opencode",
                       engine_probe=lambda n: True,
                       engine_capabilities=lambda e: {"thread_resume": True})
        r = await sched.dispatch(issue_id)
        dev = r["task_id"]
        assert await tm.transition_task(dev, "running")
        assert await tm.transition_task(dev, "failed", error="boom-oc")
        await tm.set_task_thread(dev, "ses_abc123")
        out = await sched.retry_dev_task(issue_id)
        assert out["redispatched"] is True
        res = (await store.events("task_retry", issue_id))[0]["result"]
        assert res.split(";")[0].removeprefix("task_id=") == dev, "resume 复用同任务"
        assert ";path=resume;" in res
        got = await tm.get_task(dev)
        assert got["runs"][-1]["origin"] == "followup"

    async def test_no_resume_capability_falls_back_new_task(self, store, tm):
        # 验收④：能力面缺席/为假 → 回退新建任务（即便有 thread）；
        # 新任务引擎/身份仍跟随工厂引擎
        issue_id = await _make_ready_issue(store, gh_no=1021)
        sched = _sched(store, tm, engine="opencode",
                       engine_probe=lambda n: True,
                       engine_capabilities=lambda e: {"thread_resume": False})
        r = await sched.dispatch(issue_id)
        dev = r["task_id"]
        assert await tm.transition_task(dev, "running")
        assert await tm.transition_task(dev, "failed", error="boom-nr")
        await tm.set_task_thread(dev, "ses_x")
        out = await sched.retry_dev_task(issue_id)
        assert out["redispatched"] is True
        res = (await store.events("task_retry", issue_id))[0]["result"]
        new_id = res.split(";")[0].removeprefix("task_id=")
        assert new_id != dev
        assert ";path=new-task;" in res
        got = await tm.get_task(new_id)
        assert got["engine"] == "opencode", "新任务引擎跟随工厂引擎"
        assert got["agent_id"] == "opencode:captain"
        assert got["writes_authorized"] is True

    async def test_codex_default_resume_flow_unchanged(self, store, tm):
        # 验收①④：缺省 codex 路径 resume 行为与 #50 前一致（回归锁死）
        issue_id = await _make_ready_issue(store, gh_no=1022)
        sched = _sched(store, tm)
        r = await sched.dispatch(issue_id)
        dev = r["task_id"]
        assert await tm.transition_task(dev, "running")
        assert await tm.transition_task(dev, "failed", error="boom-cx")
        await tm.set_task_thread(dev, "t-codex-1")
        out = await sched.retry_dev_task(issue_id)
        assert out["redispatched"] is True
        res = (await store.events("task_retry", issue_id))[0]["result"]
        assert res.split(";")[0].removeprefix("task_id=") == dev
        assert ";path=resume;" in res


# ============================================================
# 缺省探针 = registry 安装探测（fail-closed 的依据）
# ============================================================

class TestDefaultProbeRegistryBacked:
    def test_cli_absent_means_unmounted(self, monkeypatch, real_default_engine_probe):
        # CLI 缺席（which 未命中）+ Python 包缺席 → 未挂载；未登记引擎 → 未挂载不抛错
        # #87：缺省探针归接缝（_registry_engine_probe(settings) 显式收 settings，
        # 不再内部 get_settings()——用例直接传入，无需 monkeypatch settings 源）
        monkeypatch.setattr(shutil, "which", lambda name: None)
        monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
        settings = SimpleNamespace(
            ld_codex_cli="codex",
            checkpoints_db_path=Path("data/checkpoints.db"),
            ld_data_dir=Path("data"))
        probe = real_default_engine_probe(settings)
        assert probe("codex") is False
        assert probe("jarvis") is False
        assert probe("opencode") is False
        assert probe("no-such-engine") is False  # 未登记 → False，绝不抛错

    def test_cli_present_means_mounted(self, monkeypatch, real_default_engine_probe):
        # which 命中 → codex 挂载（探测目标随 LD_CODEX_CLI 钉选）
        monkeypatch.setattr(shutil, "which", lambda name: f"C:/bin/{name}")
        monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
        settings = SimpleNamespace(
            ld_codex_cli="codex",
            checkpoints_db_path=Path("data/checkpoints.db"),
            ld_data_dir=Path("data"))
        probe = real_default_engine_probe(settings)
        assert probe("codex") is True
        assert probe("opencode") is True
        # probe 只看安装态（which/find_spec 命中）；构造器在位与否由 assemble 决定
        assert probe("cline") is True
        assert probe("jarvis") is False  # find_spec 未命中


# ============================================================
# IntakeService planner 引擎跟随（验收①②）
# ============================================================

class _FakeDispatcher:
    """_ensure_planner_attached 正常路径不触 dispatcher（仅孤儿取消用）。"""

    def __init__(self) -> None:
        self.cancelled: list[str] = []

    async def cancel_task(self, task_id: str) -> None:
        self.cancelled.append(task_id)


class _FakeGateway:
    """_ensure_planner_attached 不触 gateway（预取在 submit 路径）。"""


async def _attach_planner(store, tm, *, engine_kw: dict[str, Any]) -> dict:
    """建项目 + 请求 → 挂接 planner → 返回 planner 任务行。"""
    await store.upsert_project(REPO, name="test-repo", default_branch="main",
                               local_clone_path=CLONE, worktree_root=WTS,
                               base_ref="main")
    row = await store.create_request(
        REPO, "intake", spec_ref="验收描述",
        idem_key=f"intake-test-{uuid.uuid4().hex[:6]}")
    svc = IntakeService(store=store, gateway=_FakeGateway(),
                        task_manager=tm,
                        dispatcher=_FakeDispatcher(),
                        submission=make_submission(tm),
                        **engine_kw)
    proj = {"local_clone_path": CLONE}
    fresh = await svc._ensure_planner_attached(row, proj, REPO, "验收描述", [])
    tid = fresh["planner_task_id"]
    assert tid is not None
    task = await tm.get_task(tid)
    assert task is not None
    return task


class TestIntakePlannerEngine:
    async def test_planner_default_codex(self, store, tm):
        # 验收①：缺省 → codex:planner 只读任务（行为不变）
        task = await _attach_planner(store, tm, engine_kw={})
        assert task["engine"] == "codex"
        assert task["agent_id"] == "codex:planner"
        assert task["writes_authorized"] is False

    async def test_planner_follows_explicit_engine(self, store, tm):
        # 验收②：显式注入 → opencode:planner
        task = await _attach_planner(store, tm, engine_kw={"engine": "opencode"})
        assert task["engine"] == "opencode"
        assert task["agent_id"] == "opencode:planner"
        assert task["writes_authorized"] is False

    async def test_planner_follows_settings(self, store, tm, monkeypatch):
        # 验收②：无显式入参 → 跟随 LD_FACTORY_ENGINE 配置
        monkeypatch.setattr("app.agents.catalog.get_settings",
                            lambda: _settings("opencode"))
        task = await _attach_planner(store, tm, engine_kw={})
        assert task["engine"] == "opencode"
        assert task["agent_id"] == "opencode:planner"