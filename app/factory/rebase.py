"""T14 近合并 rebase 与冲突处理——受控 rebase 自己分支（单写者 + 成本阈值）。

设计（交接文档 §8.2 + 工单 14 四个验收框）：
- 近合并判定（rebase 成本阈值，可查）：用 `git rev-list --count HEAD..origin/<base>`
  数 base 领先 head 的提交数：
  - 0 → base 未动，跳过（no-op）；
  - 1..MAX_BASE_COST（默认 3）→ 近合并候选，执行受控 rebase；
  - >MAX_BASE_COST → rebase 成本过高，跳过（交合并队列/人工），避免 CI 风暴。
- 单写者：全程持有 worktree 租约 wt:{issue}；租约被他人持有即拒绝并记
  rebase_refused 事件（验收框 1）。
- 推送形状：`git push --force-with-lease=refs/heads/<branch>:<旧远端SHA> origin <branch>`，
  branch 必须精确匹配 issue 分支（形状校验与构造归 branch_names，#89 单一
  owner；只推自己的分支，绝不 force-push
  集成分支）（验收框 2）。旧远端 SHA 取 `git ls-remote origin <branch>`；取不到
  即 fail-closed，不发起 force push。
- 冲突：`git rebase --abort` 复原现场，任务 → BLOCKED + rebase_conflict 事件，
  等人工决策（验收框 3）；push 失败同样 abort 并 BLOCKED（rebase_push_failed）。
- 成功：任务 → WAITING_CI + rebase_pushed 事件（新 SHA 必须重跑 CI，A07）。
- gateway 为预留参数（T17 E2E 钩子可复读 PR 活状态）；本流程纯本地 git 调用。
"""
from __future__ import annotations

from typing import Any

from app.factory.branch_names import ISSUE_BRANCH_RE, issue_branch
from app.factory.github import GitHubGateway
from app.factory.worktrees import ACTIVE_STATES, GitRunner

#: 近合并成本阈值：base 领先 1..3 个提交才 rebase；>3 跳过（模块 doc 细节见上）。
MAX_BASE_COST = 3


class RebaseController:
    """近合并 rebase 入口（MERGE_READY → NEEDS_REBASE → WAITING_CI / BLOCKED）。"""

    def __init__(self, store: Any, gateway: GitHubGateway | None,
                 git: GitRunner, *, holder: str = "rebase",
                 lease_ttl: float = 300.0,
                 max_base_cost: int = MAX_BASE_COST) -> None:
        self._store = store
        self._gw = gateway
        self._git = git
        self._holder = holder
        self._lease_ttl = lease_ttl
        self._max_cost = max_base_cost

    # ---------- 对外 API ----------

    async def run(self, issue_id: str) -> dict[str, Any]:
        """执行一次受控 rebase；返回 dict：rebased / reason /（cost, old_sha）。

        所有拒绝 fail-closed：记 rebase_refused 事件，不抛异常。
        """
        issue = await self._store.get_issue(issue_id)
        if issue is None:
            return {"rebased": False, "reason": "issue-missing"}
        if issue["state"] != "MERGE_READY":
            return await self._refuse(issue, f"state-{issue['state'].lower()}")
        proj = await self._store.get_project(issue["repo_id"])
        if proj is None:
            return await self._refuse(issue, "project-missing")
        resource = f"wt:{issue_id}"
        if not await self._store.acquire_lease(
                resource, self._holder, self._lease_ttl):
            holder = await self._store.lease_holder(resource)
            return await self._refuse(issue, "lease-busy", f"holder={holder}")
        try:
            return await self._run_locked(issue, proj)
        finally:
            await self._store.release_lease(resource, self._holder)

    @property
    def max_cost(self) -> int:
        """近合并成本上限(可配)。"""
        return self._max_cost

    async def probe_cost(self, issue_id: str) -> int | None:
        """零副作用预探测：返回 base 领先 HEAD 的提交数；不可判定返回 None。"""
        issue = await self._store.get_issue(issue_id)
        if issue is None or issue["state"] not in ("WAITING_CI", "MERGE_READY"):
            return None
        proj = await self._store.get_project(issue["repo_id"])
        if proj is None:
            return None
        active = [r for r in await self._store.list_worktrees(issue_id)
                  if r.get("state") in ACTIVE_STATES]
        if len(active) != 1:
            return None
        rec = active[0]
        branch = str(rec.get("branch") or "")
        expected = issue_branch(issue["gh_issue_number"])
        if branch != expected:
            return None
        wt = rec["path"]
        base_ref = proj["base_ref"]
        r = await self._git.run(["-C", wt, "fetch", "origin", base_ref])
        if not r.ok:
            return None
        r = await self._git.run(
            ["-C", wt, "rev-list", "--count",
             f"HEAD..origin/{base_ref}"])
        if not r.ok:
            return None
        return int((r.stdout or "0").strip() or "0")

    # ---------- 租约内执行 ----------

    async def _run_locked(self, issue: dict[str, Any],
                          proj: dict[str, Any]) -> dict[str, Any]:
        issue_id = issue["issue_id"]
        base_ref = proj["base_ref"]
        expected = issue_branch(issue["gh_issue_number"])
        active = [r for r in await self._store.list_worktrees(issue_id)
                  if r.get("state") in ACTIVE_STATES]
        if len(active) != 1:
            return await self._refuse(
                issue, "no-single-worktree", f"active={len(active)}")
        rec = active[0]
        branch = str(rec.get("branch") or "")
        if ISSUE_BRANCH_RE.fullmatch(branch) is None or branch != expected:
            return await self._refuse(
                issue, "unsafe-branch",
                f"branch={branch};expected={expected}")
        wt = rec["path"]
        r = await self._git.run(["-C", wt, "fetch", "origin", base_ref])
        if not r.ok:
            return await self._refuse(issue, "fetch-failed", self._tail(r))
        r = await self._git.run(
            ["-C", wt, "rev-list", "--count", f"HEAD..origin/{base_ref}"])
        if not r.ok:
            return await self._refuse(issue, "cost-unknown", self._tail(r))
        cost = int((r.stdout or "0").strip() or "0")
        skip = await self._skip_check(issue, cost)
        if skip is not None:
            return skip
        return await self._rebase_and_push(issue, wt, base_ref, branch, cost)

    async def _skip_check(self, issue: dict[str, Any],
                          cost: int) -> dict[str, Any] | None:
        """成本门：0 与 >max 均跳过（记 rebase_skipped）；1..max 放行返回 None。"""
        issue_id = issue["issue_id"]
        if cost == 0:
            await self._store.append_event(
                "rebase_skipped", issue_id, issue["state"], issue["state"],
                idem_key=f"rebase-skipped:{issue_id}:0", result="base-unmoved")
            return {"rebased": False, "reason": "base-unmoved", "cost": 0}
        if cost > self._max_cost:
            await self._store.append_event(
                "rebase_skipped", issue_id, issue["state"], issue["state"],
                idem_key=f"rebase-skipped:{issue_id}:{cost}",
                result=f"cost-exceeded;cost={cost};max={self._max_cost}")
            return {"rebased": False, "reason": "cost-exceeded", "cost": cost}
        return None

    async def _rebase_and_push(self, issue: dict[str, Any], wt: str,
                               base_ref: str, branch: str,
                               cost: int) -> dict[str, Any]:
        issue_id = issue["issue_id"]
        await self._store.transition_issue(
            issue_id, "NEEDS_REBASE", idem_key=f"rebase-start:{issue_id}")
        r = await self._git.run(["-C", wt, "ls-remote", "origin", branch])
        old_sha = ""
        lines = (r.stdout or "").splitlines()
        if lines:
            old_sha = lines[0].split("\t")[0].strip()
        if not r.ok or not old_sha:
            await self._block(
                issue, "rebase_push_failed", f"lease-sha-missing;branch={branch}")
            return {"rebased": False, "reason": "lease-sha-missing", "cost": cost}
        r = await self._git.run(["-C", wt, "rebase", f"origin/{base_ref}"])
        if not r.ok:
            await self._git.run(["-C", wt, "rebase", "--abort"])
            await self._block(issue, "rebase_conflict",
                              f"cost={cost};{self._tail(r)}")
            return {"rebased": False, "reason": "conflict", "cost": cost}
        r = await self._git.run(
            ["-C", wt, "push",
             f"--force-with-lease=refs/heads/{branch}:{old_sha}",
             "origin", branch])
        if not r.ok:
            await self._git.run(["-C", wt, "rebase", "--abort"])
            await self._block(
                issue, "rebase_push_failed", f"old={old_sha};{self._tail(r)}")
            return {"rebased": False, "reason": "push-failed", "cost": cost}
        await self._store.transition_issue(
            issue_id, "WAITING_CI", idem_key=f"rebase-done:{issue_id}")
        await self._store.append_event(
            "rebase_pushed", issue_id, "NEEDS_REBASE", "WAITING_CI",
            idem_key=f"rebase-pushed:{issue_id}:{old_sha}",
            result=f"old={old_sha};cost={cost};branch={branch}")
        return {"rebased": True, "reason": "ok", "cost": cost,
                "old_sha": old_sha}

    # ---------- 内部 ----------

    async def _block(self, issue: dict[str, Any], kind: str,
                     detail: str) -> None:
        issue_id = issue["issue_id"]
        await self._store.transition_issue(
            issue_id, "BLOCKED", idem_key=f"rebase-blocked:{issue_id}")
        await self._store.append_event(
            kind, issue_id, "NEEDS_REBASE", "BLOCKED",
            idem_key=f"{kind.replace('_', '-')}:{issue_id}", result=detail)

    async def _refuse(self, issue: dict[str, Any], code: str,
                      detail: str | None = None) -> dict[str, Any]:
        await self._store.append_event(
            "rebase_refused", issue["issue_id"], issue["state"], issue["state"],
            idem_key=f"rebase-refused:{issue['issue_id']}:{code}",
            result=code if detail is None else f"{code};{detail}")
        return {"rebased": False, "reason": code}

    @staticmethod
    def _tail(r: Any) -> str:
        return ((getattr(r, "stderr", "") or getattr(r, "stdout", ""))
                or "").strip()[-200:]