"""#14 工厂监控台只读聚合层测试（app/factory/dashboard.py）。

纯函数直测 + 最小内存 fakes（FakeStore/FakeTaskManager/FakeGate/
FakeGateway）驱动 snapshot / issue_detail / timeline / _fetch_events；
不触真实 SQLite / 子进程 / 网络。行键契约与 FactoryStore 十个只读方法
一致（app/factory/store.py）。

纪律：纯内存无临时目录；pytest asyncio_mode=auto，同步测试函数内经
_run_sync（asyncio.run）驱动异步视图。
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import app.factory.dashboard as _dash_mod
from app.factory.dashboard import (
    FactoryDashboard,
    _attention_reason,
    _blocked_evidence,
    _classify_checks,
    _elapsed_seconds,
    _issue_events,
    _issue_title,
    _label_issue,
    _label_task,
    _minutes_since,
    _newer,
    _parse_result,
    _role_entry,
    _stage_view,
    _stalled,
    _summary,
    _timed_out,
    _unknown_task_fields,
    _waiting_view,
)
from app.factory.github import GhError
from app.factory.store import KNOWN_ISSUE_STATES

NOW = datetime(2026, 12, 21, 2, 0, 0, tzinfo=UTC)


def _run_sync(coro: Any) -> Any:
    return asyncio.run(coro)


# ---------- 世界数据（行键契约见 checkpoint §4） ----------

def _ev(eid: int, kind: str, obj: str, result: str, ts: str,
        frm: str | None = None, to: str | None = None, *,
        task_id: str | None = None, run_id: str | None = None,
        pr_number: int | None = None,
        head_sha: str | None = None) -> dict[str, Any]:
    # #76：行键契约对齐 FactoryStore._EVENT_COLS——四族事实带类型化列
    # （reader 已切类型化列读取，prose 仅余展示解析）
    return {"event_id": eid, "kind": kind, "object_id": obj,
            "from_state": frm, "to_state": to, "idem_key": f"idem-{eid}",
            "result": result, "retry_at": None, "ts": ts,
            "task_id": task_id, "run_id": run_id,
            "pr_number": pr_number, "head_sha": head_sha}


def _pend(run: str, task: str | None, wait: str,
          timeout: str | None) -> dict[str, Any]:
    return {"run_id": run, "task_id": task, "attempt": 1, "kind": "write",
            "path": r"C:\x", "detail": "d", "wait_reason": "blacklist",
            "wait_requested_at": wait, "timeout_at": timeout,
            "instruction": "inst", "workspace": "ws",
            "approved_paths": [], "pending_op": "op", "side_effects": []}


def make_world() -> dict[str, Any]:
    projects = [
        {"repo_id": "a/r1", "name": "a/r1", "default_branch": "main",
         "local_clone_path": r"C:\clones\r1",
         "worktree_root": r"C:\clones\r1\wts", "base_ref": "main",
         "feature_flags": {"enabled": True, "auto_merge": False,
                           "auto_clean": True,
                           "integration_breaker": False},
         "required_checks": ["pytest"],
         "created_at": "2026-12-20T00:00:00Z",
         "updated_at": "2026-12-20T00:00:00Z"},
        {"repo_id": "a/r2", "name": "a/r2", "default_branch": "main",
         "local_clone_path": r"C:\clones\r2",
         "worktree_root": r"C:\clones\r2\wts", "base_ref": "main",
         "feature_flags": {"enabled": False, "auto_merge": False,
                           "auto_clean": False,
                           "integration_breaker": False},
         "required_checks": [],
         "created_at": "2026-12-20T00:00:00Z",
         "updated_at": "2026-12-20T00:00:00Z"},
    ]
    issues = {
        "i1": {"issue_id": "i1", "repo_id": "a/r1", "request_id": "FRQ-1",
               "gh_issue_number": 101, "state": "DEVELOPING",
               "prior_state": None,
               "created_at": "2026-12-21T00:00:00Z",
               "updated_at": "2026-12-21T01:00:00Z"},
        "i2": {"issue_id": "i2", "repo_id": "a/r1", "request_id": None,
               "gh_issue_number": 102, "state": "DONE",
               "prior_state": None,
               "created_at": "2026-12-21T00:00:00Z",
               "updated_at": "2026-12-21T02:00:00Z"},
        "i3": {"issue_id": "i3", "repo_id": "a/r2", "request_id": None,
               "gh_issue_number": 201, "state": "BLOCKED",
               "prior_state": "DEVELOPING",
               "created_at": "2026-12-21T00:00:00Z",
               "updated_at": "2026-12-21T01:50:00Z"},
    }
    requests = [{
        "request_id": "FRQ-1", "repo_id": "a/r1", "kind": "dev",
        "spec_ref": "spec-1", "idem_key": "k1", "state": "planned",
        "planner_task_id": "T-planner-1", "plan_json": "{}",
        "issues_created": 1, "conversation_id": "conv-1",
        "created_at": "2026-12-21T00:05:00Z",
        "updated_at": "2026-12-21T00:05:00Z"}]
    worktrees = [
        {"worktree_id": "WT-1", "issue_id": "i1", "path": r"C:\wt\1",
         "branch": "fix/issue-14", "state": "active",
         "created_at": "2026-12-21T00:30:00Z",
         "updated_at": "2026-12-21T01:00:00Z"},
        {"worktree_id": "WT-2", "issue_id": None, "path": r"C:\wt\2",
         "branch": "misc", "state": "active",
         "created_at": "2026-12-21T00:30:00Z",
         "updated_at": "2026-12-21T01:00:00Z"},
    ]
    merges = [
        {"merge_id": "M-1", "repo_id": "a/r1", "base_ref": "master",
         "pr_number": 7, "head_sha": "abc123", "state": "MERGED",
         "created_at": "2026-12-21T00:00:00Z",
         "updated_at": "2026-12-21T00:00:00Z"},
        {"merge_id": "M-2", "repo_id": "a/r1", "base_ref": "master",
         "pr_number": 8, "head_sha": None, "state": "PENDING",
         "created_at": "2026-12-21T00:10:00Z",
         "updated_at": "2026-12-21T00:10:00Z"},
        {"merge_id": "M-3", "repo_id": "a/r2", "base_ref": "master",
         "pr_number": 42, "head_sha": None, "state": "MERGED",
         "created_at": "2026-12-21T00:10:00Z",
         "updated_at": "2026-12-21T00:10:00Z"},
    ]
    events = [
        _ev(1, "task_created", "i1",
            "task_id=T-dev-1; run_id=R1; branch=fix/issue-14; "
            "worktree=WT-1",
            "2026-12-21T00:00:00Z", None, "DEVELOPING",
            task_id="T-dev-1", run_id="R1"),
        _ev(2, "task_retry", "i1", "task_id=T-dev-2; reason=cli_timeout",
            "2026-12-21T00:10:00Z", task_id="T-dev-2"),
        _ev(3, "task_created", "i2",
            "task_id=T-dev-3; run_id=R3; branch=fix/issue-19; "
            "worktree=WT-9",
            "2026-12-21T00:30:00Z", task_id="T-dev-3", run_id="R3"),
        _ev(4, "review_task_created", "i2",
            "review_task_id=T-rev-1; pr_number=7; head_sha=abc123",
            "2026-12-21T01:40:00Z",
            task_id="T-rev-1", pr_number=7, head_sha="abc123"),
        _ev(5, "human_transition", "i3", "reason=ci_red",
            "2026-12-21T01:30:00Z", "DEVELOPING", "BLOCKED"),
        _ev(6, "task_created", "WT-1",
            "task_id=T-dev-1; run_id=R1; branch=fix/issue-14; "
            "worktree=WT-1",
            "2026-12-21T00:35:00Z", task_id="T-dev-1", run_id="R1"),
        _ev(7, "review_task_created", "i1",
            "review_task_id=T-rev-9; pr_number=9; head_sha=def456",
            "2026-12-21T01:55:00Z",
            task_id="T-rev-9", pr_number=9, head_sha="def456"),
    ]
    return {
        "projects": projects, "issues": issues, "requests": requests,
        "worktrees": worktrees, "merges": merges, "events": events,
        "edges": {"a/r1": [(101, 100), (102, 101)], "a/r2": []},
        "leases": {"wt:i1": "agent-B"},
        "conv_issues": {"conv-1": ["i1"]},
        "tasks": {
            "T-dev-3": {"task_id": "T-dev-3", "status": "reported",
                        "agent_id": "agent-A", "engine": "codex",
                        "updated_at": "2026-12-21T01:00:00Z"},
            "T-rev-1": {"task_id": "T-rev-1", "status": "running",
                        "agent_id": "agent-C", "engine": "codex",
                        "updated_at": "2026-12-21T01:00:00Z"}},
        "active": {"T-rev-1"}, "queued": 1,
        "pending": [
            _pend("RUN-1", "T-dev-3", "2026-12-21T00:10:00Z",
                  "2026-12-21T00:40:00Z"),
            _pend("RUN-2", "T-ghost", "2026-12-21T01:00:00Z", None),
            _pend("RUN-3", "T-planner-1", "2026-12-21T01:30:00Z",
                  "2026-12-21T02:30:00Z"),
        ],
    }


# ---------- 内存 fakes ----------

def make_three_role_world() -> dict[str, Any]:
    """#167 验收世界：planner + dev + reviewer 三角色同属一个 issue
    （i9 / gh 301 / DEVELOPING），request 带 plan_json + issues_created
    （标题「重构小部件」经位置对应可解析）。三角色任务齐备、状态各异：
    planner=reported / dev=running / reviewer=queued（updated_at 卡滞）。
    """
    projects = [
        {"repo_id": "a/r1", "name": "a/r1", "default_branch": "main",
         "local_clone_path": r"C:\clones\r1",
         "worktree_root": r"C:\clones\r1\wts", "base_ref": "main",
         "feature_flags": {"enabled": True, "auto_merge": False,
                           "auto_clean": True,
                           "integration_breaker": False},
         "required_checks": ["pytest"],
         "created_at": "2026-12-20T00:00:00Z",
         "updated_at": "2026-12-20T00:00:00Z"},
    ]
    issues = {
        "i9": {"issue_id": "i9", "repo_id": "a/r1", "request_id": "FRQ-9",
               "gh_issue_number": 301, "state": "DEVELOPING",
               "prior_state": None,
               "created_at": "2026-12-21T00:00:00Z",
               "updated_at": "2026-12-21T01:00:00Z"},
    }
    requests = [{
        "request_id": "FRQ-9", "repo_id": "a/r1", "kind": "dev",
        "spec_ref": "spec-9", "idem_key": "k9", "state": "planned",
        "planner_task_id": "T-p-9",
        "plan_json": ('{"issues": [{"title": "重构小部件", "body": "b"}]}'),
        "issues_created": "[301]", "conversation_id": "conv-9",
        "created_at": "2026-12-21T00:00:00Z",
        "updated_at": "2026-12-21T00:00:00Z"}]
    events = [
        _ev(1, "task_created", "i9",
            "task_id=T-d-9; run_id=R9; branch=fix/issue-301; worktree=WT-9",
            "2026-12-21T00:40:00Z", None, "DEVELOPING",
            task_id="T-d-9", run_id="R9"),
        _ev(2, "review_task_created", "i9",
            "review_task_id=T-r-9; pr_number=31; head_sha=aaa111",
            "2026-12-21T00:50:00Z",
            task_id="T-r-9", pr_number=31, head_sha="aaa111"),
    ]
    return {
        "projects": projects, "issues": issues, "requests": requests,
        "worktrees": [], "merges": [], "events": events,
        "edges": {"a/r1": []},
        "leases": {},
        "conv_issues": {"conv-9": ["i9"]},
        "tasks": {
            "T-p-9": {"task_id": "T-p-9", "status": "reported",
                      "agent_id": "agent-P", "engine": "codex",
                      "updated_at": "2026-12-21T00:30:00Z",
                      "runs": [{"started_at": "2026-12-21T00:05:00Z",
                                "finished_at": "2026-12-21T00:30:00Z"}]},
            "T-d-9": {"task_id": "T-d-9", "status": "running",
                      "agent_id": "agent-D", "engine": "codex",
                      "updated_at": "2026-12-21T01:50:00Z",
                      "runs": [{"started_at": "2026-12-21T00:40:00Z"}]},
            "T-r-9": {"task_id": "T-r-9", "status": "queued",
                      "agent_id": None, "engine": "codex",
                      "updated_at": "2026-12-21T01:00:00Z",
                      "runs": []},
        },
        "active": {"T-d-9"}, "queued": 1,
        "pending": [],
    }


class FakeStore:
    def __init__(self, world: dict[str, Any]) -> None:
        self._w = world
        self.event_calls: list[tuple[tuple[str, ...], int]] = []

    async def list_projects(self) -> list[dict]:
        return [dict(p) for p in self._w["projects"]]

    async def get_issue(self, issue_id: str) -> dict | None:
        i = self._w["issues"].get(issue_id)
        return dict(i) if i else None

    async def list_issues(self, repo_id: str | None = None, *,
                         state: str | None = None) -> list[dict]:
        out = [dict(i) for i in self._w["issues"].values()]
        if repo_id is not None:
            out = [i for i in out if i["repo_id"] == repo_id]
        if state is not None:
            out = [i for i in out if i["state"] == state]
        return out

    async def list_issues_by_conversation(
            self, conversation_id: str) -> list[dict]:
        ids = self._w["conv_issues"].get(conversation_id, [])
        return [dict(self._w["issues"][i]) for i in ids]

    async def dependency_edges(self, repo_id: str) -> list[tuple[int, int]]:
        return list(self._w["edges"].get(repo_id, ()))

    async def list_merges(self,
                          repo_id: str | None = None) -> list[dict]:
        out = [dict(m) for m in self._w["merges"]]
        if repo_id is not None:
            out = [m for m in out if m["repo_id"] == repo_id]
        return out

    async def list_events(self, *, object_ids: list[str] | None = None,
                          kinds: list[str] | None = None,
                          limit: int = 200,
                          before: int | None = None) -> list[dict]:
        self.event_calls.append((tuple(object_ids or ()), limit))
        rows = [dict(e) for e in self._w["events"]]
        if object_ids is not None:
            allowed = set(object_ids)
            rows = [e for e in rows if e["object_id"] in allowed]
        if before is not None:
            rows = [e for e in rows if e["event_id"] < before]
        rows.sort(key=lambda e: e["event_id"], reverse=True)
        return rows[:limit]

    async def list_all_worktrees(self) -> list[dict]:
        return [dict(w) for w in self._w["worktrees"]]

    async def list_requests(self, repo_id: str | None = None,
                            conversation_id: str | None = None
                            ) -> list[dict]:
        out = [dict(r) for r in self._w["requests"]]
        if repo_id is not None:
            out = [r for r in out if r["repo_id"] == repo_id]
        if conversation_id is not None:
            out = [r for r in out if r["conversation_id"] == conversation_id]
        return out

    async def lease_holder(self, resource: str) -> str | None:
        return self._w["leases"].get(resource)

    async def list_external_agent_sessions(
            self, *, now=None) -> list[dict]:
        """#170：外部会话台账只读——世界字典缺 external_agents 键 → 空
        （既有测试世界不感知外部会话，行为不变）。"""
        return [dict(s) for s in self._w.get("external_agents", [])]


class FakeTaskManager:
    def __init__(self, world: dict[str, Any]) -> None:
        self._w = world
        self.get_calls: list[str | None] = []

    async def get_task(self, task_id: str | None) -> dict | None:
        self.get_calls.append(task_id)
        t = self._w["tasks"].get(task_id)
        return dict(t) if t else None

    async def active_task_ids(self) -> set[str]:
        return set(self._w["active"])

    async def queued_count(self) -> int:
        return self._w["queued"]

    async def activity_summary(self, task_id: str) -> dict:
        """#169：活动摘要只读消费——世界字典缺 activities 键/任务无活动 →
        空摘要（角色行回退台账时间，不崩；恢复/秘书测试复用本替身）。"""
        summary = self._w.get("activities", {}).get(task_id)
        return dict(summary) if summary else {}


class FakeGate:
    def __init__(self, world: dict[str, Any]) -> None:
        self._w = world

    async def list_pending(self) -> list[dict]:
        return [dict(p) for p in self._w["pending"]]


class FakeGateway:
    def __init__(self, *, fail_abc: bool = False) -> None:
        self._fail_abc = fail_abc
        self.calls: list[tuple[str, str]] = []

    async def read_checks(self, repo: str, ref: str) -> list[dict]:
        self.calls.append((repo, ref))
        if self._fail_abc and ref == "abc123":
            raise GhError("gh: rate limited")
        if ref == "abc123":
            return [{"conclusion": "success", "name": "pytest"}]
        if ref == "def456":
            return [{"conclusion": None, "name": "pytest"}]
        return []


def build(world: dict[str, Any],
          gateway: str | None = "ok", *,
          action_reporting: dict[str, bool] | None = None,
          ) -> tuple[FactoryDashboard,
                                               FakeStore,
                                               FakeGateway | None]:
    store = FakeStore(world)
    tm = FakeTaskManager(world)
    gate = FakeGate(world)
    gw: FakeGateway | None
    if gateway is None:
        gw = None
    elif gateway == "gh-error":
        gw = FakeGateway(fail_abc=True)
    else:
        gw = FakeGateway()
    dash = FactoryDashboard(store, tm, gate, gw, stall_after_min=30.0,
                            action_reporting=action_reporting)
    return dash, store, gw


# ---------- 纯函数直测 ----------

def test_label_issue_unknown_fallback() -> None:
    assert _label_issue("DEVELOPING") == "开发中"
    assert _label_issue("BLOCKED") == "已阻塞"
    assert _label_issue("MERGED") == "MERGED"  # 非 issue 态回退原值
    assert _label_issue(None) == "未知"


def test_label_task_known_and_fallback() -> None:
    assert _label_task("reported") == "已完成"
    assert _label_task("running") == "执行中"
    assert _label_task("weird") == "weird"
    assert _label_task(None) == "未知"


def test_parse_result_semantics() -> None:
    got = _parse_result("task_id=T-dev-1; run_id=R1; branch=fix/issue-14")
    assert got == {"task_id": "T-dev-1", "run_id": "R1",
                   "branch": "fix/issue-14"}
    assert _parse_result("b=2=x") == {"b": "2=x"}  # 值内 = 按首个切分
    assert _parse_result("noeq; ;") == {}
    assert _parse_result(None) == {}


def test_unknown_task_fields_shape() -> None:
    f = _unknown_task_fields()
    assert set(f) == {"task_id", "status", "status_label", "agent_id",
                      "engine", "run_id", "branch", "worktree",
                      "updated_at"}
    assert f["status"] == "unknown" and f["status_label"] == "未知"
    assert f["task_id"] is None and f["agent_id"] is None


def test_classify_checks_rules() -> None:
    assert _classify_checks([{"conclusion": "success"}]) == "passed"
    assert _classify_checks([{"conclusion": "skipped"}]) == "passed"
    assert _classify_checks([{"conclusion": None}]) == "pending"
    assert _classify_checks([{"conclusion": "failure"},
                             {"conclusion": "success"}]) == "failed"
    assert _classify_checks(None) == "passed"


def test_newer_compare() -> None:
    old = {"updated_at": "2026-12-21T00:00:00Z"}
    new = {"updated_at": "2026-12-21T01:00:00Z"}
    assert _newer(old, new) is True
    assert _newer(new, old) is False
    assert _newer({"updated_at": None}, new) is False
    assert _newer(old, {}) is False


def test_stalled_and_timeout_boundaries() -> None:
    # 恰好 30 分钟 → 不超（严格 >）；差 1 秒 → 超
    assert _stalled(NOW, "2026-12-21T01:30:00Z", 30.0) is False
    assert _stalled(NOW, "2026-12-21T01:29:59Z", 30.0) is True
    assert _stalled(NOW, None, 30.0) is None  # 不可解析不猜
    assert _minutes_since(NOW, "2026-12-21T01:30:00Z") == 30.0
    assert _minutes_since(NOW, None) is None
    assert _timed_out("2026-12-21T02:30:00Z", NOW) is False
    assert _timed_out("2026-12-21T01:59:59Z", NOW) is True
    assert _timed_out(None, NOW) is None


def test_role_entry_missing_task_unknown() -> None:
    e = _role_entry("dev", "T-x", None)
    assert e == {"role": "dev", "task_id": "T-x", "status": "unknown",
                 "status_label": "未知", "agent_id": "unknown"}
    e2 = _role_entry("planner", "T-y",
                     {"status": "waiting-approval", "agent_id": "a1"})
    assert e2["approval_pending"] is True
    assert "stalled" not in e2


def test_issue_events_pool_ordering() -> None:
    by_obj = {
        "i1": [_ev(1, "task_created", "i1", "task_id=T-dev-1",
                   "2026-12-21T00:00:00Z"),
               _ev(2, "task_retry", "i1", "task_id=T-dev-2",
                   "2026-12-21T00:10:00Z")],
        "WT-1": [_ev(6, "task_created", "WT-1", "task_id=T-dev-1",
                     "2026-12-21T00:35:00Z")],
    }
    pool = _issue_events(by_obj, "i1", ["WT-1"])
    assert [e["event_id"] for e in pool] == [6, 2, 1]
    assert _issue_events({}, "i9", []) == []


def test_blocked_evidence_first_blocked_desc() -> None:
    pool = [_ev(9, "review_task_created", "i3", "pr_number=9",
                "2026-12-21T01:55:00Z"),
            _ev(5, "human_transition", "i3", "reason=ci_red",
                "2026-12-21T01:30:00Z", "DEVELOPING", "BLOCKED")]
    got = _blocked_evidence(pool)
    assert got == {"kind": "human_transition", "from_state": "DEVELOPING",
                   "ts": "2026-12-21T01:30:00Z",
                   "result_parsed": {"reason": "ci_red"}}
    assert _blocked_evidence([_ev(1, "task_created", "i1", "",
                                  "2026-12-21T00:00:00Z")]) is None


def test_waiting_view_empty_pool_none() -> None:
    assert _waiting_view([], NOW, 30.0) is None
    pool = [_ev(7, "review_task_created", "i1", "",
                "2026-12-21T01:55:00Z")]
    assert _waiting_view(pool, NOW, 30.0) == {
        "last_event_at": "2026-12-21T01:55:00Z",
        "stalled_suspected": False}


# ---------- #167 子任务 1：阶段映射 / summary 口径 / 标题 / 关注原因 ----------

# issue state 全集 → (stage, stage_index, waiting_reason, next_action)；
# 全集锁定 = KNOWN_ISSUE_STATES（store 迁移表键 ∪ 终态），新增状态未登记 → 红
_EXPECTED_STAGES: dict[str, tuple[str, int | None, str | None, str]] = {
    "PLANNING": ("planning", 0, None, "等待规划完成"),
    "WAITING_DEPENDENCY": ("planning", 0, "上游依赖", "等待上游依赖"),
    "READY": ("planning", 0, None, "等待派发"),
    "CLAIMED": ("planning", 0, None, "等待开发启动"),
    "DEVELOPING": ("developing", 1, None, "等待开发完成"),
    "PR_OPEN": ("pr", 2, None, "等待评审"),
    "REVIEWING": ("review", 3, None, "等待评审"),
    "WAITING_CI": ("ci", 4, "CI", "等待 CI"),
    "NEEDS_FIX": ("developing", 1, None, "等待修复"),
    "MERGE_READY": ("merge", 5, None, "等待合并"),
    "NEEDS_REBASE": ("merge", 5, "变基", "等待变基"),
    "MERGING": ("merge", 5, None, "合并中"),
    "VERIFYING_BASE": ("merge", 5, None, "校验基线"),
    "DONE": ("done", None, None, "无"),
    "CLEANUP_ELIGIBLE": ("done", None, None, "等待清理"),
    "CLEANED": ("done", None, None, "无"),
    "PAUSED": ("paused", None, None, "等待恢复"),
    "BLOCKED": ("blocked", None, None, "需要解除阻塞"),
    "CANCELLED": ("cancelled", None, None, "无"),
    "INTEGRATION_FAILED": ("blocked", None, None, "需要解除阻塞"),
}


def test_stage_view_all_known_states() -> None:
    # 映射覆盖 issue state 全集（不凭空猜状态集合，也不许漏）
    assert set(_EXPECTED_STAGES) == set(KNOWN_ISSUE_STATES)
    for state, (stage, idx, reason, action) in _EXPECTED_STAGES.items():
        v = _stage_view(state)
        assert v["stage"] == stage
        assert v["stage_index"] == idx
        assert v["waiting_reason"] == reason
        assert v["next_action"] == action
        assert v["stage_label"] == _dash_mod._STAGE_LABELS[stage]
    # 正常流水线六阶段 = 0–5 连续；异常/终态阶段 index 一律 None
    pipeline_stages = {"planning", "developing", "pr", "review", "ci",
                       "merge"}
    assert {v[1] for v in _EXPECTED_STAGES.values()
            if v[0] in pipeline_stages} == {0, 1, 2, 3, 4, 5}
    assert all(v[1] is None for v in _EXPECTED_STAGES.values()
               if v[0] not in pipeline_stages)


def test_stage_view_unknown_and_none() -> None:
    # 未知 state → blocked（fail-closed），原始 state 由调用方保留
    for state in ("WEIRD", "", "PLANNING2", "blocked"):
        assert _stage_view(state) == {
            "stage": "blocked", "stage_label": "阻塞", "stage_index": None,
            "waiting_reason": None, "next_action": "需要解除阻塞"}
    assert _stage_view(None)["stage"] == "blocked"


def test_summary_counts_pure() -> None:
    briefs = [
        {"stage": "developing", "stage_index": 1},
        {"stage": "review", "stage_index": 3},
        {"stage": "ci", "stage_index": 4},
        {"stage": "done", "stage_index": None},
        {"stage": "blocked", "stage_index": None},
    ]
    # 两个 issue 行：首行双角色（一 running 一 attention），次行单角色
    agents = [
        {"roles": [{"status": "running", "attention": False},
                   {"status": "waiting-approval", "attention": True}]},
        {"roles": [{"status": "running", "attention": False}]},
    ]
    repos = [{"integration_breaker": False},
             {"integration_breaker": True}]
    s = _summary(briefs, agents, repos, NOW)
    assert s == {
        "running_agents": 2,       # 按角色计：同 issue 多角色分别计
        "active_issues": 3,        # issue 只计一次；done/blocked 不计
        "attention_count": 1,
        "waiting_ci_or_review": 2,  # review + ci；pr 阶段不计
        "breaker_active": True,
        "generated_at": NOW.isoformat(),
    }
    assert _summary([], [], [], NOW)["active_issues"] == 0


def test_issue_title_from_request_plan() -> None:
    req = {
        "plan_json": ('{"issues": [{"title": "甲", "body": "b1"},'
                      '{"title": "乙", "body": "b2"}]}'),
        "issues_created": "[101, 102]",
    }
    assert _issue_title(req, 101) == "甲"   # 位置对应：issues_created[k]
    assert _issue_title(req, 102) == "乙"
    assert _issue_title(req, 999) is None   # gh 号不在台账
    assert _issue_title(None, 101) is None  # 发现类 issue 无 request
    assert _issue_title(req, None) is None
    # fail-soft：JSON 非法 / 形态错误 / 非 dict plan → None，不猜
    assert _issue_title({"plan_json": "{bad", "issues_created": "[101]"},
                        101) is None
    assert _issue_title({"plan_json": "{}", "issues_created": 1},
                        101) is None
    assert _issue_title({"plan_json": "[]", "issues_created": "[101]"},
                        101) is None
    assert _issue_title({"plan_json": '{"issues": "x"}',
                         "issues_created": "[101]"}, 101) is None


def test_attention_reason_precedence() -> None:
    # 具体事实先于通用卡滞：unknown_task > waiting_approval > failed >
    # unknown_time > stalled/no_heartbeat（#169：二者按有无心跳互斥）
    assert _attention_reason("unknown", None, True) == "unknown_task"
    assert _attention_reason("waiting-approval", None, False) == \
        "waiting_approval"
    assert _attention_reason("waiting-approval", True, False) == \
        "waiting_approval"
    assert _attention_reason("failed", False, False) == "failed"
    assert _attention_reason("running", None, False) == "unknown_time"
    # #169：超阈但从无心跳（回退 updated_at 判定）→ no_heartbeat
    assert _attention_reason("running", True, False,
                             has_heartbeat=False) == "no_heartbeat"
    assert _attention_reason("queued", True, False,
                             has_heartbeat=False) == "no_heartbeat"
    assert _attention_reason("running", True, False,
                             has_heartbeat=True) == "stalled"
    assert _attention_reason("running", False, False) is None
    assert _attention_reason("reported", False, False) is None


def test_elapsed_seconds_boundaries() -> None:
    assert _elapsed_seconds(NOW, "2026-12-21T01:30:00Z") == 1800
    assert _elapsed_seconds(NOW, None) is None       # 不拿当前时间冒充
    assert _elapsed_seconds(NOW, "garbage") is None  # 不可解析 → None


# ---------- snapshot：顶层形状与计数 ----------

def test_snapshot_top_level_shape_and_counts() -> None:
    world = make_world()
    dash, store, _gw = build(world)
    snap = _run_sync(dash.snapshot(now=NOW))
    assert snap["generated_at"] == NOW.isoformat()
    assert snap["conversation"] is None
    assert snap["stall_threshold_min"] == 30.0
    assert snap["event_coverage"] == "complete"
    assert snap["task_status"] == {"active": 1, "queued": 1}
    assert set(snap) == {"generated_at", "conversation",
                         "stall_threshold_min", "summary",
                         "event_coverage", "repos",
                         "issues", "agents", "worktrees", "approvals",
                         "prs", "task_status"}
    # 9 个事件对象全集单块拉取（>500 才分块，5000 封顶）
    assert len(store.event_calls) == 1
    assert store.event_calls[0][0] == ("FRQ-1", "M-1", "M-2", "M-3",
                                       "WT-1", "WT-2", "i1", "i2", "i3")
    assert store.event_calls[0][1] == 5000
    # 全量视图：issue 按 (updated_at or "", issue_id) DESC
    assert [b["issue_id"] for b in snap["issues"]] == ["i2", "i3", "i1"]


def test_snapshot_issue_briefs_fields() -> None:
    world = make_world()
    dash, _s, _g = build(world)
    snap = _run_sync(dash.snapshot(now=NOW))
    by_id = {b["issue_id"]: b for b in snap["issues"]}
    # i1：dev 取最新 task_retry（orphan → unknown 九字段 + retry_count 1）
    i1 = by_id["i1"]
    assert i1["state"] == "DEVELOPING" and i1["state_label"] == "开发中"
    assert i1["conversation_id"] == "conv-1"
    assert i1["planner_task_id"] == "T-planner-1"
    assert i1["pr_number"] == 9 and i1["head_sha"] == "def456"
    assert i1["retry_count"] == 1
    d1 = i1["dev_task"]
    assert d1["task_id"] == "T-dev-2"
    assert d1["status"] == "unknown" and d1["status_label"] == "未知"
    for k in ("run_id", "branch", "worktree", "agent_id", "engine",
              "updated_at"):
        assert d1[k] is None
    assert i1["review_task"] == {"task_id": "T-rev-9", "pr_number": 9,
                                 "head_sha": "def456"}
    assert i1["upstreams"] == [{"gh_issue_number": 100, "state": "unknown",
                                "state_label": "未知"}]
    assert i1["blocked_evidence"] is None
    assert i1["waiting_view"] == {"last_event_at": "2026-12-21T01:55:00Z",
                                  "stalled_suspected": False}
    # i2：dev 全字段 + review 事件 → pr 7
    i2 = by_id["i2"]
    assert i2["completed"] is True and i2["waiting"] is False
    assert i2["dev_task"] == {
        "task_id": "T-dev-3", "status": "reported",
        "status_label": "已完成", "agent_id": "agent-A", "engine": "codex",
        "run_id": "R3", "branch": "fix/issue-19", "worktree": "WT-9",
        "updated_at": "2026-12-21T01:00:00Z", "retry_count": 0}
    assert i2["review_task"] == {"task_id": "T-rev-1", "pr_number": 7,
                                 "head_sha": "abc123"}
    assert i2["retry_count"] == 0
    assert i2["upstreams"] == [{"gh_issue_number": 101,
                                "state": "DEVELOPING",
                                "state_label": "开发中"}]
    assert i2["waiting_view"] == {"last_event_at": "2026-12-21T01:40:00Z",
                                  "stalled_suspected": False}
    # i3：BLOCKED + 阻塞证据 + 无任务/无上游
    i3 = by_id["i3"]
    assert i3["state_label"] == "已阻塞"
    assert i3["prior_state"] == "DEVELOPING"
    assert i3["completed"] is False and i3["waiting"] is False
    assert i3["dev_task"]["task_id"] is None
    assert i3["dev_task"]["status"] == "unknown"
    assert i3["review_task"] == {"task_id": None, "pr_number": None,
                                  "head_sha": None}
    assert i3["upstreams"] == []
    assert i3["blocked_evidence"] == {
        "kind": "human_transition", "from_state": "DEVELOPING",
        "ts": "2026-12-21T01:30:00Z", "result_parsed": {"reason": "ci_red"}}
    # 恰好 30 分钟 → 严格 > 阈值不成立
    assert i3["waiting_view"] == {"last_event_at": "2026-12-21T01:30:00Z",
                                  "stalled_suspected": False}


def test_snapshot_agents_view() -> None:
    world = make_world()
    dash, _s, _g = build(world)
    snap = _run_sync(dash.snapshot(now=NOW))
    rows = {r["issue_id"]: r for r in snap["agents"]}
    assert set(rows) == {"i1", "i2"}  # i3 无角色不出
    r2 = rows["i2"]
    assert [x["role"] for x in r2["roles"]] == ["dev", "reviewer"]
    dev_row, rev_row = r2["roles"]
    assert dev_row["status"] == "reported" and dev_row["stalled"] is False
    assert rev_row["status"] == "running" and rev_row["agent_id"] == "agent-C"
    assert rev_row["stalled"] is True  # 01:00 → 60 min > 30
    assert r2["active"] is True
    r1 = rows["i1"]
    assert [x["role"] for x in r1["roles"]] == ["planner", "dev",
                                                 "reviewer"]
    for x in r1["roles"]:
        assert x["status"] == "unknown" and x["stalled"] is False
    assert r1["active"] is False


def test_snapshot_worktrees_view() -> None:
    world = make_world()
    dash, _s, _g = build(world)
    snap = _run_sync(dash.snapshot(now=NOW))
    wts = {w["worktree_id"]: w for w in snap["worktrees"]}
    w1 = wts["WT-1"]
    assert w1["issue_id"] == "i1" and w1["repo_id"] == "a/r1"
    assert w1["branch"] == "fix/issue-14"
    assert w1["lease_holder"] == "agent-B" and w1["occupied"] is True
    assert w1["git_state"] == "unknown"
    w2 = wts["WT-2"]
    assert w2["issue_id"] is None and w2["repo_id"] is None
    assert w2["lease_holder"] is None and w2["occupied"] is False


def test_snapshot_approvals_view() -> None:
    world = make_world()
    dash, _s, _g = build(world)
    snap = _run_sync(dash.snapshot(now=NOW))
    rows = {p["run_id"]: p for p in snap["approvals"]}
    p1 = rows["RUN-1"]
    assert p1["issue_id"] == "i2"
    assert p1["agent_id"] == "agent-A" and p1["task_status"] == "reported"
    assert p1["waited_minutes"] == 110.0 and p1["timed_out"] is True
    p2 = rows["RUN-2"]
    assert p2["issue_id"] is None
    assert p2["agent_id"] is None and p2["task_status"] == "unknown"
    assert p2["waited_minutes"] == 60.0 and p2["timed_out"] is None
    p3 = rows["RUN-3"]
    assert p3["issue_id"] == "i1"
    assert p3["agent_id"] is None and p3["task_status"] == "unknown"
    assert p3["waited_minutes"] == 30.0 and p3["timed_out"] is False


def test_snapshot_prs_view_gateway_ok() -> None:
    world = make_world()
    dash, _s, gw = build(world, "ok")
    snap = _run_sync(dash.snapshot(now=NOW))
    prs = snap["prs"]
    assert [p["pr_number"] for p in prs] == [7, 8, 9, 42]
    p7, p8, p9, p42 = prs
    assert p7["merge_id"] == "M-1" and p7["state"] == "MERGED"
    assert p7["checks"]["status"] == "passed"
    assert p7["checks"]["checks"] == [{"conclusion": "success",
                                       "name": "pytest"}]
    assert p7["checks"]["reason"] is None
    assert p8["head_sha"] is None and p8["checks"] is None
    assert p8["merge_id"] == "M-2" and p8["state"] == "PENDING"
    # pr 9 仅存在于评审事件 → 合成行，state unknown / merge_id None
    assert p9["state"] == "unknown" and p9["merge_id"] is None
    assert p9["checks"]["status"] == "pending"
    assert p42["merge_id"] == "M-3" and p42["checks"] is None
    assert gw.calls == [("a/r1", "abc123"), ("a/r1", "def456")]


def test_snapshot_prs_view_gateway_not_configured() -> None:
    world = make_world()
    dash, _s, gw = build(world, None)
    snap = _run_sync(dash.snapshot(now=NOW))
    p7, p8, p9, _p42 = snap["prs"]
    for p in (p7, p9):
        assert p["checks"] == {"status": "unavailable",
                               "reason": "github gateway not configured",
                               "checks": None, "fetched_at": None}
    assert p8["checks"] is None
    assert gw is None


def test_snapshot_prs_view_gateway_gh_error() -> None:
    world = make_world()
    dash, _s, gw = build(world, "gh-error")
    snap = _run_sync(dash.snapshot(now=NOW))
    p7, _p8, p9, _p42 = snap["prs"]
    assert p7["checks"]["status"] == "unavailable"
    assert p7["checks"]["reason"] == "gh: rate limited"
    assert p7["checks"]["checks"] is None
    assert p9["checks"]["status"] == "pending"  # 其余 head 不受影响
    assert gw.calls == [("a/r1", "abc123"), ("a/r1", "def456")]


def test_prs_view_dedup_newer_wins() -> None:
    world = make_world()
    m1 = world["merges"][0]
    m4 = {"merge_id": "M-4", "repo_id": "a/r1", "base_ref": "master",
          "pr_number": 7, "head_sha": "abc123", "state": "MERGED",
          "created_at": "2026-12-21T00:30:00Z",
          "updated_at": "2026-12-21T01:00:00Z"}
    assert m1["updated_at"] < m4["updated_at"]  # 较新者应胜出
    world["merges"].append(m4)
    dash, _s, gw = build(world)
    snap = _run_sync(dash.snapshot(now=NOW))
    p7 = next(p for p in snap["prs"] if p["pr_number"] == 7)
    assert p7["merge_id"] == "M-4"
    # 同 (repo, head) 只拉一次 checks（缓存）
    assert gw.calls.count(("a/r1", "abc123")) == 1


def test_snapshot_repos_view_counts_and_flags() -> None:
    world = make_world()
    dash, _s, _g = build(world)
    snap = _run_sync(dash.snapshot(now=NOW))
    r = {x["repo_id"]: x for x in snap["repos"]}
    assert [x["repo_id"] for x in snap["repos"]] == ["a/r1", "a/r2"]
    assert r["a/r1"]["issue_counts"] == {"DEVELOPING": 1, "DONE": 1}
    assert r["a/r1"]["enabled"] is True
    assert r["a/r1"]["auto_clean"] is True
    assert r["a/r1"]["auto_merge"] is False
    assert r["a/r1"]["integration_breaker"] is False
    assert r["a/r1"]["required_checks"] == ["pytest"]
    assert r["a/r1"]["blocked_issues"] == []
    assert r["a/r2"]["issue_counts"] == {"BLOCKED": 1}
    assert r["a/r2"]["enabled"] is False
    blocked = r["a/r2"]["blocked_issues"]
    assert [b["issue_id"] for b in blocked] == ["i3"]
    assert blocked[0]["gh_issue_number"] == 201
    # #38 子单 D：BLOCKED 卡片带机器诊断；该 issue 无恢复记录 → 空视图
    assert blocked[0]["recovery_state"] is None
    assert blocked[0]["recovery"]["state"] is None
    assert blocked[0]["recovery"]["attempts"] == []
    assert blocked[0]["recovery"]["suggested_action"] == "none"


def test_snapshot_conversation_view() -> None:
    world = make_world()
    dash, store, gw = build(world)
    snap = _run_sync(dash.snapshot(now=NOW, conversation_id="conv-1"))
    assert snap["conversation"] == "conv-1"
    assert [b["issue_id"] for b in snap["issues"]] == ["i1"]
    assert [w["worktree_id"] for w in snap["worktrees"]] == ["WT-1"]
    # 对话视图跳过 0 issue 的项目（a/r2）
    assert [r["repo_id"] for r in snap["repos"]] == ["a/r1"]
    assert [p["run_id"] for p in snap["approvals"]] == ["RUN-3"]
    assert [p["pr_number"] for p in snap["prs"]] == [7, 8, 9]
    assert len(store.event_calls) == 1
    assert store.event_calls[0][0] == ("FRQ-1", "M-1", "M-2", "WT-1",
                                       "i1")
    assert gw.calls == [("a/r1", "abc123"), ("a/r1", "def456")]


# ---------- #167 子任务 1：summary / 阶段字段 / 角色契约 ----------

def test_snapshot_issue_brief_stage_fields() -> None:
    dash, _s, _g = build(make_world())
    snap = _run_sync(dash.snapshot(now=NOW))
    by_id = {b["issue_id"]: b for b in snap["issues"]}
    i1 = by_id["i1"]  # DEVELOPING
    assert i1["stage"] == "developing" and i1["stage_index"] == 1
    assert i1["stage_label"] == "开发"
    assert i1["waiting_reason"] is None
    assert i1["next_action"] == "等待开发完成"
    assert i1["last_event_at"] == "2026-12-21T01:55:00Z"  # ev7 最新
    # 旧字段并存不删不改名
    assert i1["state"] == "DEVELOPING" and i1["state_label"] == "开发中"
    i2 = by_id["i2"]  # DONE
    assert i2["stage"] == "done" and i2["stage_index"] is None
    assert i2["last_event_at"] == "2026-12-21T01:40:00Z"
    i3 = by_id["i3"]  # BLOCKED
    assert i3["stage"] == "blocked" and i3["stage_index"] is None
    assert i3["stage_label"] == "阻塞"
    assert i3["next_action"] == "需要解除阻塞"
    assert i3["last_event_at"] == "2026-12-21T01:30:00Z"


def test_snapshot_summary_full_world() -> None:
    dash, _s, _g = build(make_world())
    snap = _run_sync(dash.snapshot(now=NOW))
    assert snap["summary"] == {
        "running_agents": 1,        # 仅 T-rev-1 running
        "active_issues": 1,         # 仅 i1 在流水线（i2 done / i3 blocked）
        "attention_count": 4,       # i1 三角色任务缺失 + i2 reviewer 无心跳超阈
        "waiting_ci_or_review": 0,  # 无 review/ci 阶段 issue
        "breaker_active": False,
        "generated_at": NOW.isoformat(),
    }
    # 无 request 的 issue（i2）→ 角色 issue_title 拿不到为 None，不猜
    i2_roles = (next(r for r in snap["agents"]
                     if r["issue_id"] == "i2")["roles"])
    assert all(x["issue_title"] is None for x in i2_roles)
    assert all(x["issue_number"] == 102 for x in i2_roles)


def test_snapshot_three_roles_same_issue_summary() -> None:
    dash, _s, _g = build(make_three_role_world())
    snap = _run_sync(dash.snapshot(now=NOW))
    # 三角色同 Issue 口径：代理按角色计（分别计），Issue 只计一次
    assert snap["summary"]["running_agents"] == 1   # 仅 dev running
    assert snap["summary"]["active_issues"] == 1
    assert snap["summary"]["attention_count"] == 1  # reviewer queued 无心跳超阈
    assert snap["summary"]["waiting_ci_or_review"] == 0
    assert snap["summary"]["breaker_active"] is False
    rows = {r["issue_id"]: r for r in snap["agents"]}
    assert set(rows) == {"i9"}
    roles = {x["role"]: x for x in rows["i9"]["roles"]}
    assert list(roles) == ["planner", "dev", "reviewer"]
    for x in roles.values():
        assert x["issue_number"] == 301
        assert x["issue_title"] == "重构小部件"
        assert x["source"] == "factory"
        assert x["current_action"] is None       # #169：无活动数据 → 不猜
        assert x["last_heartbeat_at"] is None    # #169：无心跳活动 → None
    p, d, r = roles["planner"], roles["dev"], roles["reviewer"]
    assert p["status"] == "reported"
    assert p["started_at"] == "2026-12-21T00:05:00Z"
    assert p["elapsed_seconds"] == 6900  # 00:05 → 02:00 = 115 min
    assert p["attention"] is False
    assert d["status"] == "running"
    assert d["started_at"] == "2026-12-21T00:40:00Z"
    assert d["elapsed_seconds"] == 4800  # 00:40 → 02:00 = 80 min
    assert d["last_activity_at"] == "2026-12-21T01:50:00Z"
    assert d["attention"] is False
    assert r["status"] == "queued"
    assert r["started_at"] is None and r["elapsed_seconds"] is None
    assert r["stalled"] is True  # 01:00 → 60 min > 30（无心跳，回退 updated_at）
    # #169：从无心跳、回退 updated_at 判超阈 → no_heartbeat（区别于停跳 stalled）
    assert r["attention"] is True and r["attention_reason"] == "no_heartbeat"
    # issue 简报阶段字段与 summary 同快照口径一致
    b = snap["issues"][0]
    assert b["stage"] == "developing" and b["stage_index"] == 1
    assert b["last_event_at"] == "2026-12-21T00:50:00Z"


def test_snapshot_conversation_summary_scoped() -> None:
    world = make_world()
    world["projects"][1]["feature_flags"]["integration_breaker"] = True
    dash, _s, _g = build(world)
    full = _run_sync(dash.snapshot(now=NOW))
    conv = _run_sync(dash.snapshot(now=NOW, conversation_id="conv-1"))
    # 圈定后只剩 i1 → summary/agents 与圈定后的 issues 一致
    assert conv["summary"]["active_issues"] == 1
    assert conv["summary"]["running_agents"] == 0  # i1 三角色均任务缺失
    assert conv["summary"]["attention_count"] == 3  # i1 三角色 unknown_task
    assert conv["summary"]["waiting_ci_or_review"] == 0
    # a/r2 不可见 → 其熔断不计入（与 status() 随可见行聚合同口径）
    assert conv["summary"]["breaker_active"] is False
    assert {r["issue_id"] for r in conv["agents"]} == {"i1"}
    # 全量对照：i2 reviewer（running + 卡滞）与 a/r2 熔断只在全量视图计入
    assert full["summary"]["running_agents"] == 1
    assert full["summary"]["attention_count"] == 4
    assert full["summary"]["breaker_active"] is True


def test_agent_row_missing_task_attention_unknown_task() -> None:
    dash, _s, _g = build(make_world())
    e = dash._agent_row("dev", "T-x", None, NOW, 101, "标题")
    # 旧字段保留
    assert e["role"] == "dev" and e["task_id"] == "T-x"
    assert e["status"] == "unknown" and e["status_label"] == "未知"
    assert e["agent_id"] == "unknown" and e["stalled"] is False
    # 新契约字段：任务缺失 → 时间全 None、attention 为 true 且原因明确
    assert e["issue_number"] == 101 and e["issue_title"] == "标题"
    assert e["source"] == "factory"
    for k in ("started_at", "updated_at", "elapsed_seconds",
              "last_activity_at", "current_action", "last_heartbeat_at"):
        assert e[k] is None
    assert e["attention"] is True
    assert e["attention_reason"] == "unknown_task"


def test_agent_row_times_from_task_ledger() -> None:
    dash, _s, _g = build(make_world())
    task = {"status": "running", "agent_id": "a1",
            "updated_at": "2026-12-21T01:30:00Z",
            "runs": [{"started_at": "2026-12-21T01:00:00Z"},
                     {"started_at": "2026-12-21T00:30:00Z"},
                     {"started_at": None},
                     {"started_at": "garbage"}]}
    e = dash._agent_row("dev", "T-t", task, NOW, 202, None)
    assert e["started_at"] == "2026-12-21T00:30:00Z"  # runs 最早
    assert e["updated_at"] == "2026-12-21T01:30:00Z"
    assert e["last_activity_at"] == "2026-12-21T01:30:00Z"
    assert e["elapsed_seconds"] == 5400  # 00:30 → 02:00 = 90 min
    assert e["stalled"] is False  # 恰好 30 min 不超
    assert e["attention"] is False and e["attention_reason"] is None
    assert e["issue_number"] == 202 and e["issue_title"] is None
    assert e["source"] == "factory"
    assert e["current_action"] is None and e["last_heartbeat_at"] is None


def test_agent_row_unparseable_time_attention() -> None:
    dash, _s, _g = build(make_world())
    e = dash._agent_row("dev", "T-bad",
                        {"status": "running", "updated_at": "not-a-time",
                         "runs": []}, NOW, 1, None)
    assert e["started_at"] is None
    assert e["updated_at"] is None and e["last_activity_at"] is None
    assert e["elapsed_seconds"] is None
    assert e["stalled"] is None  # 时间不可解析 → 死活不明，不猜
    assert e["attention"] is True
    assert e["attention_reason"] == "unknown_time"
    # waiting-approval / failed 是更具体的事实，优先于时间类原因
    e2 = dash._agent_row("dev", "T-w",
                         {"status": "waiting-approval",
                          "updated_at": "not-a-time"}, NOW, 1, None)
    assert e2["attention_reason"] == "waiting_approval"
    e3 = dash._agent_row("dev", "T-f",
                         {"status": "failed",
                          "updated_at": "2026-12-21T01:00:00Z"}, NOW, 1,
                         None)
    assert e3["attention"] is True and e3["attention_reason"] == "failed"


# ---------- #169：心跳优先卡滞判定 / 当前动作 / 活动摘要消费 ----------

def test_agent_row_heartbeat_priority_over_updated_at() -> None:
    """长任务持续心跳：updated_at 早已超阈（旧语义会误报卡滞），
    心跳在跳 → 不误报（#169 验收：长任务不误报卡滞）。"""
    dash, _s, _g = build(make_world())
    task = {"status": "running", "agent_id": "a1",
            "updated_at": "2026-12-21T00:40:00Z",  # 80 min 前 → 旧语义超阈
            "runs": [{"started_at": "2026-12-21T00:40:00Z"}]}
    act = {"last_heartbeat_at": "2026-12-21T01:59:00Z",  # 1 min 前
           "last_activity_at": "2026-12-21T01:59:00Z",
           "latest_action": None, "latest": None}
    e = dash._agent_row("dev", "T-hb", task, NOW, 1, None, act)
    assert e["stalled"] is False
    assert e["attention"] is False and e["attention_reason"] is None
    assert e["last_heartbeat_at"] == "2026-12-21T01:59:00Z"
    assert e["last_activity_at"] == "2026-12-21T01:59:00Z"


def test_agent_row_heartbeat_stale_marks_attention() -> None:
    """停跳超阈 → 需要关注 + 原因 stalled + 给出最后心跳时间（#169 验收）。"""
    dash, _s, _g = build(make_world())
    task = {"status": "running", "agent_id": "a1",
            "updated_at": "2026-12-21T01:55:00Z",  # 台账新于心跳（状态未变化）
            "runs": []}
    act = {"last_heartbeat_at": "2026-12-21T01:00:00Z",  # 60 min 前 > 30
           "last_activity_at": "2026-12-21T01:00:00Z",
           "latest_action": None, "latest": None}
    e = dash._agent_row("dev", "T-dead", task, NOW, 1, None, act)
    assert e["stalled"] is True
    assert e["attention"] is True and e["attention_reason"] == "stalled"
    assert e["last_heartbeat_at"] == "2026-12-21T01:00:00Z"


def test_agent_row_no_heartbeat_falls_back_updated_at() -> None:
    """从无心跳：回退 updated_at；超阈 → no_heartbeat（区别于停跳 stalled）。"""
    dash, _s, _g = build(make_world())
    task = {"status": "running", "updated_at": "2026-12-21T01:00:00Z",
            "runs": []}
    e = dash._agent_row("dev", "T-nhb", task, NOW, 1, None, {})
    assert e["stalled"] is True
    assert e["attention"] is True
    assert e["attention_reason"] == "no_heartbeat"
    assert e["last_heartbeat_at"] is None


def test_agent_row_current_action_from_latest_action() -> None:
    """running + 最近动作类活动 → current_action = 该活动 label（不伪造）。"""
    dash, _s, _g = build(make_world(), action_reporting={"fake": True})
    task = {"status": "running", "engine": "fake", "updated_at": None,
            "runs": []}
    act = {"latest_action": {"kind": "test", "label": "跑 pytest"},
           "last_heartbeat_at": None, "last_activity_at": None,
           "latest": None}
    e = dash._agent_row("dev", "T-act", task, NOW, 1, None, act)
    assert e["current_action"] == "跑 pytest"


def test_agent_row_current_action_capability_fallback() -> None:
    """running 无动作活动：按能力面如实降级——支持 → 运行中（无动作细节）；
    不支持 → 暂无动作上报；能力未知 → None（不猜）。"""
    task = {"status": "running", "engine": "fake", "updated_at": None,
            "runs": []}
    d_yes, _s, _g = build(make_world(), action_reporting={"fake": True})
    e = d_yes._agent_row("dev", "T-c1", task, NOW, 1, None, {})
    assert e["current_action"] == "运行中（无动作细节）"
    d_no, _s, _g = build(make_world(), action_reporting={"fake": False})
    e = d_no._agent_row("dev", "T-c2", task, NOW, 1, None, {})
    assert e["current_action"] == "暂无动作上报"
    d_unk, _s, _g = build(make_world())  # 未装配能力映射 → 未知
    e = d_unk._agent_row("dev", "T-c3", task, NOW, 1, None, {})
    assert e["current_action"] is None


def test_agent_row_current_action_terminal_never_running() -> None:
    """终态后不再显示运行中（#169 验收）：非 running 一律 None，
    即使存在历史动作活动。"""
    dash, _s, _g = build(make_world(), action_reporting={"fake": True})
    act = {"latest_action": {"kind": "tool", "label": "fake tool call"},
           "last_heartbeat_at": None, "last_activity_at": None,
           "latest": None}
    for status in ("reported", "completed", "failed", "cancelled",
                   "queued", "unknown"):
        e = dash._agent_row(
            "dev", "T-term",
            {"status": status, "engine": "fake", "updated_at": None,
             "runs": []}, NOW, 1, None, act)
        assert e["current_action"] is None, status


def test_snapshot_agents_activity_summary_consumed() -> None:
    """快照消费活动摘要（每角色一条摘要，不带全量流水）：current_action /
    last_heartbeat_at / last_activity_at 随摘要更新；心跳在跳不误报。"""
    world = make_world()
    # i2 reviewer running（台账 updated_at 01:00 超阈）→ 注入新鲜心跳摘要
    world["activities"] = {
        "T-rev-1": {
            "latest": {"kind": "heartbeat", "label": "运行中（无动作细节）",
                       "created_at": "2026-12-21T01:59:00Z"},
            "latest_action": {"kind": "tool", "label": "edit main.py",
                              "created_at": "2026-12-21T01:58:00Z"},
            "last_heartbeat_at": "2026-12-21T01:59:00Z",
            "last_activity_at": "2026-12-21T01:59:00Z",
        },
    }
    dash, _s, _g = build(world, action_reporting={"fake": True})
    snap = _run_sync(dash.snapshot(now=NOW))
    rows = {r["issue_id"]: r for r in snap["agents"]}
    rev = next(x for x in rows["i2"]["roles"] if x["role"] == "reviewer")
    assert rev["status"] == "running"
    assert rev["current_action"] == "edit main.py"
    assert rev["last_heartbeat_at"] == "2026-12-21T01:59:00Z"
    assert rev["last_activity_at"] == "2026-12-21T01:59:00Z"
    # 心跳在跳 → 台账超阈也不标关注（#169 验收：长任务不误报卡滞）
    assert rev["stalled"] is False
    assert rev["attention"] is False
    # 无活动数据的角色（i2 dev）回退台账时间，行为与 #167 一致
    dev = next(x for x in rows["i2"]["roles"] if x["role"] == "dev")
    assert dev["last_heartbeat_at"] is None
    assert dev["current_action"] is None  # 能力映射有 fake=True 但 dev 引擎缺席


# ---------- issue_detail ----------

def test_issue_detail_i1(monkeypatch) -> None:
    world = make_world()
    dash, _s, _g = build(world)
    detail = _run_sync(dash.issue_detail("i1"))
    assert detail["issue"]["issue_id"] == "i1"
    assert detail["repo"]["repo_id"] == "a/r1"
    assert [w["worktree_id"] for w in detail["worktrees"]] == ["WT-1"]
    assert [e["event_id"] for e in detail["events"]] == [7, 6, 2, 1]
    ev7 = detail["events"][0]
    assert ev7["result"] == ("review_task_id=T-rev-9; pr_number=9; "
                             "head_sha=def456")
    assert ev7["result_parsed"]["pr_number"] == "9"  # 原值保留，解析另存
    # 卡滞截断
    monkeypatch.setattr(_dash_mod, "_DETAIL_EVENT_CAP", 3)
    detail2 = _run_sync(dash.issue_detail("i1"))
    assert [e["event_id"] for e in detail2["events"]] == [7, 6, 2]
    assert detail2["issue"]["waiting_view"]["last_event_at"] == \
        "2026-12-21T01:55:00Z"


def test_issue_detail_missing_returns_none() -> None:
    world = make_world()
    dash, _s, _g = build(world)
    assert _run_sync(dash.issue_detail("nope")) is None


# ---------- timeline ----------

def test_timeline_global_and_limit_clamped() -> None:
    world = make_world()
    dash, _s, _g = build(world)
    out = _run_sync(dash.timeline())
    assert [e["event_id"] for e in out["events"]] == [7, 6, 5, 4, 3, 2, 1]
    assert out["count"] == 7 and out["limit"] == 50
    assert out["next_cursor"] is None  # 不足一页不出游标
    assert out["events"][0]["result_parsed"]["pr_number"] == "9"
    out3 = _run_sync(dash.timeline(limit=3))
    assert [e["event_id"] for e in out3["events"]] == [7, 6, 5]
    assert out3["count"] == 3 and out3["next_cursor"] == 5
    # 1000 → 夹到 500；0/缺省 → 50
    out_huge = _run_sync(dash.timeline(limit=1000))
    assert out_huge["limit"] == 500 and out_huge["count"] == 7
    out_zero = _run_sync(dash.timeline(limit=0))
    assert out_zero["limit"] == 50


def test_timeline_filters_intersection() -> None:
    world = make_world()
    dash, _s, _g = build(world)
    out_i = _run_sync(dash.timeline(issue_id="i1"))
    assert [e["event_id"] for e in out_i["events"]] == [7, 6, 2, 1]
    out_r = _run_sync(dash.timeline(repo_id="a/r1"))
    # a/r1 池 = i1/i2 + 名下 WT-1 + M-1/M-2 + FRQ-1；ev5 属 i3(a/r2) 不入池
    assert [e["event_id"] for e in out_r["events"]] == [7, 6, 4, 3, 2, 1]
    out_c = _run_sync(dash.timeline(conversation_id="conv-1"))
    assert [e["event_id"] for e in out_c["events"]] == [7, 6, 2, 1]
    out_x = _run_sync(dash.timeline(issue_id="i1",
                                    conversation_id="conv-1"))
    assert [e["event_id"] for e in out_x["events"]] == [7, 6, 2, 1]


def test_timeline_cursor_before() -> None:
    world = make_world()
    dash, _s, _g = build(world)
    out = _run_sync(dash.timeline(before=4))
    assert [e["event_id"] for e in out["events"]] == [3, 2, 1]
    assert out["count"] == 3 and out["before"] == 4


# ---------- _fetch_events 分块与封顶 ----------

def test_fetch_events_chunking_and_cap() -> None:
    world = make_world()
    dash, store, _g = build(world)
    rows, truncated = _run_sync(dash._fetch_events([]))
    assert rows == [] and truncated is False
    assert store.event_calls == []
    ids = [f"o{i}" for i in range(5100)]
    _rows, truncated = _run_sync(dash._fetch_events(ids))
    assert truncated is True
    calls = store.event_calls
    assert len(calls) == 10  # 5000 对象 / 500 每块
    assert all(c[1] == 5000 for c in calls)
    assert all(len(c[0]) == 500 for c in calls)
    assert sum(len(c[0]) for c in calls) == 5000
    store.event_calls.clear()
    _run_sync(dash._fetch_events([f"p{i}" for i in range(1000)]))
    assert [len(c[0]) for c in store.event_calls] == [500, 500]
    store.event_calls.clear()
    _run_sync(dash._fetch_events([f"q{i}" for i in range(500)]))
    assert [len(c[0]) for c in store.event_calls] == [500]
