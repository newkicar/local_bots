"""T12 合并控制器核心——(repo, base) 串行合并锁 + 合格性重读 + head 锁定。

设计（交接文档 §8.2 + 工单 12 五个验收框）：
- 按 (repo, base_ref) 串行合并锁：同目标分支一次只推进一个合并，第二个在
  第一个 base 验证完成（T13 release_after_verify）前被拒。
- 合并前合格性重读：PR 存在/open/非 draft/base 一致/mergeable 确认、
  head 检查全绿（严格：仅 conclusion=="success" 计绿）、评审 verdict 为
  pass 且 head SHA 与当前 PR head 一致。
- 合并命令带 --match-head-commit <head>（ADR-0007 决策 2），锁评审过的 head。
- auto_merge 默认关闭：合格性全过仅迁 MERGE_READY 并留事件，人工合并；
  auto_merge 开启才发起合并（MERGING → VERIFYING_BASE / BLOCKED）。
- T13 熔断闸门：仓库级熔断（integration_breaker）激活时拒绝新合并。
- #7 Part 2：合并占用租约持久化（factory_lease 表）：重启后内存层
  清空，(repo, base) 串行合并约束仍由 DB 租约保持；判绿门禁可选
  按检查来源 app 身份校验（str 条目 = 未配置，fail-closed）。
"""
from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

from app.factory.checks_gate import evaluate_checks, required_app_map
from app.factory.github import GhError, GitHubGateway
from app.factory.rebase import RebaseController
from app.factory.store import ConcurrentModificationError, IllegalTransition

logger = logging.getLogger(__name__)

# 旧 result prose 镜像解析正则（#76 起无使用方：_pr_number /
# _last_review_head 已切 facts_for 类型化列）；死代码待 #77 删除。
_HEAD_RE = re.compile(r"head_sha=([0-9a-fA-F]+)")
_PR_NUM_RE = re.compile(r"number=(\d+)")


# #7 Part 2：合并占用租约（跨重启）：单实例部署由本进程独占持租；
# 重启后内存层清空，DB 租约仍保持 (repo, base) 串行合并；
# TTL 兜底防租约卡死（超期可被抢占）。
LEASE_HOLDER = "factory"
LEASE_TTL_S = 86400.0


def _lease_resource(repo: str, base_ref: str) -> str:
    """租约资源键：merge:<repo>:<base_ref>（每个目标分支一把租约）。"""
    return f"merge:{repo}:{base_ref}"


class MergeController:
    """issue 合并入口（WAITING_CI 合格性重读 + head 锁定合并）。"""

    def __init__(self, store: Any, gateway: GitHubGateway,
                 merge_method: str = "merge", *,
                 rebase: RebaseController | None = None,
                 reporter: Any = None,
                 post_merge_hook: Callable[[str, str], Awaitable[None]] | None = None,
                 campaign_gate: Any = None) -> None:
        self._store = store
        self._gw = gateway
        self._merge_method = merge_method
        # 票 22：终态报告 reporter（可选；None=不回推）
        # T23b: 可选 rebase 控制器（maybe_rebase 使用；None=未接）
        self._rebase = rebase
        self._reporter = reporter
        # #70：合并后审计钩子 (repo_id, head_sha) → awaitable（异常隔离，
        # 永不影响合并主链）；合并前测试战役门禁（gate_verdict 协议对象）
        self._post_merge_hook = post_merge_hook
        self._campaign_gate = campaign_gate
        # (repo, base_ref) 串行合并锁（FIFO）；_held = 合并后验证期（T13 消费）
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._held: set[tuple[str, str]] = set()

    # ---------- 对外 API ----------

    async def attempt_merge(self, issue_id: str, *,
                            dry_run: bool = False) -> dict[str, Any]:
        """尝试合并：合格性重读全过才发起；默认 auto_merge 关闭停 MERGE_READY。

        返回 dict：merged / reason /（dry_run 时 argv / 成功时 head_sha）。
        所有拒绝记 merge_refused 事件（fail-closed，不抛异常）。
        """
        issue = await self._store.get_issue(issue_id)
        if issue is None:
            return {"merged": False, "reason": "issue-missing"}
        repo = issue["repo_id"]
        proj = await self._store.get_project(repo)
        if proj is None:
            return {"merged": False, "reason": "project-missing"}
        base_ref = proj["base_ref"]
        # #2 P0：必需检查集合显式声明（pre_merge 组）；未配置 → 拒绝判绿
        # #7 Part 2：条目可携带来源 app id；str 条目 → 未配置，fail-closed
        entries = proj["required_checks"]["pre_merge"]
        app_map = required_app_map(entries)
        required = set(app_map)
        # T13 熔断闸门：仓库级熔断激活 → 拒绝新合并（闸门先于合并锁获取）
        if await self._store.is_integration_breaker_active(repo):
            return await self._refuse(issue, "breaker-set")
        async with self._lock_for(repo, base_ref):
            refusal = await self._serialization_refusal(issue, repo, base_ref)
            if refusal is not None:
                return refusal
            pr_number, head, refused = await self._eligibility(
                issue, base_ref, required, app_ids=app_map)
            if refused is not None:
                code, detail = refused
                return await self._refuse(issue, code, detail)
            # #70 合并前门禁：确认 CRITICAL 阻断；确认 HIGH 只记警告放行；
            # 门禁自身异常 fail-open（记审计事件，不停合并主链）
            refused_gate = await self._campaign_gate_check(issue, head)
            if refused_gate is not None:
                return await self._refuse(
                    issue, "campaign-gate-critical",
                    detail=(f"campaign={refused_gate.get('campaign_id')};"
                            f"blocking={len(refused_gate['blocking'])}"))
            return await self._perform_merge(
                issue, base_ref, pr_number, head, dry_run)

    async def _serialization_refusal(self, issue: dict[str, Any],
                                     repo: str,
                                     base_ref: str) -> dict[str, Any] | None:
        """合并串行化预检：内存锁 / DB 租约 / 他单 MERGING / 状态门。

        全部通过返回 None；否则返回拒绝结果 dict（已记 merge_refused 事件）。
        """
        if (repo, base_ref) in self._held:
            return await self._refuse(issue, "prior-base-in-progress")
        # #7 Part 2：租约层（跨重启）：重启后内存层空，DB 持久租约
        # 仍保持 (repo, base) 串行——仅持租者可释放。
        holder = await self._store.lease_holder(
            _lease_resource(repo, base_ref))
        if holder is not None:
            return await self._refuse(
                issue, "prior-base-in-progress",
                detail=f"lease-holder={holder}")
        for other in await self._store.list_issues(repo, state="MERGING"):
            if other["issue_id"] != issue["issue_id"]:
                return await self._refuse(issue, "prior-merge-in-progress")
        if issue["state"] != "WAITING_CI":
            return await self._refuse(
                issue, f"state-{issue['state'].lower()}")
        return None

    async def _campaign_gate_check(self, issue: dict[str, Any],
                                   head: str) -> dict[str, Any] | None:
        """跑测试战役门禁；返回 blocking 字典（需阻断）或 None（放行）。"""
        if self._campaign_gate is None:
            return None
        repo = issue["repo_id"]
        gate = None
        try:
            gate = await self._campaign_gate.gate_verdict(repo, head)
        except Exception as exc:
            logger.exception("campaign gate failed for %s@%s", repo, head)
            await self._store.append_event(
                "merge_refused", issue["issue_id"], issue["state"],
                issue["state"],
                idem_key=(f"campaign-gate-error:"
                          f"{issue['issue_id']}:{head}"),
                result=f"campaign-gate-error;{str(exc)[-120:]}")
        if gate is None:
            return None
        if gate.get("warning"):
            await self._store.append_event(
                "merge_warning", issue["issue_id"],
                issue["state"], issue["state"],
                idem_key=(f"merge-warning:{issue['issue_id']}:"
                          f"{head}"),
                result=("campaign-gate-warning;"
                        f"campaign={gate.get('campaign_id')};"
                        f"warning={len(gate['warning'])}"))
        if gate.get("blocking"):
            return gate
        return None

    async def release_after_verify(self, issue_id: str) -> bool:
        """T13 base 验证完成钩子：释放该 issue 所属 (repo, base) 的合并锁。"""
        issue = await self._store.get_issue(issue_id)
        if issue is None:
            return False
        proj = await self._store.get_project(issue["repo_id"])
        if proj is None:
            return False
        key = (issue["repo_id"], proj["base_ref"])
        was = key in self._held
        self._held.discard(key)
        # #7 Part 2：DB 租约一并释放（跨重启）；内存层曾持有或
        # DB 层释放成功即视为已释放。
        released = await self._store.release_lease(
            _lease_resource(*key), LEASE_HOLDER)
        return was or released

    async def maybe_rebase(self, issue_id: str) -> dict[str, Any]:
        """T23b：合并前 rebase 预探测——base 领先 1..max_cost 提交才 rebase。

        返回 dict：rebased / reason。rebased=True 表示已完成 rebase（issue
        回到 WAITING_CI）；rebased=False 表示无需/无法/跳过，调用方照常走
        attempt_merge。未接 rebase 控制器返回 rebase-unwired。
        """
        if self._rebase is None:
            return {"rebased": False, "reason": "rebase-unwired"}
        issue = await self._store.get_issue(issue_id)
        if issue is None:
            return {"rebased": False, "reason": "issue-missing"}
        cost = await self._rebase.probe_cost(issue_id)
        if cost is None:
            return {"rebased": False, "reason": "probe-undeterminable"}
        if cost == 0:
            return {"rebased": False, "reason": "base-unmoved"}
        if cost > self._rebase.max_cost:
            await self._store.append_event(
                "rebase_skipped", issue_id, issue["state"], issue["state"],
                idem_key=f"rebase-skip:{issue_id}:{cost}",
                result=f"cost-exceeded;cost={cost};max={self._rebase.max_cost}")
            return {"rebased": False, "reason": "cost-exceeded"}
        if issue["state"] == "WAITING_CI":
            try:
                await self._store.transition_issue(
                    issue_id, "MERGE_READY",
                    idem_key=f"rebase-prep:{issue_id}:{cost}")
            except (IllegalTransition, ConcurrentModificationError):
                pass  # 并发已推进或状态不符：交给 attempt_merge 重读
        return await self._rebase.run(issue_id)

    # ---------- 合格性重读 ----------

    async def _eligibility(self, issue: dict[str, Any], base_ref: str,
                           required: set[str],
                           app_ids: dict[str, int | None] | None = None
                           ) -> tuple[int | None, str | None,
                                      tuple[str, str | None] | None]:
        """按序重读合格性：返回 (pr_number, head, 拒绝码)；拒绝码 None 即全过。

        required：#2 P0 显式必需检查集合（pre_merge 组）；空集合 → 拒判绿。
        app_ids：#7 Part 2 期望来源身份映射（必需名 → 期望 app id）；
        未配置/不匹配均落 pending 桶（fail-closed，不判绿也不熔断）。
        """
        issue_id = issue["issue_id"]
        pr_number = await self._pr_number(issue_id)
        if pr_number is None:
            return None, None, ("pr-number-missing", None)
        try:
            pr = await self._gw.read_pr(issue["repo_id"], pr_number)
        except GhError:
            # 读 PR 失败（限流/网络/未登录）→ fail-closed 拒绝并记事件，不抛异常（验收框 2）
            return pr_number, None, ("pr-read-failed", None)
        code, head = self._pr_gate(pr, base_ref)
        if code is not None:
            return pr_number, None, (code, None)
        code, detail = await self._checks_gate(
            issue["repo_id"], head, required, app_ids=app_ids)
        if code is not None:
            return pr_number, head, (code, detail)
        code, detail = await self._verdict_gate(issue_id, head)
        if code is not None:
            return pr_number, head, (code, detail)
        return pr_number, head, None

    @staticmethod
    def _pr_gate(pr: dict | None,
                 base_ref: str) -> tuple[str | None, str | None]:
        """PR 侧静态门：返回 (拒绝码, head)；拒绝码 None 时 head 必有。"""
        if pr is None:
            return "pr-missing", None
        if pr.get("state") != "open":
            return "pr-not-open", None
        if pr.get("draft"):
            return "pr-draft", None
        if (pr.get("base") or {}).get("ref") != base_ref:
            return "base-mismatch", None
        if pr.get("mergeable") is not True:
            return "mergeable-not-confirmed", None
        head = (pr.get("head") or {}).get("sha")
        if not head:
            return "head-missing", None
        return None, head

    async def _checks_gate(self, repo: str, head: str,
                           required: set[str],
                           app_ids: dict[str, int | None] | None = None
                           ) -> tuple[str | None, str | None]:
        """#2 P0 判绿门禁：必需集合显式、fail-closed、精确 head SHA。

        - 必需集合未配置（空）→ 拒判绿（不靠猜）；
        - 未知 / 缺失 / 过期（非当前 head 的结论）/ SHA 不匹配 → 拒；
        - 终态失败（failed 桶）→ checks-failed；
        - 其余（pending/nonpass/missing/...）→ checks-pending。
        - app_ids 给定时按来源 app 身份校验（#7 Part 2）：wrong-app / no-app /
          app-unconfigured 均落 checks-pending（不判绿、不熔断）。
        """
        if not required:
            return "checks-unconfigured", f"head={head}"
        try:
            runs = await self._gw.read_checks(repo, head)
        except GhError:
            return "checks-read-failed", f"head={head}"
        verdict = evaluate_checks(required, runs, expected_sha=head,
                                  app_ids=app_ids)
        if verdict["ok"]:
            return None, None
        if any(v == "failed" for v in verdict["problems"].values()):
            return "checks-failed", verdict["detail"]
        return "checks-pending", verdict["detail"]

    async def _verdict_gate(self, issue_id: str,
                            head: str) -> tuple[str | None, str | None]:
        verdict_head = await self._last_review_head(issue_id)
        if verdict_head is None:
            return "no-review-passed", None
        if verdict_head != head:
            return ("verdict-head-mismatch",
                    f"verdict={verdict_head};current={head}")
        return None, None

    # ---------- 合并执行 ----------

    async def _perform_merge(self, issue: dict[str, Any], base_ref: str,
                             pr_number: int, head: str,
                             dry_run: bool) -> dict[str, Any]:
        issue_id = issue["issue_id"]
        repo = issue["repo_id"]
        if dry_run:
            argv = await self._gw.merge_pr(
                repo, pr_number, head_commit=head,
                method=self._merge_method, dry_run=True)
            assert argv is not None
            await self._store.append_event(
                "merge_dry_run", issue_id, issue["state"], issue["state"],
                idem_key=f"merge-dry-run:{issue_id}:{head}",
                result="argv=" + " ".join(argv))
            return {"merged": False, "reason": "dry-run", "argv": list(argv)}
        flags = await self._store.get_feature_flags(repo)
        if not flags.get("auto_merge"):
            await self._store.transition_issue(
                issue_id, "MERGE_READY",
                idem_key=f"merge-ready:{issue_id}:{head}")
            await self._store.append_event(
                "merge_ready", issue_id, issue["state"], "MERGE_READY",
                idem_key=f"merge-ready-event:{issue_id}:{head}",
                result=f"pr={pr_number};head={head};auto-merge-disabled")
            return {"merged": False, "reason": "auto-merge-disabled"}
        return await self._auto_merge(issue, base_ref, pr_number, head)

    async def _auto_merge(self, issue: dict[str, Any], base_ref: str,
                          pr_number: int, head: str) -> dict[str, Any]:
        issue_id = issue["issue_id"]
        repo = issue["repo_id"]
        merge = await self._store.record_merge(
            repo, base_ref, pr_number, head,
            issue_id=issue_id,
            idem_key=f"merge-recorded:{issue_id}:{head}")
        # 两段迁移：状态机禁止 WAITING_CI→MERGING 直连（先 MERGE_READY 再 MERGING）
        await self._store.transition_issue(
            issue_id, "MERGE_READY",
            idem_key=f"merge-ready:{issue_id}:{head}")
        await self._store.transition_issue(
            issue_id, "MERGING",
            idem_key=f"merging:{issue_id}:{head}")
        await self._store.append_event(
            "merge_started", issue_id, "MERGE_READY", "MERGING",
            idem_key=f"merge-started:{issue_id}:{head}",
            result=f"pr={pr_number};head={head}")
        try:
            await self._gw.merge_pr(repo, pr_number, head_commit=head,
                                    method=self._merge_method)
        except GhError as exc:
            return await self._merge_failed(merge, issue, head, str(exc))
        return await self._post_merge_check(merge, issue, base_ref,
                                            pr_number, head)

    async def _merge_failed(self, merge: dict[str, Any],
                            issue: dict[str, Any], head: str,
                            reason: str) -> dict[str, Any]:
        issue_id = issue["issue_id"]
        await self._store.set_merge_state(
            merge["merge_id"], "failed",
            idem_key=f"merge-failed:{issue_id}:{head}")
        await self._store.transition_issue(
            issue_id, "BLOCKED",
            idem_key=f"merge-failed:{issue_id}:{head}")
        await self._store.append_event(
            "merge_failed", issue_id, "MERGING", "BLOCKED",
            idem_key=f"merge-failed-event:{issue_id}:{head}",
            result=reason[-120:])
        return {"merged": False, "reason": "merge-failed"}

    async def _post_merge_check(self, merge: dict[str, Any],
                                issue: dict[str, Any], base_ref: str,
                                pr_number: int, head: str) -> dict[str, Any]:
        issue_id = issue["issue_id"]
        repo = issue["repo_id"]
        try:
            post = await self._gw.read_pr(repo, pr_number)
        except GhError:
            post = None  # 复读失败 = 结果不确定，走下方 uncertain 路径
        merged_sha = (post or {}).get("merge_commit_sha")
        if not self._merge_confirmed(post, merged_sha):
            # 结果不确定：不重触发，交 T15 重启核对
            await self._store.set_merge_state(
                merge["merge_id"], "uncertain",
                idem_key=f"merge-uncertain:{issue_id}:{head}")
            await self._store.transition_issue(
                issue_id, "BLOCKED",
                idem_key=f"merge-uncertain:{issue_id}:{head}")
            await self._store.append_event(
                "merge_uncertain", issue_id, "MERGING", "BLOCKED",
                idem_key=f"merge-uncertain-event:{issue_id}:{head}",
                result=f"pr={pr_number};head={head}",
                pr_number=pr_number, head_sha=head)
            # 票 22：终态 BLOCKED 回推（fail 隔离，见 reporting.py）
            if self._reporter is not None:
                await self._reporter.report_issue(issue_id)
            return {"merged": False, "reason": "merge-uncertain"}
        # #75 Q8：merged_sha（合并提交 sha）落合并台账（merge 结果唯一
        # owner）；merged 事件本身保持纯迁移证据（不带类型化列）。
        await self._store.set_merge_state(
            merge["merge_id"], "merged",
            idem_key=f"merge-merged:{issue_id}:{head}",
            merged_sha=merged_sha)
        await self._store.transition_issue(
            issue_id, "VERIFYING_BASE",
            idem_key=f"verifying-base:{issue_id}:{head}")
        await self._store.append_event(
            "merged", issue_id, "MERGING", "VERIFYING_BASE",
            idem_key=f"merged:{issue_id}:{head}",
            result=f"sha={merged_sha};pr={pr_number}")
        self._held.add((repo, base_ref))
        # #7 Part 2：占用租约持久化（跨重启）：confirmed 合并才持租，
        # 直到 release_after_verify 释放；uncertain/failed 路径不持租。
        await self._store.acquire_lease(
            _lease_resource(repo, base_ref), LEASE_HOLDER, LEASE_TTL_S)
        # #70 合并后审计：异步派发测试战役（钩子内部已兜底，永不影响合并链）
        if self._post_merge_hook is not None:
            try:
                await self._post_merge_hook(repo, head)
            except Exception:
                logger.exception("post-merge hook failed for %s@%s",
                                 repo, head)
        return {"merged": True, "head_sha": head,
                "merge_commit_sha": merged_sha}

    @staticmethod
    def _merge_confirmed(post: dict | None,
                         merged_sha: str | None) -> bool:
        """合并后复读确认（T17 run-3）：接受两种真实 PR 形状。

        - legacy 形状（测试 fake）：state == "merged"
        - 真实 gh api 形状（T17 run-3 发现）：已合并 PR 的
          state == "closed" + merged is True；两种形状均要求
          merge_commit_sha 非空，否则仍判 uncertain（fail-closed）。
        """
        if post is None or not merged_sha:
            return False
        if post.get("state") == "merged":
            return True
        return post.get("state") == "closed" and post.get("merged") is True

    # ---------- 内部 ----------

    def _lock_for(self, repo: str, base_ref: str) -> asyncio.Lock:
        key = (repo, base_ref)
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def _refuse(self, issue: dict[str, Any], code: str,
                      detail: str | None = None) -> dict[str, Any]:
        await self._store.append_event(
            "merge_refused", issue["issue_id"], issue["state"], issue["state"],
            idem_key=f"merge-refused:{issue['issue_id']}:{code}",
            result=code if detail is None else f"{code};{detail}")
        return {"merged": False, "reason": code}

    async def _pr_number(self, issue_id: str) -> int | None:
        """#76：最新 pr_open PR 号经事实快照读取（类型化列，非 prose）。"""
        facts = await self._store.facts_for(issue_id)
        return facts["pr_number"]

    async def _last_review_head(self, issue_id: str) -> str | None:
        """#76：评审 head 经事实快照读取（review_head=最新带 head 的评审
        事件）。等价性：本门只在 WAITING_CI/MERGE_READY 可达态评估，
        created/failed 评审事件必然伴随迁出这些状态，故与旧「最新
        review_passed head」同值（详见 PR 说明）。"""
        facts = await self._store.facts_for(issue_id)
        return facts["review_head"]
