"""T20 验收：Intake 统一入口 + Planner——Secretary/API 共用 IntakeService。

覆盖（工单 20 验收框 + 用户约束）：
1. submit → planner 只读任务（codex:planner、无写授权、workspace=clone）；
   planner 完成事件 → 应用规划 → 批量建 issue（账本去重、依赖登记）；
2. 幂等键：同描述再提交 → 同一请求、不重复建 planner 任务；
3. 批量创建中途失败 → 失败事件 + retry_pending 补建（号不重复、不重发）；
4. plan JSON 不合法 → plan_failed fail-closed（无 gh 调用），再提交返回
   plan_failed 视图；
5. 未知依赖标题 → intake-deps-unknown 事件（issue 本体照常创建）；
6. 未登记仓库 → 错误 + 已登记仓库列表；空描述 → 拒绝；
7. planner_instruction（skills 按需分流文本）+ parse_plan 校验矩阵；
8. Secretary 接线：factory_intake 工具与系统提示词段仅在 set_factory_intake
   之后出现；
9. E2E：/api/factory/intake 202 → planner（假引擎）→ planned + 2 issue
   + 依赖边；调度器开关关闭时事件路径仍闭环（recover/身份登记不受门控）。
"""
from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager

from fastapi.testclient import TestClient

from app.agents.catalog import PLANNER_AGENT_ID
from app.factory.github import GhResult, GitHubGateway
from app.factory.intake import IntakeService, parse_plan, planner_instruction
from app.factory.store import FactoryStore
from app.main import create_app
from app.secretary import Secretary
from app.settings import Settings
from app.task_manager import TaskManager
from tests.factory_seam import make_submission
from tests.fakes import FakeEngine
from tests.test_factory_scheduler import FakeGh
from tests.test_factory_wiring import _git, _settings

REPO = "newkicar/local-dots-factory-test"
CLONE = r"C:\clones\test"

GARBAGE = "经过分析，当前信息不足以给出结构化方案，抱歉无法按要求输出 JSON。"

PLAN3 = {
    "issues": [
        {"title": "A: 修复登录 bug", "body": "做 A"},
        {"title": "B: 增加登出", "body": "做 B",
         "depends_on": ["A: 修复登录 bug"]},
        {"title": "C: 回归测试", "body": "做 C"},
    ],
    "plan_summary": "三步走",
    "skills_used": ["to-spec"],
}
PLAN_NO_DEPS = {
    "issues": [
        {"title": f"任务{i}", "body": f"内容{i}"} for i in (1, 2, 3)
    ],
    "plan_summary": "三件独立任务",
}
PLAN_GHOST = {
    "issues": [
        {"title": "A", "body": "做 A"},
        {"title": "B", "body": "做 B", "depends_on": ["A", "ghost"]},
    ],
}
PLAN2 = {
    "issues": [
        {"title": "T20 A: 基础改造", "body": "做 A"},
        {"title": "T20 B: 上层功能", "body": "做 B",
         "depends_on": ["T20 A: 基础改造"]},
    ],
    "plan_summary": "两步",
    "skills_used": ["to-spec"],
}


class IssueGh(FakeGh):
    """FakeGh + gh issue create 队列（T20 批量建 issue 断言用）。"""

    def __init__(self, fail_calls: set[int] | None = None) -> None:
        super().__init__()
        self.gh_no = 100
        self.create_calls = 0
        self.fail_calls = set(fail_calls or ())

    async def run(self, args: list[str], *, timeout: float = 60.0) -> GhResult:
        a = tuple(args)
        self.calls.append(a)
        if a[0] == "--version":
            return GhResult(True, 0, "gh version 2.60.0\n", "")
        if a[0] == "auth" and a[1] == "status":
            return GhResult(True, 0,
                           "Logged in to github.com as newkicar\n", "")
        if a[0] == "issue" and a[1] == "create":
            self.create_calls += 1
            if self.create_calls in self.fail_calls:
                return GhResult(False, 1, "",
                                "gh: issue create failed (simulated)")
            self.gh_no += 1
            return GhResult(True, 0,
                            f"https://github.com/{REPO}/issues/{self.gh_no}\n",
                            "")
        if a[0] == "api" and any("issues?state=open" in x for x in a):
            return GhResult(True, 0, json.dumps([
                {"number": 5, "title": "既有缺陷：旧问题",
                 "state": "open"}], ensure_ascii=False), "")
        return GhResult(True, 0, "{}", "")


class PlannerFakeEngine(FakeEngine):
    """planner 任务执行时确定性回复 plan JSON（仅 E2E 用）。"""

    name = "codex"

    def __init__(self, plan: str, **kw) -> None:
        super().__init__(delay=0.05, **kw)
        self._plan = plan

    async def execute(self, task, run, thread, hooks, *,
                      resume_note=None) -> str:
        await super().execute(task, run, thread, hooks,
                              resume_note=resume_note)
        return self._plan


class StubDispatcher:
    """IntakeService 单测替身：只提供 cancel_task（断言无孤儿取消）。

    engine_names 为空集：Secretary 接线只测工具装配，不派活（#94 公共属性）。
    """

    def __init__(self, tm: TaskManager) -> None:
        self._tm = tm
        self.cancelled: list[str] = []
        self.engine_names: set[str] = set()

    async def cancel_task(self, task_id: str) -> None:
        if await self._tm.get_task(task_id) is None:
            raise KeyError(task_id)
        self.cancelled.append(task_id)


async def _seed_project(settings: Settings) -> None:
    """独立工厂库预置项目 + 开关（句柄独立、随即关闭，避免锁竞争）。"""
    import os

    os.makedirs(os.path.dirname(str(settings.factory_db_path)),
                exist_ok=True)

    store = FactoryStore(settings.factory_db_path)
    try:
        await store.init()
        await store.upsert_project(REPO, name="test-repo",
                                   default_branch="main",
                                   local_clone_path=CLONE,
                                   worktree_root=r"C:\clones\test\wts",
                                   base_ref="main")
        await store.set_feature_flags(REPO, enabled=True)
    finally:
        await store.close()


def _mk_intake(settings: Settings, tm: TaskManager, store: FactoryStore,
               gh: IssueGh, stub: StubDispatcher) -> IntakeService:
    return IntakeService(store=store, gateway=GitHubGateway(gh),
                         task_manager=tm, dispatcher=stub,
                         submission=make_submission(tm))


@asynccontextmanager
async def _open_pair(settings: Settings):
    """打开 TaskManager/FactoryStore 并保证 close（测试中途失败不留句柄）。"""
    tm = TaskManager(settings.tasks_db_path)
    await tm.open()
    store = FactoryStore(settings.factory_db_path)
    await store.init()
    try:
        yield tm, store
    finally:
        await store.close()
        await tm.close()


# ---------- 1. 提交 → planner 任务 → 完成事件 → planned + 批量建 issue ----------

async def test_submit_planner_task_and_plan_apply():
    settings = _settings("t20_u1")
    await _seed_project(settings)
    async with _open_pair(settings) as (tm, store):
        gh = IssueGh()
        stub = StubDispatcher(tm)
        intake = _mk_intake(settings, tm, store, gh, stub)
        out = await intake.submit(REPO, "登录 bug：刷新后 token 丢失")
        assert out["ok"] is True and out["state"] == "planning"
        rid, tid = out["request_id"], out["planner_task_id"]
        row = await store.get_request(rid)
        assert row["state"] == "planning" and row["planner_task_id"] == tid
        task = await tm.get_task(tid)
        assert task["engine"] == "codex"
        assert task["agent_id"] == PLANNER_AGENT_ID
        assert task["writes_authorized"] is False
        assert task["workspace"] == CLONE and task["sandbox_root"] == CLONE
        assert "登录 bug：刷新后 token 丢失" in task["instruction"]
        assert rid in task["instruction"]
        assert stub.cancelled == []
        await intake.on_task_state(
            {"type": "task_state", "task_id": tid, "from": "running",
             "to": "completed",
             "result": json.dumps(PLAN3, ensure_ascii=False)})
        row = await store.get_request(rid)
        assert row["state"] == "planned"
        assert json.loads(row["issues_created"]) == [101, 102, 103]
        assert (102, 101) in await store.dependency_edges(REPO)
        assert gh.create_calls == 3


# ---------- 2. 幂等 ----------

async def test_submit_idempotent():
    settings = _settings("t20_u2")
    await _seed_project(settings)
    async with _open_pair(settings) as (tm, store):
        gh = IssueGh()
        stub = StubDispatcher(tm)
        intake = _mk_intake(settings, tm, store, gh, stub)
        o1 = await intake.submit(REPO, "同样的需求描述")
        o2 = await intake.submit(REPO, "同样的需求描述")
        assert o1["request_id"] == o2["request_id"]
        assert o1["planner_task_id"] == o2["planner_task_id"]
        assert o2["ok"] is True and o2["state"] == "planning"
        tasks = [t for t in await tm.list_tasks()
                 if t.get("agent_id") == PLANNER_AGENT_ID]
        assert len(tasks) == 1


# ---------- 3. 批量创建中途失败 → 补建 ----------

async def test_batch_issue_mid_failure_and_retry():
    settings = _settings("t20_u3")
    await _seed_project(settings)
    async with _open_pair(settings) as (tm, store):
        gh = IssueGh(fail_calls={2})
        stub = StubDispatcher(tm)
        intake = _mk_intake(settings, tm, store, gh, stub)
        out = await intake.submit(REPO, "三件事")
        rid, tid = out["request_id"], out["planner_task_id"]
        await intake.on_task_state(
            {"type": "task_state", "task_id": tid, "from": "running",
             "to": "completed",
             "result": json.dumps(PLAN_NO_DEPS, ensure_ascii=False)})
        row = await store.get_request(rid)
        assert row["state"] == "planned"
        assert json.loads(row["issues_created"]) == [101]
        evs = await store.events("request", rid)
        assert any(e.get("idem_key")
                   == f"intake-issue-failed:{rid}:1:1" for e in evs)
        # 新服务实例补建：不重复建、gh 号不重复
        intake2 = _mk_intake(settings, tm, store, gh, stub)
        await intake2.retry_pending()
        nums = json.loads((await store.get_request(rid))["issues_created"])
        assert nums == [101, 102, 103] and len(set(nums)) == 3
        assert gh.create_calls == 4
        # 再次补建无动作（已完成批次不重发）
        await intake2.retry_pending()
        assert gh.create_calls == 4


# ---------- 4. 垃圾 plan → plan_failed fail-closed ----------

async def test_garbage_plan_fails_closed():
    settings = _settings("t20_u4")
    await _seed_project(settings)
    async with _open_pair(settings) as (tm, store):
        gh = IssueGh()
        stub = StubDispatcher(tm)
        intake = _mk_intake(settings, tm, store, gh, stub)
        out = await intake.submit(REPO, "无法规划的需求")
        rid, tid = out["request_id"], out["planner_task_id"]
        await intake.on_task_state(
            {"type": "task_state", "task_id": tid, "from": "running",
             "to": "completed", "result": GARBAGE})
        row = await store.get_request(rid)
        assert row["state"] == "plan_failed"
        assert gh.create_calls == 0
        evs = [e for e in await store.events("request", rid)
               if e["to_state"] == "plan_failed"]
        assert evs and "via=completed" in (evs[-1].get("result") or "")
        again = await intake.submit(REPO, "无法规划的需求")
        assert again["ok"] is False
        assert again["state"] == "plan_failed"
        assert again["request_id"] == rid
        assert again["evidence"]


# ---------- 5. 未知依赖标题 → 事件记录，不阻塞建 issue ----------

async def test_unknown_dep_title_recorded():
    settings = _settings("t20_u5")
    await _seed_project(settings)
    async with _open_pair(settings) as (tm, store):
        gh = IssueGh()
        stub = StubDispatcher(tm)
        intake = _mk_intake(settings, tm, store, gh, stub)
        out = await intake.submit(REPO, "带幽灵依赖的需求")
        rid, tid = out["request_id"], out["planner_task_id"]
        await intake.on_task_state(
            {"type": "task_state", "task_id": tid, "from": "running",
             "to": "completed",
             "result": json.dumps(PLAN_GHOST, ensure_ascii=False)})
        row = await store.get_request(rid)
        assert row["state"] == "planned"
        assert json.loads(row["issues_created"]) == [101, 102]
        assert (102, 101) in await store.dependency_edges(REPO)
        unk = [e for e in await store.events("request", rid)
               if (e.get("idem_key") or "").startswith(
                   f"intake-deps-unknown:{rid}")]
        assert unk and "ghost" in (unk[0].get("result") or "")


# ---------- 6. 未登记仓库 / 空描述 ----------

async def test_unregistered_repo_and_empty_desc():
    settings = _settings("t20_u6")
    await _seed_project(settings)
    async with _open_pair(settings) as (tm, store):
        gh = IssueGh()
        stub = StubDispatcher(tm)
        intake = _mk_intake(settings, tm, store, gh, stub)
        out = await intake.submit("other/unknown-repo", "描述")
        assert out == {"ok": False, "error": "repo not registered",
                       "registered_repos": [REPO]}
        out2 = await intake.submit(REPO, "   ")
        assert out2 == {"ok": False, "error": "description empty"}
        assert gh.create_calls == 0


# ---------- 7. 指令文本 + parse_plan 校验矩阵 ----------

def test_planner_instruction_and_parse_plan():
    text = planner_instruction(repo_id=REPO, request_id="REQ-1",
                               description="desc", clone_path=CLONE)
    for tok in ("to-spec", "to-tickets", "ask-matt", "prototype",
                "issues", "skills_used", "REQ-1", "desc", CLONE, REPO):
        assert tok in text

    # T23：预取快照版追加 open issues 快照；空列表版报「当前无 open issues」；
    # None（向后兼容）不追加
    text_with = planner_instruction(
        repo_id=REPO, request_id="REQ-1", description="desc",
        clone_path=CLONE,
        existing_issues=[{"number": 5, "title": "既有缺陷：旧问题",
                          "state": "open"}])
    assert "预取 open issues 快照" in text_with
    assert "#5 既有缺陷：旧问题" in text_with
    text_empty = planner_instruction(
        repo_id=REPO, request_id="REQ-1", description="desc",
        clone_path=CLONE, existing_issues=[])
    assert "（当前无 open issues）" in text_empty
    assert "预取 open issues 快照" not in text

    good = {"issues": [
        {"title": "A", "body": "b", "depends_on": ["B", 42]},
        {"title": "B", "body": "b2"},
    ], "plan_summary": "s", "skills_used": ["to-spec"]}
    plan = parse_plan(json.dumps(good, ensure_ascii=False))
    assert plan is not None
    assert plan["issues"][0]["depends_on"] == ["B", 42]
    assert plan["skills_used"] == ["to-spec"]
    # 散文包裹 JSON 可提取
    assert parse_plan(
        "分析过程……\n" + json.dumps(good, ensure_ascii=False)
        + "\n以上。") == plan

    bad_cases = [
        {"issues": [{"title": "A", "body": "b", "depends_on": [True]}]},
        {"issues": [{"title": "A", "body": "b", "depends_on": "B"}]},
        {"issues": [{"title": "A", "body": "b", "depends_on": [-3]}]},
        {"issues": [{"title": "A", "body": "b", "depends_on": ["  "]}]},
        {"issues": [{"title": f"t{i}", "body": "b"}
                    for i in range(13)]},
        {"issues": [{"title": "A", "body": "b"},
                    {"title": "A", "body": "c"}]},
        {"issues": [{"title": "x" * 121, "body": "b"}]},
        {"issues": [{"title": "A", "body": "   "}]},
        {"issues": []},
        {"issues": "not-a-list"},
        {"issues": [{"title": "A", "body": 7}]},
        {"issues": [{"title": "A", "body": "b"}], "plan_summary": 1},
        {"issues": [{"title": "A", "body": "b"}],
         "skills_used": "to-spec"},
    ]
    for raw in bad_cases:
        assert parse_plan(json.dumps(raw, ensure_ascii=False)) is None, raw
    assert parse_plan(GARBAGE) is None
    assert parse_plan(None) is None
    assert parse_plan("") is None


# ---------- 8. Secretary 接线（opt-in） ----------

async def test_secretary_wiring_opt_in():
    settings = _settings("t20_u8")
    await _seed_project(settings)
    async with _open_pair(settings) as (tm, store):
        gh = IssueGh()
        stub = StubDispatcher(tm)
        intake = _mk_intake(settings, tm, store, gh, stub)
        sec = Secretary(tm, stub, settings)
        assert "factory_intake" not in {t.name for t in sec._build_tools()}
        assert "【开发任务】" not in sec.system_prompt()
        sec.set_factory_intake(intake)
        assert "factory_intake" in {t.name for t in sec._build_tools()}
        assert "【开发任务】" in sec.system_prompt()


# ---------- 9. E2E：API → planner（假引擎）→ planned + issue + 依赖边 ----------

async def test_e2e_api_intake_to_planned_issues():
    settings = _settings("t20_e2e", ld_factory_janitor_enabled=False,
                         ld_factory_scheduler_enabled=False)
    await _seed_project(settings)
    gh = IssueGh()
    app = create_app(
        settings,
        engines={"codex": PlannerFakeEngine(
            json.dumps(PLAN2, ensure_ascii=False))},
        factory_gateway=GitHubGateway(gh),
        factory_git_runner=_git(),
    )
    with TestClient(app) as client:
        r = client.post(
            "/api/factory/intake",
            json={"repo_id": REPO, "description": "E2E 闭环验收"},
            headers={"Authorization": "Bearer test-token"})
        assert r.status_code == 202, r.text
        body = r.json()
        assert body["ok"] is True and body["state"] == "planning"
        rid = body["request_id"]
        # 事件路径闭环（planner 假引擎完成 → _notify → intake）；
        # 调度器开关关闭不影响（on_task_state/recover 不受门控）
        deadline = time.time() + 30
        row = None
        while time.time() < deadline:
            store = FactoryStore(settings.factory_db_path)
            await store.init()
            row = await store.get_request(rid)
            await store.close()
            if (row and row["state"] == "planned"
                    and len(json.loads(row["issues_created"] or "[]")) == 2):
                break
            await asyncio.sleep(0.2)
        assert row is not None and row["state"] == "planned", row
        nums = json.loads(row["issues_created"])
        assert nums == [101, 102]
        store = FactoryStore(settings.factory_db_path)
        await store.init()
        edges = await store.dependency_edges(REPO)
        await store.close()
        assert (102, 101) in edges
        assert gh.create_calls == 2
