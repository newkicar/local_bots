"""#71 验收：三档自治（full / ai-first / human）+ 每仓库并行度 + 自主处置闭环。

覆盖（issue #71 共识 1-8 与验收 8 条）：
- store：autonomy 配置（默认档=full、热生效、非法校验、None 回落）、
  machine_cancel 受控通道（BLOCKED→CANCELLED 幂等）、list_repo_audit；
- github：close_issue argv（reason / comment）；
- autonomy：audit 逐条留存、close_gh_issue 去重防重、report_delivery
  五要素、terminate_issue 状态感知通道（BLOCKED / 非终态 / 已终止幂等）；
- triage：结构化工单契约 + 严格 JSON 解析（失败=低置信）+ EngineTriage
  超时 / 失败 fail-closed；
- recovery：五处 fail-closed 决策点三档分流（full 终止、ai-first 高置信
  自动处置 / 低置信升级、human 现状）、全托管候选纳入 WAITING_HUMAN、
  网关窗口耗尽不升级人工；
- scheduler：每仓库容量门（max_parallel 热生效）、inflight_count 仓库
  过滤、重启核对 fatal / 预算耗尽 full 档终止；
- HTTP：/api/factory/repo/autonomy 读写 + /api/factory/audit。

纪律：不碰真实 github.com（网关经假 runner 注入）；自建 tests/tmp_workspace
目录（禁 tmp_path / tempfile.mkdtemp）。
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.factory import autonomy as aut
from app.factory.autonomy import (
    AUTONOMY_AUDIT_KIND,
    DELIVERY_REPORT_KIND,
)
from app.factory.github import GhError, GhResult, GitHubGateway
from app.factory.recovery import RecoveryOrchestrator
from app.factory.scheduler import FactoryScheduler
from app.factory.store import (
    AUTONOMY_TIERS,
    DEFAULT_AUTONOMY_TIER,
    FactoryStore,
    IllegalTransition,
)
from app.factory.triage import (
    TRIAGE_CONFIDENCE,
    EngineTriage,
    TriageUnavailable,
    build_instruction,
    parse_verdict,
)
from app.factory.worktrees import WorktreeManager
from app.main import create_app
from app.settings import Settings
from app.task_manager import TaskManager
from tests.factory_seam import make_submission
from tests.fakes import FakeEngine

BASE = Path(__file__).resolve().parent / "tmp_workspace" / "factory_autonomy"
REPO = "newkicar/factory-autonomy-test"
REPO_B = "newkicar/factory-autonomy-b"
CLONE = "D:/clone"
WTS = "D:/wt"


# ============================================================
# 注入缝：假 gh runner / 假任务管理器 / 假分诊 / 探针与报告器
# ============================================================

class GhRunner:
    """假 gh 子进程：记录 argv；issue 读取 / close 可编排失败。"""

    def __init__(self, *, issue_state: str = "open",
                 read_fail: bool = False,
                 close_fail: bool = False) -> None:
        self.calls: list[tuple] = []
        self.issue_state = issue_state
        self.read_fail = read_fail
        self.close_fail = close_fail

    async def run(self, args: list[str], *,
                  timeout: float = 60.0) -> GhResult:
        a = tuple(args)
        self.calls.append(a)
        if a[0] == "--version":
            return GhResult(True, 0, "gh version 2.60.0\n", "")
        if a[0] == "auth" and a[1] == "status":
            return GhResult(True, 0, "ok\n", "")
        if a[0] == "api" and re.search(r"issues/\d+$", a[1]):
            if self.read_fail:
                return GhResult(False, 1, "", "gh: API error (simulated)")
            num = int(a[1].rsplit("/", 1)[1])
            return GhResult(
                True, 0,
                json.dumps({"number": num, "state": self.issue_state}), "")
        if a[0] == "issue" and a[1] == "close":
            if self.close_fail:
                return GhResult(False, 1, "", "gh: close failed (simulated)")
            return GhResult(True, 0, "", "")
        return GhResult(True, 0, "{}", "")


class FakeTriageTM:
    """EngineTriage 视角的 TaskManager 替身：状态 / 结果可编排。

    #87：任务创建改走提交接缝——替身补齐接缝契约面（create_task 回传
    workspace/engine；transition_task / set_task_workspace 记录不生效）。
    """

    def __init__(self, *, status: str = "completed",
                 result: str | None = None,
                 create_fail: bool = False) -> None:
        self.calls: list[dict] = []
        self.transitions: list[dict] = []
        self.workspace_updates: list[tuple] = []
        self.status = status
        self.result = result
        self.create_fail = create_fail

    async def create_task(self, **kw) -> dict:
        self.calls.append(kw)
        if self.create_fail:
            raise RuntimeError("create boom")
        return {"task_id": "Ttriage0000001",
                "workspace": kw.get("workspace"),
                "engine": kw.get("engine")}

    async def transition_task(self, task_id: str, to: str,
                              **kw) -> bool:
        self.transitions.append({"task_id": task_id, "to": to, **kw})
        return True

    async def set_task_workspace(self, task_id: str, workspace: str) -> None:
        self.workspace_updates.append((task_id, workspace))

    async def get_task(self, task_id: str) -> dict:
        return {"task_id": task_id, "status": self.status,
                "result": self.result, "engine": "codex"}


class FakeTriage:
    """RecoveryOrchestrator 视角的分诊客户端替身。"""

    def __init__(self, verdict=None) -> None:
        self.verdict = verdict
        self.calls: list[dict] = []

    async def classify(self, **kw):
        self.calls.append(kw)
        return self.verdict


class FakeProbe:
    def __init__(self, up: bool = True) -> None:
        self.up = up

    async def check(self, max_age_s: float | None = None) -> dict:
        return {"up": self.up}


class FakeReporter:
    def __init__(self) -> None:
        self.reported: list[str] = []

    async def report_issue(self, issue_id: str) -> bool:
        self.reported.append(issue_id)
        return True


def _verdict(root_cause="transient-network", confidence=0.9,
             action="retry", reason="AI 判为瞬时网络"):
    from app.factory.triage import TriageVerdict
    return TriageVerdict(root_cause=root_cause, confidence=confidence,
                         action=action, reason=reason)


# ============================================================
# 夹具
# ============================================================

@pytest.fixture
async def store():
    d = BASE / "store" / uuid.uuid4().hex[:12]
    os.makedirs(d, exist_ok=True)
    s = FactoryStore(d / "factory.db")
    await s.init()
    yield s
    await s.close()


@pytest.fixture
async def orch_env():
    """恢复编排环境：store + TaskManager + 调度器 + 假网关/探针/报告器/分诊。"""
    d = BASE / "orch" / uuid.uuid4().hex[:12]
    os.makedirs(d, exist_ok=True)
    s = FactoryStore(d / "factory.db")
    await s.init()
    t = TaskManager(d / "tasks.db")
    await t.open()
    gh = GhRunner()
    gw = GitHubGateway(runner=gh)
    probe = FakeProbe()
    reporter = FakeReporter()
    triage = FakeTriage()
    sched = FactoryScheduler(s, gw, WorktreeManager(s, GhRunner()), t,
                             git_runner=GhRunner(),
                             submission=make_submission(t))
    orch = RecoveryOrchestrator(
        s, sched, gateway_probe=probe, attempts_total=3, concurrency_cap=2,
        cooldown_s=0, gateway_window_s=0, reporter=reporter,
        gateway=gw, triage=triage)
    yield type("Env", (), {
        "store": s, "tm": t, "gh": gh, "gw": gw, "probe": probe,
        "reporter": reporter, "triage": triage, "sched": sched, "orch": orch,
    })
    await t.close()
    await s.close()


async def _repo(s: FactoryStore, repo: str = REPO, *,
                tier: str | None = None, parallel: int | None = None) -> None:
    await s.upsert_project(repo_id=repo, name="autonomy-test",
                           default_branch="master", local_clone_path=CLONE,
                           worktree_root=WTS, base_ref="master")
    await s.set_feature_flags(repo, enabled=True, issue_discovery=False)
    if tier is not None or parallel is not None:
        await s.set_autonomy_config(repo, tier=tier, max_parallel=parallel)


async def _blocked_issue(s: FactoryStore, gh: int, *,
                         repo: str = REPO) -> str:
    req = await s.create_request(repo, "batch", spec_ref="spec.md",
                                 idem_key=f"req:{gh}")
    issue = await s.register_issue(repo, req["request_id"], gh,
                                   idem_key=f"issue:{gh}")
    iid = issue["issue_id"]
    await s.transition_issue(iid, "READY", idem_key=f"ready:{gh}")
    await s.transition_issue(iid, "BLOCKED", idem_key=f"blocked:{gh}")
    return iid


async def _ready_issue(s: FactoryStore, gh: int, *,
                       repo: str = REPO) -> str:
    """注册并推进到 READY（容量门测试用：可再迁移，BLOCKED 无出边）。"""
    req = await s.create_request(repo, "batch", spec_ref="spec.md",
                                 idem_key=f"req:{gh}")
    issue = await s.register_issue(repo, req["request_id"], gh,
                                   idem_key=f"issue:{gh}")
    iid = issue["issue_id"]
    await s.transition_issue(iid, "READY", idem_key=f"ready:{gh}")
    return iid


async def _fail_entry(s: FactoryStore, iid: str, gh: int, *,
                      kind: str = "worktree_failed",
                      result: str = "stream disconnected") -> int:
    await s.append_event(kind, iid, "DEVELOPING", "BLOCKED",
                         idem_key=f"entry:{gh}", result=result)
    events = await s.events(kind, iid)
    return events[-1]["event_id"]


# ============================================================
# store：自治配置
# ============================================================

async def test_autonomy_config_default_is_full(store):
    await _repo(store)
    cfg = await store.get_autonomy_config(REPO)
    assert cfg["tier"] == DEFAULT_AUTONOMY_TIER == "full"
    assert cfg["tier_explicit"] is False
    assert cfg["max_parallel"] is None


async def test_autonomy_config_roundtrip_and_hot(store):
    await _repo(store)
    await store.set_autonomy_config(REPO, tier="ai-first", max_parallel=3)
    cfg = await store.get_autonomy_config(REPO)
    assert cfg["tier"] == "ai-first"
    assert cfg["tier_explicit"] is True
    assert cfg["max_parallel"] == 3
    # 其余 feature_flags 键保留
    flags = (await store.get_project(REPO))["feature_flags"]
    assert flags.get("enabled") is True


async def test_autonomy_config_invalid_tier_rejected(store):
    await _repo(store)
    with pytest.raises(ValueError):
        await store.set_autonomy_config(REPO, tier="yolo")


@pytest.mark.parametrize("bad", [True, False, 1.5, "2", 0, 17])
async def test_autonomy_config_invalid_parallel_rejected(store, bad):
    await _repo(store)
    exc = TypeError if isinstance(bad, (bool, float, str)) else ValueError
    with pytest.raises(exc):
        await store.set_autonomy_config(REPO, max_parallel=bad)


async def test_autonomy_config_none_removes_key(store):
    await _repo(store)
    await store.set_autonomy_config(REPO, tier="human", max_parallel=5)
    await store.set_autonomy_config(REPO, tier=None, max_parallel=None)
    cfg = await store.get_autonomy_config(REPO)
    assert cfg["tier"] == "full"  # 回落全局默认档
    assert cfg["max_parallel"] is None


@pytest.mark.parametrize("fn", ["get_autonomy_config", "set_autonomy_config"])
async def test_autonomy_config_unregistered_raises(store, fn):
    with pytest.raises(KeyError):
        if fn == "get_autonomy_config":
            await getattr(store, fn)("nobody/repo")
        else:
            await getattr(store, fn)("nobody/repo", tier="human")


def test_autonomy_tiers_are_exactly_three():
    assert AUTONOMY_TIERS == ("full", "ai-first", "human")


# ============================================================
# store：machine_cancel 受控通道 + list_repo_audit
# ============================================================

async def test_machine_cancel_blocked_to_cancelled(store):
    await _repo(store)
    iid = await _blocked_issue(store, 1)
    out = await store.machine_cancel(
        iid, reason_rule="autonomy-terminate", idem_key="autonomy-terminate:i")
    assert out["state"] == "CANCELLED"
    assert out["recovery_state"] is None
    evs = await store.events("machine_cancel", iid)
    assert len(evs) == 1
    assert "rule=autonomy-terminate" in evs[0]["result"]


async def test_machine_cancel_idempotent_no_double_event(store):
    await _repo(store)
    iid = await _blocked_issue(store, 2)
    await store.machine_cancel(
        iid, reason_rule="autonomy-terminate", idem_key="k")
    out = await store.machine_cancel(
        iid, reason_rule="autonomy-terminate", idem_key="k")
    assert out["state"] == "CANCELLED"
    assert len(await store.events("machine_cancel", iid)) == 1


async def test_machine_cancel_rejects_non_blocked(store):
    await _repo(store)
    # READY 非终态（且非 BLOCKED）→ machine_cancel CAS 守卫拒绝
    req = await store.create_request(REPO, "batch", spec_ref="s.md",
                                     idem_key="req:3")
    issue = await store.register_issue(REPO, req["request_id"], 3,
                                       idem_key="issue:3")
    iid = issue["issue_id"]
    await store.transition_issue(iid, "READY", idem_key="ready:3")
    with pytest.raises(IllegalTransition):
        await store.machine_cancel(
            iid, reason_rule="autonomy-terminate", idem_key="k")
    assert (await store.get_issue(iid))["state"] == "READY"


async def test_machine_cancel_unknown_rule_raises(store):
    await _repo(store)
    iid = await _blocked_issue(store, 4)
    with pytest.raises(ValueError):
        await store.machine_cancel(iid, reason_rule="nope")


async def test_list_repo_audit_scopes_repo_events(store):
    await _repo(store)
    await _repo(store, REPO_B)
    iid = await _blocked_issue(store, 5)
    await store.append_event(aut.AUTONOMY_AUDIT_KIND, iid, "BLOCKED",
                             "terminate", result="reason=test")
    await store.append_event(aut.AUTONOMY_AUDIT_KIND, REPO, "READY",
                             "repo-registered", result="ok")
    rows = await store.list_repo_audit(REPO)
    kinds = {r["kind"] for r in rows}
    assert AUTONOMY_AUDIT_KIND in kinds
    assert all(r["object_id"] in (iid, REPO) for r in rows)
    # 其他仓库的事件不混入
    iid_b = await _blocked_issue(store, 6, repo=REPO_B)
    await store.append_event(aut.AUTONOMY_AUDIT_KIND, iid_b, "BLOCKED",
                             "terminate", result="other")
    rows_a = await store.list_repo_audit(REPO)
    assert all(r["object_id"] != iid_b for r in rows_a)
    # kinds 过滤
    rows_filtered = await store.list_repo_audit(REPO, kinds=[DELIVERY_REPORT_KIND])
    assert all(r["kind"] == DELIVERY_REPORT_KIND for r in rows_filtered)


# ============================================================
# github：close_issue
# ============================================================

async def test_close_issue_argv_and_reason():
    runner = GhRunner()
    gw = GitHubGateway(runner=runner)
    await gw.close_issue(REPO, 9, comment="[factory-autonomy] test",
                         reason="not_planned")
    close_calls = [c for c in runner.calls if c[0] == "issue" and c[1] == "close"]
    assert len(close_calls) == 1
    args = close_calls[0]
    assert f"{REPO}#9" in args
    assert "--reason" in args and "not_planned" in args
    assert "--comment" in args


async def test_close_issue_failure_raises():
    runner = GhRunner(close_fail=True)
    gw = GitHubGateway(runner=runner)
    with pytest.raises(GhError):
        await gw.close_issue(REPO, 9)


# ============================================================
# autonomy：audit / close_gh_issue / report_delivery / terminate_issue
# ============================================================

async def test_audit_appends_events_verbatim(store):
    await _repo(store)
    iid = await _blocked_issue(store, 7)
    await aut.audit(store, iid, "BLOCKED", "triage", "cause=unknown")
    await aut.audit(store, iid, "BLOCKED", "triage", "cause=unknown")
    rows = await store.events(AUTONOMY_AUDIT_KIND, iid)
    assert len(rows) == 2  # 逐条不去重（审计要全量）
    assert rows[-1]["to_state"] == "triage"
    assert rows[-1]["result"] == "cause=unknown"


async def test_close_gh_issue_dedup_and_fallbacks(store):
    await _repo(store)
    iid = await _blocked_issue(store, 8)
    issue = {"issue_id": iid, "repo_id": REPO, "gh_issue_number": 8,
             "state": "BLOCKED"}
    # 远端已关闭 → already-closed，不再调 close
    gw_closed = GitHubGateway(runner=GhRunner(issue_state="closed"))
    assert await aut.close_gh_issue(store, gw_closed, issue,
                                    reason_text="r") == "already-closed"
    # 远端 open → closed
    gw_open = GitHubGateway(runner=GhRunner(issue_state="open"))
    assert await aut.close_gh_issue(store, gw_open, issue,
                                    reason_text="r") == "closed"
    # 无编号 / 无网关 / 读取失败 / 关闭失败 → fail-soft 标记
    no_num = {"issue_id": iid, "repo_id": REPO, "gh_issue_number": None,
              "state": "BLOCKED"}
    assert await aut.close_gh_issue(store, gw_open, no_num,
                                    reason_text="r") == "no-number"
    assert await aut.close_gh_issue(store, None, issue,
                                    reason_text="r") == "no-gateway"
    gw_fail_read = GitHubGateway(runner=GhRunner(read_fail=True))
    assert await aut.close_gh_issue(store, gw_fail_read, issue,
                                    reason_text="r") == "read-failed"
    gw_fail_close = GitHubGateway(runner=GhRunner(close_fail=True))
    assert await aut.close_gh_issue(store, gw_fail_close, issue,
                                    reason_text="r") == "close-failed"


async def test_report_delivery_five_elements(store):
    await _repo(store)
    iid = await _blocked_issue(store, 9)
    issue = {"issue_id": iid, "repo_id": REPO, "gh_issue_number": 9,
             "state": "BLOCKED", "pr_number": 12, "pr_url": "http://x/pr/12"}
    await aut.report_delivery(store, issue, status="terminated",
                              tests="952 passed", leftover="CI 红")
    rows = await store.events(DELIVERY_REPORT_KIND, iid)
    assert len(rows) == 1
    payload = json.loads(rows[0]["result"])
    assert payload["issue"]["issue_id"] == iid
    assert payload["pr"]["number"] == 12
    assert payload["status"] == "terminated"
    assert payload["tests"] == "952 passed"
    assert payload["leftover"] == "CI 红"


async def test_terminate_issue_blocked_path(store):
    await _repo(store)
    iid = await _blocked_issue(store, 10)
    runner = GhRunner(issue_state="open")
    gw = GitHubGateway(runner=runner)
    issue = await store.get_issue(iid)
    out = await aut.terminate_issue(store, gw, issue,
                                    reason="retry-exhausted",
                                    detail="cause=code")
    assert out["terminated"] is True
    assert out["close"] == "closed"
    row = await store.get_issue(iid)
    assert row["state"] == "CANCELLED"
    assert row["recovery_state"] is None  # 台账清空
    assert any(c[0] == "issue" and c[1] == "close" for c in runner.calls)
    # 幂等：重复终止不重复写 machine_cancel / 不报错
    out2 = await aut.terminate_issue(store, gw, await store.get_issue(iid),
                                     reason="retry-exhausted")
    assert out2["terminated"] is True
    assert len(await store.events("machine_cancel", iid)) == 1


async def test_terminate_issue_nonterminal_path(store):
    await _repo(store)
    req = await store.create_request(REPO, "batch", spec_ref="s.md",
                                     idem_key="req:11")
    issue = await store.register_issue(REPO, req["request_id"], 11,
                                       idem_key="issue:11")
    iid = issue["issue_id"]
    await store.transition_issue(iid, "READY", idem_key="ready:11")
    gw = GitHubGateway(runner=GhRunner(issue_state="open"))
    out = await aut.terminate_issue(store, gw, await store.get_issue(iid),
                                    reason="ai-triage:test")
    assert out["from_state"] == "READY"
    assert (await store.get_issue(iid))["state"] == "CANCELLED"


async def test_terminate_issue_terminal_state_no_migrate(store):
    await _repo(store)
    req = await store.create_request(REPO, "batch", spec_ref="s.md",
                                     idem_key="req:12")
    issue = await store.register_issue(REPO, req["request_id"], 12,
                                       idem_key="issue:12")
    iid = issue["issue_id"]
    for state in ("READY", "BLOCKED"):
        await store.transition_issue(iid, state, idem_key=f"{state}:12")
    gw = GitHubGateway(runner=GhRunner(issue_state="open"))
    out = await aut.terminate_issue(store, gw, await store.get_issue(iid),
                                    reason="x")
    assert out["terminated"] is True  # BLOCKED 走 machine_cancel → CANCELLED
    assert (await store.get_issue(iid))["state"] == "CANCELLED"


# ============================================================
# triage：结构化工单 + 严格解析 + EngineTriage fail-closed
# ============================================================

def test_build_instruction_contract():
    text = build_instruction(
        repo_id=REPO, gh_issue_number=42, entry_kind="task_failed",
        cause="unknown", error_text="stream disconnected")
    assert REPO in text
    assert "#42" in text
    assert "unknown" in text
    assert "JSON" in text
    assert "只读" in text
    assert "confidence" in text and "0.0" in text


def test_parse_verdict_valid_and_fenced():
    v = parse_verdict(json.dumps(
        {"root_cause": "transient-network", "confidence": 0.8,
         "action": "retry", "reason": "瞬时"}))
    assert v is not None
    assert v.root_cause == "transient-network"
    assert v.confidence == 0.8
    assert v.action == "retry"
    fenced = parse_verdict("前置说明\n```json\n" + json.dumps(
        {"root_cause": "unknown", "confidence": 0.2,
         "action": "escalate", "reason": "x"}) + "\n```\n后缀")
    assert fenced is not None and fenced.action == "escalate"


@pytest.mark.parametrize("text", [
    None, "", "   ", "不是 JSON", "{}", "[]",
    json.dumps({"root_cause": "", "confidence": 0.9,
                "action": "retry", "reason": "r"}),
    json.dumps({"root_cause": "x", "confidence": True,
                "action": "retry", "reason": "r"}),
    json.dumps({"root_cause": "x", "confidence": 1.5,
                "action": "retry", "reason": "r"}),
    json.dumps({"root_cause": "x", "confidence": 0.9,
                "action": "delete", "reason": "r"}),
    json.dumps({"root_cause": "x", "confidence": 0.9,
                "action": "retry"}),
])
def test_parse_verdict_invalid_is_none(text):
    assert parse_verdict(text) is None


async def test_engine_triage_reads_task_result():
    tm = FakeTriageTM(status="completed", result=json.dumps(
        {"root_cause": "transient-network", "confidence": 0.9,
         "action": "retry", "reason": "瞬时"}))
    tri = EngineTriage(tm, submission=make_submission(tm), engine="codex", timeout_s=5, poll_s=0.05)
    v = await tri.classify(repo_id=REPO, gh_issue_number=1,
                           entry_kind="task_failed", cause="unknown",
                           error_text="x", workspace=WTS)
    assert v is not None and v.action == "retry"
    # 只读工单纪律：writes_authorized=False + 任务级 workspace
    call = tm.calls[0]
    assert call["writes_authorized"] is False
    assert call["workspace"] == WTS
    assert "JSON" in call["instruction"]


async def test_engine_triage_parse_failure_is_low_confidence():
    """#99 对照：AI 有产出但解析失败 → 仍低置信 None（既有标记语义不变）。"""
    tm = FakeTriageTM(status="completed", result="非 JSON 输出")
    tri = EngineTriage(tm, submission=make_submission(tm), engine="codex", timeout_s=5, poll_s=0.05)
    assert await tri.classify(repo_id=REPO, gh_issue_number=2,
                              entry_kind="task_failed", cause="unknown",
                              error_text=None) is None


@pytest.mark.parametrize("tm_kwargs,token", [
    ({"status": "failed"}, "task-not-success: failed"),
    ({"status": "cancelled"}, "task-not-success: cancelled"),
    ({"create_fail": True}, "task-create-failed"),
])
async def test_engine_triage_infrastructure_failures_raise_unavailable(
        tm_kwargs, token):
    """#99：任务创建失败 / 任务非成功终态 → TriageUnavailable（与解析失败
    低置信显式区分；调用方 recovery 审计标记 triage-unavailable）。"""
    tm = FakeTriageTM(**tm_kwargs)
    tri = EngineTriage(tm, submission=make_submission(tm), engine="codex", timeout_s=5, poll_s=0.05)
    with pytest.raises(TriageUnavailable, match=re.escape(token)):
        await tri.classify(repo_id=REPO, gh_issue_number=2,
                           entry_kind="task_failed", cause="unknown",
                           error_text=None)


async def test_engine_triage_timeout_raises_unavailable():
    """#99：有界等待超时 → TriageUnavailable（task-not-success: timeout；
    任务留待自然结束的既有语义不变）。"""
    tm = FakeTriageTM(status="queued")
    tri = EngineTriage(tm, submission=make_submission(tm), engine="codex", timeout_s=0.2, poll_s=0.05)
    with pytest.raises(TriageUnavailable, match=re.escape("timeout")):
        await tri.classify(repo_id=REPO, gh_issue_number=3,
                           entry_kind="task_failed", cause="unknown",
                           error_text=None)


# ============================================================
# recovery：三档分流（full 终止 / ai-first 分诊 / human 现状）
# ============================================================

async def test_full_tier_fatal_terminates_no_waiting_human(orch_env):
    env = orch_env
    await _repo(env.store, tier="full")
    iid = await _blocked_issue(env.store, 21)
    await _fail_entry(env.store, iid, 21, kind="pr_identity_rejected",
                      result="identity mismatch")
    results = await env.orch.run_cycle()
    assert len(results) == 1
    assert results[0]["action"] == "terminated"
    row = await env.store.get_issue(iid)
    assert row["state"] == "CANCELLED"
    assert row["recovery_state"] is None  # 绝不落 WAITING_HUMAN
    assert not env.reporter.reported  # 不走人工升级报告
    assert any(c[0] == "issue" and c[1] == "close" for c in env.gh.calls)


async def test_full_tier_gateway_window_continues(orch_env):
    env = orch_env
    env.probe.up = False  # 网关全断 → transient-gateway
    await _repo(env.store, tier="full")
    iid = await _blocked_issue(env.store, 22)
    await _fail_entry(env.store, iid, 22, kind="worktree_failed")
    results = await env.orch.run_cycle()
    assert results[0]["action"] == "waiting"
    assert results[0]["reason"] == "gateway-window-continued"
    row = await env.store.get_issue(iid)
    assert row["state"] == "BLOCKED"  # 基础设施等待不升级不终止
    assert row["recovery_state"] is None


async def test_full_tier_waiting_human_cleared(orch_env):
    env = orch_env
    await _repo(env.store, tier="full")
    iid = await _blocked_issue(env.store, 23)
    await env.store.machine_transition(
        iid, recovery_state="WAITING_HUMAN",
        recovery_fields={"last_root_cause": "unknown"},
        reason_rule="root-cause-fatal", idem_key=f"wh:{iid}")
    results = await env.orch.run_cycle()
    assert results[0]["action"] == "terminated"
    assert (await env.store.get_issue(iid))["state"] == "CANCELLED"


async def test_ai_first_high_confidence_retry_recovers(orch_env):
    env = orch_env
    await _repo(env.store, tier="ai-first")
    iid = await _blocked_issue(env.store, 24)
    await _fail_entry(env.store, iid, 24, kind="pr_identity_rejected",
                      result="identity mismatch")
    env.triage.verdict = _verdict(root_cause="transient-network",
                                  confidence=0.95, action="retry")
    results = await env.orch.run_cycle()
    assert results[0]["action"] == "recovering"
    assert results[0]["cause"] == "transient-network"  # AI 改判非致命根因
    row = await env.store.get_issue(iid)
    assert row["recovery_state"] == "RECOVERING"
    assert env.triage.calls  # 分诊被调用且入审计
    audit = await env.store.events(AUTONOMY_AUDIT_KIND, iid)
    assert any(e["to_state"] == "triage" for e in audit)


async def test_ai_first_low_confidence_escalates(orch_env):
    env = orch_env
    await _repo(env.store, tier="ai-first")
    iid = await _blocked_issue(env.store, 25)
    await _fail_entry(env.store, iid, 25, kind="pr_identity_rejected",
                      result="identity mismatch")
    env.triage.verdict = _verdict(confidence=0.4, action="retry")
    results = await env.orch.run_cycle()
    assert results[0]["action"] == "escalated"
    assert results[0]["reason"] == "root-cause-fatal"
    assert (await env.store.get_issue(iid))["recovery_state"] == "WAITING_HUMAN"


async def test_ai_first_unparseable_is_low_confidence(orch_env):
    env = orch_env
    await _repo(env.store, tier="ai-first")
    iid = await _blocked_issue(env.store, 26)
    await _fail_entry(env.store, iid, 26, kind="pr_identity_rejected",
                      result="identity mismatch")
    env.triage.verdict = None  # 解析失败 → 低置信
    results = await env.orch.run_cycle()
    assert results[0]["action"] == "escalated"
    assert (await env.store.get_issue(iid))["recovery_state"] == "WAITING_HUMAN"


# ---------- #99 分诊降级可见性：triage-unavailable 与低置信审计可区分 ----------

def _no_triage_orch(env) -> RecoveryOrchestrator:
    """同环境但不注入分诊客户端的编排器（未接入场景）。"""
    return RecoveryOrchestrator(
        env.store, env.sched, gateway_probe=env.probe,
        attempts_total=3, concurrency_cap=2, cooldown_s=0,
        gateway_window_s=0, reporter=env.reporter, gateway=env.gw)


async def test_ai_first_triage_not_connected_audits_unavailable(orch_env):
    """#99：分诊客户端未接入 → 审计显式标记 triage-unavailable（不再无痕），
    处置行为不变（升级人工，fail-closed）。"""
    env = orch_env
    await _repo(env.store, tier="ai-first")
    iid = await _blocked_issue(env.store, 41)
    await _fail_entry(env.store, iid, 41, kind="pr_identity_rejected",
                      result="identity mismatch")
    results = await _no_triage_orch(env).run_cycle()
    assert results[0]["action"] == "escalated"
    assert (await env.store.get_issue(iid))["recovery_state"] == "WAITING_HUMAN"
    assert not env.triage.calls  # 未接入即未调用分诊
    audit = await env.store.events(AUTONOMY_AUDIT_KIND, iid)
    assert len(audit) == 1
    assert audit[0]["to_state"] == "triage-unavailable"
    assert "client-not-connected" in (audit[0]["result"] or "")


async def test_ai_first_triage_unavailable_audits_and_escalates(orch_env):
    """#99：引擎任务创建失败（TriageUnavailable）→ 审计显式标记
    triage-unavailable + 失败原因，处置行为不变（升级人工）。"""
    env = orch_env
    await _repo(env.store, tier="ai-first")
    iid = await _blocked_issue(env.store, 42)
    await _fail_entry(env.store, iid, 42, kind="pr_identity_rejected",
                      result="identity mismatch")

    class BrokenTriage:
        async def classify(self, **kw):
            raise TriageUnavailable("task-create-failed: engine unavailable")

    orch = RecoveryOrchestrator(
        env.store, env.sched, gateway_probe=env.probe,
        attempts_total=3, concurrency_cap=2, cooldown_s=0,
        gateway_window_s=0, reporter=env.reporter, gateway=env.gw,
        triage=BrokenTriage())
    results = await orch.run_cycle()
    assert results[0]["action"] == "escalated"
    assert (await env.store.get_issue(iid))["recovery_state"] == "WAITING_HUMAN"
    audit = await env.store.events(AUTONOMY_AUDIT_KIND, iid)
    assert len(audit) == 1
    assert audit[0]["to_state"] == "triage-unavailable"
    assert "task-create-failed" in (audit[0]["result"] or "")


async def test_triage_unavailable_and_low_confidence_audits_distinguishable(
        orch_env):
    """#99 验收第 4 条：triage-unavailable 与低置信在 autonomy_audit 事件中
    可区分——同一轮恢复两个失败现场：其一任务创建失败（不可用），其一 AI
    有产出但解析失败（低置信）；两类事件 to_state 与 result 标记互不混淆，
    处置均升级人工（行为不变）。"""
    env = orch_env
    await _repo(env.store, tier="ai-first")
    iid_a = await _blocked_issue(env.store, 43)
    await _fail_entry(env.store, iid_a, 43, kind="pr_identity_rejected",
                      result="identity mismatch")
    iid_b = await _blocked_issue(env.store, 44)
    await _fail_entry(env.store, iid_b, 44, kind="pr_identity_rejected",
                      result="identity mismatch")

    class FirstBrokenTriage:
        """首次分诊任务创建失败；后续 AI 有产出但解析失败（None=低置信）。"""

        def __init__(self) -> None:
            self.calls = 0

        async def classify(self, **kw):
            self.calls += 1
            if self.calls > 1:
                return  # AI 有产出但解析失败 → 低置信（None 语义）
            raise TriageUnavailable("task-create-failed: boom")

    orch = RecoveryOrchestrator(
        env.store, env.sched, gateway_probe=env.probe,
        attempts_total=3, concurrency_cap=2, cooldown_s=0,
        gateway_window_s=0, reporter=env.reporter, gateway=env.gw,
        triage=FirstBrokenTriage())
    results = await orch.run_cycle()
    assert [r["action"] for r in results] == ["escalated", "escalated"]
    ev_a = await env.store.events(AUTONOMY_AUDIT_KIND, iid_a)
    ev_b = await env.store.events(AUTONOMY_AUDIT_KIND, iid_b)
    assert len(ev_a) == 1 and len(ev_b) == 1
    # 两类标记各占其一（不依赖候选扫描顺序）
    assert {ev_a[0]["to_state"], ev_b[0]["to_state"]} == {
        "triage-unavailable", "triage"}
    un = ev_a[0] if ev_a[0]["to_state"] == "triage-unavailable" else ev_b[0]
    low = ev_b[0] if un is ev_a[0] else ev_a[0]
    assert "task-create-failed" in (un["result"] or "")
    assert low["to_state"] == "triage"
    assert "unparsed(low-confidence)" in (low["result"] or "")
    # 处置不变：两 issue 均升级人工
    for iid in (iid_a, iid_b):
        row = await env.store.get_issue(iid)
        assert row["recovery_state"] == "WAITING_HUMAN"


async def test_ai_first_high_confidence_terminate(orch_env):
    env = orch_env
    await _repo(env.store, tier="ai-first")
    iid = await _blocked_issue(env.store, 27)
    await _fail_entry(env.store, iid, 27, kind="pr_identity_rejected",
                      result="identity mismatch")
    env.triage.verdict = _verdict(root_cause="fatal-security",
                                  confidence=0.9, action="terminate")
    results = await env.orch.run_cycle()
    assert results[0]["action"] == "terminated"
    assert (await env.store.get_issue(iid))["state"] == "CANCELLED"


async def test_ai_first_retry_rejected_for_fatal_root_cause(orch_env):
    """AI 改判根因仍属致命集合 → retry 不生效（不变量：AI 不可绕过）。"""
    env = orch_env
    await _repo(env.store, tier="ai-first")
    iid = await _blocked_issue(env.store, 28)
    await _fail_entry(env.store, iid, 28, kind="pr_identity_rejected",
                      result="identity mismatch")
    env.triage.verdict = _verdict(root_cause="unknown", confidence=0.95,
                                  action="retry")
    results = await env.orch.run_cycle()
    assert results[0]["action"] == "escalated"
    assert (await env.store.get_issue(iid))["recovery_state"] == "WAITING_HUMAN"


async def test_ai_first_budget_exhausted_never_retries(orch_env):
    """预算耗尽点 allow_retry=False：AI 建议 retry 也不开新重试。"""
    env = orch_env
    await _repo(env.store, tier="ai-first")
    iid = await _blocked_issue(env.store, 29)
    eid = await _fail_entry(env.store, iid, 29, kind="task_failed")
    for n in (1, 2):
        await env.store.append_event(
            "recovery_attempt", iid, "BLOCKED", "BLOCKED",
            idem_key=f"recovery-attempt:{iid}:ev{eid}:n{n}",
            result=f"cause=transient-network;n={n}",
            episode_id=eid, attempt_no=n)
    await env.store.machine_transition(
        iid, recovery_state="RECOVERING",
        recovery_fields={"attempts_used": 2, "attempts_total": 3,
                         "last_root_cause": "transient-network"},
        reason_rule="enter-recovering", idem_key=f"seed:{iid}")
    env.triage.verdict = _verdict(confidence=0.99, action="retry")
    # 第 1 轮：第 3 次尝试（预算内）；第 2 轮：预算耗尽
    results = await env.orch.run_cycle()
    assert results[0]["action"] == "recovering"
    results = await env.orch.run_cycle()
    assert results[0]["action"] == "escalated"
    assert results[0]["reason"] == "budget-exhausted"
    assert (await env.store.get_issue(iid))["recovery_state"] == "WAITING_HUMAN"


async def test_full_tier_budget_exhausted_terminates(orch_env):
    env = orch_env
    await _repo(env.store, tier="full")
    iid = await _blocked_issue(env.store, 30)
    eid = await _fail_entry(env.store, iid, 30, kind="task_failed")
    for n in (1, 2):
        await env.store.append_event(
            "recovery_attempt", iid, "BLOCKED", "BLOCKED",
            idem_key=f"recovery-attempt:{iid}:ev{eid}:n{n}",
            result=f"cause=transient-network;n={n}",
            episode_id=eid, attempt_no=n)
    await env.store.machine_transition(
        iid, recovery_state="RECOVERING",
        recovery_fields={"attempts_used": 2, "attempts_total": 3,
                         "last_root_cause": "transient-network"},
        reason_rule="enter-recovering", idem_key=f"seed:{iid}")
    # 第 1 轮：第 3 次尝试（预算内）；第 2 轮：预算耗尽 → 终止
    results = await env.orch.run_cycle()
    assert results[0]["action"] == "recovering"
    results = await env.orch.run_cycle()
    assert results[0]["action"] == "terminated"
    assert (await env.store.get_issue(iid))["state"] == "CANCELLED"


async def test_human_tier_keeps_escalation(orch_env):
    """人决策档保持现状：fatal → WAITING_HUMAN（#36 回归基线）。"""
    env = orch_env
    await _repo(env.store, tier="human")
    iid = await _blocked_issue(env.store, 31)
    await _fail_entry(env.store, iid, 31, kind="pr_identity_rejected",
                      result="identity mismatch")
    results = await env.orch.run_cycle()
    assert results[0]["action"] == "escalated"
    assert (await env.store.get_issue(iid))["recovery_state"] == "WAITING_HUMAN"
    assert env.reporter.reported == [iid]


# ============================================================
# recovery：验证链硬失败三档分流（_verify_fail；startswith 契约回归）
# ============================================================

async def test_verify_fail_full_tier_infra_token_waits(orch_env):
    """full 档基础设施类验证失败：留 VERIFYING 复核，不升级不终止。"""
    env = orch_env
    await _repo(env.store, tier="full")
    iid = await _blocked_issue(env.store, 32)
    row = await env.store.get_issue(iid)
    out = await env.orch._verify_fail(row, iid, 1, "pr-read-failed:boom")
    assert out["action"] == "waiting"
    assert out["reason"] == "verify-infra-retry"
    fresh = await env.store.get_issue(iid)
    assert fresh["state"] == "BLOCKED"
    assert fresh["recovery_state"] is None  # 未升级未终止
    audit = await env.store.events(AUTONOMY_AUDIT_KIND, iid)
    assert any(e["to_state"] == "verify-retry" for e in audit)


async def test_verify_fail_full_tier_substantive_terminates(orch_env):
    """full 档实质验证失败（身份/CI/续链）：自主终止，绝不放行坏 PR。"""
    env = orch_env
    await _repo(env.store, tier="full")
    iid = await _blocked_issue(env.store, 33)
    row = await env.store.get_issue(iid)
    out = await env.orch._verify_fail(row, iid, 1, "identity-rejected:head")
    assert out["action"] == "terminated"
    fresh = await env.store.get_issue(iid)
    assert fresh["state"] == "CANCELLED"
    assert fresh["recovery_state"] is None


@pytest.mark.parametrize("token", [
    "checks-failed", "identity-rejected:head-mismatch",
    "verify-task-missing", "release-target-unsupported:READY",
    "verify-unavailable",  # tuple(...) 转换后 frozenset 契约仍成立
])
async def test_verify_fail_tiers_dispatch_by_token(orch_env, token):
    """三档分流契约：full 终止（除 infra）/ human 升级 / ai-first 低置信升级。"""
    infra = token in ("verify-unavailable",)
    for tier, gh in (("full", 34), ("human", 35), ("ai-first", 36)):
        env = orch_env
        await _repo(env.store, tier=tier)
        iid = await _blocked_issue(env.store, gh)
        row = await env.store.get_issue(iid)
        out = await env.orch._verify_fail(row, iid, 1, token)
        fresh = await env.store.get_issue(iid)
        if tier == "full" and not infra:
            assert out["action"] == "terminated", token
            assert fresh["state"] == "CANCELLED"
        elif tier == "full":  # infra：留复核
            assert out["reason"] == "verify-infra-retry", token
            assert fresh["recovery_state"] is None
        else:  # human / ai-first（无分诊注入 → 低置信）：现状升级
            assert out["action"] == "escalated", token
            assert fresh["recovery_state"] == "WAITING_HUMAN"


# ============================================================
# scheduler：每仓库容量门 / inflight 过滤 / 重启核对终止
# ============================================================

async def test_inflight_count_repo_filter(orch_env):
    env = orch_env
    await _repo(env.store)
    a1 = await _ready_issue(env.store, 41)
    a2 = await _ready_issue(env.store, 42)
    b1 = await _ready_issue(env.store, 43, repo=REPO_B)
    await env.store.transition_issue(a1, "CLAIMED", idem_key="c1")
    await env.store.transition_issue(a2, "CLAIMED", idem_key="c2")
    await env.store.transition_issue(a2, "DEVELOPING", idem_key="d2")
    await env.store.transition_issue(b1, "CLAIMED", idem_key="c3")
    assert await env.sched.inflight_count() == 3
    assert await env.sched.inflight_count(REPO) == 2
    assert await env.sched.inflight_count(REPO_B) == 1


async def test_rolling_gate_per_repo_max_parallel(orch_env):
    env = orch_env
    await _repo(env.store, tier="human", parallel=1)  # A：每仓库上限 1
    a1 = await _ready_issue(env.store, 51)
    a2 = await _ready_issue(env.store, 52)
    b1 = await _ready_issue(env.store, 53, repo=REPO_B)
    await env.store.transition_issue(a1, "CLAIMED", idem_key="c1")
    gate_a2 = await env.sched._rolling_gate(a2)
    assert gate_a2 is not None and gate_a2["dispatched"] is False
    assert "rolling limit 1" in gate_a2["reason"]
    # B 仓库未配置 → 继承全局上限（默认 2），不受 A 影响
    assert await env.sched._rolling_gate(b1) is None


async def test_reconcile_full_tier_fatal_terminates(orch_env):
    env = orch_env
    await _repo(env.store, tier="full")
    iid = await _blocked_issue(env.store, 61)
    await env.store.machine_transition(
        iid, recovery_state="RECOVERING",
        recovery_fields={"attempts_used": 1, "attempts_total": 3,
                         "last_root_cause": "fatal-security"},
        reason_rule="enter-recovering", idem_key=f"seed:{iid}")
    report = await env.sched.reconcile_on_restart()
    assert report["actions"].get("autonomy-terminated") == 1, report
    assert (await env.store.get_issue(iid))["state"] == "CANCELLED"


async def test_reconcile_full_tier_orphan_exhausted_terminates(orch_env):
    env = orch_env
    await _repo(env.store, tier="full")
    iid = await _blocked_issue(env.store, 62)
    await env.store.machine_transition(
        iid, recovery_state="RECOVERING",
        recovery_fields={"attempts_used": 3, "attempts_total": 3,
                         "last_root_cause": "code"},
        reason_rule="enter-recovering", idem_key=f"seed:{iid}")
    report = await env.sched.reconcile_on_restart()
    assert report["actions"].get("autonomy-terminated") == 1, report
    assert (await env.store.get_issue(iid))["state"] == "CANCELLED"


# ============================================================
# HTTP：autonomy 配置端点 + 审计端点
# ============================================================

def _settings(name: str) -> Settings:
    d = BASE / "http" / name
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d / "data")
    return Settings(
        ld_data_dir=str(d / "data"),
        ld_workspace_dir=str(d / "workspace"),
        ld_api_token="test-token",
        ld_agent_sync_on_startup=False,
        ld_factory_scheduler_enabled=False,
        _env_file=None,
    )


def _headers() -> dict[str, str]:
    return {"Authorization": "Bearer test-token"}


@pytest.fixture
def client():
    gw = GitHubGateway(runner=GhRunner())
    with TestClient(create_app(_settings("autonomy_http"),
                               {"fake": FakeEngine()},
                               factory_gateway=gw)) as c:
        yield c


def test_autonomy_get_requires_auth(client):
    r = client.get("/api/factory/repo/autonomy",
                   params={"repo_id": REPO})
    assert r.status_code == 401


def test_autonomy_get_unregistered_404(client):
    r = client.get("/api/factory/repo/autonomy",
                   params={"repo_id": "nobody/repo"}, headers=_headers())
    assert r.status_code == 404


def test_autonomy_set_roundtrip_and_422(client):
    h = _headers()
    store = client.app.state.factory_store

    async def seed():
        await store.upsert_project(
            repo_id=REPO, name="t", default_branch="master",
            local_clone_path=CLONE, worktree_root=WTS, base_ref="master")
    client.portal.call(seed)
    r = client.post("/api/factory/repo/autonomy",
                    json={"repo_id": REPO, "tier": "ai-first",
                          "max_parallel": 4}, headers=h)
    assert r.status_code == 200
    assert r.json()["config"]["tier"] == "ai-first"
    assert r.json()["config"]["max_parallel"] == 4
    got = client.get("/api/factory/repo/autonomy",
                     params={"repo_id": REPO}, headers=h).json()
    assert got["config"]["tier"] == "ai-first"
    # 非法档位 → 422
    assert client.post("/api/factory/repo/autonomy",
                       json={"repo_id": REPO, "tier": "yolo"},
                       headers=h).status_code == 422
    # 非法并行度 → 422
    assert client.post("/api/factory/repo/autonomy",
                       json={"repo_id": REPO, "max_parallel": 0},
                       headers=h).status_code == 422
    # 未注册 → 404
    assert client.post("/api/factory/repo/autonomy",
                       json={"repo_id": "nobody/repo", "tier": "full"},
                       headers=h).status_code == 404


def test_audit_endpoint_lists_events(client):
    h = _headers()
    store = client.app.state.factory_store

    async def seed():
        await store.upsert_project(
            repo_id=REPO, name="t", default_branch="master",
            local_clone_path=CLONE, worktree_root=WTS, base_ref="master")
        req = await store.create_request(REPO, "batch", spec_ref="s.md",
                                         idem_key="req:77")
        issue = await store.register_issue(REPO, req["request_id"], 77,
                                           idem_key="issue:77")
        await store.transition_issue(issue["issue_id"], "READY",
                                     idem_key="ready:77")
        await store.append_event(aut.AUTONOMY_AUDIT_KIND, issue["issue_id"],
                                 "BLOCKED", "terminate", result="reason=x")
    client.portal.call(seed)
    r = client.get("/api/factory/audit", params={"repo_id": REPO},
                   headers=h)
    assert r.status_code == 200
    kinds = [e["kind"] for e in r.json()["events"]]
    assert AUTONOMY_AUDIT_KIND in kinds
    # kinds 过滤
    r2 = client.get("/api/factory/audit",
                    params={"repo_id": REPO,
                            "kinds": DELIVERY_REPORT_KIND}, headers=h)
    assert all(e["kind"] == DELIVERY_REPORT_KIND for e in r2.json()["events"])


def test_triage_confidence_threshold_sane():
    assert 0.0 < TRIAGE_CONFIDENCE < 1.0


# ============================================================
# #99 启动 warning：工厂引擎未注册 → ai-first 分诊降级人兜底留痕
# ============================================================

def _warning_messages(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records
            if r.levelno >= logging.WARNING]


def test_factory_engine_unregistered_startup_warning(monkeypatch, caplog):
    """#99：LD_FACTORY_ENGINE 解析到的引擎未注册进装配引擎集 →
    启动日志含降级 warning（排查无痕缺口闭合）。"""
    # #86 归一后 resolve_factory_engine 住 app.agents.catalog（scheduler 再导出），
    # 配置读取以定义模块的 get_settings 为准
    monkeypatch.setattr("app.agents.catalog.get_settings",
                        lambda: SimpleNamespace(
                            ld_factory_engine="no-such-engine"))
    with caplog.at_level(logging.WARNING, logger="app.main"), TestClient(create_app(
            _settings("warn99"), {"fake": FakeEngine()},
            factory_gateway=GitHubGateway(runner=GhRunner()))):
        pass
    msgs = _warning_messages(caplog)
    assert any("no-such-engine" in m and "降级人兜底" in m
               for m in msgs), msgs


def test_factory_engine_registered_no_downgrade_warning(monkeypatch, caplog):
    """#99 对照：工厂引擎已注册进装配引擎集 → 无降级 warning（不误报）。"""
    monkeypatch.setattr("app.agents.catalog.get_settings",
                        lambda: SimpleNamespace(ld_factory_engine="codex"))
    with caplog.at_level(logging.WARNING, logger="app.main"), TestClient(create_app(
            _settings("warn99ok"), {"codex": FakeEngine()},
            factory_gateway=GitHubGateway(runner=GhRunner()))):
        pass
    msgs = _warning_messages(caplog)
    assert not any("降级人兜底" in m for m in msgs), msgs
