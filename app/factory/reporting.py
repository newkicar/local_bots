"""T22 工厂终态结果回推来源对谍（复用 SSE + 对谍 report 消息通道，不增新消息中间件）。

设计（工单 22 验收框“汇报回推来源对谍”）：
- 仅对“经 intake 创建且请求带 conversation_id”的 issue 回推；面板创建（无对谍绑定）
  静默跳过，不抛异常。
- 触发点：MergeController 的 merge-uncertain → BLOCKED；IntegrationBreaker 的
  VERIFYING_BASE 绿 → DONE / 红 → INTEGRATION_FAILED（看门中）。
- 幂等：报告前先写 factory_event 账本（kind=factory_report，幂等键
  factory-report:{issue_id}:{state}）；重放不重推。三个报告态均为终态（BLOCKED /
  DONE / INTEGRATION_FAILED 均无迁出），同 issue 同态不会合法二次触发。
- fail 隔离：report_issue 内部全程 try/except，报告失败只记日志，不回传影响状态机主链（移位已完成）。
- 防循环：报告产出的 factory_report 事件不会反馈任何发射/合并/验证逻辑，无事件回调。

BLOCKED 仅在存在 merge_uncertain 事件时报告（结果不确定）；其它路径派出的
BLOCKED 不强行报告，避免绔持不准确的原因推断。
"""
from __future__ import annotations

import logging
import re
from typing import Any

from app.factory.github import redact_secrets

logger = logging.getLogger(__name__)

#: 报告的终态集（均为 store 终态，无迁出）
REPORT_STATES: frozenset[str] = frozenset(
    {"DONE", "INTEGRATION_FAILED", "BLOCKED"})

# 旧 result prose 正则（#76 起无使用方：_compose/_merged_facts/
# _integration_facts 已切台账 + 类型化列）；死代码待 #77 删除。
_MERGED_RE = re.compile(r"sha=([^;\s]+);pr=(\d+)")
_INTEG_RE = re.compile(r"pr=(\d+|None);sha=([^;\s]+);failure=(\d+)")
_UNCERTAIN_RE = re.compile(r"pr=(\d+);head=([^;\s]+)")


class FactoryReporter:
    """T22：工厂终态 → 来源对谍 report 消息 + SSE 刷新。

    共用现有 ConversationStore.append_message(role="report") 与 SSEHub
    publish(conversation_updated)，与票 14 followup 同范式；不引入新中间件。
    """

    def __init__(self, store: Any, conv_store: Any, hub: Any) -> None:
        self._store = store
        self._conv = conv_store
        self._hub = hub

    # ---------- 对外入口（展现调用点，fail 隔离） ----------

    async def report_issue(self, issue_id: str) -> bool:
        """终态错回推：成功推送返 True；无来源对谍/已报告/不适用返 False；失败记日志返 False。"""
        try:
            return await self._report(issue_id)
        except Exception:
            logger.exception(
                "T22: 工厂结果回推失败（fail 隔离，不影响状态机） issue=%s",
                issue_id)
            return False

    async def report_recovery_verify_failed(self, issue_id: str,
                                            detail: str) -> bool:
        """#37 恢复验证失败回推：成功推送返 True；无来源对话/已报告/失败返 False。

        与终态报告分键（factory-report:{iid}:BLOCKED:verify-failed），
        互不吞键；fail 隔离，不打断恢复编排。
        """
        try:
            return await self._report_verify(issue_id, detail)
        except Exception:
            logger.exception(
                "T22: 工厂恢复验证失败回推失败（fail 隔离） issue=%s",
                issue_id)
            return False

    # ---------- 内部 ----------

    async def _report(self, issue_id: str) -> bool:
        issue = await self._store.get_issue(issue_id)
        if issue is None:
            return False
        state = issue["state"]
        if state not in REPORT_STATES:
            return False
        req_id = issue.get("request_id")
        req = await self._store.get_request(req_id) if req_id else None
        cid = (req or {}).get("conversation_id")
        if not cid:
            return False
        text = await self._compose(issue, state)
        if text is None:
            return False
        # 先落账本（幂等键去重），再推送：双重放不重发报告
        inserted = await self._store.append_event(
            "factory_report", issue_id, issue.get("prior_state"), state,
            idem_key=f"factory-report:{issue_id}:{state}",
            result=f"cid={cid}")
        if not inserted:
            return False
        await self._conv.append_message(cid, "report", text)
        await self._hub.publish(
            {"type": "conversation_updated", "conversation_id": cid})
        return True

    async def _report_verify(self, issue_id: str, detail: str) -> bool:
        issue = await self._store.get_issue(issue_id)
        if issue is None:
            return False
        req_id = issue.get("request_id")
        req = await self._store.get_request(req_id) if req_id else None
        cid = (req or {}).get("conversation_id")
        if not cid:
            return False
        idem = f"factory-report:{issue_id}:BLOCKED:verify-failed"
        inserted = await self._store.append_event(
            "factory_report", issue_id, "BLOCKED", "BLOCKED",
            idem_key=idem, result=f"cid={cid}")
        if not inserted:
            return False
        text = await self._compose_verify_failed(issue, detail)
        await self._conv.append_message(cid, "report", text)
        await self._hub.publish(
            {"type": "conversation_updated", "conversation_id": cid})
        return True

    async def _compose_verify_failed(self, issue: dict[str, Any],
                                     detail: str) -> str:
        repo = issue["repo_id"]
        proj = await self._store.get_project(repo)
        name = (proj or {}).get("name") or repo
        no = issue["gh_issue_number"]
        safe = redact_secrets(detail)[:120]
        return (f"工厂状态：{name} 的 issue #{no} 恢复验证未通过"
                f"（已升级 WAITING_HUMAN，等待人工处理）。"
                f"\n- 验证结果：{safe}"
                "\n- 请在工厂面板核对恢复台账，人工处理后再解除阻塞")

    async def _compose(self, issue: dict[str, Any],
                       state: str) -> str | None:
        repo = issue["repo_id"]
        proj = await self._store.get_project(repo)
        name = (proj or {}).get("name") or repo
        no = issue["gh_issue_number"]
        if state == "DONE":
            pr, sha, n = await self._merged_facts(issue["issue_id"])
            checks = (f"验证：主分支 CI 全绿（{n} 项检查）"
                      if n else "验证：主分支 CI 全绿")
            pr_line = (f"合并：PR #{pr}（head {sha[:12]}）"
                       if pr and sha else "合并：已进入主分支")
            return (f"工厂结果：{name} 的 issue #{no} 已完成并合入。\n"
                    f"- {pr_line}\n- {checks}")
        if state == "INTEGRATION_FAILED":
            pr, sha, n = await self._integration_facts(issue["issue_id"])
            pr_part = (f"PR #{pr}（{sha[:12]}）"
                       if pr and sha else "触发合并提交")
            return (f"工厂结果：{name} 的 issue #{no} 合并后主分支 CI 未通过，"
                    f"工厂已暂停该仓库（库级熔断激活，停派发）。"
                    f"\n- 触发：{pr_part}，失败 {n} 项检查"
                    f"\n- 需人工处理：修复主分支后清除熔断（工厂面板 breaker clear）才能续派")
        # BLOCKED：仅 merge-uncertain 存在时报告
        evs = await self._store.events("merge_uncertain", issue["issue_id"])
        if not evs:
            return None
        # #76：现场 PR / head 经事件类型化列读取（非 prose 正则）
        ev = evs[-1]
        pr, head = ev.get("pr_number"), ev.get("head_sha")
        detail = ""
        if pr is not None and head:
            detail = f"\n- 现场：PR #{pr}（head {head[:12]}）"
        return (f"工厂状态：{name} 的 issue #{no} 合并结果不确定，"
                f"已 BLOCKED（不自动重试）。{detail}"
                "\n- 请人工核对 PR 实际状态后再续处理")

    async def _merged_facts(self, issue_id: str
                            ) -> tuple[int | None, str | None, int | None]:
        """合并事实（pr, merged_sha, checks数）；#76 经 factory_merge 台账
        读取（facts_for），checks 数仍取 base_verified 事件 prose（非四族）。

        pr 与 merged_sha 同取同舍（台账未确认合并 → 两者皆 None，
        呈现层回退「已进入主分支」文案，与旧 merged 事件缺失行为一致）。
        """
        facts = await self._store.facts_for(issue_id)
        sha = facts["merged_sha"]
        pr: int | None = facts["pr_number"] if sha else None
        n: int | None = None
        for ev in reversed(await self._store.events("base_verified", issue_id)):
            m = re.search(r"checks=(\d+)", ev.get("result") or "")
            if m:
                n = int(m.group(1))
                break
        return pr, sha, n

    async def _integration_facts(self, issue_id: str
                                 ) -> tuple[int | None, str | None, int | None]:
        """熔断事实（pr, head, 失败检查数）；#76 pr/head 经 integration_failed
        事件类型化列读取，failure 数仍取 prose（非四族）。"""
        for ev in reversed(await self._store.events(
                "integration_failed", issue_id)):
            m = re.search(r"failure=(\d+)", ev.get("result") or "")
            if m is None:
                continue
            return ev.get("pr_number"), ev.get("head_sha"), int(m.group(1))
        return None, None, None
