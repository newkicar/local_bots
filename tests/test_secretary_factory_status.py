"""#46 子单 E：秘书对话呈现工厂阻塞/恢复状态。

覆盖（设计契约 docs/factory-recovery-design.md §7 呈现延伸 + #46 验收标准 3）：
- FactoryDashboard.issue_status（新增只读视图，不改既有 API 行为）：
  过滤（issue_id / repo_id / gh_issue_number / state）、BLOCKED 排前、
  上限截断、未找到提示、关联 issue（上游依赖）/run/事件、
  脱敏纪律（只含规则表枚举词/状态名/数字/时间戳/ID，
  永不输出原始错误全文与凭据）；
- Secretary 接线：opt-in（未注入不注册工具、无提示词段；注入后工具与
  提示词段出现）；工具永不向 LLM 抛异常（_jerr 模式）；
- 对话级代表性场景：脚本化假模型经 factory_issue_status 回答阻塞/恢复
  状态（机器自动恢复中，不要求人工输入）；
- create_app 默认接线：秘书状态源 = FactoryDashboard。

测试使用 tests/tmp_workspace 下的真实 SQLite 库（AGENTS.md 禁用
tmp_path / tempfile），不访问真实 GitHub / 真实模型 / 其他 worktree。
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from app.factory.dashboard import FactoryDashboard
from app.factory.store import FactoryStore
from app.main import create_app
from app.secretary import Secretary
from app.task_manager import TaskManager
from tests.test_factory_dashboard import FakeGate, FakeTaskManager
from tests.test_factory_recovery_verify import REPO, _issue_in
from tests.test_secretary import (
    HoldEngine,
    ScriptedModel,
    _headers,
    _settings,
)

BASE = Path(__file__).parent / "tmp_workspace" / "secretary_factory_status"


# ---------- 测试脚手架 ----------

@pytest.fixture
async def store() -> FactoryStore:
    os.makedirs(BASE, exist_ok=True)
    db = BASE / "factory.db"
    if db.exists():
        db.unlink()
    instance = FactoryStore(db)
    await instance.init()
    yield instance
    await instance.close()


def _dash(store: FactoryStore) -> FactoryDashboard:
    return FactoryDashboard(
        store, FakeTaskManager({"tasks": {}, "active": set(), "queued": 0}),
        FakeGate({"pending": []}))


async def _seed_blocked_recovering(store: FactoryStore, *, gh: int) -> dict:
    """BLOCKED + RECOVERING（1/3 次尝试在途）+ task_retry 关联 ID 事件。"""
    issue = await _issue_in(store, "BLOCKED", gh=gh)
    iid = issue["issue_id"]
    await store.machine_transition(
        iid, recovery_state="RECOVERING",
        recovery_fields={"attempts_used": 1, "attempts_total": 3,
                         "last_attempt_ts": "2026-12-28T00:00:00+00:00",
                         "last_root_cause": "transient-network"},
        reason_rule="enter-recovering",
        idem_key=f"enter-recovering:{iid}:ev1")
    await store.append_event(
        "recovery_attempt", iid, "BLOCKED", "BLOCKED",
        idem_key=f"recovery-attempt:{iid}:ev1:n1",
        result="cause=transient-network;n=1")
    # #76：关联 ID 经事件类型化列读取（_linked_ids 已切类型化列）
    await store.append_event(
        "task_retry", iid, "BLOCKED", "BLOCKED",
        idem_key=f"retry:{iid}:1",
        result="task_id=T-seed;run_id=R-seed;branch=feature/x",
        task_id="T-seed", run_id="R-seed")
    return issue


class FakeStatusSource:
    """假工厂状态源：记录调用参数并返回预设视图（或抛预设异常）。"""

    def __init__(self, payload: dict | None = None,
                 exc: Exception | None = None) -> None:
        self.payload = payload if payload is not None else {
            "issues": [], "count": 0, "truncated": False, "note": None}
        self.exc = exc
        self.calls: list[dict] = []

    async def issue_status(self, **kw) -> dict:
        self.calls.append(kw)
        if self.exc is not None:
            raise self.exc
        return self.payload


def _mk_secretary(name: str) -> tuple[Secretary, TaskManager]:
    settings = _settings(name)
    tm = TaskManager(settings.tasks_db_path)
    sec = Secretary(
        tm, None, settings,
        model=ScriptedModel([AIMessage(content="ok")]))
    return sec, tm


# ---------- dashboard.issue_status：形状 / 过滤 / 上限 ----------

async def test_issue_status_blocked_recovering(store) -> None:
    """代表性场景：BLOCKED + 机器自动恢复中 → 完整脱敏恢复视图。"""
    issue = await _seed_blocked_recovering(store, gh=701)
    dash = _dash(store)
    out = await dash.issue_status(issue_id=issue["issue_id"])
    assert out["count"] == 1 and out["truncated"] is False
    assert out["note"] is None
    row = out["issues"][0]
    assert row["state"] == "BLOCKED" and row["state_label"] == "已阻塞"
    assert row["gh_issue_number"] == 701
    rec = row["recovery"]
    assert rec["state"] == "RECOVERING"
    assert rec["suggested_action"] == "machine-working"
    assert rec["budget"]["attempts_used"] == 1
    assert rec["budget"]["attempts_total"] == 3
    assert rec["budget"]["last_root_cause"] == "transient-network"
    assert [a["n"] for a in rec["attempts"]] == [1]
    assert rec["attempts"][0]["cause"] == "transient-network"
    assert rec["attempts"][0]["outcome"] == "in-flight"
    # 紧凑事件：白名单字段（数字/事件名/状态名/时间戳/泳道），无 result 原文
    kinds = {e["kind"] for e in row["events"]}
    assert {"recovery_attempt", "task_retry", "machine_transition"} <= kinds
    assert all(set(e) == {"event_id", "kind", "from_state", "to_state",
                          "ts", "lane"} for e in row["events"])
    lanes = {e["kind"]: e["lane"] for e in row["events"]}
    assert lanes["recovery_attempt"] == "recovery"
    assert lanes["machine_transition"] == "recovery"
    assert lanes["task_retry"] is None
    # 关联 run/task ID（#76：来自事件类型化列，非 result 白名单键解析）
    assert row["linked"]["task_ids"] == ["T-seed"]
    assert row["linked"]["run_ids"] == ["R-seed"]
    assert row["linked"]["pr_numbers"] == []


async def test_issue_status_filters_order_limit_and_not_found(store) -> None:
    """过滤叠加 / BLOCKED 排前 / limit 截断 / issue_id 优先与未找到提示。"""
    await _issue_in(store, "BLOCKED", gh=710)
    await _issue_in(store, "READY", gh=711)
    await _issue_in(store, "BLOCKED", gh=712)
    dash = _dash(store)
    # 无过滤：BLOCKED 在前（gh 升序），其余在后
    out = await dash.issue_status()
    assert [i["gh_issue_number"] for i in out["issues"]] == [710, 712, 711]
    # state 过滤（只看被阻塞的）
    out = await dash.issue_status(state="BLOCKED")
    assert [i["gh_issue_number"] for i in out["issues"]] == [710, 712]
    # repo 过滤
    out = await dash.issue_status(repo_id=REPO)
    assert out["count"] == 3
    out = await dash.issue_status(repo_id="other/repo")
    assert out["count"] == 0
    # gh 号精确过滤
    out = await dash.issue_status(gh_issue_number=711)
    assert out["count"] == 1
    assert out["issues"][0]["state"] == "READY"
    # limit 截断标记
    out = await dash.issue_status(limit=2)
    assert out["count"] == 2 and out["truncated"] is True
    # issue_id 精确查询优先（忽略其余过滤）；未找到 → note 提示
    out = await dash.issue_status(issue_id="ISS-nope", repo_id=REPO)
    assert out["count"] == 0
    assert out["note"] and "不存在" in out["note"]


async def test_issue_status_upstreams(store) -> None:
    """关联 issue：上游依赖行（gh 号 + 状态枚举/标签）；无依赖 → 空。"""
    a = await _issue_in(store, "BLOCKED", gh=720)
    b = await _issue_in(store, "READY", gh=721)
    await store.add_dependency(REPO, 720, 721)  # 720 依赖 721
    dash = _dash(store)
    out = await dash.issue_status(issue_id=a["issue_id"])
    assert out["issues"][0]["upstreams"] == [
        {"gh_issue_number": 721, "state": "READY", "state_label": "就绪"}]
    out = await dash.issue_status(issue_id=b["issue_id"])
    assert out["issues"][0]["upstreams"] == []


# ---------- 脱敏纪律（#46 验收 3：永不输出原始错误全文与凭据） ----------

async def test_issue_status_redaction(store) -> None:
    """原始错误文本与凭据只存在于事件 result 原文 → 视图永不泄露；
    表外根因降级 unknown，验证失败只取枚举前缀。"""
    issue = await _issue_in(store, "BLOCKED", gh=702)
    iid = issue["issue_id"]
    secret = "sk-SECRET123"
    await store.append_event(
        "task_failed", iid, "BLOCKED", "BLOCKED",
        idem_key=f"failed:{iid}:1",
        result="error=stream disconnected;token=sk-SECRET123")
    await store.machine_transition(
        iid, recovery_state="WAITING_HUMAN",
        recovery_fields={"attempts_used": 1, "attempts_total": 1,
                         "last_root_cause": "boom-secret-token"},
        reason_rule="verify-failed", idem_key=f"vf:{iid}:ev1")
    await store.append_event(
        "recovery_verify_failed", iid, "BLOCKED", "BLOCKED",
        idem_key=f"verify-failed:{iid}:ev1:{secret}",
        result=f"identity-rejected:head-mismatch;token={secret}")
    dash = _dash(store)
    out = await dash.issue_status(issue_id=iid)
    blob = json.dumps(out, ensure_ascii=False)
    assert secret not in blob
    assert "stream disconnected" not in blob
    assert "head-mismatch" not in blob
    assert "boom-secret-token" not in blob
    rec = out["issues"][0]["recovery"]
    assert rec["state"] == "WAITING_HUMAN"
    assert rec["suggested_action"] == "human-intervention"
    assert rec["budget"]["last_root_cause"] == "unknown"  # 表外根因降级
    assert rec["attempts"] == []  # 无 attempt（机器没尝试过，如实呈现）


# ---------- Secretary 接线（opt-in，对齐 set_factory_intake 模式） ----------

async def test_secretary_status_tool_opt_in() -> None:
    """未注入：工具不注册、提示词无状态段；注入后两者出现，工具透传视图。"""
    sec, tm = _mk_secretary("sec_status_optin")
    await tm.open()
    try:
        assert "factory_issue_status" not in {t.name for t in sec._build_tools()}
        assert "工厂阻塞/恢复状态" not in sec.system_prompt()
        src = FakeStatusSource({"issues": [{"issue_id": "ISS-x"}],
                                "count": 1, "truncated": False, "note": None})
        sec.set_factory_status(src)
        assert "factory_issue_status" in {t.name for t in sec._build_tools()}
        sp = sec.system_prompt()
        assert "factory_issue_status" in sp and "工厂阻塞/恢复状态" in sp
        assert "RECOVERING" in sp and "不得要求用户提供解除理由" in sp
        assert "不是运维工程师" in sp
        tools = {t.name: t for t in sec._build_tools()}
        out = json.loads(
            await tools["factory_issue_status"].ainvoke({"state": "BLOCKED"}))
        assert out == src.payload
        assert src.calls[-1]["state"] == "BLOCKED"
        # 无参调用同样可用（全参数可选）
        await tools["factory_issue_status"].ainvoke({})
        assert src.calls[-1]["issue_id"] is None
    finally:
        await tm.close()


async def test_secretary_status_tool_never_raises() -> None:
    """状态源异常 → JSON 错误体（_jerr 模式），永不向 LLM 抛异常。"""
    sec, tm = _mk_secretary("sec_status_err")
    await tm.open()
    try:
        sec.set_factory_status(FakeStatusSource(exc=RuntimeError("db down")))
        tools = {t.name: t for t in sec._build_tools()}
        out = json.loads(await tools["factory_issue_status"].ainvoke({}))
        assert "error" in out and "db down" in out["error"]
    finally:
        await tm.close()


# ---------- 对话级代表性场景 + create_app 默认接线 ----------

def test_chat_answers_blocked_recovery_status() -> None:
    """对话级：用户问阻塞状态 → 假模型调 factory_issue_status →
    按视图枚举词回复（机器自动恢复中，无强制人工输入）。"""
    release = threading.Event()
    release.set()
    settings = _settings("sec_status_chat")
    payload = {
        "issues": [{
            "issue_id": "ISS-701", "repo_id": REPO, "gh_issue_number": 701,
            "state": "BLOCKED", "state_label": "已阻塞",
            "recovery": {"state": "RECOVERING", "suggested_action":
                         "machine-working",
                         "budget": {"attempts_used": 1,
                                    "attempts_total": 3,
                                    "last_root_cause": "transient-network"},
                         "attempts": [{"n": 1, "outcome": "in-flight"}]},
            "upstreams": [], "events": [], "linked": {},
        }],
        "count": 1, "truncated": False, "note": None}
    src = FakeStatusSource(payload)
    model = ScriptedModel([
        AIMessage(content="", tool_calls=[
            {"name": "factory_issue_status",
             "args": {"state": "BLOCKED"}, "id": "st1"},
        ]),
        AIMessage(content="issue #701 已阻塞：机器正在自动恢复（RECOVERING），"
                          "已尝试 1/3 次，根因 transient-network，无需你操作。"),
    ])
    captured: list[Secretary] = []

    def factory(tm, dispatcher, st):
        sec = Secretary(tm, dispatcher, st, model=model)
        captured.append(sec)
        return sec

    with TestClient(create_app(
            settings, engines={"jarvis": HoldEngine(release, key="jarvis")},
            secretary_factory=factory)) as c:
        captured[0].set_factory_status(src)  # 注入假状态源（重建 agent）
        r = c.post("/api/chat",
                   json={"message": "工厂里哪些任务被阻塞了？恢复到什么程度了？"},
                   headers=_headers())
        assert r.status_code == 200, r.text
        body = r.json()
        assert "RECOVERING" in body["reply"]
        assert body["task_ids"] == []  # 状态查询不产生新任务
        assert src.calls and src.calls[0].get("state") == "BLOCKED"


def test_main_wires_dashboard_to_secretary() -> None:
    """create_app 默认接线：秘书工厂状态源 = FactoryDashboard（只读）。"""
    release = threading.Event()
    release.set()
    settings = _settings("sec_status_wire")
    with TestClient(create_app(
            settings,
            engines={"jarvis": HoldEngine(release, key="jarvis")})) as c:
        sec = c.app.state.secretary
        assert sec._factory_status is c.app.state.factory_dashboard
        assert "factory_issue_status" in {t.name for t in sec._build_tools()}
        assert "工厂阻塞/恢复状态" in sec.system_prompt()
