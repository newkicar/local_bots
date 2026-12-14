"""GitHub Gateway：工厂访问 GitHub 的唯一出口（gh CLI 子进程统一封装，工单 06）。

设计约束（ADR-0007 / 交接文档）：
- runner 可注入：生产默认 SubprocessGhRunner（asyncio 子进程）；测试注入 fake runner
  记录调用形状与顺序，不碰真实 GitHub。
- 凭据只走本机 gh keyring：本模块从不传递 token 参数或环境变量，凭据永不回传环外。
- 日志只输出子命令名与退出码，不输出任何参数值；异常消息对 stderr/stdout 尾段统一
  redact_secrets 脱敏（ghp_/gho_/ghu_/ghs_/ghr_/github_pat_/lsv2_ 形态 token → ***）。
- fail-closed：gh 缺失或未登录时 ensure_ready() 分别抛 GhMissingError / GhAuthError。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"(?:gh[pousr]_|github_pat_|lsv2_)[A-Za-z0-9_]{8,}")


def redact_secrets(text: str) -> str:
    """把凭据形态的串替换为 ***（用于异常消息，保证 token 不落日志/库）。"""
    return _TOKEN_RE.sub("***", text)


class GhResult:
    """一次 gh 子进程调用的结果。"""

    __slots__ = ("exit_code", "ok", "stderr", "stdout")

    def __init__(self, ok: bool, exit_code: int, stdout: str, stderr: str) -> None:
        self.ok = ok
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr

    def __repr__(self) -> str:  # 便于 fake 记录断言
        return f"GhResult(ok={self.ok}, exit={self.exit_code})"


class GhError(RuntimeError):
    """gh 调用失败（业务级）。消息已脱敏。"""


class GhMissingError(GhError):
    """gh CLI 不可用（fail-closed）。"""


class GhAuthError(GhError):
    """gh 未登录（fail-closed）。"""


class SubprocessGhRunner:
    """默认 runner：本机 gh 子进程（凭据由 gh keyring 持有，本进程不注入任何 token）。"""

    async def run(self, args: list[str], *, timeout: float = 60.0) -> GhResult:
        try:
            proc = await asyncio.create_subprocess_exec(
                "gh", *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except (FileNotFoundError, OSError) as exc:
            return GhResult(False, 127, "", f"gh executable not found: {exc}")
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except TimeoutError:
            proc.kill()
            return GhResult(False, -1, "", f"gh timeout after {timeout:.0f}s")
        out = out.decode("utf-8", errors="replace") if out else ""
        err = err.decode("utf-8", errors="replace") if err else ""
        return GhResult(proc.returncode == 0, proc.returncode or 0, out, err)


class GitHubGateway:
    """工厂访问 GitHub 的唯一出口；所有 gh 调用收敛在此模块。"""

    def __init__(self, runner: SubprocessGhRunner | None = None) -> None:
        self._runner = runner or SubprocessGhRunner()
        self._ready: bool | None = None

    # ---- fail-closed 自检 -------------------------------------------------

    async def ensure_ready(self) -> None:
        """gh 可用且已登录；不满足即抛错（fail-closed，不静默降级）。"""
        if self._ready:
            return
        v = await self._runner.run(["--version"])
        if not v.ok:
            raise GhMissingError(
                f"gh CLI 不可用（exit {v.exit_code}）：{redact_secrets(v.stderr.strip()[-200:])}")
        a = await self._runner.run(["auth", "status"])
        if not a.ok:
            raise GhAuthError(
                f"gh 未登录（exit {a.exit_code}）：{redact_secrets(a.stderr.strip()[-200:])}")
        self._ready = True

    # ---- 内部 -------------------------------------------------------------

    async def _run_json(self, args: list[str]) -> object:
        r = await self._runner.run(args)
        head = args[1] if len(args) > 1 else args[0]
        logger.debug("gh %s ... rc=%d", head, r.exit_code)  # 只记子命令名，不记参数值
        if r.ok:
            try:
                return json.loads(r.stdout)
            except json.JSONDecodeError as exc:
                raise GhError(
                    f"gh {head} 输出非 JSON：{redact_secrets(r.stdout.strip()[-200:])}") from exc
        tail = (r.stderr or r.stdout).strip()[-200:]
        raise GhError(f"gh {' '.join(args[:2])} 失败（exit {r.exit_code}）：{redact_secrets(tail)}")

    # ---- 读 issue -----------------------------------------------------------

    async def read_issue(self, repo: str, number: int) -> dict | None:
        """读单个 issue（404 返回 None，其它失败 fail-closed 抛 GhError）。"""
        await self.ensure_ready()
        r = await self._runner.run(["api", f"repos/{repo}/issues/{number}"])
        logger.debug("gh api repos/.../issues rc=%d", r.exit_code)
        if r.ok:
            return json.loads(r.stdout)
        if "Not Found" in r.stdout:
            return None
        raise GhError(
            f"gh api issue {repo}#{number} 失败（exit {r.exit_code}）："
            f"{redact_secrets((r.stderr or r.stdout).strip()[-200:])}")

    async def create_issue(self, repo: str, title: str, body: str) -> str:
        """建 issue，返回其 URL。"""
        await self.ensure_ready()
        data = await self._run_json([
            "issue", "create", "--repo", repo,
            "--title", title, "--body", body, "--json", "url"])
        return str(data["url"])  # type: ignore[index]

    # ---- PR -----------------------------------------------------------------

    async def create_pr(
        self, repo: str, *, title: str, head: str, base: str, body: str = "",
    ) -> dict:
        """建 PR（head 指向 worktree 分支），返回 {"url", "number"}。"""
        await self.ensure_ready()
        data = await self._run_json([
            "pr", "create", "--repo", repo,
            "--title", title, "--body", body,
            "--head", head, "--base", base, "--json", "url,number"])
        return {"url": str(data["url"]), "number": int(data["number"])}  # type: ignore[index]

    async def merge_pr(
        self,
        repo: str,
        number: int,
        *,
        head_commit: str,
        method: str = "merge",
        delete_branch: bool = True,
    ) -> None:
        """合并 PR：显式合并方法 + --match-head-commit 锁 head（ADR-0007 决策 2）。

        非交互必须显式传方法旗标（缺省被 gh 拒绝）；默认 auto_merge=false 语义由
        本方法“发起即合并”承担，平台侧 auto-merge 永不使用。
        """
        if method not in {"merge", "squash", "rebase"}:
            raise ValueError(f"非法合并方法：{method!r}（仅 merge/squash/rebase）")
        await self.ensure_ready()
        args = ["pr", "merge", "--repo", repo, str(number),
                f"--{method}", "--match-head-commit", head_commit]
        if delete_branch:
            args.append("--delete-branch")
        r = await self._runner.run(args)
        logger.debug("gh pr merge rc=%d", r.exit_code)
        if not r.ok:
            raise GhError(
                f"gh pr merge {repo}#{number} 失败（exit {r.exit_code}）："
                f"{redact_secrets((r.stderr or r.stdout).strip()[-200:])}")

    # ---- 读 checks / 仓库设置 -------------------------------------------------

    async def read_checks(self, repo: str, ref: str) -> list[dict]:
        """读某 commit 的 check runs（ADR-0007 p6：Actions 读可用）。"""
        await self.ensure_ready()
        data = await self._run_json([
            "api", f"/repos/{repo}/commits/{ref}/check-runs", "--paginate"])
        runs = data.get("check_runs") if isinstance(data, dict) else data
        return list(runs or [])

    async def read_repo_settings(self, repo: str) -> dict:
        """读仓库设置（permissions / private / default_branch，ADR-0007 p2）。"""
        await self.ensure_ready()
        return await self._run_json(["api", f"/repos/{repo}"])  # type: ignore[return-value]
