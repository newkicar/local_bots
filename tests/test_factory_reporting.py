"""T22 工厂终态汇报测试——结果回推来源对话（conversation_id 透传 / 幂等去重 / fail 隔离）。

对应 .scratch/software-factory/issues/22 验收框：
1. 绿链（auto_merge 合并 → 主分支 CI 绿 → DONE）：向来源对话推
   "已完成并合入 / CI 全绿" report 消息 + SSE conversation_updated，
   并落一条 factory_report 账本（幂等键 factory-report:{issue}:{state}）
2. 红链（合并后主分支 CI 红 → INTEGRATION_FAILED + 仓库熔断）：
   回推"未通过 / 熔断 / 暂停"
3. 不确定链（合并后复读失败 → BLOCKED merge-uncertain）：回推
   "结果不确定 / 不自动重试"；再次尝试合并被拒 state-blocked，不重复报告
4. 请求未绑来源对话（conversation_id=None）：全程静默，无消息 / 无 SSE / 无账本
5. 幂等：重复 report_issue 第二次返回 False；DONE 后重验证 not-verifying，
   消息 / SSE / 账本计数不变
6. 无 merge_uncertain 的 BLOCKED（非不确定路径）：不强行报告
7. Intake submit conversation_id 透传：request 行落库 conversation_id
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any

import pytest

from app.factory.github import GitHubGateway
from app.factory.intake import IntakeService
from app.factory.integration_breaker import IntegrationBreaker
from app.factory.merge_controller import MergeController
from app.factory.reporting import FactoryReporter
from app.factory.store import FactoryStore
from tests.factory_seam import make_submission
from tests.test_factory_merge_controller import (
    GREEN,
    HEAD,
    PR_NUM,
    PR_NUM2,
    FakeMergeGh,
    _advance_to_waiting_ci,
    _register_project,
    _run,
)
from tests.test_factory_scheduler import CLONE, REPO, WTS, FakeGh

CID = "conv-t22-1"


# ============================================================
# Fakes（最小面：只覆盖 reporter / intake 实际调用的方法）
# ============================================================

class FakeConvStore:
    """ConversationStore 假件：仅记录 append_message。"""

    def __init__(self) -> None:
        self.messages: list[tuple[str, str, str]] = []

    async def append_message(self, conversation_id: str, role: str,
                             content: str) -> None:
        self.messages.append((conversation_id, role, content))


class FakeHub:
    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    async def publish(self, event: dict[str, Any]) -> None:
        self.published.append(event)


class FakeTM:
    """TaskManager 假件：create_task 恒定返回 task-x（不建真任务）。

    #87：planner 创建改走提交接缝——补齐接缝契约面（workspace/engine 回传、
    transition_task 记录、get_task 带 engine）。
    """

    def __init__(self) -> None:
        self.transitions: list[dict] = []

    async def create_task(self, **kwargs: Any) -> dict[str, Any]:
        return {"task_id": "task-x", "workspace": r"C:\fake\ws",
                "engine": kwargs.get("engine")}

    async def transition_task(self, task_id: str, to: str,
                              **kwargs: Any) -> bool:
        self.transitions.append({"task_id": task_id, "to": to, **kwargs})
        return True

    async def get_task(self, task_id: str) -> dict[str, Any]:
        return {"task_id": task_id, "status": "completed", "result": None,
                "engine": "codex"}


class FakeDispatcher:
    async def cancel_task(self, task_id: str) -> None:
        raise KeyError(task_id)


# ============================================================
# Fixtures
# ============================================================

@pytest.fixture
def tmp_dir():
    base = Path(__file__).resolve().parent / "tmp_workspace" / "factory_reporting"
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


# ============================================================
# 共用助手
# ============================================================

async def _linked_issue(store: FactoryStore, gh_no: int, pr_number: int,
                        *, cid: str | None,
                        head_sha: str = HEAD) -> str:
    """登记仓库（auto_merge 开）+ intake 请求（带/不带 cid）+ issue 推进到
    WAITING_CI，并写 pr_open / review_passed 事件（合并门齐备）。"""
    await _register_project(store, REPO, CLONE, WTS, auto_merge=True)
    req = await store.create_request(
        REPO, "intake", spec_ref=f"spec-{gh_no}",
        idem_key=f"t22-intake-{gh_no}", conversation_id=cid)
    await store.attach_planner(req["request_id"], "task-x")
    row = await store.register_issue(
        REPO, req["request_id"], gh_no, idem_key=f"t22-issue-{gh_no}")
    issue_id = row["issue_id"]
    await store.transition_issue(issue_id, "READY")
    await _advance_to_waiting_ci(store, issue_id)
    # #76：类型化列与生产 producer 同形（reader 已切类型化列读取）
    await store.append_event(
        "pr_open", issue_id, "PR_OPEN", "PR_OPEN",
        idem_key=f"pr-opened-{issue_id}",
        result=(f"pr=https://github.com/x/y/pull/{pr_number}"
                f";number={pr_number}"),
        pr_number=pr_number)
    await store.append_event(
        "review_passed", issue_id, "REVIEWING", "WAITING_CI",
        idem_key=f"review-passed-{issue_id}",
        result=f"head_sha={head_sha};diff 完整，测试通过",
        pr_number=pr_number, head_sha=head_sha)
    return issue_id


async def _run_green_chain(store: FactoryStore, issue_id: str,
                           gh: FakeMergeGh, rep: FactoryReporter, *,
                           pr_number: int = PR_NUM) -> None:
    """绿链：auto merge（PR {pr_number}）→ VERIFYING_BASE → 主分支 CI 绿 → DONE。"""
    gh.prs[pr_number] = {"head": {"sha": HEAD}}
    gh.check_runs = list(GREEN)
    # #2 P0：post-merge 核验精确 merge SHA，run 夹具须挂在 merged SHA 上
    gh.check_runs_by_ref["merged-" + HEAD] = [_run("merged-" + HEAD)]
    gw = GitHubGateway(runner=gh)
    mc = MergeController(store, gw, reporter=rep)
    res = await mc.attempt_merge(issue_id)
    assert res["merged"] is True, res
    brk = IntegrationBreaker(store, gw, mc, reporter=rep)
    ver = await brk.verify_base_ci(issue_id)
    assert ver == {"verified": True}, ver


# ============================================================
# 1. 绿链终态回推
# ============================================================

class TestGreenChain:
    async def test_done_report_pushed_to_source_conversation(self, store):
        issue = await _linked_issue(store, 501, PR_NUM, cid=CID)
        conv, hub = FakeConvStore(), FakeHub()
        rep = FactoryReporter(store, conv, hub)
        await _run_green_chain(store, issue, FakeMergeGh(), rep)

        assert (await store.get_issue(issue))["state"] == "DONE"
        assert len(conv.messages) == 1
        cid, role, text = conv.messages[0]
        assert cid == CID
        assert role == "report"
        assert "issue #501" in text
        assert "已完成并合入" in text
        assert "CI 全绿" in text
        # SSE 只推一次刷新
        assert hub.published == [
            {"type": "conversation_updated", "conversation_id": CID}]
        # 账本：一条 factory_report（幂等键去重依据）
        evs = await store.events("factory_report", issue)
        assert len(evs) == 1
        assert evs[0]["result"] == f"cid={CID}"


# ============================================================
# 2. 红链（INTEGRATION_FAILED + 熔断）回推
# ============================================================

class TestRedChain:
    async def test_integration_failed_report_and_breaker(self, store):
        issue = await _linked_issue(store, 502, PR_NUM2, cid=CID)
        conv, hub = FakeConvStore(), FakeHub()
        rep = FactoryReporter(store, conv, hub)
        gh = FakeMergeGh()
        gh.prs[PR_NUM2] = {"head": {"sha": HEAD}}
        gh.check_runs = list(GREEN)
        gh.check_runs_by_ref["merged-" + HEAD] = [
            _run("merged-" + HEAD, "failure", run_id=7)]
        gw = GitHubGateway(runner=gh)
        mc = MergeController(store, gw, reporter=rep)
        res = await mc.attempt_merge(issue)
        assert res["merged"] is True, res
        brk = IntegrationBreaker(store, gw, mc, reporter=rep)
        ver = await brk.verify_base_ci(issue)
        assert ver == {"verified": False,
                       "reason": "integration-failed"}, ver

        assert (await store.get_issue(issue))["state"] == "INTEGRATION_FAILED"
        assert await store.is_integration_breaker_active(REPO) is True
        assert len(conv.messages) == 1
        text = conv.messages[0][2]
        assert "未通过" in text
        assert "熔断" in text
        assert "暂停" in text
        evs = await store.events("integration_failed", issue)
        assert evs[0]["result"] == (
            f"pr={PR_NUM2};sha=merged-{HEAD};failure=1;failed=ci")


# ============================================================
# 3. 不确定链（merge-uncertain → BLOCKED）回推一次
# ============================================================

class TestUncertainChain:
    async def test_merge_uncertain_blocked_reported_once(self, store):
        issue = await _linked_issue(store, 503, PR_NUM, cid=CID)
        conv, hub = FakeConvStore(), FakeHub()
        rep = FactoryReporter(store, conv, hub)
        gh = FakeMergeGh()
        gh.post_read_fail = True
        gh.check_runs = list(GREEN)  # 合并前检查门（head 引用）全绿
        gw = GitHubGateway(runner=gh)
        mc = MergeController(store, gw, reporter=rep)
        res = await mc.attempt_merge(issue)
        assert res == {"merged": False, "reason": "merge-uncertain"}
        assert (await store.get_issue(issue))["state"] == "BLOCKED"

        # 报告只推一条：结果不确定 + 不自动重试 + 现场 PR
        assert len(conv.messages) == 1
        text = conv.messages[0][2]
        assert "不确定" in text
        assert f"PR #{PR_NUM}" in text
        assert "不自动重试" in text

        # 再次尝试合并：state-blocked 拒绝；不重复报告
        res2 = await mc.attempt_merge(issue)
        assert res2 == {"merged": False, "reason": "state-blocked"}
        assert len(conv.messages) == 1
        assert len(hub.published) == 1
        assert len(await store.events("factory_report", issue)) == 1


# ============================================================
# 4. 未绑来源对话：全程静默
# ============================================================

class TestNoConversation:
    async def test_unbound_request_silent(self, store):
        issue = await _linked_issue(store, 504, PR_NUM, cid=None)
        conv, hub = FakeConvStore(), FakeHub()
        rep = FactoryReporter(store, conv, hub)
        await _run_green_chain(store, issue, FakeMergeGh(), rep)

        assert (await store.get_issue(issue))["state"] == "DONE"
        assert await rep.report_issue(issue) is False
        assert conv.messages == []
        assert hub.published == []
        assert await store.events("factory_report", issue) == []


# ============================================================
# 5. 幂等：重复报告 / 重验证不产生重复
# ============================================================

class TestIdempotency:
    async def test_report_idempotent_no_duplicate(self, store):
        issue = await _linked_issue(store, 505, PR_NUM, cid=CID)
        conv, hub = FakeConvStore(), FakeHub()
        rep = FactoryReporter(store, conv, hub)
        gh = FakeMergeGh()
        await _run_green_chain(store, issue, gh, rep)
        assert len(conv.messages) == 1

        # 直接二次报告：幂等键去重，False
        assert await rep.report_issue(issue) is False
        # DONE 终态后重验证：not-verifying，不触发新报告
        gw = GitHubGateway(runner=gh)
        mc = MergeController(store, gw, reporter=rep)
        brk = IntegrationBreaker(store, gw, mc, reporter=rep)
        assert await brk.verify_base_ci(issue) == {
            "verified": False, "reason": "not-verifying"}
        assert len(conv.messages) == 1
        assert len(hub.published) == 1
        assert len(await store.events("factory_report", issue)) == 1


# ============================================================
# 6. 无 merge_uncertain 的 BLOCKED 不强行报告
# ============================================================

class TestBlockedWithoutUncertain:
    async def test_blocked_without_merge_uncertain_not_reported(self, store):
        issue = await _linked_issue(store, 506, PR_NUM, cid=CID)
        # 非 merge-uncertain 路径派出的 BLOCKED（如 WAITING_CI 人工拦截）
        await store.transition_issue(issue, "BLOCKED")
        conv, hub = FakeConvStore(), FakeHub()
        rep = FactoryReporter(store, conv, hub)

        assert await rep.report_issue(issue) is False
        assert conv.messages == []
        assert hub.published == []
        assert await store.events("factory_report", issue) == []


# ============================================================
# 7. Intake submit conversation_id 透传
# ============================================================

class TestIntakePassthrough:
    async def test_submit_conversation_id_stored_on_request(self, store):
        await _register_project(store, REPO, CLONE, WTS)
        ftm = FakeTM()
        svc = IntakeService(
            store=store, gateway=GitHubGateway(runner=FakeGh()),
            task_manager=ftm, dispatcher=FakeDispatcher(),
            submission=make_submission(ftm))
        res = await svc.submit(REPO, "修一下首页崩溃",
                               conversation_id=CID)

        assert res["ok"] is True
        assert res["state"] == "planning"
        assert res["planner_task_id"] == "task-x"
        row = await store.get_request(res["request_id"])
        assert row is not None
        assert row["conversation_id"] == CID
