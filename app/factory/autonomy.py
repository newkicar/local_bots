"""#71 自主处置底座：审计流水 / issue 终止 / 自主关闭 / 交付报告五要素。

全托管与 AI 先判档共用的机器动作集合（共识 3/7/8）：
- 一切自主处置（重试/跳过/终止/自主关闭/分诊）写 factory_event 审计流水
  （kind=autonomy_audit；to_state=动作名，result=详情，逐条留存不去重）；
- issue 终止 = CANCELLED 迁移 + 自主关闭 GitHub issue + 审计 + 交付报告；
- 交付报告五要素（issue、PR 链接、完成状态、测试结果、遗留问题）以
  JSON 写 kind=delivery_report 事件（在既有 factory_event 底座上累积，
  供事后审计，不作事前门）。

机器不变量三档全适用：本模块只动台账与 GitHub issue 状态，绝不触碰
CI 门禁 / PR 身份门禁 / 沙箱 / 基线分支保护。
"""
from __future__ import annotations

import json
import logging
from typing import Any

from app.factory.github import GhError
from app.factory.store import ISSUE_TERMINAL_STATES, IllegalTransition

logger = logging.getLogger(__name__)

#: 自主处置审计事件 kind（to_state=动作名：terminate/skip/close/triage/
#: triage-unavailable（#99：分诊设施不可用，与低置信区分）/...）
AUTONOMY_AUDIT_KIND = "autonomy_audit"

#: 交付报告事件 kind（result=五要素 JSON）
DELIVERY_REPORT_KIND = "delivery_report"

#: 自主关闭 GitHub issue 的 reason（gh 枚举：not_planned / completed / duplicate）
CLOSE_REASON = "not_planned"


async def audit(store: Any, issue_id: str, from_state: str | None,
                action: str, detail: str = "") -> None:
    """自主处置审计：逐条留存（idem_key=None，不去重——审计要全量）。"""
    try:
        await store.append_event(
            AUTONOMY_AUDIT_KIND, issue_id, from_state, action,
            result=detail[:500] if detail else None)
    except Exception:
        logger.exception("autonomy audit failed: issue=%s action=%s",
                         issue_id, action)


async def close_gh_issue(store: Any, gateway: Any, issue: dict[str, Any],
                         *, reason_text: str) -> str:
    """自主关闭 GitHub issue（先读远端状态去重防重；关闭理由入审计）。

    返回处置标记：closed / already-closed / no-number / read-failed /
    close-failed（全部落审计，fail-soft 不阻断终止主链）。
    """
    issue_id = issue["issue_id"]
    number = issue.get("gh_issue_number")
    if not number:
        await audit(store, issue_id, issue.get("state"), "close-skipped",
                    "no-gh-issue-number")
        return "no-number"
    if gateway is None:
        await audit(store, issue_id, issue.get("state"), "close-skipped",
                    "no-gateway")
        return "no-gateway"
    try:
        remote = await gateway.read_issue(issue["repo_id"], int(number))
    except GhError as exc:
        await audit(store, issue_id, issue.get("state"), "close-read-failed",
                    str(exc)[-160:])
        return "read-failed"
    if remote is None or remote.get("state") != "open":
        await audit(store, issue_id, issue.get("state"), "close-skipped",
                    f"issue#{number} not open")
        return "already-closed"
    try:
        await gateway.close_issue(issue["repo_id"], int(number),
                                  comment=reason_text[:4000],
                                  reason=CLOSE_REASON)
    except GhError as exc:
        await audit(store, issue_id, issue.get("state"), "close-failed",
                    f"issue#{number}: {str(exc)[-160:]}")
        return "close-failed"
    await audit(store, issue_id, issue.get("state"), "closed",
                f"issue#{number};reason={reason_text[:200]}")
    return "closed"


async def report_delivery(store: Any, issue: dict[str, Any], *,
                          status: str, tests: str = "",
                          leftover: str = "") -> None:
    """交付报告五要素落账（issue、PR 链接、完成状态、测试结果、遗留问题）。"""
    payload = {
        "issue": {
            "issue_id": issue["issue_id"],
            "gh_issue_number": issue.get("gh_issue_number"),
            "repo_id": issue.get("repo_id"),
        },
        "pr": {
            "number": issue.get("pr_number"),
            "url": issue.get("pr_url"),
        },
        "status": status,
        "tests": (tests or "")[:500],
        "leftover": (leftover or "")[:500],
    }
    try:
        await store.append_event(
            DELIVERY_REPORT_KIND, issue["issue_id"], issue.get("state"),
            status, idem_key=f"delivery:{issue['issue_id']}:{status}",
            result=json.dumps(payload, ensure_ascii=False)[:2000])
    except Exception:
        logger.exception("delivery report failed: issue=%s",
                         issue["issue_id"])


async def terminate_issue(store: Any, gateway: Any, issue: dict[str, Any],
                          *, reason: str, detail: str = "",
                          tests: str = "") -> dict[str, Any]:
    """#71 全托管档终止：CANCELLED + 自主关闭 GitHub issue + 审计 + 交付报告。

    状态感知通道：BLOCKED（终态停放，无常规出边）走 machine_cancel 受控
    机器通道；PAUSED 等非终态走常规状态机；INTEGRATION_FAILED/CLEANED 等
    终态不迁移（只关闭与报告）。只终止该 issue（不停全仓库——poll 后续
    issue 照常推进）；迁移幂等（idem_key），重复调用安全。返回处置摘要。
    """
    issue_id = issue["issue_id"]
    row = await store.get_issue(issue_id)
    from_state = (row or issue).get("state")
    cancel_note = ""
    try:
        if from_state == "BLOCKED":
            await store.machine_cancel(
                issue_id, reason_rule="autonomy-terminate",
                idem_key=f"autonomy-terminate:{issue_id}")
        elif from_state == "CANCELLED":
            pass  # 幂等：已终止
        elif row is not None and from_state in ISSUE_TERMINAL_STATES:
            cancel_note = f"terminal-state:{from_state}"
        else:
            await store.transition_issue(
                issue_id, "CANCELLED",
                idem_key=f"autonomy-terminate:{issue_id}")
    except (IllegalTransition, KeyError) as exc:
        # 状态竞争/并发迁移/行消失 → 照常走完关闭与报告（幂等），差异入审计
        cancel_note = f"transition: {str(exc)[-160:]}"
        await audit(store, issue_id, from_state, "terminate-skipped",
                    cancel_note)
    reason_text = f"[factory-autonomy] {reason}" + (
        f"；{detail}" if detail else "")
    close_result = await close_gh_issue(store, gateway, issue,
                                        reason_text=reason_text)
    await audit(store, issue_id, from_state, "terminate",
                f"reason={reason};close={close_result}"
                + (f";{cancel_note}" if cancel_note else ""))
    await report_delivery(store, issue, status="terminated",
                          tests=tests, leftover=reason)
    return {"terminated": True, "close": close_result, "reason": reason,
            "from_state": from_state, "cancel_note": cancel_note}