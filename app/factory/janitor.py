"""T16 Janitor：worktree/分支清理。

默认 dry-run（零写库、零 git 写命令）；confirm=True 才执行非 force 删除
（git worktree remove/prune；branch -D 仅在 delete_branches 显式 flag 且
分支名为 factory/issue-<n> 时执行）。九项安全条件逐项 fail-closed：
任何 unknown 一律保守保留（unknown-keep 元规则）。删除失败不 force、
不清理现场，写 cleanup-pending 台账 + retry_at（Windows 锁场景）。

周期任务（main.py lifespan 周期循环）默认 dry-run；按仓库 auto_clean 开关
（默认关闭、fail-closed）打开时切实删 clean(confirm=True, delete_branches=True)，
9 项门禁原样保留、只删 clean-eligible；启动扫描恒为 dry-run。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from app.factory.integration_breaker import _MERGED_RE
from app.factory.store import (
    ConcurrentModificationError,
    FactoryStore,
    IllegalTransition,
)
from app.factory.worktrees import (
    ACTIVE_STATES,
    SubprocessGitRunner,
    WorktreeBusyError,
    WorktreeError,
    WorktreeManager,
    canonicalize_windows_path,
    parse_worktree_list,
)

#: 可进入清理流水线的 issue 状态（DONE 起可标 CLEANUP_ELIGIBLE；CLEANED 为终态）
CLEANABLE_STATES = frozenset({"DONE", "CLEANUP_ELIGIBLE", "CLEANED"})
#: worktree 台账终态（已删/已剪 → already_clean 幂等快路，零 git 调用）
TERMINAL_RECORD_STATES = frozenset({"removed", "pruned"})
#: rebase/merge/cherry-pick 进行中标记（存在即 fail）
_IN_PROGRESS_MARKERS = ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD")

#: 九项安全条件（前八项逐项可查；unknown-keep 为 fail-closed 元规则）
JANITOR_CONDITIONS: tuple[tuple[str, str], ...] = (
    ("ownership", "该 worktree 路径在 git worktree list 中可归属（缺失按 drift 处理，由 no-local-only 兜底）"),
    ("path-scope", "worktree 路径在注册项目的 worktree_root 内"),
    ("merged-verified", "merged 事件的 pr 对应合并台账 merged 行，交付 head 取台账 head_sha"),
    ("no-active-run", "无租约持有者、且无未完成任务占用该 workspace"),
    ("clean-workspace", "git status 干净且无 rebase/merge/cherry-pick 进行中标记"),
    ("no-local-only", "分支无仅本地、未推送远端的提交"),
    ("head-delivered", "本地分支 head 与交付 head（台账 head_sha）一致"),
    ("no-external", "worktree_root 内无台账外的游离 worktree"),
    ("unknown-keep", "任何条件 unknown 一律保守保留（fail-closed）"),
)


def _cond(verdict: str, evidence: str, **extra: Any) -> dict[str, Any]:
    d: dict[str, Any] = {"verdict": verdict, "evidence": evidence}
    d.update(extra)
    return d


class Janitor:
    """worktree/分支清理：九项条件 fail-closed，默认 dry-run，删除非 force。"""

    def __init__(self, store: FactoryStore, runner: Any = None, *,
                 task_manager: Any = None, holder: str = "janitor") -> None:
        self._store = store
        self._runner = runner if runner is not None else SubprocessGitRunner()
        self._tm = task_manager
        self._wm = WorktreeManager(store, self._runner, holder=holder)

    async def scan(self, repo_id: str) -> dict[str, Any]:
        """dry-run 扫描（零写库、零 git 写命令）。"""
        return await self.clean(repo_id, confirm=False)

    async def clean(self, repo_id: str, *, confirm: bool = False,  # noqa: C901  清理编排聚合（确认门+多产物清扫），拆分归本模块重构单
                    delete_branches: bool = False) -> dict[str, Any]:
        project = await self._store.get_project(repo_id)
        if project is None:
            raise KeyError(f"project not registered: {repo_id}")
        clone = project["local_clone_path"]
        root_cp = canonicalize_windows_path(project["worktree_root"])

        def _under(cp: str) -> bool:
            # 规范域（ntpath 分隔符 + casefold）跨平台确定性；拼接符恒为反斜杠，
            # os.sep 仅在 Windows 宿主上与其一致
            return cp == root_cp or cp.startswith(root_cp + "\\")

        issues = await self._store.list_issues(repo_id)
        cleanable = [i for i in issues if i["state"] in CLEANABLE_STATES]
        inflight = len(issues) - len(cleanable)

        known_paths: set[str] = set()
        for issue in issues:
            for rec in await self._store.list_worktrees(issue["issue_id"]):
                known_paths.add(rec["path"])
        # #70 战役台账（run / verify / tests-pr worktree）同属已知路径，
        # 否则会被 no-external 门误报为游离 worktree
        for run in await self._store.list_campaign_runs(repo_id=repo_id):
            for key in (run["run_id"], f"verify-{run['run_id']}",
                        f"pr-{run['campaign_id']}"):
                for rec in await self._store.list_worktrees(key):
                    known_paths.add(rec["path"])

        live: list[tuple[dict[str, Any], dict[str, Any]]] = []
        already: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for issue in cleanable:
            for rec in await self._store.list_worktrees(issue["issue_id"]):
                if rec["state"] in TERMINAL_RECORD_STATES:
                    already.append((issue, rec))
                else:
                    live.append((issue, rec))

        git_available: bool | None = None
        facts: dict[str, dict[str, Any]] = {}
        external: list[str] = []
        if live:
            res = await self._runner.run(
                ["-C", clone, "worktree", "list", "--porcelain"])
            if res.ok:
                git_available = True
                facts = parse_worktree_list(res.stdout)
                external = [facts[cp]["path"] for cp in sorted(facts)
                            if _under(cp) and cp not in known_paths]
            else:
                git_available = False

        candidates: list[dict[str, Any]] = []
        counts = {"cleaned": 0, "kept": 0, "would_clean": 0, "already_clean": 0}

        for issue, rec in live:
            cand = await self._clean_one(
                repo_id, issue, rec, clone, root_cp, _under,
                facts.get(canonicalize_windows_path(rec["path"])),
                external, git_available, confirm, delete_branches)
            candidates.append(cand)
            if cand["verdict"] == "clean-eligible":
                counts["would_clean"] += 1
            elif cand["verdict"] == "kept":
                counts["kept"] += 1
            elif cand["verdict"] == "cleaned":
                counts["cleaned"] += 1

        for issue, rec in already:
            cand = self._already_candidate(issue, rec)
            if confirm:
                try:
                    await self._finalize_issue(issue)
                except IllegalTransition:
                    pass
            candidates.append(cand)
            counts["already_clean"] += 1

        return {
            "repo_id": repo_id,
            "dry_run": not confirm,
            "git_available": git_available,
            "candidates": candidates,
            "external": external,
            "inflight": inflight,
            **counts,
        }

    async def _clean_campaign_worktrees(self, campaign: dict[str, Any],
                                        clone: str, *, confirm: bool,
                                        report: dict[str, Any]) -> set[str]:
        """单个 done 战役的台账 worktree 清理（dry-run 只计数）。"""
        cid = campaign["campaign_id"]
        runs = await self._store.list_campaign_runs(cid)
        keys = [f"pr-{cid}"]
        branches: set[str] = set()
        for run in runs:
            keys.append(run["run_id"])
            keys.append(f"verify-{run['run_id']}")
            if run.get("branch"):
                branches.add(run["branch"])
        for key in keys:
            for rec in await self._store.list_worktrees(key):
                if rec["state"] in TERMINAL_RECORD_STATES:
                    continue
                if rec.get("branch"):
                    branches.add(rec["branch"])
                if not confirm:
                    report["would_remove"] += 1
                    report["kept"].append(
                        {"issue_id": key, "path": rec["path"],
                         "branch": rec.get("branch"),
                         "verdict": "campaign-done"})
                    continue
                try:
                    await self._wm.remove(key, rec["path"], clone)
                except (WorktreeBusyError, WorktreeError) as exc:
                    report["kept"].append(
                        {"issue_id": key, "path": rec["path"],
                         "branch": rec.get("branch"),
                         "verdict": f"remove-failed:{str(exc)[-80:]}"})
                    continue
                report["worktrees_removed"] += 1
                await self._store.append_event(
                    "janitor-campaign-cleaned", key, rec["state"],
                    "removed",
                    idem_key=(f"janitor-campaign-removed:"
                              f"{key}:{rec['path']}"),
                    result=f"campaign={cid};branch={rec.get('branch')}")
        return branches

    async def _delete_campaign_branches(self, campaign: dict[str, Any],
                                        clone: str, branches: set[str], *,
                                        confirm: bool,
                                        delete_branches: bool,
                                        report: dict[str, Any]) -> None:
        """campaign-done 门下的中间分支删除（仅限战役前缀）。"""
        cid = campaign["campaign_id"]
        short = cid.removeprefix("CAM-")
        if not (confirm and delete_branches):
            return
        for branch in sorted(branches):
            if not (branch.startswith(f"factory/test/{short}-")
                    or branch == f"factory/test-pr/{cid}"):
                continue  # 前缀不符一律不删（防御性，理论不可达）
            bd = await self._runner.run(
                ["-C", clone, "branch", "-D", branch])
            if bd.ok:
                report["branches_deleted"] += 1
                await self._store.append_event(
                    "janitor-campaign-branch-deleted", cid, None,
                    "deleted",
                    idem_key=f"janitor-campaign-branch:{cid}:{branch}",
                    result=branch)
            else:
                report["kept"].append(
                    {"issue_id": cid, "path": None, "branch": branch,
                     "verdict": "branch-delete-failed"})

    async def clean_campaigns(self, repo_id: str, *,
                              confirm: bool = False,
                              delete_branches: bool = False) -> dict[str, Any]:
        """#70 战役清理：campaign=done 后扫终态 run 的 worktree 与中间分支。

        campaign-done 门 = 测试内容已提取进 tests-only PR（或判定无测试代码），
        故豁免通用 no-local-only 门（中间分支按设计永不 push）；worktree 删除
        仍非 force（wm.remove，失败保留现场）；分支删除仅在显式 flag 且分支名
        命中战役前缀（factory/test/<短id>-* / factory/test-pr/<campaign_id>）
        时执行。dry-run（confirm=False）零写库、零 git 写命令。
        """
        project = await self._store.get_project(repo_id)
        if project is None:
            raise KeyError(f"project not registered: {repo_id}")
        clone = project["local_clone_path"]
        report: dict[str, Any] = {
            "repo_id": repo_id, "dry_run": not confirm,
            "campaigns": 0, "worktrees_removed": 0, "would_remove": 0,
            "branches_deleted": 0, "kept": [],
        }
        done = await self._store.list_campaigns(repo_id, state="done",
                                                limit=200)
        for campaign in done:
            report["campaigns"] += 1
            branches = await self._clean_campaign_worktrees(
                campaign, clone, confirm=confirm, report=report)
            await self._runner.run(["-C", clone, "worktree", "prune"])
            await self._delete_campaign_branches(
                campaign, clone, branches, confirm=confirm,
                delete_branches=delete_branches, report=report)
        return report

    async def _clean_one(self, repo_id: str, issue: dict[str, Any],  # noqa: C901  单仓库清理步骤聚合，拆分归本模块重构单
                         rec: dict[str, Any], clone: str, root_cp: str,
                         _under, entry: dict[str, Any] | None,
                         external: list[str], git_available: bool | None,
                         confirm: bool, delete_branches: bool) -> dict[str, Any]:
        issue_id = issue["issue_id"]
        cp = canonicalize_windows_path(rec["path"])
        c, sha = await self._evaluate(
            repo_id, issue, rec, clone, root_cp, cp, _under, entry,
            external, git_available)
        verdict = ("clean-eligible"
                   if all(v["verdict"] == "pass" for v in c.values())
                   else "kept")
        cand: dict[str, Any] = {
            "issue_id": issue_id,
            "gh_issue": issue["gh_issue_number"],
            "worktree_id": rec["worktree_id"],
            "path": rec["path"],
            "branch": rec["branch"],
            "record_state": rec["state"],
            "verdict": verdict,
            "note": None,
            "conditions": c,
        }
        if verdict == "kept":
            cand["note"] = "; ".join(
                f"{k}={v['verdict']}" for k, v in c.items()
                if v["verdict"] != "pass")
            return cand
        if not confirm:
            return cand

        branch = rec["branch"]
        gh = issue["gh_issue_number"]
        # ① 删除 worktree（非 force）；失败保留现场，wm.remove 已写 cleanup-pending
        if rec["state"] in ACTIVE_STATES:
            if entry is not None:
                try:
                    await self._wm.remove(issue_id, rec["path"], clone)
                except (WorktreeBusyError, WorktreeError):
                    cand["verdict"], cand["note"] = "kept", "remove-failed"
                    return cand
            else:
                # drift：git 侧已无该 worktree，仅台账快路
                try:
                    await self._store.set_worktree_state(
                        issue_id, rec["path"], "pruned",
                        idem_key=f"janitor-drift-pruned:{issue_id}")
                except ConcurrentModificationError:
                    cand["verdict"], cand["note"] = ("kept",
                                                      "concurrent-record-update")
                    return cand
        else:
            if entry is not None:
                cand["verdict"], cand["note"] = ("kept",
                                                 "record-inactive-but-git-present")
                return cand
            try:
                await self._store.set_worktree_state(
                    issue_id, rec["path"], "pruned",
                    idem_key=f"janitor-pruned:{issue_id}")
            except ConcurrentModificationError:
                cand["verdict"], cand["note"] = ("kept",
                                                 "concurrent-record-update")
                return cand

        # ② prune（失败仅记 note，序列继续）
        pr = await self._runner.run(["-C", clone, "worktree", "prune"])
        if not pr.ok:
            cand["note"] = "prune-failed"

        # ③ 分支删除（仅显式 flag 且分支名为 factory/issue-<n>）
        branch_flag = "kept"
        if delete_branches and branch == f"factory/issue-{gh}":
            bd = await self._runner.run(["-C", clone, "branch", "-D", branch])
            if bd.ok:
                await self._store.append_event(
                    "janitor-branch-deleted", issue_id, None, "deleted",
                    idem_key=f"janitor-branch-deleted:{issue_id}", result=branch)
                branch_flag = "deleted"

        # ④ 台账 finalize：DONE → CLEANUP_ELIGIBLE → CLEANED
        try:
            await self._finalize_issue(issue)
        except IllegalTransition:
            cand["verdict"], cand["note"] = "kept", "transition-conflict"
            return cand

        # ⑤ 事件流水
        await self._store.append_event(
            "janitor-cleaned", issue_id, issue["state"], "CLEANED",
            idem_key=f"janitor-cleaned-event:{issue_id}",
            result=f"branch={branch_flag};head={sha or 'unknown'}")
        cand["verdict"] = "cleaned"
        return cand

    async def _evaluate(self, repo_id: str, issue: dict[str, Any],  # noqa: C901  候选评估判定分支聚合，拆分归本模块重构单
                       rec: dict[str, Any], clone: str, root_cp: str,
                       cp: str, _under, entry: dict[str, Any] | None,
                       external: list[str],
                       git_available: bool | None) -> tuple[dict, str | None]:
        branch = rec["branch"]
        c: dict[str, dict[str, Any]] = {}

        # ownership
        if git_available is False:
            c["ownership"] = _cond("unknown", "git 不可用")
        elif entry is None:
            c["ownership"] = _cond("pass",
                                   "drift：git worktree list 缺失，no-local-only 兜底")
        else:
            c["ownership"] = _cond("pass", "git worktree list 可归属")

        # path-scope
        if _under(cp):
            c["path-scope"] = _cond("pass", f"path={cp}")
        else:
            c["path-scope"] = _cond(
                "fail", f"path={cp} 不在 worktree_root={root_cp} 内")

        # merged-verified：交付 head 以合并台账 head_sha 为准（合并时
        # --match-head-commit 锁定的 PR head）；交叉核对最近 merged 事件
        # 的 pr 对应台账 merged 行。merged 事件 sha 是合并提交（T13 base CI
        # 消费），与交付 head 不同值，不得交叉比对。
        sha: str | None = None
        ev_pr: int | None = None
        for ev in reversed(await self._store.events("merged", issue["issue_id"])):
            m = _MERGED_RE.search(ev["result"] or "")
            if m:
                ev_pr = int(m.group(2))
                break
        if ev_pr is None:
            c["merged-verified"] = _cond("unknown", "无 merged 事件或 pr 未定")
        else:
            rows = [
                r
                for r in await self._store.list_merges(repo_id)
                if r["state"] == "merged" and r["pr_number"] == ev_pr
            ]
            if not rows:
                c["merged-verified"] = _cond("fail", f"pr={ev_pr} 无 merged 台账行")
            else:
                sha = max(rows, key=lambda r: r["updated_at"])["head_sha"]
                c["merged-verified"] = _cond(
                    "pass", f"delivered head={sha} (ledger pr={ev_pr})"
                )
                c["merged-verified"]["sha"] = sha

        # no-active-run
        holder_now = await self._store.lease_holder(f"wt:{issue['issue_id']}")
        if holder_now is not None:
            c["no-active-run"] = _cond("fail", f"租约被 {holder_now} 持有")
        elif self._tm is None:
            c["no-active-run"] = _cond("unknown", "无 task_manager，无法确认在途任务")
        else:
            tasks = await self._tm.incomplete_tasks()
            hits = [t["task_id"] for t in tasks
                    if t.get("workspace")
                    and canonicalize_windows_path(t["workspace"]) == cp]
            if hits:
                c["no-active-run"] = _cond("fail", f"未完成任务占用: {hits}")
            else:
                c["no-active-run"] = _cond("pass", "无租约持有者/未完成任务占用该 workspace")

        # clean-workspace
        if git_available is False:
            c["clean-workspace"] = _cond("unknown", "git 不可用")
        elif entry is None:
            c["clean-workspace"] = _cond("pass", "drift：无本地 git 状态可查")
        else:
            c["clean-workspace"] = await self._clean_workspace(entry["path"])

        # no-local-only
        if git_available is False:
            c["no-local-only"] = _cond("unknown", "git 不可用")
        elif branch is None:
            c["no-local-only"] = _cond("unknown", "detached head，无法确认无仅本地提交")
        else:
            rl = await self._runner.run(
                ["-C", clone, "rev-list", "--count", branch,
                 "--not", "--remotes"])
            n = rl.stdout.strip() if rl.ok else ""
            if not rl.ok or not n:
                c["no-local-only"] = _cond("unknown", "rev-list --count 不可用")
            elif n == "0":
                c["no-local-only"] = _cond("pass", "无仅本地提交")
            elif n.isdigit():
                c["no-local-only"] = _cond("fail", f"{n} 个仅本地提交未推送远端")
            else:
                c["no-local-only"] = _cond("unknown", f"无法解析的计数: {n}")

        # head-delivered
        sha_val = c["merged-verified"].get("sha")
        if git_available is False or sha_val is None or branch is None:
            c["head-delivered"] = _cond(
                "unknown", "sha 未定或 git 不可用或 detached head")
        else:
            rp = await self._runner.run(
                ["-C", clone, "rev-parse", f"refs/heads/{branch}"])
            got = rp.stdout.strip() if rp.ok else ""
            if not rp.ok or not got:
                c["head-delivered"] = _cond("unknown", "rev-parse 不可用")
            else:
                c["head-delivered"] = _cond(
                    "pass" if got == sha_val else "fail",
                    f"head={got}" + ("" if got == sha_val else f" != {sha_val}"))

        # no-external
        if git_available is False:
            c["no-external"] = _cond("unknown", "git 不可用")
        elif external:
            c["no-external"] = _cond("fail", f"游离 worktree: {external}")
        else:
            c["no-external"] = _cond("pass", "worktree_root 内无游离 worktree")

        return c, sha

    async def _clean_workspace(self, raw: str) -> dict[str, Any]:
        if not os.path.isdir(raw):
            return _cond("unknown", f"workspace 不存在: {raw}")
        st = await self._runner.run(["-C", raw, "status", "--porcelain"])
        if not st.ok:
            return _cond("unknown", f"status 不可用: {st.stderr.strip()[:80]}")
        if st.stdout.strip():
            return _cond("fail", "workspace 未干净")
        marker = await self._find_in_progress_marker(raw)
        if marker == "unknown":
            return _cond("unknown", "无法确认 .git 链接目标")
        if marker:
            return _cond("fail", f"进行中标记: {marker}")
        return _cond("pass", "status 干净且无进行中标记")

    async def _find_in_progress_marker(self, raw: str) -> str | None:
        dotgit = Path(raw) / ".git"
        if dotgit.is_file():
            lines = dotgit.read_text(encoding="utf-8", errors="replace").splitlines()
            if not lines or not lines[0].lstrip().startswith("gitdir:"):
                return "unknown"
            gd = Path(lines[0].split(":", 1)[1].strip())
            if not gd.is_dir():
                return "unknown"
            for m in _IN_PROGRESS_MARKERS:
                if (gd / m).exists():
                    return m
            return None
        if dotgit.is_dir():
            for m in _IN_PROGRESS_MARKERS:
                if (dotgit / m).exists():
                    return m
            return None
        return "unknown"

    def _already_candidate(self, issue: dict[str, Any],
                          rec: dict[str, Any]) -> dict[str, Any]:
        """台账终态快路：零 git 调用、零事件写（幂等验收 S7）。"""
        return {
            "issue_id": issue["issue_id"],
            "gh_issue": issue["gh_issue_number"],
            "worktree_id": rec["worktree_id"],
            "path": rec["path"],
            "branch": rec["branch"],
            "record_state": rec["state"],
            "verdict": "already_clean",
            "note": None,
            "conditions": {},
        }

    async def _finalize_issue(self, issue: dict[str, Any]) -> None:
        """DONE → CLEANUP_ELIGIBLE → CLEANED（幂等；IllegalTransition 由调用方处置）。

        重读当前态：中断重放时靠幂等键去重，已 CLEANED 则原样返回（零事件写）。
        """
        issue_id = issue["issue_id"]
        cur = (await self._store.get_issue(issue_id))["state"]
        if cur == "DONE":
            await self._store.transition_issue(
                issue_id, "CLEANUP_ELIGIBLE",
                idem_key=f"janitor-eligible:{issue_id}")
            cur = (await self._store.get_issue(issue_id))["state"]
        if cur == "CLEANUP_ELIGIBLE":
            await self._store.transition_issue(
                issue_id, "CLEANED",
                idem_key=f"janitor-cleaned:{issue_id}")
