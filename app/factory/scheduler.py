"""T08 单 issue 垂直切片调度器：ready 判定 → 派发 → 独立 PR。

把平台四个冻结模块（FactoryStore / GitHubGateway / WorktreeManager /
TaskManager）拼成"一 issue 一 PR"垂直切片（工单 08 验收框 1–5）。
本模块是唯一创建 Codex 开发任务的地方（验收框 5/6：写任务显式
writes_authorized=True，非写任务走 TaskManager 默认；不触碰
app/adapters/，CodexAdapter 调用方式零差异）。

流程：evaluate_readiness（state/flag/deps/base_ci 四项）→ dispatch
（claim → worktree → task_created 事件 → DEVELOPING）→ 任务 completed →
finish_dev_task（push → 一 issue 一 PR → PR_OPEN）；任务 failed /
push 或 PR 失败 → BLOCKED。所有状态迁移 CAS + 事件幂等键；重启后
_recover_task_issue 从 task_created 事件流水回填 task→issue 映射
（正式核对留 T15）。
T10 滚动并发 ≤ rolling_limit（默认 2）：任务终态后 poll 自动补位 +
容量门（工厂在飞额度只数工厂 issue，独立于平台 Dispatcher 任务池上限）。
"""
from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from app.factory.dependency import DependencyError
from app.factory.github import GhError, GitHubGateway, redact_secrets
from app.factory.store import FactoryStore, IllegalTransition
from app.factory.worktrees import (
    GitRunner,
    SubprocessGitRunner,
    WorktreeError,
    WorktreeManager,
)
from app.task_manager import TaskManager

logger = logging.getLogger(__name__)

#: 内置 Captain 身份（source_scope=builtin → 初始 trusted+available，幂等登记）
CAPTAIN_AGENT_ID = "codex:captain"
CAPTAIN_DESCRIPTOR: dict[str, Any] = {
    "agent_id": CAPTAIN_AGENT_ID,
    "engine": "codex",
    "engine_profile_id": "default",
    "name": "Codex Captain",
    "description": "软件工厂 Captain：在 issue worktree 内实现并本地 commit（不 push、不开 PR）",
    "source_scope": "builtin",
    "source_id": "captain",
    "invocation_mode": "direct",
    "profile_version": "builtin",
    "profile_hash": "builtin",
    "capabilities": {},
    "metadata": {"role": "captain"},
    "source_path": None,
}

#: 四项就绪检查的顺序（reason 取第一个失败项的 evidence）
CHECK_ORDER = ("state", "flag", "dependencies", "base_ci")

#: task_created 事件 result 字段中的 task_id（T + 12 位小写 hex，与 TaskManager 生成格式一致）
_TASK_CREATED_RESULT = re.compile(r"task_id=(T[0-9a-f]{12})")

#: T10 滚动并发：在飞状态集合（容量只数工厂 issue，不数 Dispatcher 任务池）
_INFLIGHT_STATES = ("CLAIMED", "DEVELOPING")

#: 依赖解析回调（DependencyGate.unresolved；None = 未接，deps 检查直接放行）
DependencyCheck = Callable[[str, int], Awaitable[list[int]]]


async def ensure_captain_identity(catalog: Any) -> dict[str, Any]:
    """幂等把内置 Captain 登记进 AgentCatalog（builtin → trusted+available）。"""
    return await catalog.upsert_agent(CAPTAIN_DESCRIPTOR, change_kind="metadata")


def captain_instruction(*, repo_id: str, gh_issue_number: int,
                        branch: str, worktree_path: str) -> str:
    """Captain 任务的工作单提示词（执行面严格限定在 issue worktree 内）。"""
    return "\n".join([
        f"实现 {repo_id}#{gh_issue_number}（软件工厂 Captain 工作单）：",
        f"1. 在 {worktree_path} 中阅读并实现 {repo_id} 的 issue #{gh_issue_number}。",
        (f"2. 只在 {worktree_path}（分支 {branch}）内工作：不 push、不开 PR、"
        "不改其它分支、不碰凭据 / .env / CI 配置。"),
        ("3. 完成后本地 commit：Conventional Commits + 中文描述"
        "（例：feat(factory): T08 单 issue 垂直切片——ready 判定 → 派发 → 独立 PR）。"),
    ])


class SchedulerError(RuntimeError):
    """工厂调度器领域错误（项目/issue 配置缺失）。"""


class FactoryScheduler:
    """单 issue 垂直切片调度器：检查 → 认领 → worktree → Codex 任务 → PR。"""

    def __init__(self, store: FactoryStore, gateway: GitHubGateway,
                 worktrees: WorktreeManager, task_manager: TaskManager, *,
                 git_runner: GitRunner | None = None, agent_id: str = CAPTAIN_AGENT_ID,
                 dependency_check: DependencyCheck | None = None,
                 rolling_limit: int = 2) -> None:
        self._store = store
        self._gateway = gateway
        self._worktrees = worktrees
        self._task_manager = task_manager
        self._git = git_runner or SubprocessGitRunner()
        self._agent_id = agent_id
        self._dependency_check = dependency_check
        self._task_issue: dict[str, str] = {}
        self._rolling_limit = max(1, int(rolling_limit))
        self._poll_lock = asyncio.Lock()

    # ---------- 就绪判定 ----------

    async def evaluate_readiness(self, issue_id: str) -> dict[str, Any]:
        """四项检查 state/flag/deps/base_ci；reason 为第一个失败项的 evidence。"""
        issue = await self._store.get_issue(issue_id)
        if issue is None:
            return {"ready": False, "issue_id": issue_id,
                    "checks": {}, "reason": "issue not found"}
        repo = issue["repo_id"]
        proj = await self._store.get_project(repo)
        if proj is None:
            raise SchedulerError(f"project {repo} 未登记")

        checks: dict[str, dict[str, Any]] = {}
        state_ok = issue["state"] == "READY"
        checks["state"] = {"pass": state_ok,
                          "evidence": f"issue state={issue['state']}"}

        flag = await self._store.is_factory_enabled(repo)
        checks["flag"] = {"pass": flag,
                          "evidence": f"factory flag enabled={flag} for {repo}"}

        if self._dependency_check is None:
            checks["dependencies"] = {"pass": True, "evidence": "T09 依赖 DAG 未接"}
        else:
            try:
                open_deps = await self._dependency_check(repo, issue["gh_issue_number"])
            except DependencyError as exc:
                checks["dependencies"] = {
                    "pass": False,
                    "evidence": (f"dependency validation failed ({exc.reason}): "
                                 f"{exc.detail}"),
                }
            else:
                checks["dependencies"] = {
                    "pass": not open_deps,
                    "evidence": (f"unresolved dependencies: {open_deps}" if open_deps
                                 else "no unresolved dependencies"),
                }

        runs = await self._gateway.read_checks(repo, proj["base_ref"])
        failed = [r for r in runs if r.get("conclusion") == "failure"]
        # stale=检查结论失效 并入 pending（保守闸门）；neutral=跑过非失败 不拦
        pending = [r for r in runs if r.get("conclusion") in (None, "stale")]
        ci_ok = not failed and not pending
        checks["base_ci"] = {
            "pass": ci_ok,
            "evidence": (f"base_ref={proj['base_ref']} checks total={len(runs)} "
                         f"failure={len(failed)} pending={len(pending)}"),
        }

        reason = None
        for name in CHECK_ORDER:
            if not checks[name]["pass"]:
                reason = checks[name]["evidence"]
                break
        return {"ready": reason is None, "issue_id": issue_id,
                "checks": checks, "reason": reason}

    # ---------- 派发 ----------

    async def _rolling_gate(self, issue_id: str) -> dict[str, Any] | None:
        """T10 容量门：在飞 ≥ 上限 → 记 dispatch_refused 记账事件并返回拒绝结果；None=放行。"""
        inflight = await self.inflight_count()
        if inflight < self._rolling_limit:
            return None
        cur = await self._store.get_issue(issue_id)
        cur_state = cur["state"] if cur else "missing"
        reason = (f"rolling limit {self._rolling_limit} reached "
                  f"(in-flight={inflight})")
        await self._store.append_event(
            "dispatch_refused", issue_id, cur_state, cur_state,
            idem_key=f"dispatch-refused:{issue_id}:rolling-limit",
            result=reason)
        return {"dispatched": False, "issue_id": issue_id, "reason": reason}

    async def dispatch(self, issue_id: str) -> dict[str, Any]:
        """公开派发入口：滚动并发锁下串行，委托 _dispatch_locked。"""
        async with self._poll_lock:
            return await self._dispatch_locked(issue_id)

    async def _dispatch_locked(self, issue_id: str) -> dict[str, Any]:
        """容量门先于 ready 判定；非 ready 仅记 dispatch_refused 记账事件（不迁移）；
        ready 走 认领→worktree→Codex 任务→DEVELOPING。"""
        gated = await self._rolling_gate(issue_id)
        if gated is not None:
            return gated
        ev = await self.evaluate_readiness(issue_id)
        if not ev["ready"]:
            first_fail = next(
                (n for n in CHECK_ORDER if not ev["checks"].get(n, {}).get("pass")),
                "state")
            cur = await self._store.get_issue(issue_id)
            cur_state = cur["state"] if cur else "missing"
            # 记账事件（不迁移状态）：from/to 记 issue 当前状态
            await self._store.append_event(
                "dispatch_refused", issue_id, cur_state, cur_state,
                idem_key=f"dispatch-refused:{issue_id}:{first_fail}",
                result=ev["reason"])
            return {"dispatched": False, "issue_id": issue_id,
                    "reason": ev["reason"]}

        issue = await self._store.get_issue(issue_id)
        if issue is None:
            raise SchedulerError(f"issue {issue_id} 不存在")
        repo = issue["repo_id"]
        gh_no = issue["gh_issue_number"]
        proj = await self._store.get_project(repo)
        if proj is None:
            raise SchedulerError(f"project {repo} 未登记")

        try:
            await self._store.transition_issue(
                issue_id, "CLAIMED", idem_key=f"dispatch:{issue_id}")
        except IllegalTransition:
            return {"dispatched": False, "issue_id": issue_id,
                    "reason": f"issue {issue_id} 已认领/派发，拒绝重复"}

        branch = f"factory/issue-{gh_no}"
        path = str(Path(proj["worktree_root"]) / f"issue-{gh_no}")
        try:
            rec = await self._worktrees.create(
                issue_id, branch, path, proj["base_ref"],
                proj["local_clone_path"])
        except WorktreeError as exc:
            await self._store.transition_issue(
                issue_id, "BLOCKED", idem_key=f"worktree-failed:{issue_id}")
            await self._store.append_event(
                "worktree_failed", issue_id, "CLAIMED", "BLOCKED",
                idem_key=f"worktree-failed:{issue_id}",
                result=redact_secrets(str(exc))[-120:])
            return {"dispatched": False, "issue_id": issue_id,
                    "reason": f"worktree: {redact_secrets(str(exc))[-120:]}"}

        task = await self._task_manager.create_task(
            instruction=captain_instruction(
                repo_id=repo, gh_issue_number=gh_no,
                branch=branch, worktree_path=rec["path"]),
            engine="codex",
            workspace=rec["path"],
            writes_authorized=True,
            agent_id=self._agent_id,
        )
        task_id = task["task_id"]
        run_id = task["runs"][0]["run_id"]
        await self._store.append_event(
            "task_created", issue_id, "CLAIMED", "DEVELOPING",
            idem_key=f"task-created:{issue_id}",
            result=(f"task_id={task_id};run_id={run_id};"
                    f"branch={branch};worktree={rec['path']}"))
        await self._store.transition_issue(
            issue_id, "DEVELOPING", idem_key=f"dispatch-developing:{issue_id}")
        self._task_issue[task_id] = issue_id
        return {"dispatched": True, "issue_id": issue_id, "task_id": task_id,
                "run_id": run_id, "branch": branch, "worktree_path": rec["path"]}

    # ---------- 滚动并发（T10） ----------

    async def inflight_count(self) -> int:
        """在飞工厂 issue 数（CLAIMED + DEVELOPING），与 Dispatcher 任务池独立。

        显式 for 循环（不用 sum + 含 await 的生成器表达式）：后者会被 CPython
        编译为 async 生成器表达式，sum() 无法同步迭代而报
        'async_generator' object is not iterable。
        """
        total = 0
        for st in _INFLIGHT_STATES:
            total += len(await self._store.list_issues(state=st))
        return total

    async def poll(self) -> list[dict[str, Any]]:
        """稳定顺序扫描 + 容量门补位派发（唯一自动补位入口）。

        按 enabled 仓库 × READY issue（gh_issue_number 升序）扫描；任务终态
        （on_task_state）后调用，工厂任务结束释放额度即补位下一个。
        """
        async with self._poll_lock:
            results: list[dict[str, Any]] = []
            for project in await self._store.list_projects():
                repo_id = project["repo_id"]
                if not await self._store.is_factory_enabled(repo_id):
                    continue
                for issue in await self._store.list_issues(
                        repo_id, state="READY"):
                    r = await self._dispatch_locked(issue["issue_id"])
                    results.append(r)
                    if not r["dispatched"] and "rolling limit" in r.get("reason", ""):
                        break
            return results

    # ---------- 收尾（一 issue 一 PR） ----------

    async def finish_dev_task(self, issue_id: str, task_id: str) -> dict[str, Any]:
        """DEVELOPING 的 issue：push 分支 + 开 PR；非 DEVELOPING 零副作用 no-op。"""
        issue = await self._store.get_issue(issue_id)
        if issue is None or issue["state"] != "DEVELOPING":
            state = issue["state"] if issue else "missing"
            return {"finished": False, "issue_id": issue_id, "task_id": task_id,
                    "reason": f"issue state={state}，跳过"}
        repo = issue["repo_id"]
        gh_no = issue["gh_issue_number"]
        proj = await self._store.get_project(repo)
        if proj is None:
            raise SchedulerError(f"project {repo} 未登记")
        branch = f"factory/issue-{gh_no}"

        push = await self._git.run(
            ["-C", proj["local_clone_path"], "push", "-u", "origin", branch])
        if not push.ok:
            tail = redact_secrets(((push.stderr or push.stdout) or "").strip())[-120:]
            await self._store.transition_issue(
                issue_id, "BLOCKED", idem_key=f"push-failed:{issue_id}")
            await self._store.append_event(
                "push_failed", issue_id, "DEVELOPING", "BLOCKED",
                idem_key=f"push-failed:{issue_id}", result=tail)
            return {"finished": False, "issue_id": issue_id, "task_id": task_id,
                    "reason": f"push 失败: {tail}"}

        try:
            await self._store.transition_issue(
                issue_id, "PR_OPEN", idem_key=f"pr-open:{issue_id}")
        except IllegalTransition:
            return {"finished": False, "issue_id": issue_id, "task_id": task_id,
                    "reason": "issue 非 DEVELOPING，跳过"}
        try:
            pr = await self._gateway.create_pr(
                repo, title=f"[factory] #{gh_no} ({repo})",
                head=branch, base=proj["base_ref"],
                body=(f"软件工厂 Captain 自动工作单（一 issue 一 PR）。\n\n"
                      f"Closes #{gh_no}"))
        except GhError as exc:
            await self._store.transition_issue(
                issue_id, "BLOCKED", idem_key=f"pr-failed:{issue_id}")
            await self._store.append_event(
                "pr_failed", issue_id, "PR_OPEN", "BLOCKED",
                idem_key=f"pr-failed:{issue_id}",
                result=redact_secrets(str(exc))[-120:])
            pr_tail = redact_secrets(str(exc))[-120:]
            return {"finished": False, "issue_id": issue_id, "task_id": task_id,
                    "reason": f"PR 失败: {pr_tail}"}
        await self._store.append_event(
            "pr_open", issue_id, "PR_OPEN", "PR_OPEN",
            idem_key=f"pr-opened:{issue_id}",
            result=f"pr={pr['url']};number={pr['number']}")
        return {"finished": True, "issue_id": issue_id, "task_id": task_id,
                "pr_url": pr["url"], "pr_number": pr["number"]}

    # ---------- 失败与通知 ----------

    async def on_task_failed(self, issue_id: str, task_id: str, error: str) -> None:
        """开发任务失败：DEVELOPING → BLOCKED + 审计事件（幂等键去重）。"""
        issue = await self._store.get_issue(issue_id)
        if issue is None or issue["state"] != "DEVELOPING":
            return
        try:
            await self._store.transition_issue(
                issue_id, "BLOCKED", idem_key=f"task-failed:{issue_id}")
        except IllegalTransition:
            return
        await self._store.append_event(
            "task_failed", issue_id, "DEVELOPING", "BLOCKED",
            idem_key=f"task-failed:{issue_id}",
            result=redact_secrets(error)[-120:])

    async def on_task_state(self, event: dict[str, Any]) -> None:
        """TaskManager notify 生产入口；工厂侧异常不阻断任务状态机。"""
        task_id = event.get("task_id")
        try:
            to = event.get("to")
            if to not in ("completed", "failed") or not task_id:
                return
            issue_id = self._task_issue.get(task_id)
            if issue_id is None:
                await self._recover_task_issue(task_id)
                issue_id = self._task_issue.get(task_id)
            if issue_id is None:
                logger.warning("任务 %s 无工厂 issue 对应，忽略 %s", task_id, to)
                return
            if to == "completed":
                await self.finish_dev_task(issue_id, task_id)
            else:
                await self.on_task_failed(issue_id, task_id,
                                          event.get("error", ""))
            # T10：终态释放额度 → 自动补位（持锁期无再入：嵌套 notify 均为非终态早退）
            await self.poll()
        except Exception:
            logger.exception("factory 调度器处理任务状态失败 task_id=%s", task_id)

    # ---------- 重启核对 ----------

    async def _recover_task_issue(self, task_id: str) -> None:
        """从 task_created 事件流水回填 task→issue 映射（正式核对留 T15）。"""
        if self._task_issue.get(task_id):
            return
        for row in await self._store.list_issues():
            for ev in await self._store.events("task_created", row["issue_id"]):
                match = _TASK_CREATED_RESULT.search(ev.get("result") or "")
                if match and match.group(1) == task_id:
                    self._task_issue[task_id] = row["issue_id"]
                    return
