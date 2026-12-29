"""#68 网页端仓库接入与工厂跟进开关（注册 / 开关 / 停止处置 / 恢复）。

设计（issue #68 共识 11 条）：
- 注册：仓库全名 + 基线分支（留空 → gh api 探测默认分支）；自动克隆到数据
  目录（同名目录已是 git 克隆则复用）；克隆/探测失败报错、**不写台账**；
  新仓库缺省 enabled=false（upsert_project 落 DEFAULT_FLAGS）。
- 开关：每仓库唯一开关 = feature_flags.enabled；repo_paused 是熔断器内部
  语义（自动恢复会误清人工暂停），本模块绝不读写。调度器 poll/discover/
  auto_merge 每轮重读 flags → 配置即时生效，不重启。
- 停止处置：A 只停新；B（默认）停新 + 非终态 issue → PAUSED（保留
  prior_state，收尾链对 PAUSED no-op，不 push/PR）；C = B + 取消在飞任务。
- 开启：enabled=true + PAUSED issue 按 prior_state 批量恢复现场态。
- 审计：注册/开关写 factory_event（repo_registered / repo_enabled /
  repo_disabled），result 带处置与数量，不落密钥。
"""
from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path
from typing import Any

from app.factory.github import GhError, GitHubGateway
from app.factory.store import (
    _ISSUE_TRANSITIONS,
    FactoryStore,
    IllegalTransition,
)

logger = logging.getLogger(__name__)

#: 仓库全名格式：owner/repo（各段允许字母数字 . _ -，首字符非分隔符）
_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")

#: 停止处置：A 只停新；B 停新+暂停在飞 issue（默认）；C = B + 取消在飞任务
DISPOSITIONS: frozenset[str] = frozenset({"A", "B", "C"})

#: 任务事件流水中 task_id 的承载形态（与调度器 _TASK_CREATED_RESULT 同构）
_TASK_ID_RE = re.compile(r"task_id=(T[0-9a-f]{12})")

#: 在飞任务判定外的全部任务终态（task_manager.TASK_TERMINAL_STATES 同源）
_TASK_TERMINAL = frozenset({"reported", "failed", "cancelled", "rejected"})


class RepoValidationError(ValueError):
    """注册参数非法（仓库名格式 / 处置方式）：端点映 422。"""


class RepoConflictError(RuntimeError):
    """仓库已登记 / 目标目录被非克隆占用：端点映 409。"""


class RepoConfigService:
    """仓库注册与跟进开关（网页自主配置通道；复用 store 既有原语）。"""

    def __init__(self, store: FactoryStore, *, gateway: GitHubGateway,
                 repos_root: Path, task_manager: Any = None,
                 dispatcher: Any = None) -> None:
        self._store = store
        self._gw = gateway
        self._repos_root = Path(repos_root)
        self._tm = task_manager
        self._dispatcher = dispatcher

    # ---------- 注册 ----------

    def _clone_dir(self, repo: str) -> Path:
        """数据目录下克隆目录：<owner>__<repo>（扁平化，避免嵌套授权面）。"""
        return self._repos_root / repo.replace("/", "__")

    async def register(self, repo: str, *,
                       base_branch: str | None = None) -> dict[str, Any]:
        """接入仓库：校验 → （缺省）探测默认分支 → 克隆/复用 → 写台账。

        任一步失败即抛错返回，台账（upsert_project）只在克隆成功后写入。
        """
        repo = (repo or "").strip()
        if not _REPO_RE.match(repo):
            raise RepoValidationError(
                f"仓库全名格式非法（应为 owner/repo）：{repo!r}")
        if await self._store.get_project(repo) is not None:
            raise RepoConflictError(f"仓库已登记：{repo}")
        branch = (base_branch or "").strip()
        if not branch:
            branch = await self._probe_default_branch(repo)
        clone_dir = self._clone_dir(repo)
        cloned = await self._ensure_clone(repo, clone_dir)
        wt_root = clone_dir.parent / (clone_dir.name + ".worktrees")
        project = await self._store.upsert_project(
            repo, name=repo, default_branch=branch,
            local_clone_path=str(clone_dir), worktree_root=str(wt_root),
            base_ref=branch)
        await self._store.append_event(
            "repo_registered", repo, None, "registered",
            result=f"base={branch};clone={clone_dir};cloned={cloned}")
        logger.info("仓库接入：%s（base=%s，克隆=%s）", repo, branch, cloned)
        return {"repo_id": project["repo_id"], "base_ref": branch,
                "local_clone_path": str(clone_dir), "enabled": False,
                "cloned": cloned}

    async def _probe_default_branch(self, repo: str) -> str:
        """gh api 探测默认分支；失败抛 GhError（端点映 502，不写台账）。"""
        cfg = await self._gw.read_repo_settings(repo)
        branch = str(cfg.get("default_branch") or "").strip()
        if not branch:
            raise GhError(f"仓库 {repo} 未返回 default_branch，无法确定基线分支")
        return branch

    async def _ensure_clone(self, repo: str, clone_dir: Path) -> bool:
        """确保本地克隆存在：已是 git 克隆 → 复用；失败 → 抛错不写台账。"""
        if (clone_dir / ".git").exists():
            return False  # 同名目录复用（共识 2）
        if clone_dir.exists():
            raise RepoConflictError(
                f"目录已存在且不是 git 克隆，拒绝复用：{clone_dir}")
        clone_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            await self._gw.clone_repo(repo, str(clone_dir))
        except GhError:
            # 失败现场清掉半克隆目录，避免下次注册被「非 git 克隆目录」卡死
            if clone_dir.exists():
                _rmtree_best_effort(clone_dir)
            raise
        return True

    # ---------- 开关 ----------

    async def list_repo_issues(self, repo_id: str, *,
                               state: str | None = None,
                               ) -> list[dict[str, Any]]:
        """仓库 issue 清单（确认框数据源）；state 可选过滤（如 PAUSED）。"""
        if await self._store.get_project(repo_id) is None:
            raise KeyError(repo_id)
        return [
            {"issue_id": i["issue_id"], "gh_issue_number": i["gh_issue_number"],
             "state": i["state"], "prior_state": i.get("prior_state")}
            for i in await self._store.list_issues(repo_id, state=state)
        ]

    async def set_enabled(self, repo_id: str, enabled: bool, *,
                          disposition: str = "B",
                          cancel_tasks: bool = False) -> dict[str, Any]:
        """工厂跟进开关：关闭按处置停新/暂停/取消；开启批量恢复现场态。"""
        if await self._store.get_project(repo_id) is None:
            raise KeyError(repo_id)
        disposition = (disposition or "B").upper()
        if disposition not in DISPOSITIONS:
            raise RepoValidationError(
                f"未知停止处置：{disposition!r}（可选 A/B/C）")
        if enabled:
            return await self._enable(repo_id)
        return await self._disable(
            repo_id, disposition,
            cancel_tasks=cancel_tasks or disposition == "C")

    async def _enable(self, repo_id: str) -> dict[str, Any]:
        """开启：PAUSED issue 按 prior_state 恢复现场态，再置 enabled=true。"""
        restored: list[dict[str, str]] = []
        for row in await self._store.list_issues(repo_id, state="PAUSED"):
            prior = row.get("prior_state")
            if not prior:
                continue
            try:
                await self._store.transition_issue(row["issue_id"], prior)
                restored.append({"issue_id": row["issue_id"], "to": prior})
            except IllegalTransition:
                continue  # 并发已迁走：跳过不阻断
        await self._store.set_feature_flags(repo_id, enabled=True)
        await self._store.append_event(
            "repo_enabled", repo_id, "disabled", "enabled",
            result=f"restored={len(restored)}")
        return {"repo_id": repo_id, "enabled": True, "restored": restored}

    async def _disable(self, repo_id: str, disposition: str, *,
                       cancel_tasks: bool) -> dict[str, Any]:
        """关闭：先停新（flags），再按处置暂停在飞 issue / 取消在飞任务。"""
        await self._store.set_feature_flags(repo_id, enabled=False)
        paused: list[str] = []
        if disposition in ("B", "C"):
            paused = await self._pause_open_issues(repo_id)
        cancelled: list[str] = []
        if cancel_tasks:
            cancelled = await self._cancel_inflight_tasks(repo_id)
        await self._store.append_event(
            "repo_disabled", repo_id, "enabled", "disabled",
            result=(f"disposition={disposition};paused={len(paused)};"
                    f"cancelled={len(cancelled)}"))
        return {"repo_id": repo_id, "enabled": False,
                "disposition": disposition, "paused": paused,
                "cancelled_tasks": cancelled}

    @staticmethod
    def _pausable(state: str) -> bool:
        """状态机可暂停判定（PAUSED 在其合法迁出集合内；终态自动排除）。"""
        return "PAUSED" in _ISSUE_TRANSITIONS.get(state, frozenset())

    async def _pause_open_issues(self, repo_id: str) -> list[str]:
        """全部可暂停的非终态 issue → PAUSED（保留 prior_state）。"""
        moved: list[str] = []
        for row in await self._store.list_issues(repo_id):
            if row["state"] == "PAUSED" or not self._pausable(row["state"]):
                continue
            try:
                await self._store.transition_issue(row["issue_id"], "PAUSED")
                moved.append(row["issue_id"])
            except IllegalTransition:
                continue  # 并发已迁移：跳过
        return moved

    async def _cancel_inflight_tasks(self, repo_id: str) -> list[str]:
        """取消该仓库在飞任务（处置 C / 勾选全停）：task_created/task_retry
        流水定位每个 issue 的最新任务，非终态即经 Dispatcher 取消（只取消，
        不留半状态）；未接任务管理器/派发器时跳过（纯台账模式）。"""
        if self._tm is None or self._dispatcher is None:
            return []
        cancelled: list[str] = []
        for row in await self._store.list_issues(repo_id):
            task_id = await self._last_task_id(row["issue_id"])
            if task_id is None:
                continue
            task = await self._tm.get_task(task_id)
            if task is None or task["status"] in _TASK_TERMINAL:
                continue
            try:
                await self._dispatcher.cancel_task(task_id)
                cancelled.append(task_id)
            except (KeyError, RuntimeError):
                continue  # 任务已终态/并发取消：不计入
        return cancelled

    async def _last_task_id(self, issue_id: str) -> str | None:
        """issue 最新任务 id：task_retry 流水优先，task_created 兜底
        （与调度器 _last_dev_task 同构；只取 id，不依赖调度器私有态）。"""
        for kind in ("task_retry", "task_created"):
            for ev in reversed(await self._store.events(kind, issue_id)):
                match = _TASK_ID_RE.search(ev.get("result") or "")
                if match:
                    return match.group(1)
        return None


def _rmtree_best_effort(path: Path) -> None:
    """半克隆目录尽力清理（清理失败只 warning，不遮蔽原始克隆错误）。"""
    try:
        shutil.rmtree(path, ignore_errors=True)
    except OSError as exc:  # pragma: no cover - Windows 占用偶发
        logger.warning("半克隆目录清理失败（%s）：%s", path, exc)
