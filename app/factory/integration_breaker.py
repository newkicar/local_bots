"""T13 合并后 CI 验证与仓库级熔断器。

设计（交接文档 §8.3 + 工单 13 五个验收框）：
- 绿路径：最近合并提交的 CI 全绿 → 迁 DONE + 记 base_verified，
  工厂可继续派发新 ready issue；合并锁由
  controller.release_after_verify（或外部显式释放）归还。
- 熔断路径：CI 红 → INTEGRATION_FAILED + 置仓库级熔断（feature_flags，
  含触发 PR/commit 详情）；调度器五项检查与合并控制器闸门一致拦截
  新派发与新合并；记 integration_failed / integration_breaker_set 事件。
- 非红非绿（pending/零 runs）与读失败：只记 base_verify_pending /
  base_verify_failed，不改状态、不熔断，可再验证。
- 人工恢复：clear_breaker 记 integration_breaker_cleared（含 actor），
  清除后工厂恢复派发。

#2 P0（判绿门禁）：
- 必需检查集合（post_merge 组）显式声明；未配置 / merge SHA 缺失 →
  fail-closed 拒绝（不靠猜、不回退浮动 base_ref）。
- 同名检查与重跑取最新一条并校验其 SHA；未知 / 缺失 / 过期 / 错 SHA
  一律不采信。
- 仅 "failed" 桶（failure/cancelled/timed_out）触发熔断；pending /
  nonpass / sha-mismatch / missing / unknown / wrong-app / no-app /
  app-unconfigured → base_verify_pending（不判绿也不熔断）。
"""
from __future__ import annotations

import re
from typing import Any

from app.factory.checks_gate import evaluate_checks, required_app_map
from app.factory.github import GhError, GitHubGateway

#: T12 merged 事件 result 格式："sha=<sha>;pr=<n>"
# 旧 merged 事件 prose 正则（#76 起本模块无使用方：_last_merged 已切
# facts_for 台账；janitor 私有 import 已移除）；死代码待 #77 删除。
_MERGED_RE = re.compile(r"sha=([^;\s]+);pr=(\d+)")


class IntegrationBreaker:
    """合并后目标分支 CI 验证（VERIFYING_BASE → DONE / INTEGRATION_FAILED）。"""

    def __init__(self, store: Any, gateway: GitHubGateway | None = None,
                 controller: Any = None, *,
                 reporter: Any = None) -> None:
        self._store = store
        self._gw = gateway
        # 合并控制器（可选）：验证完成后释放 (repo, base) 合并锁
        self._controller = controller
        # 票 22：终态报告 reporter（可选；绿→DONE / 红→INTEGRATION_FAILED 回推）
        self._reporter = reporter

    # ---------- 对外 API ----------

    async def verify_base_ci(self, issue_id: str) -> dict[str, Any]:  # noqa: C901  判定表分支固有复杂度，拆分归本模块重构单
        """验证最近一次合并提交的 CI；判定表见模块 docstring。"""
        if self._gw is None:
            # 未注入 gateway（如 Web 面板仅用 clear_breaker）时无法验证
            return {"verified": False, "reason": "gateway-unavailable"}
        issue = await self._store.get_issue(issue_id)
        if issue is None:
            return {"verified": False, "reason": "issue-missing"}
        if issue["state"] != "VERIFYING_BASE":
            return {"verified": False, "reason": "not-verifying"}
        repo = issue["repo_id"]
        proj = await self._store.get_project(repo)
        if proj is None:
            return {"verified": False, "reason": "project-missing"}
        sha, pr = await self._last_merged(issue_id)
        if sha is None:
            # #2 P0 fail-closed：merge SHA 缺失 → 绝不回退浮动 base_ref
            await self._store.append_event(
                "base_verify_failed", issue_id, "VERIFYING_BASE", "VERIFYING_BASE",
                idem_key=f"base-verify-failed:{issue_id}:merge-sha-missing",
                result="merge-sha-missing")
            return {"verified": False, "reason": "merge-sha-missing"}
        check_ref = sha
        entries = proj["required_checks"]["post_merge"]
        app_map = required_app_map(entries)
        required = set(app_map)
        if not required:
            # #2 P0 fail-closed：post_merge 必需集合未配置 → 拒判绿
            await self._store.append_event(
                "base_verify_failed", issue_id, "VERIFYING_BASE", "VERIFYING_BASE",
                idem_key=f"base-verify-failed:{issue_id}:required-unconfigured",
                result=f"required-checks-unconfigured for {check_ref}")
            return {"verified": False, "reason": "checks-unconfigured"}
        try:
            runs = await self._gw.read_checks(repo, check_ref)
        except GhError:
            # 读失败 fail-soft：记事件但不改状态、不熔断，可再验证
            await self._store.append_event(
                "base_verify_failed", issue_id, "VERIFYING_BASE", "VERIFYING_BASE",
                idem_key=f"base-verify-failed:{issue_id}:{check_ref}",
                result=f"gh check-runs read failed for {check_ref}")
            return {"verified": False, "reason": "read-failed"}
        verdict = evaluate_checks(
            required, runs, expected_sha=check_ref, app_ids=app_map)
        if any(v == "failed" for v in verdict["problems"].values()):
            return await self._integration_failed(
                issue_id, repo, check_ref, pr, verdict)
        if verdict["ok"]:
            await self._store.transition_issue(
                issue_id, "DONE",
                idem_key=f"base-verified:{issue_id}:{check_ref}")
            await self._store.append_event(
                "base_verified", issue_id, "VERIFYING_BASE", "DONE",
                idem_key=f"base-verified-event:{issue_id}:{check_ref}",
                result=f"pr={pr};sha={check_ref};checks={len(runs)};{verdict['detail']}")
            await self._release(issue_id)
            # 票 22：绿链终态 DONE 回推（fail 隔离）
            if self._reporter is not None:
                await self._reporter.report_issue(issue_id)
            return {"verified": True}
        await self._store.append_event(
            "base_verify_pending", issue_id, "VERIFYING_BASE", "VERIFYING_BASE",
            idem_key=f"base-verify-pending:{issue_id}:{check_ref}",
            result=f"{verdict['detail']} for {check_ref}")
        return {"verified": False, "reason": "ci-pending"}

    async def clear_breaker(self, repo_id: str, *,
                            actor: str = "manual") -> bool:
        """人工恢复：熔断激活时清除并记事件；返回是否实际清除。"""
        if not await self._store.is_integration_breaker_active(repo_id):
            return False
        # 清除前先读当前熔断周期（reason）：store 清除时移除 reason，
        # 先读后写使幂等键周期感知、同周期重复 clear 不重复记事件
        flags = await self._store.get_feature_flags(repo_id)
        cycle = str(flags.get("integration_breaker_reason", ""))
        await self._store.set_integration_breaker(repo_id, False)
        await self._store.append_event(
            "integration_breaker_cleared", repo_id, "active", "inactive",
            idem_key=f"integration-breaker-cleared:{repo_id}:{actor}:{cycle}",
            result=f"actor={actor};cycle={cycle}")
        return True

    # ---------- 内部 ----------

    async def _integration_failed(self, issue_id: str, repo: str,
                                  check_ref: str, pr: int | None,
                                  verdict: dict[str, Any]) -> dict[str, Any]:
        n_failed = sum(1 for v in verdict["problems"].values() if v == "failed")
        detail = f"pr={pr};sha={check_ref};failure={n_failed};{verdict['detail']}"
        await self._store.transition_issue(
            issue_id, "INTEGRATION_FAILED",
            idem_key=f"integration-failed:{issue_id}:{check_ref}")
        # 迁移与事件各用独立幂等键（事件单独去重，重放不吞事件）
        await self._store.append_event(
            "integration_failed", issue_id, "VERIFYING_BASE",
            "INTEGRATION_FAILED",
            idem_key=f"integration-failed-event:{issue_id}:{check_ref}",
            result=detail,
            pr_number=pr, head_sha=check_ref)
        await self._set_breaker(repo, detail, check_ref)
        await self._release(issue_id)
        # 票 22：红链终态 INTEGRATION_FAILED 回推（fail 隔离）
        if self._reporter is not None:
            await self._reporter.report_issue(issue_id)
        return {"verified": False, "reason": "integration-failed"}

    async def _set_breaker(self, repo: str, detail: str,
                           check_ref: str) -> None:
        await self._store.set_integration_breaker(repo, True, reason=detail)
        await self._store.append_event(
            "integration_breaker_set", repo, "inactive", "active",
            idem_key=f"integration-breaker-set:{repo}:{check_ref}",
            result=detail)

    async def _release(self, issue_id: str) -> None:
        if self._controller is not None:
            await self._controller.release_after_verify(issue_id)

    async def _last_merged(self, issue_id: str) -> tuple[str | None, int | None]:
        """合并事实（merged_sha, pr_number）；#76 经 factory_merge 台账
        读取（facts_for），不扫 merged 事件 prose。

        merged_sha 由 set_merge_state("merged") 与 merged 事件同点落账
        （Q8：台账是合并结果唯一 owner），VERIFYING_BASE 可达时必已写入；
        pr_number 取最新 pr_open（与合并 PR 同号）。
        """
        facts = await self._store.facts_for(issue_id)
        return facts["merged_sha"], facts["pr_number"]