"""GitHub Gateway：工厂访问 GitHub 的唯一出口（gh CLI 子进程统一封装，工单 06）。

设计约束（ADR-0007 / 交接文档）：
- runner 可注入：生产默认 SubprocessGhRunner（线程池 Popen；Python 3.14 Windows proactor
  的 create_subprocess_exec 报 WinError 5，实测后换）；测试注入 fake runner
  记录调用形状与顺序，不碰真实 GitHub。
- 凭据只走本机 gh keyring：本模块从不传递 token 参数或环境变量，凭据永不回传环外。
- 日志只输出子命令名与退出码，不输出任何参数值；异常消息对 stderr/stdout 尾段统一
  redact_secrets 脱敏（ghp_/gho_/ghu_/ghs_/ghr_/github_pat_/lsv2_ 形态 token → ***；
  形态正则单点 app/security.py::GITHUB_TOKEN_RE，#174 与活动文本脱敏双向复用）。
- fail-closed：gh 缺失或未登录时 ensure_ready() 分别抛 GhMissingError / GhAuthError。

已知边界（本工单不覆盖，承接方见下）：
- 能力探测/合并门拦（如 --match-head-commit 合格性重读）属工单 12（合并控制器核心）；网络重试/限流退避属服务层（工单 08 起）。
- ensure_ready 成功后 _ready 缓存，会话中凭据失效仅报通用 GhError（fail-closed 仍成立）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
from typing import Literal, Protocol
from urllib.parse import quote

from app.security import GITHUB_TOKEN_RE

logger = logging.getLogger(__name__)

_PR_URL_RE = re.compile(r"https://\S+/pull/\d+")


def redact_secrets(text: str) -> str:
    """把凭据形态的串替换为 ***（用于异常消息，保证 token 不落日志/库）。

    token 系正则单点 app/security.py::GITHUB_TOKEN_RE（#174：与 task_manager
    活动文本脱敏双向复用，避免 task_manager 反向依赖本上层模块）。
    """
    return GITHUB_TOKEN_RE.sub("***", text)


def _pr_head_matches(pr: dict, repo: str, head: str) -> bool:
    """PR 列表项 head 身份复核（#54 双保险）：head.ref 精确等于目标分支
    且 head.repo 同仓（拒 fork）。GitHub pulls?head= 过滤语义漂移时
    fail-closed：宁可返回 None 走 create_pr，也不误认无关 PR。"""
    hd = pr.get("head") or {}
    hd_repo = (hd.get("repo") or {}).get("full_name")
    return hd.get("ref") == head and hd_repo == repo


class GhResult:
    """一次 gh 子过程调用的结果。"""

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


class GhRunner(Protocol):
    """gh 调用契约：运行命令并返回 GhResult；注入点，默认实现 SubprocessGhRunner。"""

    async def run(self, args: list[str], *, timeout: float = 60.0) -> GhResult: ...


def _parse_json_docs(raw: str) -> list[object]:
    """解析拼接的 JSON 文档（gh api --paginate 多页 stdout 为多个 JSON 拼在一起）。"""
    decoder = json.JSONDecoder()
    docs: list[object] = []
    idx = 0
    while True:
        while idx < len(raw) and raw[idx].isspace():
            idx += 1
        if idx >= len(raw):
            break
        doc, idx = decoder.raw_decode(raw, idx)
        docs.append(doc)
    return docs


class SubprocessGhRunner:
    """默认 runner：本机 gh 子过程（凭据由 gh keyring 持有，本过程不注入任何 token）。

    二进制解析顺序：构造注入 gh_bin > PATH 上的 gh（#94：LD_FACTORY_GH_BIN 钉位
    归位 Settings.ld_factory_gh_bin，由组合根 main.py 经本构造参数注入；
    本模块不直读环境变量——.env.example 纪律单点）。
    """

    def __init__(self, gh_bin: str | None = None) -> None:
        self._gh = gh_bin or "gh"

    async def run(self, args: list[str], *, timeout: float = 60.0) -> GhResult:
        # Python 3.14 Windows proactor：create_subprocess_exec 报 WinError 5（实测），
        # 改线程池 + 同步 Popen。语义不变：不拼 shell、参数数组、spawn 失败→127、超时→-1。
        def _spawn() -> tuple[bool, int, str, str]:
            # 线程池内同步 spawn，返回 (timed_out, rc, out, err)
            p = subprocess.Popen(
                [self._gh, *args],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                raw_out, raw_err = p.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
                return True, -1, "", f"gh timeout after {timeout:.0f}s"
            rc = p.returncode if p.returncode is not None else 0
            out = raw_out.decode("utf-8", errors="replace") if raw_out else ""
            err = raw_err.decode("utf-8", errors="replace") if raw_err else ""
            return False, rc, out, err

        try:
            timed_out, rc, out, err = await asyncio.to_thread(_spawn)
        except (FileNotFoundError, OSError) as exc:
            return GhResult(False, 127, "", f"gh executable not found: {exc}")
        if timed_out:
            return GhResult(False, -1, "", err)
        return GhResult(rc == 0, rc, out, err)


class GitHubGateway:
    """工厂访问 GitHub 的唯一出口；所有 gh 调用收敛在此模块。"""

    def __init__(self, runner: GhRunner | None = None) -> None:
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

    @staticmethod
    def _gh_error(args: list[str], r: GhResult) -> GhError:
        """失败分支共享：取 stderr（空则 stdout）末 200 字符并脱敏，包成 GhError。"""
        tail = (r.stderr or r.stdout).strip()[-200:]
        return GhError(f"gh {' '.join(args[:2])} 失败（exit {r.exit_code}）：{redact_secrets(tail)}")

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
        raise self._gh_error(args, r)

    # ---- 读 issue -----------------------------------------------------------

    async def read_issue(self, repo: str, number: int) -> dict | None:
        """读单个 issue（404 返回 None，其它失败 fail-closed 抛 GhError）。

        404 判断：真实 gh api 404 时 stdout 为空、消息 gh: Not Found (HTTP 404)
        在 stderr，故查 (stderr or stdout)。
        """
        await self.ensure_ready()
        r = await self._runner.run(["api", f"repos/{repo}/issues/{number}"])
        logger.debug("gh api repos/.../issues rc=%d", r.exit_code)
        if r.ok:
            try:
                return json.loads(r.stdout)
            except json.JSONDecodeError as exc:
                raise GhError(
                    f"gh api issue {repo}#{number} 输出非 JSON："
                    f"{redact_secrets(r.stdout.strip()[-200:])}") from exc
        if "Not Found" in (r.stderr or r.stdout):
            return None
        raise self._gh_error(["api", f"repos/{repo}/issues/{number}"], r)

    async def list_open_issues(self, repo: str, limit: int = 50) -> list[dict]:
        """预取 open issues 清单（T23：planner 只读沙箱不能自调 gh，由服务端代取）。

        gh api 的 issues 列表会混入 PR（带 pull_request 键），过滤之；
        非 0 退出 / 输出非 JSON 数组 -> 抛 GhError fail-closed。
        """
        await self.ensure_ready()
        limit = max(1, min(100, int(limit)))
        r = await self._runner.run(
            ["api", f"repos/{repo}/issues?state=open&per_page={limit}"])
        logger.debug("gh api repos/.../issues(open) rc=%d", r.exit_code)
        if not r.ok:
            raise self._gh_error(
                ["api", f"repos/{repo}/issues?state=open"], r)
        try:
            items = json.loads(r.stdout)
        except json.JSONDecodeError as exc:
            raise GhError(
                f"gh api issue 清单 {repo} 输出非 JSON："
                f"{redact_secrets(r.stdout.strip()[-200:])}") from exc
        if not isinstance(items, list):
            raise GhError(
                f"gh api issue 清单 {repo} 输出非 JSON 数组："
                f"{redact_secrets(r.stdout.strip()[-200:])}")
        # issues 端点会混入 PR（带 pull_request 键）——过滤
        return [it for it in items
                if isinstance(it, dict) and "pull_request" not in it]

    async def read_pr(self, repo: str, number: int) -> dict | None:
        """读单个 PR（404 返回 None，其它失败 fail-closed 抛 GhError）。

        T11 独立评审：verdict 绑定 head SHA，接受 verdict 前需复读当前
        head 校验未移动；head.sha 缺失/PR 不存在同样 fail-closed。
        """
        await self.ensure_ready()
        r = await self._runner.run(["api", f"repos/{repo}/pulls/{number}"])
        logger.debug("gh api repos/.../pulls rc=%d", r.exit_code)
        if r.ok:
            try:
                return json.loads(r.stdout)
            except json.JSONDecodeError as exc:
                raise GhError(
                    f"gh api PR {repo}#{number} 输出非 JSON："
                    f"{redact_secrets(r.stdout.strip()[-200:])}") from exc
        if "Not Found" in (r.stderr or r.stdout):
            return None
        raise self._gh_error(["api", f"repos/{repo}/pulls/{number}"], r)

    async def create_issue(self, repo: str, title: str, body: str, *,
                           labels: list[str] | None = None) -> str:
        """建 issue，返回其 URL。

        gh issue create 成功时 stdout 即 issue URL（gh 2.106.0 无 --json
        旗标，T17 实跑发现）；URL 缺失 fail-closed。
        #70：labels 可选（蜂群缺陷严重度标签）；标签不存在等 gh 失败
        照常抛 GhError，由调用方决定降级重试（严重度已入标题，信息不丢）。
        """
        await self.ensure_ready()
        args = ["issue", "create", "--repo", repo,
                "--title", title, "--body", body]
        for label in labels or []:
            label = str(label).strip()
            if label:
                args += ["--label", label]
        r = await self._runner.run(args)
        logger.debug("gh issue create rc=%d", r.exit_code)
        if not r.ok:
            raise self._gh_error(args, r)
        url = next((ln.strip() for ln in r.stdout.splitlines() if ln.strip()), "")
        if not url.startswith(("http://", "https://")):
            tail = (r.stdout or r.stderr).strip()[-200:]
            raise GhError(
                f"gh issue create 成功但 stdout 无 issue URL："
                f"{redact_secrets(tail)}")
        return url

    async def close_issue(self, repo: str, number: int, *,
                          comment: str | None = None,
                          reason: str = "not_planned") -> None:
        """#71 自主关闭 issue（全托管档策略动作；调用方负责去重与审计）。

        gh issue close 幂等语义：已关闭的 issue 再关不报错（stdout 提示
        already closed），此处照常视为成功；失败抛 GhError 由调用方兜底。
        """
        await self.ensure_ready()
        args = ["issue", "close", f"{repo}#{int(number)}",
                "--reason", reason]
        if comment:
            args += ["--comment", comment]
        r = await self._runner.run(args)
        logger.debug("gh issue close rc=%d", r.exit_code)
        if not r.ok:
            raise self._gh_error(args, r)

    # ---- PR -----------------------------------------------------------------

    async def find_open_pr(self, repo: str, head: str) -> dict | None:
        """按 head 分支查开放 PR（无则 None；读取失败 fail-closed 抛 GhError）。

        T24 re-entry 去重：同一 head 分支已存在 PR（重试/修复循环/重启后
        收尾重入）时复用，避免 `gh pr create` 对已有 PR 的分支重复创建
        失败（gh 对重复 head 直接 exit 1）。取 number 最大者为确定性
        结果（一分支一工厂 PR 约定下正常至多一条）。

        #54：GitHub `pulls?head=` 只认 `owner:branch` 格式；裸分支名（即使
        URL 编码成 %2F）被 GitHub 忽略过滤、返回全部开放 PR（实测
        head=factory%2Fissue-46 误返回无关 PR#14）。双重保险：① 查询用
        owner:branch；② 客户端复核 head.ref/head.repo（_pr_head_matches），
        过滤语义再漂移也 fail-closed 返回 None（走 create_pr），不误认无关 PR。
        """
        await self.ensure_ready()
        owner, _, _repo_name = repo.partition("/")
        q = quote(f"{owner}:{head}", safe='')
        args = ["api", (f"repos/{repo}/pulls?head={q}"
                 "&state=open&per_page=30")]
        r = await self._runner.run(args)
        logger.debug("gh api pulls?head rc=%d", r.exit_code)
        if not r.ok:
            raise self._gh_error(args, r)
        try:
            docs = json.loads(r.stdout)
        except json.JSONDecodeError as exc:
            raise GhError(
                f"gh api PR 列表输出非 JSON："
                f"{redact_secrets(r.stdout.strip()[-200:])}") from exc
        if not isinstance(docs, list) or not docs:
            return None
        best = max(
            (d for d in docs
             if isinstance(d, dict) and d.get("number")
             and _pr_head_matches(d, repo, head)),
            key=lambda d: int(d["number"]), default=None)
        if best is None:
            return None
        return {"url": f"https://github.com/{repo}/pull/{best['number']}",
                "number": int(best["number"])}

    async def create_pr(
        self, repo: str, *, title: str, head: str, base: str, body: str = "",
    ) -> dict:
        """建 PR（head 指向 worktree 分支），返回 {"url", "number"}。

        gh pr create 成功时 stdout 即 PR URL（gh 2.106.0 无 --json 旗标，
        T17 实跑发现）；URL 缺失 fail-closed，number 从 URL 末段推导。
        """
        await self.ensure_ready()
        args = ["pr", "create", "--repo", repo,
                "--title", title, "--body", body,
                "--head", head, "--base", base]
        r = await self._runner.run(args)
        logger.debug("gh pr create rc=%d", r.exit_code)
        if not r.ok:
            raise self._gh_error(args, r)
        m = _PR_URL_RE.search(r.stdout)
        if not m:
            tail = (r.stdout or r.stderr).strip()[-200:]
            raise GhError(
                f"gh pr create 成功但 stdout 无 PR URL：{redact_secrets(tail)}")
        url = m.group(0)
        return {"url": url, "number": int(url.rstrip("/").rsplit("/", 1)[-1])}

    async def merge_pr(
        self,
        repo: str,
        number: int,
        *,
        head_commit: str,
        method: Literal["merge", "squash", "rebase"] = "merge",
        delete_branch: bool = True,
        dry_run: bool = False,
    ) -> list[str] | None:
        """合并 PR：显式合并方法 + --match-head-commit 锁 head（ADR-0007 决策 2）。

        非交互必须显式传方法旗标（缺省被 gh 拒绝）；默认 auto_merge=false 语义由
        本方法“发起即合并”承担，平台侧 auto-merge 永不使用。
        dry_run=True 时仅返回 argv 供记录，不调 runner；正常路径返回 None。
        """
        if method not in {"merge", "squash", "rebase"}:
            raise ValueError(f"非法合并方法：{method!r}（仅 merge/squash/rebase）")
        await self.ensure_ready()
        args = ["pr", "merge", "--repo", repo, str(number),
                f"--{method}", "--match-head-commit", head_commit]
        if delete_branch:
            args.append("--delete-branch")
        if dry_run:
            return args
        r = await self._runner.run(args)
        logger.debug("gh pr merge rc=%d", r.exit_code)
        if not r.ok:
            raise self._gh_error(args, r)

    # ---- 读 checks / 仓库设置 -------------------------------------------------

    async def read_checks(self, repo: str, ref: str) -> list[dict]:
        """读某 commit 的 check runs（ADR-0007 p6：Actions 读可用）。

        --paginate 多页 stdout 为拼接 JSON 文档，逐文档解析并合并 check_runs。
        """
        await self.ensure_ready()
        args = ["api", f"/repos/{repo}/commits/{ref}/check-runs", "--paginate"]
        r = await self._runner.run(args)
        logger.debug("gh api .../check-runs rc=%d", r.exit_code)
        if r.ok:
            runs: list[dict] = []
            for doc in _parse_json_docs(r.stdout):
                if isinstance(doc, dict):
                    runs.extend(doc.get("check_runs") or [])
                elif isinstance(doc, list):
                    runs.extend(doc)
            return runs
        raise self._gh_error(args, r)

    async def read_repo_settings(self, repo: str) -> dict:
        """读仓库设置（permissions / private / default_branch，ADR-0007 p2）。"""
        await self.ensure_ready()
        return await self._run_json(["api", f"/repos/{repo}"])  # type: ignore[return-value]

    async def clone_repo(self, repo: str, dest: str) -> None:
        """#68：克隆仓库到本地数据目录（gh repo clone；凭据仍只走本机 gh keyring）。

        失败抛 GhError（消息脱敏）；调用方须保证失败时不写台账。
        """
        await self.ensure_ready()
        r = await self._runner.run(["repo", "clone", repo, dest], timeout=600.0)
        logger.debug("gh repo clone ... rc=%d", r.exit_code)  # 只记子命令名
        if not r.ok:
            raise self._gh_error(["repo", "clone"], r)
