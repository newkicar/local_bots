"""Worktree 模块：Windows 感知的 git worktree 生命周期管理（T07）。

约束（交接文档 §7/§9 + AGENTS.md）：
- 所有 git 调用走参数数组，且带 "-C <clone>" 定位仓库，绝不 os.chdir 切全局目录。
- 路径规范化：大小写折叠 + ".." 折叠到同一规范形，台账与 git argv 均存/传规范形。
- 失败清理边界：create 中 add 失败后依次尝试 worktree remove / prune /
  branch -D（仅本批 -b 新建的分支）；janitor 的禁自动 -D 规则不受影响。
- 已知边界：drifted 处置归 janitor（工单 16）、网络重试归服务层（工单 08 起）。
"""
import asyncio
import logging
import os
import re
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from app.factory.store import ConcurrentModificationError

logger = logging.getLogger(__name__)


class GitResult:
    """git 子进程结果（与 GhResult 同形状，本地定义不跨模块共享）。"""

    __slots__ = ("ok", "returncode", "stderr", "stdout")

    def __init__(self, ok: bool, returncode: int, stdout: str, stderr: str) -> None:
        self.ok = ok
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr

    def __repr__(self) -> str:
        return f"GitResult(ok={self.ok}, rc={self.returncode})"


class GitRunner(Protocol):
    async def run(self, args: list[str], *, timeout: float = 120.0) -> GitResult: ...


class SubprocessGitRunner:
    """默认 runner：线程池同步 Popen spawn git（argv 数组，不拼 shell；
    Python 3.14 Windows proactor 的 create_subprocess_exec 报 WinError 5，实测后换）。
    语义不变：FileNotFound→127；Permission→127 blocked；超时→-1 kill+wait。"""

    async def run(self, args: list[str], *, timeout: float = 120.0) -> GitResult:
        def _spawn() -> tuple[str, int, str, str]:
            # 线程池内同步 spawn。返回 (err_kind, rc, out, err)；
            # err_kind 非空时 (rc, out, err) 即对应失败形态
            try:
                p = subprocess.Popen(
                    ["git", *args],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            except FileNotFoundError:
                return "not_found", 127, "", "git executable not found"
            except PermissionError:
                return "blocked", 127, "", "git spawn blocked by host"
            try:
                raw_out, raw_err = p.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
                return "timeout", -1, "", f"git {' '.join(args[:4])} timed out after {timeout}s"
            rc = p.returncode if p.returncode is not None else 0
            out = raw_out.decode(errors="replace") if raw_out else ""
            err = raw_err.decode(errors="replace") if raw_err else ""
            return "", rc, out, err

        kind, rc, out, err = await asyncio.to_thread(_spawn)
        if kind:
            return GitResult(False, rc, out, err)
        return GitResult(rc == 0, rc, out, err)


class WorktreeError(RuntimeError):
    """worktree 操作失败（含 add 失败、remove 失败、prune 失败等）。"""


class WorktreeBusyError(WorktreeError):
    """租约被其他 holder 持有，无法独占。"""


class PathConflictError(WorktreeError):
    """路径冲突：git 已占用该路径 / 同 branch 被占 / junction / 占位目录。"""


ACTIVE_STATES = frozenset({"created", "ready", "running", "paused"})


def canonicalize_windows_path(p: str) -> str:
    """规范形：大小写折叠 + ".." 折叠；同目标路径 ⇔ 规范形相等。"""
    import ntpath
    return ntpath.normpath(p).casefold()


def parse_worktree_list(stdout: str) -> dict[str, dict[str, Any]]:
    """解析 git worktree list（porcelain 文本）为 {规范形路径: facts}。

    facts: path（原样）、head、branch（去 refs/heads 前缀；detached 记 None）、
    bare/detached 标记 "true"。块间空行分隔，无 worktree 行的块跳过。
    """
    out: dict[str, dict[str, Any]] = {}
    for block in re.split(r"\n\s*\n", stdout.strip()):
        block = block.strip()
        if not block:
            continue
        lines = block.splitlines()
        if not lines or not lines[0].startswith("worktree "):
            continue
        raw_path = lines[0][len("worktree "):].strip()
        cp = canonicalize_windows_path(raw_path)
        facts: dict[str, Any] = {"path": raw_path, "head": None, "branch": None,
                                 "bare": None, "detached": None}
        for line in lines[1:]:
            line = line.strip()
            if line.startswith("HEAD "):
                facts["head"] = line[len("HEAD "):]
            elif line.startswith("branch "):
                facts["branch"] = line[len("branch "):].replace("refs/heads/", "", 1)
            elif line == "bare":
                facts["bare"] = "true"
            elif line == "detached":
                facts["detached"] = "true"
        out[cp] = facts
    return out


class WorktreeManager:
    """Windows 感知 worktree 生命周期：create/verify/remove/prune（租约防双开）。"""

    def __init__(self, store, runner: GitRunner | None = None, *,
                 holder: str = "worktree-manager", lease_ttl: float = 300.0) -> None:
        self._store = store
        self._runner = runner or SubprocessGitRunner()
        self._holder = holder
        self._lease_ttl = lease_ttl

    # ---------- 内部 ----------

    async def _git_facts(self, clone_path: str) -> dict[str, dict[str, Any]]:
        r = await self._runner.run(["-C", clone_path, "worktree", "list", "--porcelain"])
        if not r.ok:
            raise WorktreeError(f"git worktree list failed: {self._tail(r)}")
        return parse_worktree_list(r.stdout)

    @staticmethod
    def _tail(r: GitResult) -> str:
        return ((r.stderr or r.stdout) or "").strip()[-200:]

    async def _active_records(self, issue_id: str) -> list[dict[str, Any]]:
        rows = await self._store.list_worktrees(issue_id)
        return [r for r in rows if r.get("state") in ACTIVE_STATES]

    async def _find_takeover(self, issue_id: str, cp: str,
                             facts: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
        """租约失败后：active 记录中同 path 且 git list 中 cp 存在 → 接管记录。"""
        for rec in await self._active_records(issue_id):
            if rec["path"] == cp and cp in facts:
                return rec
        return None

    async def _reload(self, worktree_id: str) -> dict[str, Any]:
        """从 store 重读记录；丢失即显式报错（不静默返回 None）。"""
        got = await self._store.get_worktree(worktree_id)
        if got is None:
            raise WorktreeError(f"worktree record {worktree_id} vanished from store")
        return got

    async def _raise_busy(self, resource: str, issue_id: str) -> None:
        holder = await self._store.lease_holder(resource)
        raise WorktreeBusyError(
            f"worktree lease for {issue_id} held by {holder!r}")

    async def _mark_drifted(self, rec: dict[str, Any], idem_key: str) -> None:
        try:
            await self._store.set_worktree_state(
                rec["issue_id"], rec["path"], "drifted", idem_key=idem_key)
        except ConcurrentModificationError:
            pass  # 已被并发写入；drifted 终态由后续对账维持

    async def _cleanup_failed(self, clone_path: str, cp: str, branch: str) -> None:
        for args in (
            ["-C", clone_path, "worktree", "remove", cp],
            ["-C", clone_path, "worktree", "prune"],
            ["-C", clone_path, "branch", "-D", branch],
        ):
            r = await self._runner.run(args)
            if not r.ok:
                logger.warning("worktree cleanup step not ok (%s): %s",
                               " ".join(args[2:4]), self._tail(r))

    # ---------- create ----------

    async def create(self, issue_id: str, branch: str, path: str,
                     base_ref: str, clone_path: str) -> dict[str, Any]:
        cp = canonicalize_windows_path(path)
        resource = f"wt:{issue_id}"
        got = await self._store.acquire_lease(resource, self._holder, self._lease_ttl)
        if not got:
            facts = await self._git_facts(clone_path)
            takeover = await self._find_takeover(issue_id, cp, facts)
            if takeover is not None:
                return takeover
            await self._raise_busy(resource, issue_id)
        try:
            active = await self._active_records(issue_id)
            facts = await self._git_facts(clone_path)
            same_cp = [r for r in active if r["path"] == cp]
            if same_cp:
                rec = same_cp[0]
                if cp in facts:
                    return rec  # 幂等接管：零 add 调用、零状态写
                await self._mark_drifted(rec, f"wt-drifted:{issue_id}")
                raise WorktreeError(
                    f"worktree path {cp} drifted (absent from git list); "
                    "janitor required")
            # 预检：冲突即拒
            if cp in facts:
                raise PathConflictError(f"path {cp} already used by another worktree")
            if any(r["branch"] == branch for r in active):
                raise PathConflictError(f"branch {branch!r} already checked out")
            if os.path.islink(Path(path)):
                raise PathConflictError(
                    f"{path} is a junction/symlink; refusing worktree create")
            if os.path.isdir(path):
                raise PathConflictError(f"{path} already exists as a directory")
            r = await self._runner.run(
                ["-C", clone_path, "worktree", "add", "-b", branch, cp, base_ref])
            if not r.ok:
                await self._cleanup_failed(clone_path, cp, branch)
                tail = self._tail(r)
                await self._store.append_event(
                    "worktree", issue_id, None, "failed",
                    idem_key=f"wt-create-failed:{issue_id}", result=tail)
                raise WorktreeError(f"git worktree add failed: {tail}")
            rec = await self._store.record_worktree(
                issue_id, cp, branch, idem_key=f"wt-create:{issue_id}")
            await self._store.set_worktree_state(
                issue_id, cp, "ready", idem_key=f"wt-ready:{issue_id}")
            return await self._store.get_worktree(rec["worktree_id"]) or rec
        finally:
            await self._store.release_lease(resource, self._holder)

    # ---------- verify ----------

    async def verify(self, issue_id: str, path: str,
                     clone_path: str) -> dict[str, Any]:
        cp = canonicalize_windows_path(path)
        facts = await self._git_facts(clone_path)
        present = cp in facts
        rec = next((r for r in await self._active_records(issue_id)
                    if r["path"] == cp), None)
        if rec is not None and not present:
            await self._mark_drifted(rec, f"wt-drifted:{issue_id}")
            got = await self._store.get_worktree(rec["worktree_id"])
            rec = got if got is not None else rec
        return {
            "path": cp,
            "present": present,
            "branch": facts.get(cp, {}).get("branch"),
            "record_state": rec["state"] if rec else None,
        }

    # ---------- remove ----------

    async def remove(self, issue_id: str, path: str, clone_path: str, *,
                     retry_seconds: float = 300.0) -> dict[str, Any]:
        cp = canonicalize_windows_path(path)
        resource = f"wt:{issue_id}"
        if not await self._store.acquire_lease(resource, self._holder, self._lease_ttl):
            await self._raise_busy(resource, issue_id)
        try:
            rec = next((r for r in await self._active_records(issue_id)
                        if r["path"] == cp), None)
            if rec is None:
                raise WorktreeError(f"no active worktree record for path {cp}")
            r = await self._runner.run(["-C", clone_path, "worktree", "remove", cp])
            if r.ok:
                await self._store.set_worktree_state(
                    issue_id, cp, "removed", idem_key=f"wt-remove:{issue_id}")
                return await self._reload(rec["worktree_id"])
            tail = self._tail(r)
            retry_at = datetime.fromtimestamp(
                time.time() + retry_seconds, tz=UTC).isoformat()
            await self._store.append_event(
                "worktree", rec["worktree_id"], rec["state"], "cleanup-pending",
                idem_key=f"wt-remove-pending:{issue_id}", result=tail,
                retry_at=retry_at)
            raise WorktreeError(
                f"git worktree remove failed (not forced): {tail}")
        finally:
            await self._store.release_lease(resource, self._holder)

    # ---------- prune ----------

    async def prune(self, clone_path: str,
                    issue_ids: list[str]) -> dict[str, int]:
        r = await self._runner.run(["-C", clone_path, "worktree", "prune"])
        if not r.ok:
            raise WorktreeError(f"git worktree prune failed: {self._tail(r)}")
        facts = await self._git_facts(clone_path)
        pruned = 0
        for issue_id in issue_ids:
            for rec in await self._active_records(issue_id):
                if rec["path"] not in facts:
                    try:
                        await self._store.set_worktree_state(
                            issue_id, rec["path"], "pruned",
                            idem_key=f"wt-prune:{issue_id}:{rec['worktree_id']}")
                        pruned += 1
                    except ConcurrentModificationError:
                        pass
        return {"pruned": pruned}
